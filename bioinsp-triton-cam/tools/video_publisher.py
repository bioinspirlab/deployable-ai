#!/usr/bin/env python3
"""
Camera Stream Republisher
Remaps and processes camera streams to MANTA_LEFT, MANTA_RIGHT, MANTA_CENTER
"""

import os
import sys
import lcm
import cv2
import numpy as np
from threading import Thread, Lock
from collections import deque
import time

# Add mwt-lcm-types to Python path
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
mwt_path = os.path.join(parent_dir, 'mwt-lcm-types')
if os.path.exists(mwt_path):
    sys.path.insert(0, mwt_path)
else:
    # Fallback for different execution contexts
    alt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mwt-lcm-types')
    if os.path.exists(alt_path):
        sys.path.insert(0, alt_path)

try:
    from mwt import image_t
except ImportError:
    print("Error: Could not import image_t from mwt-lcm-types")
    print("Make sure mwt-lcm-types is in the correct location")
    sys.exit(1)

class VideoPublisher:
    def __init__(self, video_path, decimation_factor=1):
        lcm_url = "udpm://239.255.76.67:7667?ttl=0"
        self.lcm = lcm.LCM(lcm_url)
        self.decimation_factor = decimation_factor
        self.frame_counters = {}
        self.locks = {}
        self.video_path = video_path
        
        # ============= CAMERA MAPPING CONFIGURATION =============
        # Edit this mapping to match your physical camera setup
        self.camera_mapping = {
            "UMANTA_05D94F": "MANTA_LEFT",    # Change these mappings
            "UMANTA_060719": "MANTA_CENTER",  # based on your actual
            "UMANTA_06071A": "MANTA_RIGHT"    # camera positions
        }
        # ======================================================
        
        # Target image dimensions
        self.target_width = 2160
        self.target_height = 1440

    def process_video(self):
        
        cap = cv2.VideoCapture(self.video_path)
        while True:
            ret, frame = cap.read()

            if not ret:  # If no frame is read, the video has ended
                break

            #cv2.imshow('Video Playback', frame) # Display the frame in a window

            # Wait for a key press (e.g., 'q' to quit)
            #if cv2.waitKey(25) & 0xFF == ord('q'): # Adjust waitKey value for desired speed
            #    break
            self._process_and_republish("UMANTA_060719", frame)
            print("sent frame")
            time.sleep(0.1)


    def _process_and_republish(self, camera_id, data):
        """Process and republish image data"""
        try:
            
            img = data
            # Resize to target dimensions
            #resized = cv2.resize(img, (self.target_width, self.target_height), 
            #                   interpolation=cv2.INTER_LINEAR)
            
            # Create new image_t message
            out_msg = image_t()
            out_msg.utime = int(time.time()*1000000)  # Preserve original timestamp
            out_msg.width = self.target_width
            out_msg.height = self.target_height
            out_msg.row_stride = self.target_width * 3  # RGB = 3 bytes per pixel
            out_msg.pixelformat = image_t.PIXEL_FORMAT_RGB
            out_msg.data = img.tobytes()
            out_msg.size = len(out_msg.data)
            
            # Publish to mapped channel
            output_channel = "MANTA_LEFT"
            self.lcm.publish(output_channel, out_msg.encode())
            
        except Exception as e:
            print(f"Error processing {camera_id}: {e}")
    
    def run(self):
        """Run the republisher"""
        print("Camera Republisher started")
        print(f"Decimation factor: {self.decimation_factor}")
        print("Camera mapping:")
        for src, dst in self.camera_mapping.items():
            print(f"  {src} -> {dst}")
        print(f"Output resolution: {self.target_width}x{self.target_height}")
        
        try:
            self.process_video()
        except KeyboardInterrupt:
            print("\nShutting down republisher...")

def main():
    import argparse
    parser = argparse.ArgumentParser(description='Camera stream republisher')
    parser.add_argument('--decimation', type=int, default=1,
                       help='Decimation factor (1 = no decimation)')
    parser.add_argument('--video_path', type=str, default="",
                       help='Path to video file to publish')
    args = parser.parse_args()
    
    publisher = VideoPublisher(args.video_path, decimation_factor=args.decimation)
    publisher.run()

if __name__ == "__main__":
    main()
