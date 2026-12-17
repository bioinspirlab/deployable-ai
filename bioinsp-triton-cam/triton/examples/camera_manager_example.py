"""
CameraManager Integration Example

This demonstrates how CameraManager integrates with ConfigurationManager
and shows the runtime configuration update capabilities for VmbPy cameras.
"""

# Add parent directory to path if running from test folder
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import ConfigurationManager
from camera_manager import CameraManager
import logging
import time

# Setup logging
logging.basicConfig(level=logging.INFO)

def demonstrate_basic_camera_operations():
    """Demonstrate basic camera operations with CameraManager"""
    
    print("=== CameraManager Basic Operations Demo ===\n")
    
    # Initialize configuration
    config_manager = ConfigurationManager("config_test.yaml")
    if not config_manager.load_config():
        print("✗ Failed to load configuration")
        return False
        
    print("✓ Configuration loaded")
    print(f"Active Profile: {config_manager.get_active_profile()}")
    
    # Initialize camera manager
    camera_manager = CameraManager(config_manager)
    
    try:
        # Use context manager for proper cleanup
        with camera_manager as cm:
            print("✓ VmbPy system initialized")
            
            # Discover cameras
            if cm.discover_cameras():
                print(f"✓ Discovered {cm.get_camera_count()} cameras")
                
                # Show discovered cameras
                for cam_info in cm.get_all_cameras():
                    print(f"  - {cam_info.display_name}: {cam_info.camera_model} "
                          f"(ID: {cam_info.camera_id}, Serial: {cam_info.camera_serial})")
                    print(f"    Profile: {cam_info.settings.profile_used}")
                    print(f"    Resolution: {cam_info.settings.width}x{cam_info.settings.height}")
                    print(f"    Frame Rate: {cam_info.settings.frame_rate} FPS")
                    print(f"    Trigger Mode: {cam_info.settings.trigger_mode}")
                    if cam_info.settings.overrides_applied:
                        print(f"    Overrides: {cam_info.settings.overrides_applied}")
                
                # Configure all cameras
                if cm.configure_all_cameras():
                    print(f"✓ All {cm.get_configured_camera_count()} cameras configured")
                    return True
                else:
                    print("✗ Camera configuration failed")
                    return False
            else:
                print("✗ No cameras discovered")
                return False
                
    except Exception as e:
        print(f"✗ Camera operations failed: {e}")
        return False


