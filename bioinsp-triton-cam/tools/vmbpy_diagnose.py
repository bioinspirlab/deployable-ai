#!/usr/bin/env python3
"""
VmbPy Diagnostic Script
Helps identify VmbPy installation and camera connection issues
"""

import sys
import os
import time
from pathlib import Path

def check_python_environment():
    """Check Python environment"""
    print("Python Environment Check:")
    print(f"  Python version: {sys.version}")
    print(f"  Python executable: {sys.executable}")
    
    # Check if running in virtual environment
    if hasattr(sys, 'real_prefix') or (hasattr(sys, 'base_prefix') and sys.base_prefix != sys.prefix):
        print("  ✓ Running in virtual environment")
    else:
        print("  ⚠ Not running in virtual environment")
    
    print()

def check_vmbpy_installation():
    """Check VmbPy installation"""
    print("VmbPy Installation Check:")
    
    try:
        import vmbpy
        print(f"  ✓ VmbPy imported successfully")
        
        # Try to get version
        try:
            from vmbpy import VmbSystem
            vmb = VmbSystem.get_instance()
            version = vmb.get_version()
            print(f"  ✓ VmbPy version: {version}")
        except Exception as e:
            print(f"  ⚠ Could not get VmbPy version: {e}")
            
    except ImportError as e:
        print(f"  ✗ VmbPy import failed: {e}")
        print("  → Please install VmbPy from Allied Vision")
        return False
    
    print()
    return True

def check_vimba_installation():
    """Check underlying Vimba installation"""
    print("Vimba Installation Check:")
    
    # Check for Vimba environment variables
    vimba_vars = ['VIMBA_HOME', 'VIMBA_X_HOME', 'GENICAM_GENTL64_PATH', 'GENICAM_GENTL32_PATH']
    
    for var in vimba_vars:
        value = os.environ.get(var)
        if value:
            print(f"  ✓ {var}: {value}")
            if Path(value).exists():
                print(f"    ✓ Path exists")
            else:
                print(f"    ✗ Path does not exist")
        else:
            print(f"  - {var}: Not set")
    
    # Check for common Vimba library locations
    common_paths = [
        "/opt/Vimba_6_0",
        "/opt/Vimba_5_0", 
        "/usr/local/lib",
        "/usr/lib",
        "C:\\Program Files\\Allied Vision\\Vimba_6.0",
        "C:\\Program Files\\Allied Vision\\Vimba_5.0"
    ]
    
    print("\n  Checking common Vimba installation paths:")
    for path in common_paths:
        if Path(path).exists():
            print(f"    ✓ Found: {path}")
        else:
            print(f"    - Not found: {path}")
    
    print()

def test_vmbpy_basic_functionality():
    """Test basic VmbPy functionality"""
    print("VmbPy Basic Functionality Test:")
    
    try:
        import vmbpy
        from vmbpy import VmbSystem
        
        print("  ✓ Import successful")
        
        # Test VmbSystem singleton
        vmb = VmbSystem.get_instance()
        print("  ✓ VmbSystem instance created")
        
        # Test entering context (this is where many issues occur)
        print("  Testing VmbSystem context...")
        try:
            with vmb:
                print("  ✓ VmbSystem context entered successfully")
                
                # Test camera discovery
                print("  Testing camera discovery...")
                cameras = vmb.get_all_cameras()
                print(f"  ✓ Found {len(cameras)} camera(s)")
                
                for i, cam in enumerate(cameras):
                    print(f"    Camera {i+1}:")
                    print(f"      ID: {cam.get_id()}")
                    print(f"      Name: {cam.get_name()}")
                    print(f"      Model: {cam.get_model()}")
                    print(f"      Serial: {cam.get_serial()}")
                    print(f"      Interface: {cam.get_interface_id()}")
                    
                    # Test basic camera context
                    try:
                        with cam:
                            print(f"      ✓ Camera context opened successfully")
                            
                            # Test basic feature access
                            try:
                                width = cam.Width.get()
                                height = cam.Height.get()
                                print(f"      ✓ Resolution: {width}x{height}")
                            except Exception as e:
                                print(f"      ⚠ Could not read resolution: {e}")
                                
                            try:
                                pixel_format = cam.get_pixel_format()
                                print(f"      ✓ Pixel format: {pixel_format}")
                            except Exception as e:
                                print(f"      ⚠ Could not read pixel format: {e}")
                                
                    except Exception as e:
                        print(f"      ✗ Camera context failed: {e}")
                        return False
                        
        except Exception as e:
            print(f"  ✗ VmbSystem context failed: {e}")
            print(f"     Error type: {type(e).__name__}")
            return False
            
    except Exception as e:
        print(f"  ✗ Basic functionality test failed: {e}")
        return False
    
    print("  ✓ All basic functionality tests passed")
    print()
    return True

