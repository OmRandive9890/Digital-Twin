
import time
import json
import serial
from datetime import datetime, timezone

SERIAL_PORT = "/dev/serial0"
BAUD_RATE = 9600

# Common PZEM-004T V3.0 addresses:
# 0xF8 is used by many libraries as the default address.
# If your meter has a configured address, use that instead.
METER_ADDRESS = 0xF8


def modbus_crc16(data: bytes) -> int:
    """Calculate Modbus RTU CRC-16."""
    crc = 0xFFFF

    for byte in data:
        crc ^= byte

        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1

    return crc & 0xFFFF


def add_crc(data: bytes) -> bytes:
    crc = modbus_crc16(data)
    return data + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def read_pzem(ser):
    """
    Read 10 input registers from PZEM-004T V3.0.
    Modbus function 0x04, starting register 0x0000.
    """

    request = add_crc(
        bytes([
            METER_ADDRESS,
            0x04,       # Read input registers
            0x00, 0x00, # Starting register
            0x00, 0x0A  # Read 10 registers
        ])
    )

    ser.reset_input_buffer()
    ser.write(request)
    ser.flush()

    # Response: address + function + byte count +
    # 20 data bytes + 2 CRC bytes = 25 bytes.
    response = ser.read(25)

    if len(response) != 25:
        raise TimeoutError(
            f"Expected 25 response bytes, received {len(response)}. "
            "Check UART wiring, AC power, address and baud rate."
        )

    received_crc = response[-2] | (response[-1] << 8)
    calculated_crc = modbus_crc16(response[:-2])

    if received_crc != calculated_crc:
        raise ValueError("Invalid Modbus CRC; check wiring/noise.")

    if response[0] != METER_ADDRESS:
        raise ValueError(
            f"Unexpected meter address: {response[0]:#04x}"
        )

    if response[1] != 0x04 or response[2] != 20:
        raise ValueError(f"Unexpected Modbus response: {response.hex()}")

    # Ten 16-bit registers, big-endian within each register.
    regs = [
        int.from_bytes(response[i:i + 2], "big")
        for i in range(3, 23, 2)
    ]

    # PZEM V3.0 register map:
    # 0: voltage, scale 0.1 V
    # 1-2: current, scale 0.001 A
    # 3-4: active power, scale 0.1 W
    # 5-6: energy, Wh
    # 7: frequency, scale 0.1 Hz
    # 8: power factor, scale 0.01
    # 9: alarm

    current_raw = regs[1] | (regs[2] << 16)
    power_raw = regs[3] | (regs[4] << 16)
    energy_raw = regs[5] | (regs[6] << 16)

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "voltage_V": regs[0] / 10.0,
        "current_A": current_raw / 1000.0,
        "power_W": power_raw / 10.0,
        "energy_Wh": energy_raw,
        "energy_kWh": energy_raw / 1000.0,
        "frequency_Hz": regs[7] / 10.0,
        "power_factor": regs[8] / 100.0,
        "alarm": regs[9],
    }


def main():
    print(f"Opening {SERIAL_PORT} at {BAUD_RATE} baud")

    with serial.Serial(
        port=SERIAL_PORT,
        baudrate=BAUD_RATE,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=2.0,
        write_timeout=2.0,
    ) as ser:

        time.sleep(0.2)
        print("Reading PZEM-004T V3.0...")

        while True:
            try:
                measurements = read_pzem(ser)
                print(json.dumps(measurements, indent=2))

            except (TimeoutError, ValueError, serial.SerialException) as exc:
                print(f"Read error: {exc}")

            time.sleep(2)


if __name__ == "__main__":
    main()