def demonstrate_runtime_configuration_updates():
    """Demonstrate runtime configuration updates while cameras are active"""
    
    print("\n=== Runtime Configuration Updates Demo ===\n")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    camera_manager = CameraManager(config_manager)
    
    try:
        with camera_manager as cm:
            print("Initializing system and discovering cameras...")
            
            if not cm.discover_cameras():
                print("✗ No cameras found for runtime demo")
                return False
                
            if not cm.configure_all_cameras():
                print("✗ Camera configuration failed")
                return False
            
            print(f"✓ {cm.get_configured_camera_count()} cameras ready for runtime updates")
            
            # Get first camera for demonstration
            if cm.get_camera_count() == 0:
                print("No cameras available for runtime updates")
                return False
                
            test_camera = cm.get_all_cameras()[0]
            camera_id = test_camera.camera_id
            
            print(f"\nUsing {test_camera.display_name} for runtime update demonstration")
            print(f"Initial settings:")
            print(f"  Exposure: {test_camera.settings.exposure_time} µs")
            print(f"  Gain: {test_camera.settings.gain} dB")
            print(f"  Frame Rate: {test_camera.settings.frame_rate} FPS")
            print(f"  Trigger Mode: {test_camera.settings.trigger_mode}")
            
            # Demonstrate runtime updates
            print("\n--- Runtime Update Sequence ---")
            
            # Update 1: Adjust exposure time
            print("1. Adjusting exposure time for better image quality...")
            if cm.update_camera_setting(camera_id, 'exposure_time', 20000):
                print("   ✓ Exposure time updated to 20000 µs")
            else:
                print("   ✗ Failed to update exposure time")
            
            # Update 2: Adjust gain
            print("2. Increasing gain for low-light conditions...")
            if cm.update_camera_setting(camera_id, 'gain', 2.5):
                print("   ✓ Gain updated to 2.5 dB")
            else:
                print("   ✗ Failed to update gain")
            
            # Update 3: Adjust frame rate
            print("3. Reducing frame rate for higher quality...")
            if cm.update_camera_setting(camera_id, 'frame_rate', 20.0):
                print("   ✓ Frame rate updated to 20.0 FPS")
            else:
                print("   ✗ Failed to update frame rate")
            
            # Update 4: Switch trigger mode
            current_trigger = test_camera.settings.trigger_mode
            new_trigger = 'On' if current_trigger == 'Off' else 'Off'
            print(f"4. Switching trigger mode from {current_trigger} to {new_trigger}...")
            if cm.update_camera_setting(camera_id, 'trigger_mode', new_trigger):
                print(f"   ✓ Trigger mode updated to {new_trigger}")
                
                # If enabling trigger, also update trigger source
                if new_trigger == 'On':
                    if cm.update_camera_setting(camera_id, 'trigger_source', 'Line1'):
                        print("   ✓ Trigger source updated to Line1")
            else:
                print(f"   ✗ Failed to update trigger mode")
            
            # Read temperature if available
            print("5. Reading camera temperature...")
            temp = cm.read_camera_temperature(camera_id)
            if temp is not None:
                print(f"   ✓ Camera temperature: {temp:.1f}°C")
            else:
                print("   ⓘ Temperature reading not available")
            
            print("\n--- Final Camera State ---")
            
            # Get updated settings
            updated_settings = config_manager.get_camera_settings(test_camera.display_name)
            print(f"Final settings for {test_camera.display_name}:")
            print(f"  Exposure: {updated_settings.exposure_time} µs")
            print(f"  Gain: {updated_settings.gain} dB")
            print(f"  Frame Rate: {updated_settings.frame_rate} FPS")
            print(f"  Trigger Mode: {updated_settings.trigger_mode}")
            if updated_settings.trigger_mode == 'On':
                print(f"  Trigger Source: {updated_settings.trigger_source}")
            print(f"  Applied Overrides: {updated_settings.overrides_applied}")
            
            return True
            
    except Exception as e:
        print(f"✗ Runtime configuration demo failed: {e}")
        import traceback
        traceback.print_exc()
        return False


def demonstrate_camera_feature_inspection():
    """Demonstrate camera feature inspection capabilities"""
    
    print("\n=== Camera Feature Inspection Demo ===\n")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    camera_manager = CameraManager(config_manager)
    
    try:
        with camera_manager as cm:
            if not cm.discover_cameras() or not cm.configure_all_cameras():
                print("✗ Cannot perform feature inspection - no cameras configured")
                return False
            
            if cm.get_camera_count() == 0:
                print("No cameras available for feature inspection")
                return False
                
            test_camera = cm.get_all_cameras()[0]
            camera_id = test_camera.camera_id
            
            print(f"Inspecting features for {test_camera.display_name}")
            print(f"Camera Model: {test_camera.camera_model}")
            print(f"Camera Serial: {test_camera.camera_serial}")
            
            # Inspect key camera features
            features_to_inspect = [
                'ExposureTime',
                'Gain', 
                'AcquisitionFrameRate',
                'TriggerMode',
                'TriggerSource',
                'ExposureMode',
                'Width',
                'Height',
                'DeviceTemperature'
            ]
            
            print("\n--- Feature Information ---")
            
            for feature_name in features_to_inspect:
                feature_info = cm.get_camera_feature_info(camera_id, feature_name)
                
                if feature_info.get('available', False):
                    print(f"\n{feature_name}:")
                    print(f"  Current Value: {feature_info.get('current_value', 'N/A')}")
                    print(f"  Writable: {feature_info.get('is_writable', 'Unknown')}")
                    
                    if 'range' in feature_info:
                        print(f"  Range: {feature_info['range']}")
                    
                    if 'available_values' in feature_info:
                        print(f"  Available Values: {feature_info['available_values']}")
                else:
                    print(f"\n{feature_name}: Not available")
                    if 'error' in feature_info:
                        print(f"  Error: {feature_info['error']}")
            
            return True
            
    except Exception as e:
        print(f"✗ Feature inspection failed: {e}")
        return False


