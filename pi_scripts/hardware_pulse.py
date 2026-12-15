
import pigpio
import time

PULSE_PIN = 18

pi = pigpio.pi()

if not pi.connected:
    raise RuntimeError("Cannot connect to pigpio")

try:
    pi.hardware_PWM(PULSE_PIN, 1, 500000)

    print("Hardware PWM active")
    print("Frequency: 1 Hz")
    print("Duty cycle: 50%")
    print("Press Ctrl+C to stop")

    while True:
        time.sleep(1)

except KeyboardInterrupt:
    print("Stopping pulse generator")

finally:
    pi.hardware_PWM(PULSE_PIN, 0, 0)
    pi.write(PULSE_PIN, 0)
    pi.stop()
