
#!/usr/bin/env python3
"""
Raspberry Pi 4B - Digital Twin Sensor Acquisition

Sensors:
  MPU6050       I2C: SDA GPIO2, SCL GPIO3
  PZEM-004T v3  UART: /dev/serial0 (TTL UART only)
  DS18B20       1-Wire: GPIO4
  Hall sensor   Digital input: GPIO17

Output:
  Console JSON + local JSON Lines log

This script does NOT publish to AWS yet.
"""

import json
import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path

import serial
from smbus2 import SMBus
from gpiozero import DigitalInputDevice


# ============================================================
# CONFIGURATION
# ============================================================

I2C_BUS = 1
MPU6050_ADDRESS = 0x68

PZEM_PORT = "/dev/serial0"
PZEM_BAUD = 9600
PZEM_ADDRESS = 0xF8  # Typical PZEM-004T V3 default

HALL_GPIO = 17       # BCM GPIO17, physical pin 11
HALL_ACTIVE_LOW = False
# Set True if your module signals detection with a LOW output.

DS18B20_BASE = Path("/sys/bus/w1/devices")

SAMPLE_INTERVAL_SECONDS = 1.0
LOG_DIRECTORY = Path.home() / "digital-twin" / "logs"
LOG_FILE = LOG_DIRECTORY / "sensor_telemetry.jsonl"

# Set False if you do not want to use the PZEM UART.
ENABLE_PZEM = True

# Set False if you want to test other sensors before enabling PZEM.
ENABLE_MPU6050 = True
ENABLE_DS18B20 = True
ENABLE_HALL = True


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
)

LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)


# ============================================================
# MPU6050
# ============================================================

class MPU6050:
    # MPU6050 register map
    REG_PWR_MGMT_1 = 0x6B
    REG_SMPLRT_DIV = 0x19
    REG_CONFIG = 0x1A
    REG_GYRO_CONFIG = 0x1B
    REG_ACCEL_CONFIG = 0x1C
    REG_ACCEL_XOUT_H = 0x3B

    def __init__(self, bus_number=1, address=0x68):
        self.address = address
        self.bus = SMBus(bus_number)

        # Wake the device.
        self.bus.write_byte_data(
            self.address, self.REG_PWR_MGMT_1, 0x00
        )
        time.sleep(0.1)

        # Accelerometer range: +/-2 g.
        self.bus.write_byte_data(
            self.address, self.REG_ACCEL_CONFIG, 0x00
        )

        # Gyroscope range: +/-250 degrees/second.
        self.bus.write_byte_data(
            self.address, self.REG_GYRO_CONFIG, 0x00
        )

        # Basic sample configuration.
        self.bus.write_byte_data(
            self.address, self.REG_SMPLRT_DIV, 0x07
        )
        self.bus.write_byte_data(
            self.address, self.REG_CONFIG, 0x00
        )

        logging.info("MPU6050 initialized at 0x%02X", address)

    @staticmethod
    def signed_16(high, low):
        value = (high << 8) | low
        return value - 65536 if value >= 32768 else value

    def read(self):
        raw = self.bus.read_i2c_block_data(
            self.address, self.REG_ACCEL_XOUT_H, 14
        )

        ax = self.signed_16(raw[0], raw[1])
        ay = self.signed_16(raw[2], raw[3])
        az = self.signed_16(raw[4], raw[5])

        # Bytes 6 and 7 contain temperature.
        temp_raw = self.signed_16(raw[6], raw[7])

        gx = self.signed_16(raw[8], raw[9])
        gy = self.signed_16(raw[10], raw[11])
        gz = self.signed_16(raw[12], raw[13])

        # Sensitivity at configured ranges:
        # Accelerometer +/-2g: 16384 LSB/g
        # Gyroscope +/-250 dps: 131 LSB/(degree/second)
        g_to_ms2 = 9.80665

        return {
            "accel_x_ms2": round(ax / 16384.0 * g_to_ms2, 3),
            "accel_y_ms2": round(ay / 16384.0 * g_to_ms2, 3),
            "accel_z_ms2": round(az / 16384.0 * g_to_ms2, 3),
            "gyro_x_dps": round(gx / 131.0, 3),
            "gyro_y_dps": round(gy / 131.0, 3),
            "gyro_z_dps": round(gz / 131.0, 3),
            "temperature_c": round(temp_raw / 340.0 + 36.53, 2),
        }

    def close(self):
        self.bus.close()


