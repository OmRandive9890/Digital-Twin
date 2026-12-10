
#!/usr/bin/env python3

import json
import time
import logging
import threading

from datetime import datetime, timezone
from pathlib import Path

from awsiot import mqtt_connection_builder
from awscrt import mqtt

from gpiozero import DigitalInputDevice

# Reuse your tested sensor drivers
from digital_twin_sensors import (
    MPU6050,
    PZEM004TV3,
    DS18B20
)


# ============================================================
# CONFIGURATION
# ============================================================

ENDPOINT = "a23e3qhcmsuw2g-ats.iot.ap-south-1.amazonaws.com"

CLIENT_ID = "DigitalTwin-RaspberryPi-01"

CERT_DIR = "/home/jensenhuang/digital-twin/certs"

CA_FILE = f"{CERT_DIR}/Amazon-root-CA-1.pem"
CERT_FILE = f"{CERT_DIR}/device.pem.crt"
KEY_FILE = f"{CERT_DIR}/private.pem.key"

TOPIC = "digitaltwin/sensors"

PUBLISH_INTERVAL = 5

# Hall sensor configuration
HALL_GPIO = 17
HALL_ACTIVE_LOW = False

# Number of magnets producing one pulse each per revolution.
# Change this if your motor uses multiple magnets.
MAGNETS_PER_REVOLUTION = 1

# Logging
LOG_DIRECTORY = Path.home() / "digital-twin" / "logs"
LOG_FILE = LOG_DIRECTORY / "aws_telemetry.jsonl"

LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s"
)


# ============================================================
# HALL SENSOR WITH RPM CALCULATION
# ============================================================

class HallRPM:

    def __init__(self, gpio_pin, active_low=False):

        self.magnets_per_revolution = MAGNETS_PER_REVOLUTION

        self.pulse_count = 0
        self.lock = threading.Lock()

        self.last_read_time = time.monotonic()

        self.device = DigitalInputDevice(
            gpio_pin,
            pull_up=None,
            active_state=not active_low,
            bounce_time=0.002
        )

        self.device.when_activated = self.count_pulse

        logging.info(
            "Hall RPM sensor initialized on GPIO%d",
            gpio_pin
        )

    def count_pulse(self):

        with self.lock:
            self.pulse_count += 1

    def read(self):

        current_time = time.monotonic()
        elapsed = current_time - self.last_read_time

        with self.lock:
            pulses = self.pulse_count
            self.pulse_count = 0

        self.last_read_time = current_time

        if elapsed <= 0:
            raise ValueError("Invalid RPM measurement interval")

        rpm = (
            pulses * 60.0 /
            (elapsed * self.magnets_per_revolution)
        )

        return {
            "speed_rpm": round(rpm, 2),
            "pulse_count": pulses,
            "magnets_per_revolution":
                self.magnets_per_revolution,
            "detected": bool(self.device.is_active)
        }

    def close(self):
        self.device.close()


# ============================================================
# SENSOR INITIALIZATION
# ============================================================

def initialize_sensors():

    devices = {
        "mpu6050": None,
        "pzem": None,
        "ds18b20": None,
        "hall_effect": None
    }

    init_errors = {}

    constructors = {
        "mpu6050": lambda: MPU6050(1, 0x68),

        "pzem": lambda: PZEM004TV3(
            "/dev/serial0",
            9600,
            0xF8
        ),

        "ds18b20": lambda: DS18B20(),

        "hall_effect": lambda: HallRPM(
            HALL_GPIO,
            HALL_ACTIVE_LOW
        )
    }

    for name, constructor in constructors.items():

        try:
            devices[name] = constructor()
            logging.info("%s initialized successfully", name)

        except Exception as exc:

            init_errors[name] = str(exc)

            logging.exception(
                "%s initialization failed",
                name
            )

    return devices, init_errors


# ============================================================
# SENSOR READING WITH DS18B20 RETRIES
# ============================================================

def read_sensor(name, sensor):

    if sensor is None:
        raise RuntimeError("Sensor unavailable")

    if name == "ds18b20":

        last_error = None

        for attempt in range(3):

            try:
                return sensor.read()

            except Exception as exc:

                last_error = exc

                logging.warning(
                    "DS18B20 attempt %d/3 failed: %s",
                    attempt + 1,
                    exc
                )

                if attempt < 2:
                    time.sleep(0.2)

        raise last_error

    return sensor.read()


