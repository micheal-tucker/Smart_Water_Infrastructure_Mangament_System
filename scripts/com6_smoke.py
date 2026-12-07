import time
import serial

PORT = "COM6"
BAUD = 115200

def main():
    try:
        with serial.Serial(PORT, BAUD, timeout=1) as esp32:
            print(f"Connected to {PORT}")
            print("Waiting for ESP32 messages...\n")

            time.sleep(2)
            deadline = time.monotonic() + 10

            while time.monotonic() < deadline:
                raw = esp32.readline()

                if raw:
                    print(raw.decode("utf-8", errors="replace").strip())

    except serial.SerialException as error:
        print(f"Serial connection failed: {error}")


if __name__ == "__main__":
    main()