# ============================================================
# PZEM-004T V3 - MODBUS RTU OVER TTL UART
# ============================================================

def modbus_crc16(data):
    """Calculate the Modbus RTU CRC16."""
    crc = 0xFFFF

    for byte in data:
        crc ^= byte

        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1

    return crc & 0xFFFF


class PZEM004TV3:
    """
    Reader for PZEM-004T V3 using its TTL UART interface.

    Verify the device model, UART voltage levels, address and
    register map before enabling this reader.
    """

    def __init__(
        self,
        port="/dev/serial0",
        baudrate=9600,
        address=0xF8,
    ):
        self.address = address

        self.ser = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=1.0,
        )

        logging.info("PZEM UART opened on %s", port)

    def read_registers(self):
        # Modbus function 0x04: read input registers.
        # Start at 0x0000, read 10 registers.
        request = bytes([
            self.address,
            0x04,
            0x00, 0x00,
            0x00, 0x0A,
        ])

        crc = modbus_crc16(request)
        request += bytes([crc & 0xFF, (crc >> 8) & 0xFF])

        self.ser.reset_input_buffer()
        self.ser.write(request)
        self.ser.flush()

        # Response: address + function + byte count +
        # 20 data bytes + 2 CRC bytes = 25 bytes.
        response = self.ser.read(25)

        if len(response) != 25:
            raise TimeoutError(
                f"PZEM response incomplete: received {len(response)}/25 bytes"
            )

        if response[0] != self.address:
            raise ValueError("PZEM response address mismatch")

        if response[1] != 0x04 or response[2] != 20:
            raise ValueError(
                f"Unexpected PZEM response header: {response[:3].hex()}"
            )

        received_crc = response[-2] | (response[-1] << 8)
        calculated_crc = modbus_crc16(response[:-2])

        if received_crc != calculated_crc:
            raise ValueError("PZEM CRC validation failed")

        data = response[3:23]

        registers = [
            (data[i] << 8) | data[i + 1]
            for i in range(0, 20, 2)
        ]

        return registers

    def read(self):
        regs = self.read_registers()

        # PZEM-004T V3 register layout:
        # 0: voltage (0.1 V)
        # 1-2: current (0.001 A, low word first)
        # 3-4: active power (0.1 W, low word first)
        # 5-6: active energy (Wh, low word first)
        # 7: frequency (0.1 Hz)
        # 8: power factor (0.01)
        # 9: alarm status

        current_raw = regs[1] | (regs[2] << 16)
        power_raw = regs[3] | (regs[4] << 16)
        energy_raw = regs[5] | (regs[6] << 16)

        return {
            "voltage_v": round(regs[0] / 10.0, 2),
            "current_a": round(current_raw / 1000.0, 3),
            "power_w": round(power_raw / 10.0, 2),
            "energy_wh": energy_raw,
            "frequency_hz": round(regs[7] / 10.0, 1),
            "power_factor": round(regs[8] / 100.0, 2),
            "alarm_status": regs[9],
        }

    def close(self):
        self.ser.close()


# ============================================================
# DS18B20
# ============================================================

