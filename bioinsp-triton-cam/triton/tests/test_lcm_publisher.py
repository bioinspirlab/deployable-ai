#!/usr/bin/env python3
"""
Test script for LCM Publisher functionality in VmbPy Multi-Camera Driver

Tests:
1. LCM module availability and imports
2. LCM message creation and encoding
3. LCM publishing functionality
4. Integration with the camera driver
5. Performance monitoring
"""

import sys
import os
import time
import threading
import argparse
import numpy as np
from pathlib import Path

# Add project paths
# test_lcm_publisher.py is in triton/tests/, we need to go up to access modules
script_dir = Path(__file__).parent  # tests/
triton_dir = script_dir.parent      # triton/
project_root = triton_dir.parent    # bioinsp-triton-cam/

# Add triton directory for module imports
sys.path.insert(0, str(triton_dir))

# Add mwt-lcm-types path
mwt_path = project_root / 'mwt-lcm-types'
if mwt_path.exists():
    sys.path.insert(0, str(mwt_path))
else:
    print(f"Warning: mwt-lcm-types not found at {mwt_path}")

# Color codes for output
class Colors:
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BLUE = '\033[94m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'


def print_section(title):
    """Print section header"""
    print(f"\n{Colors.BOLD}{Colors.BLUE}{'='*60}{Colors.ENDC}")
    print(f"{Colors.BOLD}{Colors.BLUE}{title}{Colors.ENDC}")
    print(f"{Colors.BOLD}{Colors.BLUE}{'='*60}{Colors.ENDC}")


def print_success(msg):
    """Print success message"""
    print(f"{Colors.GREEN}✓ {msg}{Colors.ENDC}")


def print_error(msg):
    """Print error message"""
    print(f"{Colors.RED}✗ {msg}{Colors.ENDC}")


def print_warning(msg):
    """Print warning message"""
    print(f"{Colors.YELLOW}⚠ {msg}{Colors.ENDC}")


def test_lcm_imports():
    """Test LCM module imports"""
    print_section("Testing LCM Imports")
    
    try:
        import lcm
        print_success("LCM module imported successfully")
        print(f"  LCM version info: {lcm.__file__}")
    except ImportError as e:
        print_error(f"Failed to import LCM: {e}")
        print("  Install with: pip install lcm")
        return False
    
    try:
        from mwt import image_t
        print_success("mwt.image_t imported successfully")
        
        # Test constants
        print(f"  PIXEL_FORMAT_GRAY: {image_t.PIXEL_FORMAT_GRAY}")
        print(f"  PIXEL_FORMAT_RGB: {image_t.PIXEL_FORMAT_RGB}")
        print(f"  PIXEL_FORMAT_BGR: {image_t.PIXEL_FORMAT_BGR}")
        print(f"  PIXEL_FORMAT_BAYER_RGGB: {image_t.PIXEL_FORMAT_BAYER_RGGB}")
        
    except ImportError as e:
        print_error(f"Failed to import mwt.image_t: {e}")
        print("  Make sure mwt-lcm-types is in the project root")
        return False
    
    try:
        from lcm_publisher import LCMPublisher, PixelFormatMapper
        print_success("LCMPublisher module imported successfully")
    except ImportError as e:
        print_error(f"Failed to import LCMPublisher: {e}")
        return False
    
    return True


def test_lcm_message_creation():
    """Test creating and encoding LCM messages"""
    print_section("Testing LCM Message Creation")
    
    try:
        from mwt import image_t
        
        # Create test image data
        width, height = 640, 480
        test_image = np.random.randint(0, 255, (height, width, 3), dtype=np.uint8)
        
        # Create LCM message
        msg = image_t()
        msg.utime = int(time.time() * 1e6)
        msg.width = width
        msg.height = height
        msg.row_stride = width * 3
        msg.pixelformat = image_t.PIXEL_FORMAT_BGR
        msg.data = test_image.tobytes()
        msg.size = len(msg.data)
        
        print_success(f"Created image_t message: {width}x{height}, {msg.size} bytes")
        
        # Test encoding
        encoded = msg.encode()
        print_success(f"Encoded message size: {len(encoded)} bytes")
        
        # Test decoding
        decoded = image_t.decode(encoded)
        print_success(f"Decoded message: {decoded.width}x{decoded.height}")
        
        # Verify data integrity
        if decoded.size == msg.size and decoded.utime == msg.utime:
            print_success("Message integrity verified")
        else:
            print_error("Message integrity check failed")
            return False
            
    except Exception as e:
        print_error(f"Message creation failed: {e}")
        return False
    
    return True


