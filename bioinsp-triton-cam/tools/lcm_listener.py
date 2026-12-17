#!/usr/bin/env python3
import lcm
import time

def handle_msg(channel, data):
    print(f"Received message on {channel}, size: {len(data)} bytes")

lc = lcm.LCM()
subscription = lc.subscribe("MANTA_.*", handle_msg)

print("Listening for LCM messages...")
while True:
    lc.handle_timeout(100)  # 100ms timeout