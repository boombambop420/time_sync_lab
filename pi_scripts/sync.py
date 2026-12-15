import socket
import struct
import time

HOST = "0.0.0.0"
PORT = 5005

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind((HOST, PORT))

print(f"PTP-style server listening on UDP {PORT}")
print("Waiting for ESP32 requests...")

count = 0

try:
    while True:
        data, addr = sock.recvfrom(1024)

        # t2: server receives request
        t2 = time.time_ns() // 1000

        if len(data) != 8:
            continue

        # Extract client transmission timestamp
        t1 = struct.unpack("!Q", data)[0]

        # t3: server prepares response
        t3 = time.time_ns() // 1000

        response = struct.pack("!QQQ", t1, t2, t3)

        sock.sendto(response, addr)

        count += 1

        print(
            f"Request {count} | "
            f"Client: {addr[0]} | "
            f"Processing: {t3-t2} us",
            flush=True
        )

except KeyboardInterrupt:
    print("\nStopping server")

finally:
    sock.close()
