
import json
import time
from datetime import datetime, timezone

from awsiot import mqtt_connection_builder
from awscrt import mqtt


# --------------------------------------------------
# AWS IoT Core configuration
# --------------------------------------------------

ENDPOINT = "a23e3qhcmsuw2g-ats.iot.ap-south-1.amazonaws.com"

CLIENT_ID = "DigitalTwin-RaspberryPi-01"

CERT_DIR = "/home/jensenhuang/digital-twin/certs"

CA_FILE = f"{CERT_DIR}/Amazon-root-CA-1.pem"
CERT_FILE = f"{CERT_DIR}/device.pem.crt"
KEY_FILE = f"{CERT_DIR}/private.pem.key"

TOPIC = "digitaltwin/sensors"

PUBLISH_INTERVAL_SECONDS = 5
TOTAL_MESSAGES = 5


# --------------------------------------------------
# Create MQTT connection
# --------------------------------------------------

def main():
    connection = None

    try:
        print("Connecting to AWS IoT Core...")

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

        print("Connected successfully.")

        # Publish simulated sensor readings
        for sequence in range(1, TOTAL_MESSAGES + 1):

            payload = {
                "device_id": CLIENT_ID,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "sequence": sequence,
                "temperature_c": round(28.5 + (sequence - 1) * 0.2, 2),
                "vibration_x": round(0.12 + (sequence - 1) * 0.01, 3),
                "vibration_y": 0.08,
                "vibration_z": 9.78,
                "source": "test_data"
            }

            message = json.dumps(payload)

            print(f"Publishing to {TOPIC}: {message}")

            # AWS IoT Device SDK v2 returns a tuple:
            # (publish future, packet ID)
            publish_future, packet_id = connection.publish(
                topic=TOPIC,
                payload=message,
                qos=mqtt.QoS.AT_LEAST_ONCE
            )

            # Wait for the publish operation to complete
            publish_future.result(timeout=10)

            print(f"Publish successful. Packet ID: {packet_id}")

            if sequence < TOTAL_MESSAGES:
                time.sleep(PUBLISH_INTERVAL_SECONDS)

        print("All test messages published.")

    except KeyboardInterrupt:
        print("\nStopping publisher...")

    except Exception as error:
        print(f"Error: {type(error).__name__}: {error}")
        raise

    finally:
        if connection is not None:
            print("Disconnecting...")

            try:
                connection.disconnect().result(timeout=10)
                print("Disconnected.")
            except Exception as error:
                print(f"Disconnect warning: {error}")


if __name__ == "__main__":
    main()

