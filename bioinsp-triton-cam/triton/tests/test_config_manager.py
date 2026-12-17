"""
Comprehensive tests for ConfigurationManager module.

Tests cover:
- Configuration loading and validation
- Profile management and switching
- Camera-specific settings resolution
- Runtime configuration updates
- Edge cases and error handling
"""

import pytest
import tempfile
import yaml
from pathlib import Path
from unittest.mock import patch, MagicMock
import logging
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
# Import the module under test
from config_manager import ConfigurationManager, CameraSettings


class TestConfigurationManager:
    """Test suite for ConfigurationManager"""
    
    @pytest.fixture
    def temp_config_file(self):
        """Create a temporary config file for testing"""
        config_data = {
            'active_profile': 'balanced',
            'system': {
                'log_level': 'INFO',
                'max_cameras': 3,
                'startup_delay': 2.0
            },
            'cameras': {
                'camera_ids': [],
                'individual_profiles': {
                    'Cam1_05D94F': 'high_speed',
                    'Cam2_060719': 'balanced'
                },
                'individual_overrides': {
                    'Cam1_05D94F': {
                        'exposure_time': 10000,
                        'gain': 1.0
                    }
                }
            },
            'trigger': {
                'mode': 'On',
                'source': 'Line0',
                'exposure_mode': 'TriggerWidth'
            },
            'profiles': {
                'balanced': {
                    'global_settings': {
                        'pixel_format': 'auto_bayer',
                        'width': 1424,
                        'height': 1424,
                        'exposure_time': 15000,
                        'gain': 0.0,
                        'frame_rate': 30.0,
                        'buffer_count': 8,
                        'acquisition_mode': 'Continuous',
                        'trigger_mode': 'Off'
                    },
                    'performance_mode': {
                        'high_speed': False,
                        'display_decimation': 1
                    },
                    'threading': {
                        'display_workers': 3,
                        'save_workers': 4
                    }
                },
                'high_speed': {
                    'global_settings': {
                        'pixel_format': 'auto_bayer',
                        'width': 1424,
                        'height': 1424,
                        'exposure_time': 8000,
                        'gain': 0.0,
                        'frame_rate': 60.0,
                        'buffer_count': 12,
                        'acquisition_mode': 'Continuous',
                        'trigger_mode': 'Off'
                    },
                    'performance_mode': {
                        'high_speed': True,
                        'display_decimation': 2
                    }
                }
            }
        }
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name
            
        yield temp_path
        
        # Cleanup
        Path(temp_path).unlink()
        
    @pytest.fixture
    def config_manager(self, temp_config_file):
        """Create ConfigurationManager instance with test config"""
        return ConfigurationManager(temp_config_file)
        
    def test_initialization(self):
        """Test ConfigurationManager initialization"""
        manager = ConfigurationManager("test_config.yaml")
        assert manager.config_path == Path("test_config.yaml")
        assert isinstance(manager.logger, logging.Logger)
        assert not manager._config_loaded
        assert manager.config == {}
        
    def test_load_config_success(self, config_manager):
        """Test successful configuration loading"""
        result = config_manager.load_config()
        
        assert result is True
        assert config_manager._config_loaded is True
        assert config_manager.get_active_profile() == 'balanced'
        
        # Check that profiles are loaded
        assert 'balanced' in config_manager.get_available_profiles()
        assert 'high_speed' in config_manager.get_available_profiles()
        
        # Check individual profiles are preserved
        assert 'Cam1_05D94F' in config_manager.config['individual_profiles']
        assert config_manager.config['individual_profiles']['Cam1_05D94F'] == 'high_speed'
        
    def test_load_config_file_not_found(self):
        """Test loading configuration when file doesn't exist"""
        manager = ConfigurationManager("nonexistent_config.yaml")
        result = manager.load_config()
        
        assert result is False
        assert manager._config_loaded is False
        # Should fall back to default config
        assert 'system' in manager.config
        assert 'cameras' in manager.config
        
    def test_load_config_invalid_yaml(self):
        """Test loading invalid YAML file"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            f.write("invalid: yaml: content: [")
            temp_path = f.name
            
        try:
            manager = ConfigurationManager(temp_path)
            result = manager.load_config()
            
            assert result is False
            assert manager._config_loaded is False
            # Should fall back to default config
            assert 'system' in manager.config
        finally:
            Path(temp_path).unlink()
            
    def test_load_config_empty_file(self):
        """Test loading empty configuration file"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            f.write("")
            temp_path = f.name
            
        try:
            manager = ConfigurationManager(temp_path)
            result = manager.load_config()
            
            assert result is False
            assert manager._config_loaded is False
        finally:
            Path(temp_path).unlink()
            
    def test_get_default_config(self):
        """Test default configuration structure"""
        manager = ConfigurationManager()
        default_config = manager._get_default_config()
        
        # Check required sections exist
        required_sections = ['system', 'cameras', 'streaming', 'display', 'image_saving', 'performance']
        for section in required_sections:
            assert section in default_config
            
        # Check camera global_settings
        global_settings = default_config['cameras']['global_settings']
        required_keys = ['pixel_format', 'width', 'height', 'exposure_time', 'gain', 
                        'frame_rate', 'buffer_count', 'acquisition_mode', 'trigger_mode']
        for key in required_keys:
            assert key in global_settings
            
    def test_validate_config_success(self, config_manager):
        """Test successful configuration validation"""
        config_manager.load_config()
        result = config_manager._validate_config()
        assert result is True
        
    def test_validate_config_missing_section(self):
        """Test configuration validation with missing section"""
        manager = ConfigurationManager()
        manager.config = {'system': {}}  # Missing other required sections
        
        result = manager._validate_config()
        assert result is False
        
    def test_validate_config_invalid_values(self):
        """Test configuration validation with invalid values"""
        manager = ConfigurationManager()
        manager.config = manager._get_default_config()
        
        # Set invalid values
        manager.config['cameras']['global_settings']['width'] = -1
        manager.config['cameras']['global_settings']['frame_rate'] = 0
        
        result = manager._validate_config()
        assert result is False
        
    def test_set_active_profile_success(self, config_manager):
        """Test successful profile switching"""
        config_manager.load_config()
        
        result = config_manager.set_active_profile('high_speed')
        assert result is True
        assert config_manager.get_active_profile() == 'high_speed'
        
        # Check that global settings were updated
        global_settings = config_manager.config['cameras']['global_settings']
        assert global_settings['frame_rate'] == 60.0  # high_speed profile setting
        
    def test_set_active_profile_not_found(self, config_manager):
        """Test setting non-existent profile"""
        config_manager.load_config()
        
        result = config_manager.set_active_profile('nonexistent_profile')
        assert result is False
        assert config_manager.get_active_profile() == 'balanced'  # Should remain unchanged
        
    def test_set_active_profile_no_config_loaded(self):
        """Test setting profile when no config is loaded"""
        manager = ConfigurationManager()
        
        result = manager.set_active_profile('balanced')
        assert result is False
        
    def test_get_camera_settings_default(self, config_manager):
        """Test getting camera settings with default profile"""
        config_manager.load_config()
        
        settings = config_manager.get_camera_settings('TestCamera')
        
        assert isinstance(settings, CameraSettings)
        assert settings.camera_name == 'TestCamera'
        assert settings.profile_used == 'balanced'
        assert settings.trigger_mode == 'On'  # Should be overridden by trigger_overrides
        assert settings.trigger_source == 'Line0'
        assert settings.exposure_mode == 'TriggerWidth'
        
    def test_get_camera_settings_individual_profile(self, config_manager):
        """Test getting camera settings with individual profile"""
        config_manager.load_config()
        
        settings = config_manager.get_camera_settings('Cam1_05D94F')
        
        assert settings.camera_name == 'Cam1_05D94F'
        assert settings.profile_used == 'high_speed'
        assert settings.frame_rate == 60.0  # From high_speed profile
        assert settings.exposure_time == 10000  # From individual override
        assert settings.gain == 1.0  # From individual override
        assert 'exposure_time' in settings.overrides_applied
        assert 'gain' in settings.overrides_applied
        
    def test_get_camera_settings_individual_overrides_only(self, config_manager):
        """Test getting camera settings with individual overrides but no profile"""
        config_manager.load_config()
        
        settings = config_manager.get_camera_settings('Cam2_060719')
        
        assert settings.camera_name == 'Cam2_060719'
        assert settings.profile_used == 'balanced'  # Should use individual profile
        assert settings.frame_rate == 30.0  # From balanced profile
        
    def test_get_camera_settings_trigger_overrides(self, config_manager):
        """Test that global trigger overrides are applied"""
        config_manager.load_config()
        
        settings = config_manager.get_camera_settings('TestCamera')
        
        # Global trigger overrides should be applied
        assert settings.trigger_mode == 'On'
        assert settings.trigger_source == 'Line0'
        assert settings.exposure_mode == 'TriggerWidth'
        assert 'trigger_mode' in settings.overrides_applied
        
    def test_get_camera_settings_no_config_loaded(self):
        """Test getting camera settings when no config is loaded"""
        manager = ConfigurationManager()
        
        settings = manager.get_camera_settings('TestCamera')
        
        assert isinstance(settings, CameraSettings)
        assert settings.camera_name == 'TestCamera'
        assert settings.profile_used == 'default'
        # Should use built-in defaults
        assert settings.width == 1424
        assert settings.height == 1424
        
    def test_update_camera_setting_success(self, config_manager):
        """Test successful camera setting update"""
        config_manager.load_config()
        
        result = config_manager.update_camera_setting('TestCamera', 'exposure_time', 20000)
        assert result is True
        
        # Verify the setting was updated
        settings = config_manager.get_camera_settings('TestCamera')
        assert settings.exposure_time == 20000
        assert 'exposure_time' in settings.overrides_applied
        
    def test_update_camera_setting_new_camera(self, config_manager):
        """Test updating setting for a camera not in overrides"""
        config_manager.load_config()
        
        result = config_manager.update_camera_setting('NewCamera', 'gain', 2.0)
        assert result is True
        
        settings = config_manager.get_camera_settings('NewCamera')
        assert settings.gain == 2.0
        
    def test_update_global_setting_success(self, config_manager):
        """Test successful global setting update"""
        config_manager.load_config()
        
        result = config_manager.update_global_setting('frame_rate', 45.0)
        assert result is True
        
        # Verify the setting was updated globally
        global_settings = config_manager.config['cameras']['global_settings']
        assert global_settings['frame_rate'] == 45.0
        
    def test_update_global_setting_invalid_key(self, config_manager):
        """Test updating invalid global setting"""
        config_manager.load_config()
        
        result = config_manager.update_global_setting('invalid_setting', 'value')
        assert result is False
        
    def test_get_available_profiles(self, config_manager):
        """Test getting available profiles"""
        config_manager.load_config()
        
        profiles = config_manager.get_available_profiles()
        assert 'balanced' in profiles
        assert 'high_speed' in profiles
        assert len(profiles) == 2
        
    def test_get_config_sections(self, config_manager):
        """Test getting various configuration sections"""
        config_manager.load_config()
        
        system_config = config_manager.get_system_config()
        assert 'log_level' in system_config
        assert system_config['max_cameras'] == 3
        
        streaming_config = config_manager.get_streaming_config()
        assert 'timeout_ms' in streaming_config
        
        display_config = config_manager.get_display_config()
        assert 'enabled' in display_config
        
        saving_config = config_manager.get_image_saving_config()
        assert 'enabled' in saving_config
        
        perf_config = config_manager.get_performance_config()
        assert 'threading' in perf_config
        
    def test_is_trigger_enabled_for_camera(self, config_manager):
        """Test trigger mode detection for cameras"""
        config_manager.load_config()
        
        # Should be enabled due to global trigger override
        assert config_manager.is_trigger_enabled_for_camera('TestCamera') is True
        
        # Test with a camera that has individual settings
        assert config_manager.is_trigger_enabled_for_camera('Cam1_05D94F') is True
        
    def test_get_camera_ids(self, config_manager):
        """Test getting configured camera IDs"""
        config_manager.load_config()
        
        camera_ids = config_manager.get_camera_ids()
        assert camera_ids == []  # Empty list means auto-detect
        
    def test_save_config(self, config_manager):
        """Test saving configuration to file"""
        config_manager.load_config()
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            temp_path = f.name
            
        try:
            result = config_manager.save_config(temp_path)
            assert result is True
            
            # Verify file was created and contains valid YAML
            with open(temp_path, 'r') as f:
                saved_config = yaml.safe_load(f)
                
            assert 'system' in saved_config
            assert 'cameras' in saved_config
            
        finally:
            Path(temp_path).unlink()
            
    def test_runtime_config_update_scenario(self, config_manager):
        """Test complete runtime configuration update scenario"""
        config_manager.load_config()
        
        # Initial state
        settings = config_manager.get_camera_settings('Cam1_05D94F')
        initial_exposure = settings.exposure_time
        initial_profile = settings.profile_used
        
        # Update individual setting
        config_manager.update_camera_setting('Cam1_05D94F', 'exposure_time', 12000)
        
        # Update global setting
        config_manager.update_global_setting('gain', 1.5)
        
        # Switch profile
        config_manager.set_active_profile('balanced')
        
        # Get updated settings
        updated_settings = config_manager.get_camera_settings('Cam1_05D94F')
        
        # Individual override should persist through profile change
        assert updated_settings.exposure_time == 12000
        # Global setting should be updated
        assert updated_settings.gain == 1.5
        # Profile should have changed but individual profile should take precedence
        assert updated_settings.profile_used == 'high_speed'  # Individual profile
        
    def test_merge_profile_config_edge_cases(self, config_manager):
        """Test profile merging with edge cases"""
        # Test with missing profile sections
        raw_config = {
            'active_profile': 'test_profile',
            'profiles': {
                'test_profile': {
                    'global_settings': {
                        'frame_rate': 25.0
                    }
                    # Missing other sections
                }
            }
        }
        
        merged = config_manager._merge_profile_config(raw_config, raw_config['profiles'], 'test_profile')
        
        # Should have all required sections from defaults
        assert 'system' in merged
        assert 'cameras' in merged
        assert 'streaming' in merged
        
        # Should have profile-specific setting
        assert merged['cameras']['global_settings']['frame_rate'] == 25.0
        
    def test_camera_settings_dataclass(self):
        """Test CameraSettings dataclass functionality"""
        settings = CameraSettings(
            camera_name='TestCam',
            width=1920,
            height=1080,
            trigger_mode='On',
            profile_used='custom',
            overrides_applied=['width', 'height']
        )
        
        assert settings.camera_name == 'TestCam'
        assert settings.width == 1920
        assert settings.height == 1080
        assert settings.trigger_mode == 'On'
        assert settings.profile_used == 'custom'
        assert 'width' in settings.overrides_applied
        
        # Test defaults
        default_settings = CameraSettings(camera_name='DefaultCam')
        assert default_settings.width == 1424
        assert default_settings.trigger_mode == 'Off'
        assert default_settings.overrides_applied == []