def test_camera_configuration():
    """Test camera configuration"""
    print("Camera Configuration Test:")
    
    try:
        import vmbpy
        from vmbpy import VmbSystem, PixelFormat
        
        with VmbSystem.get_instance() as vmb:
            cameras = vmb.get_all_cameras()
            
            if not cameras:
                print("  ⚠ No cameras found for configuration test")
                return True
                
            # Test with first camera
            cam = cameras[0]
            print(f"  Testing configuration with: {cam.get_id()}")
            
            with cam:
                # Test pixel format setting
                try:
                    original_format = cam.get_pixel_format()
                    print(f"    Original pixel format: {original_format}")
                    
                    # Try to set Mono8
                    available_formats = cam.get_pixel_formats()
                    print(f"    Available formats: {[str(f) for f in available_formats[:5]]}...")
                    
                    if PixelFormat.Mono8 in available_formats:
                        cam.set_pixel_format(PixelFormat.Mono8)
                        new_format = cam.get_pixel_format()
                        print(f"    ✓ Set pixel format to: {new_format}")
                    else:
                        print("    ⚠ Mono8 not available, using first available format")
                        cam.set_pixel_format(available_formats[0])
                        
                except Exception as e:
                    print(f"    ✗ Pixel format configuration failed: {e}")
                    return False
                
                # Test exposure time setting
                try:
                    exposure_range = cam.ExposureTime.get_range()
                    print(f"    Exposure range: {exposure_range[0]:.1f} - {exposure_range[1]:.1f} µs")
                    
                    # Set to middle of range
                    target_exposure = (exposure_range[0] + exposure_range[1]) / 2
                    cam.ExposureTime.set(target_exposure)
                    actual_exposure = cam.ExposureTime.get()
                    print(f"    ✓ Set exposure time to: {actual_exposure:.1f} µs")
                    
                except Exception as e:
                    print(f"    ✗ Exposure time configuration failed: {e}")
                    return False
                
                # Test gain setting
                try:
                    gain_range = cam.Gain.get_range()
                    print(f"    Gain range: {gain_range[0]:.1f} - {gain_range[1]:.1f} dB")
                    
                    # Set to minimum gain
                    cam.Gain.set(gain_range[0])
                    actual_gain = cam.Gain.get()
                    print(f"    ✓ Set gain to: {actual_gain:.1f} dB")
                    
                except Exception as e:
                    print(f"    ✗ Gain configuration failed: {e}")
                    return False
                
                print("  ✓ Camera configuration test passed")
                
    except Exception as e:
        print(f"  ✗ Camera configuration test failed: {e}")
        return False
    
    print()
    return True