def read_safely(name, sensor, init_errors):

    try:

        value = read_sensor(name, sensor)

        return value, {
            "status": "ok",
            "error": None
        }

    except Exception as exc:

        logging.error("%s reading failed: %s", name, exc)

        status = (
            "initialization_error"
            if name in init_errors
            else "error"
        )

        return None, {
            "status": status,
            "error": str(exc)
        }


# ============================================================
# LOCAL JSONL STORAGE
# ============================================================

def save_locally(payload):

    with LOG_FILE.open("a", encoding="utf-8") as file:

        file.write(
            json.dumps(payload, allow_nan=False) + "\n"
        )


# ============================================================
# AWS IOT CORE CONNECTION
# ============================================================

def connect_aws():

    logging.info("Connecting to AWS IoT Core...")

    connection = mqtt_connection_builder.mtls_from_path(

        endpoint=ENDPOINT,

        cert_filepath=CERT_FILE,

        pri_key_filepath=KEY_FILE,

        ca_filepath=CA_FILE,

        client_id=CLIENT_ID,

        clean_session=True,

        keep_alive_secs=30
    )

    connection.connect().result(timeout=30)

    logging.info("Connected successfully to AWS IoT Core")

    return connection


# ============================================================
# MAIN APPLICATION
# ============================================================

def main():

    connection = None

    devices = {}
    init_errors = {}

    sequence = 0

    try:

        # Initialize all sensors
        devices, init_errors = initialize_sensors()

        # Connect to AWS
        connection = connect_aws()

        logging.info("Starting Digital Twin telemetry publisher")

        while True:

            cycle_start = time.monotonic()

            sequence += 1

            payload = {

                "device_id": CLIENT_ID,

                "timestamp": datetime.now(
                    timezone.utc
                ).isoformat(),

                "sequence": sequence,

                "sensors": {},

                "sensor_status": {},

                "source": "raspberry_pi"
            }

            # Read every sensor independently
            for name in (
                "mpu6050",
                "pzem",
                "ds18b20",
                "hall_effect"
            ):

                value, status = read_safely(
                    name,
                    devices.get(name),
                    init_errors
                )

                payload["sensors"][name] = value

                payload["sensor_status"][name] = status

            # Convert payload to JSON
            message = json.dumps(
                payload,
                allow_nan=False
            )

            print("\nPublishing telemetry:")
            print(json.dumps(payload, indent=2))

            # Save local backup
            try:

                save_locally(payload)

            except Exception as exc:

                logging.error(
                    "Local logging failed: %s",
                    exc
                )

            # Publish to AWS IoT Core
            try:

                publish_future, packet_id = connection.publish(

                    topic=TOPIC,

                    payload=message,

                    qos=mqtt.QoS.AT_LEAST_ONCE
                )

                publish_future.result(timeout=10)

                logging.info(
                    "AWS publish successful. Packet ID: %s",
                    packet_id
                )

            except Exception as exc:

                logging.error(
                    "AWS publishing failed: %s",
                    exc
                )

            # Maintain sampling interval
            elapsed = time.monotonic() - cycle_start

            time.sleep(
                max(0, PUBLISH_INTERVAL - elapsed)
            )

    except KeyboardInterrupt:

        logging.info("Stopping telemetry publisher...")

    finally:

        # Disconnect AWS
        if connection is not None:

            try:

                logging.info("Disconnecting from AWS...")

                connection.disconnect().result(timeout=10)

                logging.info("AWS disconnected successfully")

            except Exception as exc:

                logging.error("AWS disconnect error: %s", exc)

        # Close sensor interfaces
        for name, device in devices.items():

            if device is not None:

                close_method = getattr(device, "close", None)

                if callable(close_method):

                    try:
                        close_method()

                    except Exception as exc:

                        logging.error(
                            "Error closing %s: %s",
                            name,
                            exc
                        )

        logging.info("Digital Twin application stopped")


if __name__ == "__main__":
    main()