class DS18B20:
    def __init__(self, base_path=DS18B20_BASE):
        self.base_path = Path(base_path)

    def read(self):
        sensor_files = sorted(
            self.base_path.glob("28-*/w1_slave")
        )

        if not sensor_files:
            raise FileNotFoundError(
                "No DS18B20 found. Check 1-Wire configuration and wiring."
            )

        readings = []

        for sensor_file in sensor_files:
            lines = sensor_file.read_text().strip().splitlines()

            if len(lines) < 2 or not lines[0].endswith("YES"):
                raise ValueError(
                    f"DS18B20 CRC check failed: {sensor_file.parent.name}"
                )

            marker = "t="
            position = lines[1].find(marker)

            if position == -1:
                raise ValueError("DS18B20 temperature field missing")

            temp_milli_c = int(lines[1][position + len(marker):])
            temp_c = temp_milli_c / 1000.0

            readings.append({
                "device_id": sensor_file.parent.name,
                "temperature_c": round(temp_c, 3),
            })

        # Return all detected sensors to support future expansion.
        return {
            "sensors": readings,
            "count": len(readings),
        }


# ============================================================
# HALL-EFFECT SENSOR
# ============================================================

class HallSensor:
    def __init__(self, gpio_pin=17, active_low=False):
        active_state = not active_low

        self.device = DigitalInputDevice(
            gpio_pin,
            pull_up=None,
            active_state=active_state,
        )

        logging.info(
            "Hall sensor configured on BCM GPIO%d", gpio_pin
        )

    def read(self):
        return {
            "detected": bool(self.device.is_active),
            "raw_gpio_level": int(self.device.value),
        }

    def close(self):
        self.device.close()


# ============================================================
# TELEMETRY COLLECTION
# ============================================================

def read_safely(sensor_name, sensor, output_key):
    """
    Read one sensor independently.
    Failure in one reader does not stop the other readers.
    """
    if sensor is None:
        return None, {
            "status": "disabled_or_unavailable",
            "error": None,
        }

    try:
        result = sensor.read()

        return result, {
            "status": "ok",
            "error": None,
        }

    except Exception as exc:
        logging.exception("%s read failed", sensor_name)

        return None, {
            "status": "error",
            "error": str(exc),
        }


def write_jsonl(payload):
    with LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(payload, allow_nan=False) + "\n")


def main():
    devices = {
        "mpu6050": None,
        "pzem": None,
        "ds18b20": None,
        "hall_effect": None,
    }

    stop_requested = False

    def request_stop(signum, frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        # Initialize each sensor independently.
        if ENABLE_MPU6050:
            try:
                devices["mpu6050"] = MPU6050(
                    I2C_BUS, MPU6050_ADDRESS
                )
            except Exception:
                logging.exception("MPU6050 initialization failed")

        if ENABLE_PZEM:
            try:
                devices["pzem"] = PZEM004TV3(
                    PZEM_PORT, PZEM_BAUD, PZEM_ADDRESS
                )
            except Exception:
                logging.exception("PZEM initialization failed")

        if ENABLE_DS18B20:
            devices["ds18b20"] = DS18B20()

        if ENABLE_HALL:
            try:
                devices["hall_effect"] = HallSensor(
                    HALL_GPIO, HALL_ACTIVE_LOW
                )
            except Exception:
                logging.exception("Hall sensor initialization failed")

        logging.info("Starting integrated sensor acquisition")
        logging.info("JSONL log: %s", LOG_FILE)

        while not stop_requested:
            cycle_start = time.monotonic()

            payload = {
                "device_id": "machine-twin-01",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "sensors": {},
                "sensor_status": {},
            }

            for name in (
                "mpu6050",
                "pzem",
                "ds18b20",
                "hall_effect",
            ):
                value, status = read_safely(
                    name, devices[name], name
                )

                payload["sensors"][name] = value
                payload["sensor_status"][name] = status

            try:
                write_jsonl(payload)
            except Exception:
                logging.exception("Failed to write telemetry log")

            print(json.dumps(payload, indent=2, allow_nan=False))

            elapsed = time.monotonic() - cycle_start
            time.sleep(max(0.0, SAMPLE_INTERVAL_SECONDS - elapsed))

    finally:
        for name, device in devices.items():
            if device is not None:
                try:
                    device.close()
                except Exception:
                    logging.exception(
                        "Error closing sensor %s", name
                    )

        logging.info("Sensor acquisition stopped")


if __name__ == "__main__":
    main()