def test_frame_acquisition():
    """Test basic frame acquisition"""
    print("Frame Acquisition Test:")
    
    try:
        import vmbpy
        from vmbpy import VmbSystem, FrameStatus
        
        with VmbSystem.get_instance() as vmb:
            cameras = vmb.get_all_cameras()
            
            if not cameras:
                print("  ⚠ No cameras found for frame acquisition test")
                return True
                
            # Test with first camera
            cam = cameras[0]
            print(f"  Testing frame acquisition with: {cam.get_id()}")
            
            with cam:
                # Try to get a single frame
                try:
                    print("    Attempting to capture single frame...")
                    frame = cam.get_frame(timeout_ms=5000)
                    
                    print(f"    ✓ Frame captured successfully")
                    print(f"      Status: {frame.get_status()}")
                    print(f"      Width: {frame.get_width()}")
                    print(f"      Height: {frame.get_height()}")
                    print(f"      Pixel Format: {frame.get_pixel_format()}")
                    
                    if frame.get_status() == FrameStatus.Complete:
                        print("    ✓ Frame status is Complete")
                    else:
                        print(f"    ⚠ Frame status is {frame.get_status()}")
                        
                except Exception as e:
                    print(f"    ✗ Frame acquisition failed: {e}")
                    return False
                
    except Exception as e:
        print(f"  ✗ Frame acquisition test failed: {e}")
        return False
    
    print("  ✓ Frame acquisition test passed")
    print()
    return True

def check_system_resources():
    """Check system resources"""
    print("System Resources Check:")
    
    try:
        import psutil
        
        # Memory check
        memory = psutil.virtual_memory()
        print(f"  Memory: {memory.percent:.1f}% used ({memory.available // (1024**3):.1f} GB available)")
        
        # CPU check
        cpu_percent = psutil.cpu_percent(interval=1)
        print(f"  CPU: {cpu_percent:.1f}% used")
        
        # USB devices check
        try:
            import subprocess
            result = subprocess.run(['lsusb'], capture_output=True, text=True)
            usb_lines = result.stdout.split('\n')
            allied_vision_devices = [line for line in usb_lines if 'Allied Vision' in line]
            
            print(f"  USB devices: {len(usb_lines)-1} total")
            if allied_vision_devices:
                print(f"  ✓ Allied Vision USB devices found: {len(allied_vision_devices)}")
                for device in allied_vision_devices:
                    print(f"    {device}")
            else:
                print("  ⚠ No Allied Vision USB devices found")
                
        except Exception as e:
            print(f"  ⚠ Could not check USB devices: {e}")
            
    except ImportError:
        print("  ⚠ psutil not available, skipping resource check")
    except Exception as e:
        print(f"  ⚠ Resource check failed: {e}")
    
    print()

def run_comprehensive_diagnostic():
    """Run comprehensive VmbPy diagnostic"""
    print("=" * 60)
    print("VmbPy Comprehensive Diagnostic")
    print("=" * 60)
    print()
    
    # Track test results
    results = {}
    
    # Run all diagnostic tests
    check_python_environment()
    results['vmbpy_install'] = check_vmbpy_installation()
    check_vimba_installation()
    results['basic_functionality'] = test_vmbpy_basic_functionality()
    results['camera_config'] = test_camera_configuration()
    results['frame_acquisition'] = test_frame_acquisition()
    check_system_resources()
    
    # Summary
    print("=" * 60)
    print("DIAGNOSTIC SUMMARY")
    print("=" * 60)
    
    all_passed = True
    for test_name, result in results.items():
        status = "PASS" if result else "FAIL"
        print(f"{test_name:20}: {status}")
        if not result:
            all_passed = False
    
    print()
    
    if all_passed:
        print("✓ All diagnostic tests passed!")
        print("  Your VmbPy installation appears to be working correctly.")
        print("  You should be able to use the camera drivers successfully.")
    else:
        print("✗ Some diagnostic tests failed!")
        print("  Please check the failed tests above for more information.")
        print("\nCommon solutions:")
        print("  1. Ensure VmbPy is properly installed from Allied Vision")
        print("  2. Check that camera drivers are installed")
        print("  3. Verify camera connections (USB/GigE)")
        print("  4. Try running with administrator/sudo privileges")
        print("  5. Check Vimba environment variables")
    
    print("\n" + "=" * 60)

def main():
    """Main diagnostic function"""
    run_comprehensive_diagnostic()

if __name__ == "__main__":
    main()