class TestConfigurationManagerIntegration:
    """Integration tests simulating real-world usage patterns"""
    
    @pytest.fixture
    def complex_config_file(self):
        """Create a more complex configuration file"""
        config_data = {
            'active_profile': 'production',
            'system': {
                'log_level': 'DEBUG',
                'max_cameras': 5,
                'startup_delay': 1.0,
                'performance_monitoring': True
            },
            'cameras': {
                'camera_ids': ['CAM001', 'CAM002', 'CAM003'],
                'individual_profiles': {
                    'CAM001': 'high_speed',
                    'CAM002': 'balanced',
                    'CAM003': 'max_quality'
                },
                'individual_overrides': {
                    'CAM001': {
                        'exposure_time': 5000,
                        'gain': 3.0,
                        'buffer_count': 16
                    },
                    'CAM002': {
                        'frame_rate': 25.0
                    }
                }
            },
            'trigger': {
                'mode': 'On',
                'source': 'Line1',
                'selector': 'FrameStart',
                'activation': 'FallingEdge',
                'delay': 100.0,
                'exposure_mode': 'TriggerWidth'
            },
            'profiles': {
                'production': {
                    'global_settings': {
                        'pixel_format': 'auto_bayer',
                        'width': 2048,
                        'height': 2048,
                        'exposure_time': 12000,
                        'gain': 0.0,
                        'frame_rate': 30.0,
                        'buffer_count': 10,
                        'acquisition_mode': 'Continuous',
                        'trigger_mode': 'Off'
                    },
                    'performance_mode': {
                        'high_speed': False,
                        'display_decimation': 1,
                        'save_decimation': 1
                    },
                    'threading': {
                        'display_workers': 4,
                        'save_workers': 6,
                        'max_display_queue': 3,
                        'max_save_queue': 100
                    },
                    'display': {
                        'window_width': 800,
                        'window_height': 600,
                        'update_rate_limit': 25
                    }
                },
                'high_speed': {
                    'global_settings': {
                        'width': 1024,
                        'height': 1024,
                        'exposure_time': 3000,
                        'frame_rate': 100.0,
                        'buffer_count': 20
                    }
                },
                'balanced': {
                    'global_settings': {
                        'width': 1424,
                        'height': 1424,
                        'exposure_time': 8000,
                        'frame_rate': 50.0
                    }
                },
                'max_quality': {
                    'global_settings': {
                        'width': 2848,
                        'height': 2848,
                        'exposure_time': 20000,
                        'frame_rate': 10.0
                    }
                }
            }
        }
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name
            
        yield temp_path
        Path(temp_path).unlink()
        
    def test_complex_camera_configuration_resolution(self, complex_config_file):
        """Test complex camera configuration with multiple profiles and overrides"""
        manager = ConfigurationManager(complex_config_file)
        manager.load_config()
        
        # Test CAM001 - high_speed profile with overrides
        cam1_settings = manager.get_camera_settings('CAM001')
        assert cam1_settings.profile_used == 'high_speed'
        assert cam1_settings.width == 1024  # From high_speed profile
        assert cam1_settings.exposure_time == 5000  # From individual override
        assert cam1_settings.gain == 3.0  # From individual override
        assert cam1_settings.buffer_count == 16  # From individual override
        assert cam1_settings.trigger_mode == 'On'  # From global trigger override
        assert cam1_settings.trigger_source == 'Line1'  # From global trigger override
        
        # Test CAM002 - balanced profile with frame rate override
        cam2_settings = manager.get_camera_settings('CAM002')
        assert cam2_settings.profile_used == 'balanced'
        assert cam2_settings.width == 1424  # From balanced profile
        assert cam2_settings.frame_rate == 25.0  # From individual override
        assert cam2_settings.trigger_activation == 'FallingEdge'  # From global trigger override
        
        # Test CAM003 - max_quality profile, no individual overrides
        cam3_settings = manager.get_camera_settings('CAM003')
        assert cam3_settings.profile_used == 'max_quality'
        assert cam3_settings.width == 2848  # From max_quality profile
        assert cam3_settings.frame_rate == 10.0  # From max_quality profile
        assert cam3_settings.trigger_delay == 100.0  # From global trigger override
        
    def test_profile_switching_with_individual_settings(self, complex_config_file):
        """Test that individual profiles are preserved when switching active profile"""
        manager = ConfigurationManager(complex_config_file)
        manager.load_config()
        
        # Get initial settings
        initial_cam1 = manager.get_camera_settings('CAM001')
        assert initial_cam1.profile_used == 'high_speed'
        
        # Switch active profile
        manager.set_active_profile('balanced')
        
        # Individual profile assignments should be preserved
        after_switch_cam1 = manager.get_camera_settings('CAM001')
        assert after_switch_cam1.profile_used == 'high_speed'  # Should still use individual profile
        
        # But a camera without individual profile should use new active profile
        new_camera = manager.get_camera_settings('CAM_NEW')
        assert new_camera.profile_used == 'balanced'  # Should use new active profile
        
    def test_runtime_updates_during_streaming_simulation(self, complex_config_file):
        """Simulate runtime configuration updates that would happen during streaming"""
        manager = ConfigurationManager(complex_config_file)
        manager.load_config()
        
        # Simulate live adjustments
        updates = [
            ('CAM001', 'exposure_time', 4000),
            ('CAM001', 'gain', 2.5),
            ('CAM002', 'frame_rate', 30.0),
            ('CAM003', 'exposure_time', 25000)
        ]
        
        for camera, setting, value in updates:
            result = manager.update_camera_setting(camera, setting, value)
            assert result is True
            
        # Verify all updates were applied
        cam1_final = manager.get_camera_settings('CAM001')
        assert cam1_final.exposure_time == 4000
        assert cam1_final.gain == 2.5
        
        cam2_final = manager.get_camera_settings('CAM002')
        assert cam2_final.frame_rate == 30.0
        
        cam3_final = manager.get_camera_settings('CAM003')
        assert cam3_final.exposure_time == 25000
        
        # Other settings should remain unchanged
        assert cam1_final.width == 1024  # From profile
        assert cam1_final.buffer_count == 16  # From original override
        
    def test_trigger_configuration_edge_cases(self, complex_config_file):
        """Test edge cases in trigger configuration"""
        manager = ConfigurationManager(complex_config_file)
        manager.load_config()
        
        # Test that all trigger settings are properly applied
        settings = manager.get_camera_settings('CAM001')
        
        assert settings.trigger_mode == 'On'
        assert settings.trigger_source == 'Line1'
        assert settings.trigger_selector == 'FrameStart'
        assert settings.trigger_activation == 'FallingEdge'
        assert settings.trigger_delay == 100.0
        assert settings.exposure_mode == 'TriggerWidth'
        
        # Verify trigger overrides are in the applied list
        trigger_keys = ['trigger_mode', 'trigger_source', 'trigger_selector', 
                       'trigger_activation', 'trigger_delay', 'exposure_mode']
        for key in trigger_keys:
            assert key in settings.overrides_applied