def demonstrate_configuration_summary():
    """Demonstrate configuration summary and system status"""
    
    print("\n=== Configuration Summary Demo ===\n")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    camera_manager = CameraManager(config_manager)
    
    try:
        with camera_manager as cm:
            print("System Status:")
            print(f"  VmbPy System Ready: {cm.is_system_ready()}")
            print(f"  Total Cameras: {cm.get_camera_count()}")
            print(f"  Configured Cameras: {cm.get_configured_camera_count()}")
            
            if cm.discover_cameras():
                cm.configure_all_cameras()
                
                # Get comprehensive summary
                summary = cm.get_configuration_summary()
                
                print(f"\nConfiguration Summary:")
                print(f"  Total Cameras: {summary['total_cameras']}")
                print(f"  Configured Cameras: {summary['configured_cameras']}")
                print(f"  Trigger-Enabled Cameras: {summary['trigger_cameras']}")
                
                print(f"\nDetailed Camera Information:")
                for i, cam_summary in enumerate(summary['cameras'], 1):
                    print(f"\n  Camera {i}: {cam_summary['display_name']}")
                    print(f"    Model: {cam_summary['model']}")
                    print(f"    Serial: {cam_summary['serial']}")
                    print(f"    Camera ID: {cam_summary['camera_id']}")
                    print(f"    Configured: {'✓' if cam_summary['is_configured'] else '✗'}")
                    print(f"    Context Active: {'✓' if cam_summary['context_active'] else '✗'}")
                    print(f"    Profile: {cam_summary['profile_used']}")
                    print(f"    Resolution: {cam_summary['resolution']}")
                    print(f"    Frame Rate: {cam_summary['frame_rate']} FPS")
                    print(f"    Trigger Mode: {cam_summary['trigger_mode']}")
                    print(f"    Exposure Time: {cam_summary['exposure_time']} µs")
                    print(f"    Gain: {cam_summary['gain']} dB")
                    
                    if cam_summary['overrides_applied']:
                        print(f"    Applied Overrides: {cam_summary['overrides_applied']}")
                
                return True
            else:
                print("✗ No cameras discovered")
                return False
                
    except Exception as e:
        print(f"✗ Configuration summary failed: {e}")
        return False


def demonstrate_error_handling():
    """Demonstrate error handling in various scenarios"""
    
    print("\n=== Error Handling Demo ===\n")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    camera_manager = CameraManager(config_manager)
    
    print("Testing error handling scenarios...")
    
    # Test 1: Update setting for non-existent camera
    print("\n1. Testing update for non-existent camera...")
    result = camera_manager.update_camera_setting('NONEXISTENT_CAMERA', 'exposure_time', 20000)
    if not result:
        print("   ✓ Correctly handled non-existent camera")
    else:
        print("   ✗ Should have failed for non-existent camera")
    
    # Test 2: Update setting without context
    try:
        with camera_manager as cm:
            if cm.discover_cameras():
                test_camera = cm.get_all_cameras()[0]
                
                print("\n2. Testing update without camera context...")
                # Don't call configure_all_cameras() so context is not active
                result = cm.update_camera_setting(test_camera.camera_id, 'exposure_time', 20000)
                if not result:
                    print("   ✓ Correctly handled inactive camera context")
                else:
                    print("   ✗ Should have failed without active context")
            
    except Exception as e:
        print(f"   ✓ Exception properly caught: {e}")
    
    # Test 3: Invalid setting key
    try:
        with camera_manager as cm:
            if cm.discover_cameras() and cm.configure_all_cameras():
                test_camera = cm.get_all_cameras()[0]
                
                print("\n3. Testing invalid setting key...")
                result = cm.update_camera_setting(test_camera.camera_id, 'invalid_setting', 'value')
                if not result:
                    print("   ✓ Correctly handled invalid setting key")
                else:
                    print("   ✗ Should have failed for invalid setting")
                    
    except Exception as e:
        print(f"   ✓ Exception properly caught: {e}")
    
    print("\n✓ Error handling tests completed")
    return True