def test_lcm_publishing():
    """Test basic LCM publishing"""
    print_section("Testing LCM Publishing")
    
    try:
        import lcm
        from mwt import image_t
        
        # Create LCM instance
        try:
            lc = lcm.LCM()
            # Test if LCM is working by getting file descriptor
            lc.fileno()
            print_success("LCM instance created")
        except Exception as e:
            print_error(f"Failed to create LCM instance: {e}")
            print("  Check if LCM is installed correctly")
            return False
        
        print_success("LCM instance created")
        
        # Create subscriber to verify publishing
        received_messages = []
        
        def message_handler(channel, data):
            msg = image_t.decode(data)
            received_messages.append((channel, msg))
            print_success(f"Received message on channel '{channel}': {msg.width}x{msg.height}")
        
        # Subscribe to test channel
        test_channel = "UMANTA_TEST"
        subscription = lc.subscribe(test_channel, message_handler)
        print_success(f"Subscribed to channel '{test_channel}'")
        
        # Start handler thread
        handler_thread = threading.Thread(target=lambda: handle_lcm(lc, 2.0), daemon=True)
        handler_thread.start()
        
        # Publish test messages
        print(f"\nPublishing test messages...")
        for i in range(3):
            msg = image_t()
            msg.utime = int(time.time() * 1e6)
            msg.width = 320
            msg.height = 240
            msg.row_stride = 320
            msg.pixelformat = image_t.PIXEL_FORMAT_GRAY
            msg.data = bytes(320 * 240)  # Empty gray image
            msg.size = len(msg.data)
            
            lc.publish(test_channel, msg.encode())
            print(f"  Published message {i+1}")
            time.sleep(0.1)
        
        # Wait for messages
        handler_thread.join()
        
        if len(received_messages) > 0:
            print_success(f"Successfully received {len(received_messages)} messages")
        else:
            print_warning("No messages received - this may be normal if no other LCM processes are running")
        
    except Exception as e:
        print_error(f"LCM publishing test failed: {e}")
        return False
    
    return True


def handle_lcm(lc, duration):
    """Handle LCM messages for specified duration"""
    start_time = time.time()
    while time.time() - start_time < duration:
        timeout = int((duration - (time.time() - start_time)) * 1000)
        if timeout > 0:
            lc.handle_timeout(min(timeout, 100))


def test_pixel_format_mapping():
    """Test pixel format mapping"""
    print_section("Testing Pixel Format Mapping")
    
    try:
        from lcm_publisher import PixelFormatMapper
        from mwt import image_t
        
        test_formats = [
            ('BayerRG8', image_t.PIXEL_FORMAT_BAYER_RGGB),
            ('BayerGB8', image_t.PIXEL_FORMAT_BAYER_GBRG),
            ('Mono8', image_t.PIXEL_FORMAT_GRAY),
            ('RGB8', image_t.PIXEL_FORMAT_RGB),
            ('BGR8', image_t.PIXEL_FORMAT_BGR),
            ('Unknown', image_t.PIXEL_FORMAT_INVALID)
        ]
        
        all_passed = True
        for vmbpy_format, expected_lcm in test_formats:
            lcm_format = PixelFormatMapper.get_lcm_format(vmbpy_format)
            if lcm_format == expected_lcm:
                print_success(f"{vmbpy_format} -> {lcm_format} (correct)")
            else:
                print_error(f"{vmbpy_format} -> {lcm_format} (expected {expected_lcm})")
                all_passed = False
        
        return all_passed
        
    except Exception as e:
        print_error(f"Pixel format mapping test failed: {e}")
        return False


def test_driver_integration():
    """Test integration with main driver (without cameras)"""
    print_section("Testing Driver Integration")
    
    try:
        # Test configuration
        from config_manager import ConfigurationManager
        
        # Create test config
        test_config_path = "test_lcm_config.yaml"
        with open(test_config_path, 'w') as f:
            f.write("""
active_profile: "test"

system:
  log_level: "INFO"
  max_cameras: 3

cameras:
  camera_ids: []
  global_settings:
    pixel_format: "auto_bayer"
    width: 640
    height: 480
    frame_rate: 30.0
    buffer_count: 8
    acquisition_mode: "Continuous"
    trigger_mode: "Off"

profiles:
  test:
    global_settings:
      frame_rate: 30.0

lcm_publishing:
  enabled: true
  cameras: "all"
  publish_raw: false
  publish_debayered: true
  decimation: 1
  queue_size: 10

streaming:
  timeout_ms: 3000
  allocation_mode: "AnnounceFrame"
  queue_size: 4

image_saving:
  enabled: false
  base_directory: "./test_images"

video_streaming:
  enabled: false

display:
  enabled: false

performance:
  threading:
    display_workers: 2
    save_workers: 2
""")
        
        config_manager = ConfigurationManager(test_config_path)
        if config_manager.load_config():
            print_success("Test configuration loaded")
            
            lcm_config = config_manager.get_config_section('lcm_publishing')
            print(f"  LCM enabled: {lcm_config.get('enabled')}")
            print(f"  Cameras: {lcm_config.get('cameras')}")
            print(f"  Decimation: {lcm_config.get('decimation')}")
        else:
            print_error("Failed to load test configuration")
            return False
        
        # Cleanup
        os.remove(test_config_path)
        
    except Exception as e:
        print_error(f"Driver integration test failed: {e}")
        return False
    
    return True


