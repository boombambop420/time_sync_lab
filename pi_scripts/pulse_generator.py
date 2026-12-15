import RPi.GPIO as GPIO
import time

GPIO.setmode(GPIO.BCM)

PULSE_PIN = 18

GPIO.setup(PULSE_PIN, GPIO.OUT, initial=GPIO.LOW)

count = 0

try:
    while True:
        GPIO.output(PULSE_PIN, GPIO.HIGH)
        count += 1
        print(f"Pulse {count}", flush=True)

        time.sleep(0.5)

        GPIO.output(PULSE_PIN, GPIO.LOW)
        time.sleep(0.5)

except KeyboardInterrupt:
    print("Pulse generator stopped.")

finally:
    GPIO.cleanup()