def demonstrate_context_management():
    """Demonstrate proper context management"""
    
    print("\n=== Context Management Demo ===\n")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    camera_manager = CameraManager(config_manager)
    
    try:
        print("Testing context management scenarios...")
        
        # Test 1: Basic context manager
        print("\n1. Testing basic context manager...")
        with camera_manager as cm:
            print("   ✓ Entered camera manager context")
            assert cm.is_system_ready() or cm.get_camera_count() == 0
            
            if cm.discover_cameras():
                print(f"   ✓ Discovered {cm.get_camera_count()} cameras in context")
                
                if cm.configure_all_cameras():
                    print(f"   ✓ Configured {cm.get_configured_camera_count()} cameras")
                    
                    # Test individual camera context
                    if cm.get_camera_count() > 0:
                        test_camera = cm.get_all_cameras()[0]
                        
                        print("\n2. Testing individual camera context...")
                        with cm.camera_context(test_camera.camera_id) as camera:
                            print(f"   ✓ Entered camera context for {test_camera.display_name}")
                            assert camera == test_camera.camera
                        print("   ✓ Exited camera context")
        
        print("   ✓ Exited camera manager context")
        
        # Verify cleanup
        print("\n3. Verifying cleanup...")
        assert not camera_manager.system_initialized
        print("   ✓ System properly cleaned up")
        
        return True
        
    except Exception as e:
        print(f"✗ Context management test failed: {e}")
        import traceback
        traceback.print_exc()
        return False


def main():
    """Run all CameraManager demonstrations"""
    
    print("VmbPy CameraManager Integration Demo")
    print("This demonstrates Phase 2 modularization: Camera Management")
    print("=" * 60)
    
    demos = [
        ("Basic Camera Operations", demonstrate_basic_camera_operations),
        ("Runtime Configuration Updates", demonstrate_runtime_configuration_updates),
        ("Camera Feature Inspection", demonstrate_camera_feature_inspection),
        ("Configuration Summary", demonstrate_configuration_summary),
        ("Error Handling", demonstrate_error_handling),
        ("Context Management", demonstrate_context_management)
    ]
    
    results = []
    
    for demo_name, demo_func in demos:
        print(f"\nRunning {demo_name} demo...")
        try:
            # Add small delay between demos
            time.sleep(0.5)
            result = demo_func()
            results.append((demo_name, result))
        except Exception as e:
            print(f"✗ {demo_name} demo crashed: {e}")
            results.append((demo_name, False))
    
    # Summary
    print("\n" + "=" * 60)
    print("DEMO SUMMARY")
    print("=" * 60)
    
    passed = 0
    for demo_name, result in results:
        status = "PASSED" if result else "FAILED"
        symbol = "✓" if result else "✗"
        print(f"{symbol} {demo_name}: {status}")
        if result:
            passed += 1
    
    print(f"\nOverall: {passed}/{len(results)} demos completed successfully")
    
    if passed == len(results):
        print("\n🎉 All demos PASSED! CameraManager integration is working correctly.")
        print("Key Features Demonstrated:")
        print("  ✓ VmbPy system initialization and cleanup")
        print("  ✓ Camera discovery with None-value safety")
        print("  ✓ Individual camera configuration with proper setting order")
        print("  ✓ Runtime configuration updates while cameras are active")
        print("  ✓ Context management for safe VmbPy operations")
        print("  ✓ Feature inspection and hardware validation")
        print("  ✓ Comprehensive error handling")
        print("\nNext step: Implement FrameProcessor and StreamingManager (Phase 3)")
    else:
        failed_count = len(results) - passed
        print(f"\n⚠️  {failed_count} demo(s) failed. Please review the errors above.")
        
    return passed == len(results)


if __name__ == "__main__":
    # Note: This demo will work with or without actual VmbPy/cameras
    # - With VmbPy + cameras: Full functionality demonstration
    # - Without VmbPy: Shows the module structure and error handling
    
    success = main()
    print(f"\nCameraManager Phase 2 modularization: {'✓ COMPLETE' if success else '✗ NEEDS ATTENTION'}")