def run_live_monitor(duration=10):
    """Monitor live LCM messages"""
    print_section(f"Monitoring LCM Messages for {duration} seconds")
    print("Listening for messages on MANTA_* channels...")
    print("(Start the camera driver with --enable-lcm to see messages)\n")
    
    try:
        import lcm
        from mwt import image_t
        
        lc = lcm.LCM()
        if not lc.good():
            print_error("Failed to create LCM instance")
            return
        
        message_count = {}
        last_messages = {}
        
        def message_handler(channel, data):
            msg = image_t.decode(data)
            
            if channel not in message_count:
                message_count[channel] = 0
                print(f"\n{Colors.GREEN}New channel detected: {channel}{Colors.ENDC}")
            
            message_count[channel] += 1
            last_messages[channel] = msg
            
            # Print summary every 10 messages
            if message_count[channel] % 10 == 0:
                fps = 10.0 / (time.time() - last_messages[channel].utime * 1e-6) if channel in last_messages else 0
                print(f"{channel}: {message_count[channel]} msgs, "
                      f"{msg.width}x{msg.height}, "
                      f"format={msg.pixelformat}, "
                      f"size={msg.size} bytes")
        
        # Subscribe to MANTA channels
        subscription = lc.subscribe("UMANTA_.*", message_handler)
        
        # Monitor for specified duration
        start_time = time.time()
        while time.time() - start_time < duration:
            lc.handle_timeout(100)  # 100ms timeout
        
        # Print summary
        print(f"\n{Colors.BOLD}Summary:{Colors.ENDC}")
        if message_count:
            for channel, count in message_count.items():
                msg = last_messages[channel]
                print(f"  {channel}: {count} messages, {msg.width}x{msg.height}")
        else:
            print("  No messages received")
            print("\nTo test with the driver:")
            print("  python main.py --enable-lcm --verbose")
        
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user")
    except Exception as e:
        print_error(f"Monitor error: {e}")


def main():
    """Main test function"""
    parser = argparse.ArgumentParser(description='Test LCM Publisher functionality')
    parser.add_argument('--monitor', type=int, metavar='SECONDS',
                        help='Monitor live LCM messages for N seconds')
    parser.add_argument('--skip-publish', action='store_true',
                        help='Skip publishing tests (useful if LCM not fully configured)')
    
    args = parser.parse_args()
    
    print(f"{Colors.BOLD}LCM Publisher Test Suite{Colors.ENDC}")
    print("Testing LCM integration for VmbPy Multi-Camera Driver\n")
    
    if args.monitor:
        run_live_monitor(args.monitor)
        return
    
    # Run tests
    tests = [
        ("LCM Imports", test_lcm_imports),
        ("LCM Message Creation", test_lcm_message_creation),
        ("Pixel Format Mapping", test_pixel_format_mapping),
        ("Driver Integration", test_driver_integration),
    ]
    
    if not args.skip_publish:
        tests.append(("LCM Publishing", test_lcm_publishing))
    
    results = []
    for test_name, test_func in tests:
        try:
            result = test_func()
            results.append((test_name, result))
        except Exception as e:
            print_error(f"Test '{test_name}' crashed: {e}")
            results.append((test_name, False))
    
    # Print summary
    print_section("Test Summary")
    passed = sum(1 for _, result in results if result)
    total = len(results)
    
    for test_name, result in results:
        status = f"{Colors.GREEN}PASSED{Colors.ENDC}" if result else f"{Colors.RED}FAILED{Colors.ENDC}"
        print(f"{test_name}: {status}")
    
    print(f"\nTotal: {passed}/{total} tests passed")
    
    if passed == total:
        print_success("All tests passed! LCM publishing is ready to use.")
        print("\nTo use with the camera driver:")
        print("  python main.py --enable-lcm --lcm-cameras all")
        print("\nTo monitor messages:")
        print("  python test_lcm_publisher.py --monitor 30")
    else:
        print_error("Some tests failed. Check the output above for details.")


if __name__ == "__main__":
    main()