# Performance and stress tests
class TestConfigurationManagerPerformance:
    """Performance tests for ConfigurationManager"""
    
    def test_large_number_of_cameras(self):
        """Test configuration resolution with many cameras"""
        # Create config with 100 cameras
        config_data = {
            'active_profile': 'balanced',
            'cameras': {
                'individual_overrides': {
                    f'CAM{i:03d}': {
                        'exposure_time': 10000 + i * 100,
                        'gain': float(i % 10)
                    }
                    for i in range(100)
                }
            },
            'profiles': {
                'balanced': {
                    'global_settings': {
                        'pixel_format': 'auto_bayer',
                        'width': 1424,
                        'height': 1424,
                        'exposure_time': 15000,
                        'gain': 0.0,
                        'frame_rate': 30.0,
                        'buffer_count': 8,
                        'acquisition_mode': 'Continuous',
                        'trigger_mode': 'Off'
                    }
                }
            }
        }
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name
            
        try:
            manager = ConfigurationManager(temp_path)
            manager.load_config()
            
            # Test that all cameras can be configured quickly
            import time
            start_time = time.time()
            
            for i in range(100):
                settings = manager.get_camera_settings(f'CAM{i:03d}')
                assert settings.exposure_time == 10000 + i * 100
                assert settings.gain == float(i % 10)
                
            elapsed = time.time() - start_time
            assert elapsed < 1.0  # Should be very fast
            
        finally:
            Path(temp_path).unlink()


if __name__ == "__main__":
    # Run tests with pytest
    pytest.main([__file__, "-v", "--tb=short"])