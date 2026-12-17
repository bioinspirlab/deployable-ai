#!/usr/bin/env python3
"""
LCM Image Viewer - Display images from LCM MANTA channels

A simple viewer to display camera images received over LCM.
Useful for testing and monitoring the LCM publisher output.
"""

import sys
import os
import time
import threading
import argparse
import numpy as np
import cv2
from collections import deque
from datetime import datetime

# Add paths
# Assuming this script is in triton/ directory
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)  # Go up to main repo root
mwt_path = os.path.join(parent_dir, 'mwt-lcm-types')

if os.path.exists(mwt_path):
    sys.path.insert(0, mwt_path)
else:
    # Try current directory structure
    alt_path = os.path.join(script_dir, '..', 'mwt-lcm-types')
    if os.path.exists(alt_path):
        sys.path.insert(0, alt_path)
    else:
        print(f"Warning: Could not find mwt-lcm-types at {mwt_path} or {alt_path}")

try:
    import lcm
    from mwt import image_t
except ImportError as e:
    print(f"Error importing LCM modules: {e}")
    print("Make sure LCM is installed: pip install lcm")
    sys.exit(1)


class LCMImageViewer:
    """Display images received from LCM channels"""
    
    def __init__(self, channel_pattern="UMANTA_.*", max_fps=30):
        self.channel_pattern = channel_pattern
        self.max_fps = max_fps
        self.min_frame_interval = 1.0 / max_fps
        
        # LCM setup
        try:
            self.lc = lcm.LCM()
            # Test LCM by getting file descriptor
            self.lc.fileno()
        except Exception as e:
            raise RuntimeError(f"Failed to initialize LCM: {e}")
        
        # Image buffers (channel -> deque of (timestamp, image))
        self.image_buffers = {}
        self.buffer_lock = threading.Lock()
        self.max_buffer_size = 5
        
        # Statistics
        self.stats = {}
        self.start_time = time.time()
        
        # Display settings
        self.window_created = {}
        self.last_display_time = {}
        self.display_enabled = True
        
        # Subscribe to channels
        self.subscription = self.lc.subscribe(channel_pattern, self.handle_message)
        
    def handle_message(self, channel, data):
        """Handle incoming LCM message"""
        try:
            msg = image_t.decode(data)
            
            # Convert to numpy array
            image = self.decode_image(msg)
            if image is None:
                return
            
            # Store in buffer
            with self.buffer_lock:
                if channel not in self.image_buffers:
                    self.image_buffers[channel] = deque(maxlen=self.max_buffer_size)
                    self.stats[channel] = {
                        'count': 0,
                        'last_timestamp': 0,
                        'fps': 0,
                        'format': msg.pixelformat,
                        'resolution': (msg.width, msg.height)
                    }
                
                self.image_buffers[channel].append((msg.utime, image))
                
                # Update statistics
                stats = self.stats[channel]
                stats['count'] += 1
                
                if stats['last_timestamp'] > 0:
                    dt = (msg.utime - stats['last_timestamp']) * 1e-6
                    if dt > 0:
                        stats['fps'] = 0.9 * stats['fps'] + 0.1 * (1.0 / dt)
                
                stats['last_timestamp'] = msg.utime
                
        except Exception as e:
            print(f"Error handling message on {channel}: {e}")
    
    def decode_image(self, msg):
        """Decode LCM image message to numpy array"""
        try:
            # Get image data
            data = np.frombuffer(msg.data, dtype=np.uint8)
            
            # Decode based on pixel format
            if msg.pixelformat == image_t.PIXEL_FORMAT_GRAY:
                # Grayscale
                image = data.reshape((msg.height, msg.width))
                image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
                
            elif msg.pixelformat == image_t.PIXEL_FORMAT_RGB:
                # RGB
                image = data.reshape((msg.height, msg.width, 3))
                image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
                
            elif msg.pixelformat == image_t.PIXEL_FORMAT_BGR:
                # BGR (native OpenCV)
                image = data.reshape((msg.height, msg.width, 3))
                
            elif msg.pixelformat == image_t.PIXEL_FORMAT_MJPEG:
                image = cv2.imdecode(data, cv2.IMREAD_COLOR)
                if image is None:
                    print(f"Failed to decode MJPEG frame")
                    return None

            elif msg.pixelformat in [image_t.PIXEL_FORMAT_BAYER_RGGB,
                                     image_t.PIXEL_FORMAT_BAYER_GBRG,
                                     image_t.PIXEL_FORMAT_BAYER_GRBG,
                                     image_t.PIXEL_FORMAT_BAYER_BGGR]:
                # Bayer pattern - debayer it
                bayer = data.reshape((msg.height, msg.width))

                if msg.pixelformat == image_t.PIXEL_FORMAT_BAYER_RGGB:
                    image = cv2.cvtColor(bayer, cv2.COLOR_BayerRG2BGR)
                elif msg.pixelformat == image_t.PIXEL_FORMAT_BAYER_GBRG:
                    image = cv2.cvtColor(bayer, cv2.COLOR_BayerGB2BGR)
                elif msg.pixelformat == image_t.PIXEL_FORMAT_BAYER_GRBG:
                    image = cv2.cvtColor(bayer, cv2.COLOR_BayerGR2BGR)
                else:  # BGGR
                    image = cv2.cvtColor(bayer, cv2.COLOR_BayerBG2BGR)
            else:
                print(f"Unsupported pixel format: {msg.pixelformat}")
                return None
            
            return image
            
        except Exception as e:
            print(f"Error decoding image: {e}")
            return None
    
    def display_loop(self):
        """Main display loop"""
        print(f"LCM Image Viewer started. Listening on pattern: {self.channel_pattern}")
        print("Press 'q' to quit, 's' to save screenshot, 'p' to pause/resume\n")
        
        while True:
            try:
                # Get latest images from all channels
                with self.buffer_lock:
                    channels = list(self.image_buffers.keys())
                
                if not channels:
                    # No images yet
                    key = cv2.waitKey(100)
                    if key == ord('q'):
                        break
                    continue
                
                # Display each channel
                for channel in channels:
                    # Rate limiting per channel
                    current_time = time.time()
                    if channel in self.last_display_time:
                        if current_time - self.last_display_time[channel] < self.min_frame_interval:
                            continue
                    
                    self.last_display_time[channel] = current_time
                    
                    # Get latest image
                    with self.buffer_lock:
                        if self.image_buffers[channel]:
                            timestamp, image = self.image_buffers[channel][-1]
                        else:
                            continue
                    
                    if self.display_enabled:
                        # Add overlay
                        display_image = self.add_overlay(image.copy(), channel)
                        
                        # Create window if needed
                        window_name = f"LCM: {channel}"
                        if channel not in self.window_created:
                            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
                            cv2.resizeWindow(window_name, 800, 600)
                            self.window_created[channel] = True
                        
                        # Display
                        cv2.imshow(window_name, display_image)
                
                # Handle keyboard
                key = cv2.waitKey(1) & 0xFF
                if key == ord('q'):
                    break
                elif key == ord('s'):
                    self.save_screenshots()
                elif key == ord('p'):
                    self.display_enabled = not self.display_enabled
                    status = "resumed" if self.display_enabled else "paused"
                    print(f"Display {status}")
                    
            except KeyboardInterrupt:
                break
            except Exception as e:
                print(f"Display error: {e}")
                time.sleep(0.1)
        
        cv2.destroyAllWindows()
    
    def add_overlay(self, image, channel):
        """Add information overlay to image"""
        font = cv2.FONT_HERSHEY_SIMPLEX
        
        # Channel name
        cv2.putText(image, channel, (10, 30), font, 0.8, (0, 255, 0), 2)
        
        # Statistics
        if channel in self.stats:
            stats = self.stats[channel]
            
            # FPS
            cv2.putText(image, f"FPS: {stats['fps']:.1f}", (10, 60), 
                       font, 0.6, (0, 255, 0), 1)
            
            # Message count
            cv2.putText(image, f"Messages: {stats['count']}", (10, 85), 
                       font, 0.6, (0, 255, 0), 1)
            
            # Resolution
            w, h = stats['resolution']
            cv2.putText(image, f"Size: {w}x{h}", (10, 110), 
                       font, 0.6, (0, 255, 0), 1)
            
            # Format
            format_name = self.get_format_name(stats['format'])
            cv2.putText(image, f"Format: {format_name}", (10, 135), 
                       font, 0.6, (0, 255, 0), 1)
        
        # Timestamp
        timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        cv2.putText(image, timestamp, (10, image.shape[0] - 10), 
                   font, 0.5, (255, 255, 255), 1)
        
        return image
    
    def get_format_name(self, format_code):
        """Get human-readable format name"""
        format_names = {
            image_t.PIXEL_FORMAT_GRAY: "GRAY",
            image_t.PIXEL_FORMAT_RGB: "RGB",
            image_t.PIXEL_FORMAT_BGR: "BGR",
            image_t.PIXEL_FORMAT_MJPEG: "MJPEG",
            image_t.PIXEL_FORMAT_BAYER_RGGB: "BAYER_RGGB",
            image_t.PIXEL_FORMAT_BAYER_GBRG: "BAYER_GBRG",
            image_t.PIXEL_FORMAT_BAYER_GRBG: "BAYER_GRBG",
            image_t.PIXEL_FORMAT_BAYER_BGGR: "BAYER_BGGR",
        }
        return format_names.get(format_code, f"Unknown({format_code})")
    
    def save_screenshots(self):
        """Save screenshots of all channels"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        
        with self.buffer_lock:
            for channel, buffer in self.image_buffers.items():
                if buffer:
                    _, image = buffer[-1]
                    filename = f"lcm_{channel}_{timestamp}.png"
                    cv2.imwrite(filename, image)
                    print(f"Saved: {filename}")
    
    def run(self):
        """Run the viewer"""
        # Start LCM handler thread
        lcm_thread = threading.Thread(target=self.lcm_handler_loop, daemon=True)
        lcm_thread.start()
        
        # Run display loop
        self.display_loop()
    
    def lcm_handler_loop(self):
        """LCM message handler loop"""
        while True:
            try:
                self.lc.handle_timeout(100)  # 100ms timeout
            except Exception as e:
                print(f"LCM handler error: {e}")
                time.sleep(0.1)
    
    def print_statistics(self):
        """Print current statistics"""
        print("\n" + "="*60)
        print("LCM Image Viewer Statistics")
        print("="*60)
        
        runtime = time.time() - self.start_time
        print(f"Runtime: {runtime:.1f} seconds\n")
        
        for channel, stats in sorted(self.stats.items()):
            print(f"Channel: {channel}")
            print(f"  Messages: {stats['count']}")
            print(f"  FPS: {stats['fps']:.1f}")
            print(f"  Resolution: {stats['resolution'][0]}x{stats['resolution'][1]}")
            print(f"  Format: {self.get_format_name(stats['format'])}")
            print()
        
        print("="*60)


def main():
    parser = argparse.ArgumentParser(description='View images from LCM channels')
    parser.add_argument('--channel', default='UMANTA_.*',
                        help='Channel pattern to subscribe to (default: UMANTA_.*)')
    parser.add_argument('--fps', type=int, default=30,
                        help='Maximum display FPS (default: 30)')
    parser.add_argument('--stats-only', action='store_true',
                        help='Only show statistics, no display')
    
    args = parser.parse_args()
    
    try:
        viewer = LCMImageViewer(args.channel, args.fps)
        
        if args.stats_only:
            print("Running in statistics-only mode. Press Ctrl+C to stop.\n")
            viewer.display_enabled = False
            
            # Just run LCM handler and print stats periodically
            lcm_thread = threading.Thread(target=viewer.lcm_handler_loop, daemon=True)
            lcm_thread.start()
            
            while True:
                time.sleep(5)
                viewer.print_statistics()
        else:
            viewer.run()
            
    except KeyboardInterrupt:
        print("\nShutting down...")
    except Exception as e:
        print(f"Error: {e}")
        return 1
    
    return 0


if __name__ == "__main__":
    sys.exit(main())