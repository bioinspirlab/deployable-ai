"""
Example usage of ConfigurationManager module

This demonstrates how to use the ConfigurationManager in your camera driver
and shows the runtime configuration update capabilities.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import ConfigurationManager, CameraSettings
import logging

# Setup logging
logging.basicConfig(level=logging.INFO)

def main():
    """Demonstrate ConfigurationManager usage"""
    
    print("=== VmbPy ConfigurationManager Demo ===\n")
    
    # Initialize configuration manager
    config_manager = ConfigurationManager("config_test.yaml")
    
    # Load configuration
    if config_manager.load_config():
        print("✓ Configuration loaded successfully")
    else:
        print("✗ Failed to load configuration, using defaults")
    
    # Show active profile
    active_profile = config_manager.get_active_profile()
    available_profiles = config_manager.get_available_profiles()
    print(f"Active Profile: {active_profile}")
    print(f"Available Profiles: {available_profiles}")
    
    print("\n=== Camera Settings Resolution ===")
    
    # Test cameras from your config_test.yaml
    test_cameras = ["Cam1_05D94F", "Cam2_060719", "Cam3_06071A", "UnknownCamera"]
    
    for camera_name in test_cameras:
        print(f"\n--- {camera_name} ---")
        settings = config_manager.get_camera_settings(camera_name)
        
        print(f"Profile Used: {settings.profile_used}")
        print(f"Resolution: {settings.width}x{settings.height}")
        print(f"Frame Rate: {settings.frame_rate} FPS")
        print(f"Exposure: {settings.exposure_time} µs")
        print(f"Gain: {settings.gain} dB")
        print(f"Trigger Mode: {settings.trigger_mode}")
        if settings.trigger_mode == 'On':
            print(f"Trigger Source: {settings.trigger_source}")
            print(f"Exposure Mode: {settings.exposure_mode}")
        print(f"Overrides Applied: {settings.overrides_applied}")
    
    print("\n=== Runtime Configuration Updates ===")
    
    # Demonstrate runtime configuration updates
    print("Updating Cam1_05D94F exposure time to 12000 µs...")
    config_manager.update_camera_setting("Cam1_05D94F", "exposure_time", 12000)
    
    print("Updating global gain to 1.5 dB...")
    config_manager.update_global_setting("gain", 1.5)
    
    # Show updated settings
    updated_settings = config_manager.get_camera_settings("Cam1_05D94F")
    print(f"Updated Cam1_05D94F exposure: {updated_settings.exposure_time} µs")
    print(f"Updated Cam1_05D94F gain: {updated_settings.gain} dB")
    
    print("\n=== Profile Switching ===")
    
    # Switch to high_speed profile
    print("Switching to high_speed profile...")
    if config_manager.set_active_profile("high_speed"):
        print("✓ Profile switched successfully")
        
        # Check how it affects a camera without individual profile
        unknown_cam_settings = config_manager.get_camera_settings("UnknownCamera")
        print(f"UnknownCamera now uses profile: {unknown_cam_settings.profile_used}")
        print(f"UnknownCamera frame rate: {unknown_cam_settings.frame_rate} FPS")
        
        # Check that individual profiles are preserved
        cam1_settings = config_manager.get_camera_settings("Cam1_05D94F")
        print(f"Cam1_05D94F still uses individual profile: {cam1_settings.profile_used}")
        print(f"Cam1_05D94F exposure (with override): {cam1_settings.exposure_time} µs")
    
    print("\n=== Configuration Sections ===")
    
    # Show different configuration sections
    system_config = config_manager.get_system_config()
    print(f"Max Cameras: {system_config['max_cameras']}")
    print(f"Log Level: {system_config['log_level']}")
    
    performance_config = config_manager.get_performance_config()
    threading = performance_config.get('threading', {})
    print(f"Display Workers: {threading.get('display_workers', 'not set')}")
    print(f"Save Workers: {threading.get('save_workers', 'not set')}")
    
    display_config = config_manager.get_display_config()
    print(f"Display Enabled: {display_config['enabled']}")
    print(f"Window Size: {display_config['window_width']}x{display_config['window_height']}")
    
    print("\n=== Trigger Configuration ===")
    
    # Check trigger configuration for each camera
    for camera_name in ["Cam1_05D94F", "Cam2_060719", "Cam3_06071A"]:
        is_trigger_enabled = config_manager.is_trigger_enabled_for_camera(camera_name)
        print(f"{camera_name} trigger enabled: {is_trigger_enabled}")
    
    # Show camera IDs (for auto-detection)
    camera_ids = config_manager.get_camera_ids()
    print(f"Configured Camera IDs: {camera_ids if camera_ids else 'Auto-detect all'}")


def demonstrate_runtime_updates():
    """Demonstrate how configuration updates would work during camera streaming"""
    
    print("\n=== Runtime Update Simulation ===")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    # Simulate scenario: cameras are streaming, need to adjust settings
    cameras_streaming = ["Cam1_05D94F", "Cam2_060719", "Cam3_06071A"]
    
    print("Cameras are streaming with initial settings...")
    for camera in cameras_streaming:
        settings = config_manager.get_camera_settings(camera)
        print(f"{camera}: {settings.exposure_time}µs exposure, {settings.gain}dB gain")
    
    print("\nUser requests exposure adjustment for better image quality...")
    
    # Apply runtime updates (this would trigger camera reconfiguration in real driver)
    updates = [
        ("Cam1_05D94F", "exposure_time", 8000),  # Shorter for high-speed tracking
        ("Cam2_060719", "exposure_time", 18000), # Longer for better quality
        ("Cam3_06071A", "exposure_time", 22000), # Even longer for inspection
        ("Cam2_060719", "gain", 0.5),           # Slight gain boost
    ]
    
    for camera, setting, value in updates:
        config_manager.update_camera_setting(camera, setting, value)
        print(f"✓ Updated {camera}.{setting} = {value}")
    
    print("\nNew settings applied:")
    for camera in cameras_streaming:
        settings = config_manager.get_camera_settings(camera)
        print(f"{camera}: {settings.exposure_time}µs exposure, {settings.gain}dB gain")
        
    print("\nUser switches to debug profile for troubleshooting...")
    if config_manager.set_active_profile("debug"):
        print("✓ Switched to debug profile")
        
        # Individual settings are preserved, but cameras without individual profiles
        # will use the new profile settings
        for camera in cameras_streaming:
            settings = config_manager.get_camera_settings(camera)
            print(f"{camera}: profile={settings.profile_used}, "
                  f"resolution={settings.width}x{settings.height}, "
                  f"fps={settings.frame_rate}")


def demonstrate_trigger_configuration():
    """Demonstrate trigger configuration scenarios"""
    
    print("\n=== Trigger Configuration Demo ===")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    print("Current trigger configuration:")
    test_cameras = ["Cam1_05D94F", "Cam2_060719", "Cam3_06071A"]
    
    for camera in test_cameras:
        settings = config_manager.get_camera_settings(camera)
        print(f"\n{camera}:")
        print(f"  Trigger Mode: {settings.trigger_mode}")
        if settings.trigger_mode == 'On':
            print(f"  Trigger Source: {settings.trigger_source}")
            print(f"  Trigger Selector: {settings.trigger_selector}")
            print(f"  Trigger Activation: {settings.trigger_activation}")
            print(f"  Trigger Delay: {settings.trigger_delay} µs")
            print(f"  Exposure Mode: {settings.exposure_mode}")
    
    print("\nSimulating switch from external trigger to free-running mode...")
    
    # Update global trigger settings
    config_manager.update_global_setting("trigger_mode", "Off")
    
    print("Trigger disabled globally. Camera settings:")
    for camera in test_cameras:
        settings = config_manager.get_camera_settings(camera)
        print(f"{camera}: Trigger Mode = {settings.trigger_mode}")
    
    print("\nEnabling trigger for specific camera only...")
    
    # Enable trigger for just one camera
    config_manager.update_camera_setting("Cam1_05D94F", "trigger_mode", "On")
    config_manager.update_camera_setting("Cam1_05D94F", "trigger_source", "Line1")
    config_manager.update_camera_setting("Cam1_05D94F", "exposure_mode", "TriggerWidth")
    
    print("Mixed trigger configuration:")
    for camera in test_cameras:
        settings = config_manager.get_camera_settings(camera)
        trigger_status = "TRIGGERED" if settings.trigger_mode == 'On' else "FREE-RUNNING"
        print(f"{camera}: {trigger_status}")
        if settings.trigger_mode == 'On':
            print(f"  -> Source: {settings.trigger_source}, Mode: {settings.exposure_mode}")


def test_vmbpy_specific_edge_cases():
    """Test VmbPy-specific edge cases that the original driver handles"""
    
    print("\n=== VmbPy Edge Case Testing ===")
    
    config_manager = ConfigurationManager("config_test.yaml")
    config_manager.load_config()
    
    # Test that we handle None values properly (VmbPy returns None for some queries)
    print("Testing None value handling...")
    
    # Simulate what happens when VmbPy returns None for available formats
    # (This would be tested in the actual camera configuration, but we can verify 
    # our config provides safe defaults)
    
    settings = config_manager.get_camera_settings("TestCamera")
    
    # Verify all critical settings have non-None values
    critical_settings = [
        'pixel_format', 'width', 'height', 'exposure_time', 'gain',
        'frame_rate', 'buffer_count', 'acquisition_mode', 'trigger_mode'
    ]
    
    for setting in critical_settings:
        value = getattr(settings, setting)
        assert value is not None, f"{setting} should not be None"
        print(f"✓ {setting}: {value} (type: {type(value).__name__})")
    
    # Test that VmbPy-critical settings have appropriate types
    print("\nTesting VmbPy-compatible types...")
    assert isinstance(settings.width, int), "Width must be int for VmbPy"
    assert isinstance(settings.height, int), "Height must be int for VmbPy"  
    assert isinstance(settings.exposure_time, (int, float)), "Exposure must be numeric"
    assert isinstance(settings.frame_rate, (int, float)), "Frame rate must be numeric"
    assert isinstance(settings.buffer_count, int), "Buffer count must be int"
    
    print("✓ All types are VmbPy-compatible")
    
    # Test configuration order dependency (some VmbPy settings must be set in order)
    print("\nTesting configuration provides ordered settings...")
    
    # The ConfigurationManager should provide settings in a predictable order
    # so the CameraManager can apply them correctly
    ordered_settings = [
        'acquisition_mode',  # Must be set before trigger mode
        'trigger_mode',      # Must be set before trigger parameters
        'trigger_source',    # Trigger parameters
        'trigger_selector',
        'trigger_activation',
        'exposure_mode',     # Must be set for trigger mode
        'width',            # Resolution before frame rate
        'height',
        'frame_rate',       # Frame rate after resolution
        'exposure_time',    # Exposure after trigger configuration
        'gain'              # Gain last
    ]
    
    # Verify all ordered settings are present
    for setting in ordered_settings:
        assert hasattr(settings, setting), f"Missing ordered setting: {setting}"
    
    print("✓ All ordered settings present in CameraSettings")


def demonstrate_config_validation():
    """Demonstrate configuration validation features"""
    
    print("\n=== Configuration Validation Demo ===")
    
    # Test with valid configuration
    config_manager = ConfigurationManager("config_test.yaml")
    if config_manager.load_config():
        print("✓ Valid configuration loaded and validated")
    
    # Test validation of individual settings
    print("\nTesting setting validation...")
    
    settings = config_manager.get_camera_settings("Cam1_05D94F")
    
    # Check that resolution is positive
    assert settings.width > 0 and settings.height > 0, "Resolution must be positive"
    print(f"✓ Resolution valid: {settings.width}x{settings.height}")
    
    # Check that frame rate is positive  
    assert settings.frame_rate > 0, "Frame rate must be positive"
    print(f"✓ Frame rate valid: {settings.frame_rate} FPS")
    
    # Check that buffer count is reasonable
    assert 1 <= settings.buffer_count <= 100, "Buffer count should be reasonable"
    print(f"✓ Buffer count valid: {settings.buffer_count}")
    
    # Check that exposure time is reasonable (in microseconds)
    assert 100 <= settings.exposure_time <= 1000000, "Exposure time should be reasonable"
    print(f"✓ Exposure time valid: {settings.exposure_time} µs")
    
    # Check trigger mode consistency
    if settings.trigger_mode == 'On':
        assert settings.trigger_source in ['Line0', 'Line1', 'Line2', 'Line3'], \
               "Trigger source should be valid line"
        assert settings.exposure_mode in ['Timed', 'TriggerWidth'], \
               "Exposure mode should be valid for triggered operation"
        print(f"✓ Trigger configuration valid: {settings.trigger_source}/{settings.exposure_mode}")
    
    print("✓ All validation checks passed")


if __name__ == "__main__":
    main()
    demonstrate_runtime_updates()
    demonstrate_trigger_configuration() 
    test_vmbpy_specific_edge_cases()
    demonstrate_config_validation()
    
    print("\n=== ConfigurationManager Demo Complete ===")
    print("The ConfigurationManager is ready for integration with CameraManager!")