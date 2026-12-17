"""
Comprehensive tests for CameraManager module.

Tests cover:
- VmbPy system initialization and cleanup
- Camera discovery with None handling
- Camera configuration with proper setting order
- Runtime configuration updates
- Context management
- Edge cases and error handling
"""

import pytest
import tempfile
import yaml
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch, PropertyMock
import logging

# Add parent directory to path to import modules under test
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo


class MockVmbSystem:
    """Mock VmbPy VmbSystem for testing"""
    def __init__(self):
        self.entered = False
        self.cameras = []
        
    def __enter__(self):
        self.entered = True
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.entered = False
        
    def get_version(self):
        return "Mock VmbPy 1.0"
        
    def get_all_cameras(self):
        return self.cameras
        
    def get_camera_by_id(self, camera_id):
        for cam in self.cameras:
            if cam.get_id() == camera_id:
                return cam
        return None
        
    def set_cameras(self, cameras):
        self.cameras = cameras


class MockCamera:
    """Mock VmbPy Camera for testing"""
    def __init__(self, camera_id, model="MockCamera", serial="12345"):
        self.camera_id = camera_id
        self.model = model
        self.serial = serial
        self.entered = False
        self.pixel_formats = ['BayerRG8']
        self.settings = {}
        
        # Mock features
        self.Width = MockFeature('width', 1424, (64, 2848))
        self.Height = MockFeature('height', 1424, (64, 2848))
        self.ExposureTime = MockFeature('exposure_time', 15000, (10, 1000000))
        self.Gain = MockFeature('gain', 0.0, (0.0, 20.0))
        self.AcquisitionFrameRate = MockFeature('frame_rate', 30.0, (1.0, 120.0))
        self.TriggerMode = MockEnumFeature('trigger_mode', 'Off', ['Off', 'On'])
        self.TriggerSource = MockEnumFeature('trigger_source', 'Line0', ['Line0', 'Line1', 'Line2'])
        self.ExposureMode = MockEnumFeature('exposure_mode', 'Timed', ['Timed', 'TriggerWidth'])
        self.AcquisitionMode = MockEnumFeature('acquisition_mode', 'Continuous', ['Continuous', 'SingleFrame'])
        self.TriggerSelector = MockEnumFeature('trigger_selector', 'FrameStart', ['FrameStart'])
        self.TriggerActivation = MockEnumFeature('trigger_activation', 'RisingEdge', ['RisingEdge', 'FallingEdge'])
        self.ExposureAuto = MockEnumFeature('exposure_auto', 'Off', ['Off', 'Once', 'Continuous'])
        self.GainAuto = MockEnumFeature('gain_auto', 'Off', ['Off', 'Once', 'Continuous'])
        self.AcquisitionFrameRateEnable = MockFeature('frame_rate_enable', True, (False, True))
        self.DeviceTemperature = MockFeature('temperature', 42.5, (0.0, 100.0))
        
        # Optional features
        self.TriggerDelay = MockFeature('trigger_delay', 0.0, (0.0, 1000000.0))
        
    def __enter__(self):
        self.entered = True
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.entered = False
        
    def get_id(self):
        return self.camera_id
        
    def get_model(self):
        return self.model
        
    def get_serial(self):
        return self.serial
        
    def get_name(self):
        return f"{self.model}_{self.camera_id}"
        
    def get_pixel_formats(self):
        return self.pixel_formats
        
    def set_pixel_format(self, format_val):
        self.settings['pixel_format'] = format_val
        
    def get_streams(self):
        """Mock streams for packet size optimization"""
        stream = Mock()
        stream.GVSPAdjustPacketSize = Mock()
        stream.GVSPAdjustPacketSize.run = Mock()
        stream.GVSPAdjustPacketSize.is_done = Mock(return_value=True)
        return [stream]


class MockFeature:
    """Mock VmbPy feature with get/set and range support"""
    def __init__(self, name, initial_value, value_range=None):
        self.name = name
        self.value = initial_value
        self.range = value_range
        self.writable = True
        
    def get(self):
        return self.value
        
    def set(self, value):
        if self.range:
            self.value = max(min(value, self.range[1]), self.range[0])
        else:
            self.value = value
            
    def get_range(self):
        return self.range
        
    def is_writable(self):
        return self.writable
        
    def is_writeable(self):  # VmbPy has both spellings
        return self.writable


class MockEnumFeature:
    """Mock VmbPy enumeration feature"""
    def __init__(self, name, initial_value, available_values):
        self.name = name
        self.value = initial_value
        self.available_values = available_values
        
    def get(self):
        return self.value
        
    def set(self, value):
        if value in self.available_values:
            self.value = value
        else:
            raise ValueError(f"Invalid value {value} for {self.name}")
            
    def get_available_entries(self):
        return self.available_values
        
    def is_writable(self):
        return True


class TestCameraManager:
    """Test suite for CameraManager"""
    
    @pytest.fixture
    def config_manager(self):
        """Create ConfigurationManager with test config"""
        config_data = {
            'active_profile': 'balanced',
            'system': {
                'log_level': 'INFO',
                'max_cameras': 3,
                'startup_delay': 0.1  # Short delay for tests
            },
            'cameras': {
                'camera_ids': [],
                'individual_profiles': {
                    'Cam1_ABC123': 'high_speed'
                },
                'individual_overrides': {
                    'Cam1_ABC123': {
                        'exposure_time': 10000,
                        'gain': 1.0
                    }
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
                },
                'high_speed': {
                    'global_settings': {
                        'frame_rate': 60.0,
                        'exposure_time': 8000
                    }
                }
            }
        }
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name
            
        config_mgr = ConfigurationManager(temp_path)
        config_mgr.load_config()
        
        yield config_mgr
        
        # Cleanup
        Path(temp_path).unlink()
    
    @pytest.fixture
    def mock_cameras(self):
        """Create mock cameras for testing"""
        return [
            MockCamera('ABC123', 'TestCamera1', 'SN001'),
            MockCamera('DEF456', 'TestCamera2', 'SN002'),
            MockCamera('GHI789', 'TestCamera3', 'SN003')
        ]
    
    @pytest.fixture
    def camera_manager(self, config_manager):
        """Create CameraManager instance"""
        return CameraManager(config_manager)
    
    def test_initialization(self, config_manager):
        """Test CameraManager initialization"""
        manager = CameraManager(config_manager)
        
        assert manager.config_manager == config_manager
        assert isinstance(manager.logger, logging.Logger)
        assert manager.vmb_system is None
        assert not manager.system_initialized
        assert len(manager.cameras) == 0
        assert len(manager.camera_lookup) == 0
    
    @patch('camera_manager.VmbSystem')
    def test_initialize_vmb_system_success(self, mock_vmb_class, camera_manager):
        """Test successful VmbPy system initialization"""
        # Setup mock
        mock_system = MockVmbSystem()
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Test initialization
        result = camera_manager.initialize_vmb_system()
        
        assert result is True
        assert camera_manager.system_initialized is True
        assert camera_manager.vmb_system == mock_system
        assert mock_system.entered is True
    
    @patch('camera_manager.VmbSystem')
    def test_initialize_vmb_system_failure(self, mock_vmb_class, camera_manager):
        """Test VmbPy system initialization failure"""
        # Setup mock to return None
        mock_vmb_class.get_instance.return_value = None
        
        # Test initialization
        result = camera_manager.initialize_vmb_system()
        
        assert result is False
        assert camera_manager.system_initialized is False
    
    @patch('camera_manager.VmbSystem')
    def test_discover_cameras_success(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test successful camera discovery"""
        # Setup mock system
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Initialize system
        camera_manager.initialize_vmb_system()
        
        # Test discovery
        result = camera_manager.discover_cameras()
        
        assert result is True
        assert len(camera_manager.cameras) == 3
        assert len(camera_manager.camera_lookup) == 3
        
        # Check camera info creation
        cam_info = camera_manager.cameras[0]
        assert isinstance(cam_info, CameraInfo)
        assert cam_info.camera_id == 'ABC123'
        assert cam_info.display_name == 'Cam1_ABC123'
        assert cam_info.camera_model == 'TestCamera1'
        assert cam_info.camera_serial == 'SN001'
    
    @patch('camera_manager.VmbSystem')
    def test_discover_cameras_none_handling(self, mock_vmb_class, camera_manager):
        """Test camera discovery with VmbPy returning None"""
        # Setup mock system that returns None
        mock_system = MockVmbSystem()
        mock_system.get_all_cameras = Mock(return_value=None)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Initialize system
        camera_manager.initialize_vmb_system()
        
        # Test discovery
        result = camera_manager.discover_cameras()
        
        assert result is False
        assert len(camera_manager.cameras) == 0
    
    @patch('camera_manager.VmbSystem')
    def test_discover_cameras_with_none_values(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera discovery filtering None values from list"""
        # Setup mock system with None values in camera list
        mock_system = MockVmbSystem()
        cameras_with_none = [mock_cameras[0], None, mock_cameras[1], None, mock_cameras[2]]
        mock_system.set_cameras(cameras_with_none)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Initialize system
        camera_manager.initialize_vmb_system()
        
        # Test discovery
        result = camera_manager.discover_cameras()
        
        assert result is True
        assert len(camera_manager.cameras) == 3  # Should filter out None values
        
    @patch('camera_manager.VmbSystem')
    def test_discover_cameras_max_limit(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera discovery respects max_cameras limit"""
        # Create more cameras than the limit
        extra_cameras = [
            MockCamera('JKL012', 'TestCamera4', 'SN004'),
            MockCamera('MNO345', 'TestCamera5', 'SN005')
        ]
        all_cameras = mock_cameras + extra_cameras
        
        # Setup mock system
        mock_system = MockVmbSystem()
        mock_system.set_cameras(all_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Initialize system
        camera_manager.initialize_vmb_system()
        
        # Test discovery (max_cameras = 3 in config)
        result = camera_manager.discover_cameras()
        
        assert result is True
        assert len(camera_manager.cameras) == 3  # Should respect max limit
    
    @patch('camera_manager.VmbSystem')
    def test_configure_camera_success(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test successful camera configuration"""
        # Setup and discover cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])  # Use one camera
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        
        # Test configuration
        cam_info = camera_manager.cameras[0]
        result = camera_manager.configure_camera(cam_info)
        
        assert result is True
        assert cam_info.is_configured is True
        assert cam_info.context_active is True
    
    @patch('camera_manager.VmbSystem')
    def test_configure_camera_trigger_mode(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera configuration with trigger mode"""
        # Update config to enable trigger mode
        camera_manager.config_manager.update_global_setting('trigger_mode', 'On')
        
        # Setup and discover cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        
        # Test configuration
        cam_info = camera_manager.cameras[0]
        result = camera_manager.configure_camera(cam_info)
        
        assert result is True
        assert cam_info.trigger_enabled is True
        
        # Check that trigger settings were applied
        camera = cam_info.camera
        assert camera.TriggerMode.get() == 'On'
        assert camera.AcquisitionMode.get() == 'Continuous'
    
    @patch('camera_manager.VmbSystem')
    def test_configure_all_cameras(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test configuring all cameras"""
        # Setup and discover cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        
        # Test configuration
        result = camera_manager.configure_all_cameras()
        
        assert result is True
        assert all(cam.is_configured for cam in camera_manager.cameras)
        assert all(cam.context_active for cam in camera_manager.cameras)
    
    @patch('camera_manager.VmbSystem')
    def test_update_camera_setting_success(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test successful runtime camera setting update"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Test setting update
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        result = camera_manager.update_camera_setting(camera_id, 'exposure_time', 20000)
        
        assert result is True
        assert cam_info.camera.ExposureTime.get() == 20000
        
        # Check that config was updated
        updated_settings = camera_manager.config_manager.get_camera_settings(cam_info.display_name)
        assert updated_settings.exposure_time == 20000
    
    @patch('camera_manager.VmbSystem')
    def test_update_camera_setting_by_display_name(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test updating camera setting using display name"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Test setting update by display name
        cam_info = camera_manager.cameras[0]
        display_name = cam_info.display_name
        
        result = camera_manager.update_camera_setting(display_name, 'gain', 2.5)
        
        assert result is True
        assert cam_info.camera.Gain.get() == 2.5
    
    @patch('camera_manager.VmbSystem')
    def test_update_camera_setting_invalid_camera(self, mock_vmb_class, camera_manager):
        """Test updating setting for non-existent camera"""
        # Setup system without cameras
        mock_system = MockVmbSystem()
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        
        # Test setting update for invalid camera
        result = camera_manager.update_camera_setting('invalid_camera', 'exposure_time', 20000)
        
        assert result is False
    
    @patch('camera_manager.VmbSystem')
    def test_update_camera_setting_no_context(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test updating setting when camera context is not active"""
        # Setup cameras but don't configure (no context)
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        # Don't call configure_all_cameras()
        
        # Test setting update
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        result = camera_manager.update_camera_setting(camera_id, 'exposure_time', 20000)
        
        assert result is False
    
    @patch('camera_manager.VmbSystem')
    def test_camera_context_manager(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera context manager"""
        # Setup and discover cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        # Test context manager
        with camera_manager.camera_context(camera_id) as camera:
            assert cam_info.context_active is True
            assert camera == cam_info.camera
        
        # Context should be closed after with block
        assert cam_info.context_active is False
    
    @patch('camera_manager.VmbSystem')
    def test_camera_context_already_active(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera context manager when context already active"""
        # Setup and configure cameras (sets context active)
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        # Context should already be active
        assert cam_info.context_active is True
        
        # Test context manager with already active context
        with camera_manager.camera_context(camera_id) as camera:
            assert cam_info.context_active is True
            assert camera == cam_info.camera
        
        # Context should remain active (was active before)
        assert cam_info.context_active is True
    
    @patch('camera_manager.VmbSystem')
    def test_read_camera_temperature(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test reading camera temperature"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Test temperature reading
        cam_info = camera_manager.cameras[0]
        temp = camera_manager.read_camera_temperature(cam_info.camera_id)
        
        assert temp == 42.5  # Mock temperature value
        assert cam_info.temperature == 42.5
    
    @patch('camera_manager.VmbSystem')
    def test_get_camera_feature_info(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test getting camera feature information"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Test feature info
        cam_info = camera_manager.cameras[0]
        feature_info = camera_manager.get_camera_feature_info(cam_info.camera_id, 'ExposureTime')
        
        assert feature_info['available'] is True
        assert 'current_value' in feature_info
        assert 'range' in feature_info
        assert 'is_writable' in feature_info
        
        # Test non-existent feature
        invalid_info = camera_manager.get_camera_feature_info(cam_info.camera_id, 'NonExistentFeature')
        assert invalid_info['available'] is False
    
    @patch('camera_manager.VmbSystem')
    def test_configuration_summary(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test getting configuration summary"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Test summary
        summary = camera_manager.get_configuration_summary()
        
        assert summary['total_cameras'] == 3
        assert summary['configured_cameras'] == 3
        assert summary['trigger_cameras'] == 0  # No trigger mode in test config
        assert len(summary['cameras']) == 3
        
        # Check individual camera summary
        cam_summary = summary['cameras'][0]
        assert 'display_name' in cam_summary
        assert 'camera_id' in cam_summary
        assert 'is_configured' in cam_summary
        assert 'profile_used' in cam_summary
    
    @patch('camera_manager.VmbSystem')
    def test_cleanup_cameras(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test camera cleanup"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Verify contexts are active
        assert all(cam.context_active for cam in camera_manager.cameras)
        
        # Test cleanup
        camera_manager.cleanup_cameras()
        
        # Verify contexts are closed
        assert all(not cam.context_active for cam in camera_manager.cameras)
    
    @patch('camera_manager.VmbSystem')
    def test_cleanup_vmb_system(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test VmbPy system cleanup"""
        # Setup system
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Verify system is initialized
        assert camera_manager.system_initialized is True
        assert mock_system.entered is True
        
        # Test cleanup
        camera_manager.cleanup_vmb_system()
        
        # Verify system is cleaned up
        assert camera_manager.system_initialized is False
        assert mock_system.entered is False
    
    @patch('camera_manager.VmbSystem')
    def test_context_manager_interface(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test CameraManager as context manager"""
        # Setup mock
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Test context manager
        with camera_manager as cm:
            assert cm == camera_manager
            assert camera_manager.system_initialized is True
        
        # System should be cleaned up after context
        assert camera_manager.system_initialized is False
    
    def test_context_manager_initialization_failure(self, camera_manager):
        """Test context manager with initialization failure"""
        # Mock initialization to fail
        with patch.object(camera_manager, 'initialize_vmb_system', return_value=False):
            with pytest.raises(RuntimeError):
                with camera_manager as cm:
                    pass
    
    @patch('camera_manager.VmbSystem')
    def test_individual_camera_profiles(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test that individual camera profiles are applied correctly"""
        # Setup and discover cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])  # Use camera with ID ABC123
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        
        # Check that individual profile was applied
        cam_info = camera_manager.cameras[0]
        assert cam_info.settings.profile_used == 'high_speed'
        assert cam_info.settings.exposure_time == 10000  # From individual override
        assert cam_info.settings.gain == 1.0  # From individual override
        assert cam_info.settings.frame_rate == 60.0  # From high_speed profile
    
    @patch('camera_manager.VmbSystem')
    def test_multiple_setting_updates(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test multiple sequential setting updates"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        # Test multiple updates
        updates = [
            ('exposure_time', 25000),
            ('gain', 3.0),
            ('frame_rate', 45.0)
        ]
        
        for setting, value in updates:
            result = camera_manager.update_camera_setting(camera_id, setting, value)
            assert result is True
        
        # Verify all updates were applied
        camera = cam_info.camera
        assert camera.ExposureTime.get() == 25000
        assert camera.Gain.get() == 3.0
        assert camera.AcquisitionFrameRate.get() == 45.0
    
    @patch('camera_manager.VmbSystem')
    def test_trigger_mode_switching(self, mock_vmb_class, camera_manager, mock_cameras):
        """Test switching trigger mode at runtime"""
        # Setup and configure cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(mock_cameras[:1])
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        cam_info = camera_manager.cameras[0]
        camera_id = cam_info.camera_id
        
        # Initially should be in free-running mode
        assert cam_info.camera.TriggerMode.get() == 'Off'
        assert not cam_info.trigger_enabled
        
        # Switch to trigger mode
        result = camera_manager.update_camera_setting(camera_id, 'trigger_mode', 'On')
        assert result is True
        assert cam_info.camera.TriggerMode.get() == 'On'
        assert cam_info.trigger_enabled is True
        
        # Switch back to free-running
        result = camera_manager.update_camera_setting(camera_id, 'trigger_mode', 'Off')
        assert result is True
        assert cam_info.camera.TriggerMode.get() == 'Off'
        assert cam_info.trigger_enabled is False


class TestCameraManagerIntegration:
    """Integration tests for CameraManager with real-world scenarios"""
    
    @pytest.fixture
    def complex_config_manager(self):
        """Create ConfigurationManager with complex configuration"""
        config_data = {
            'active_profile': 'production',
            'system': {
                'log_level': 'DEBUG',
                'max_cameras': 5,
                'startup_delay': 0.1
            },
            'cameras': {
                'camera_ids': ['CAM001', 'CAM002', 'CAM003'],
                'individual_profiles': {
                    'Cam1_CAM001': 'high_speed',
                    'Cam2_CAM002': 'balanced',
                    'Cam3_CAM003': 'max_quality'
                },
                'individual_overrides': {
                    'Cam1_CAM001': {
                        'exposure_time': 5000,
                        'gain': 2.0
                    },
                    'Cam2_CAM002': {
                        'frame_rate': 25.0
                    }
                }
            },
            'trigger': {
                'mode': 'On',
                'source': 'Line1',
                'exposure_mode': 'TriggerWidth'
            },
            'profiles': {
                'production': {
                    'global_settings': {
                        'width': 2048,
                        'height': 2048,
                        'exposure_time': 12000,
                        'frame_rate': 30.0,
                        'trigger_mode': 'Off'
                    }
                },
                'high_speed': {
                    'global_settings': {
                        'width': 1024,
                        'height': 1024,
                        'exposure_time': 3000,
                        'frame_rate': 100.0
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
            
        config_mgr = ConfigurationManager(temp_path)
        config_mgr.load_config()
        
        yield config_mgr
        
        Path(temp_path).unlink()
    
    @pytest.fixture
    def specific_mock_cameras(self):
        """Create mock cameras with specific IDs for integration test"""
        return [
            MockCamera('CAM001', 'HighSpeedCamera', 'HS001'),
            MockCamera('CAM002', 'BalancedCamera', 'BL002'),
            MockCamera('CAM003', 'QualityCamera', 'QC003')
        ]
    
    @patch('camera_manager.VmbSystem')
    def test_complex_multi_camera_setup(self, mock_vmb_class, complex_config_manager, specific_mock_cameras):
        """Test complex multi-camera setup with different profiles"""
        # Setup camera manager
        camera_manager = CameraManager(complex_config_manager)
        
        # Setup mock system with specific cameras
        mock_system = MockVmbSystem()
        mock_system.set_cameras(specific_mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        # Initialize and discover
        camera_manager.initialize_vmb_system()
        result = camera_manager.discover_cameras()
        assert result is True
        assert len(camera_manager.cameras) == 3
        
        # Configure all cameras
        result = camera_manager.configure_all_cameras()
        assert result is True
        
        # Check individual camera configurations
        cam1 = next(cam for cam in camera_manager.cameras if 'CAM001' in cam.camera_id)
        cam2 = next(cam for cam in camera_manager.cameras if 'CAM002' in cam.camera_id)
        cam3 = next(cam for cam in camera_manager.cameras if 'CAM003' in cam.camera_id)
        
        # Cam1 should use high_speed profile with overrides and trigger
        assert cam1.settings.profile_used == 'high_speed'
        assert cam1.settings.exposure_time == 5000  # Individual override
        assert cam1.settings.gain == 2.0  # Individual override
        assert cam1.settings.width == 1024  # From high_speed profile
        assert cam1.settings.trigger_mode == 'On'  # From global trigger override
        assert cam1.trigger_enabled is True
        
        # Cam2 should use balanced profile with frame rate override and trigger
        assert cam2.settings.profile_used == 'balanced'
        assert cam2.settings.frame_rate == 25.0  # Individual override
        assert cam2.settings.width == 1424  # From balanced profile
        assert cam2.settings.trigger_mode == 'On'  # From global trigger override
        
        # Cam3 should use max_quality profile with trigger
        assert cam3.settings.profile_used == 'max_quality'
        assert cam3.settings.width == 2848  # From max_quality profile
        assert cam3.settings.frame_rate == 10.0  # From max_quality profile
        assert cam3.settings.trigger_mode == 'On'  # From global trigger override
    
    @patch('camera_manager.VmbSystem')
    def test_runtime_configuration_workflow(self, mock_vmb_class, complex_config_manager, specific_mock_cameras):
        """Test complete runtime configuration update workflow"""
        # Setup and configure system
        camera_manager = CameraManager(complex_config_manager)
        mock_system = MockVmbSystem()
        mock_system.set_cameras(specific_mock_cameras)
        mock_vmb_class.get_instance.return_value = mock_system
        
        camera_manager.initialize_vmb_system()
        camera_manager.discover_cameras()
        camera_manager.configure_all_cameras()
        
        # Simulate runtime adjustments during operation
        cam1 = camera_manager.cameras[0]
        cam2 = camera_manager.cameras[1]
        cam3 = camera_manager.cameras[2]
        
        # Scenario: Adjust exposure times for better image quality
        exposure_updates = [
            (cam1.camera_id, 4000),   # Reduce for high-speed
            (cam2.camera_id, 12000),  # Increase for better quality
            (cam3.camera_id, 25000)   # Increase for maximum quality
        ]
        
        for camera_id, exposure in exposure_updates:
            result = camera_manager.update_camera_setting(camera_id, 'exposure_time', exposure)
            assert result is True
        
        # Scenario: Adjust gains
        gain_updates = [
            (cam1.camera_id, 1.5),
            (cam2.camera_id, 0.5),
            (cam3.camera_id, 0.0)
        ]
        
        for camera_id, gain in gain_updates:
            result = camera_manager.update_camera_setting(camera_id, 'gain', gain)
            assert result is True
        
        # Scenario: Switch one camera from trigger to free-running
        result = camera_manager.update_camera_setting(cam2.camera_id, 'trigger_mode', 'Off')
        assert result is True
        assert not cam2.trigger_enabled
        
        # Verify final configuration
        summary = camera_manager.get_configuration_summary()
        assert summary['total_cameras'] == 3
        assert summary['configured_cameras'] == 3
        assert summary['trigger_cameras'] == 2  # Only cam1 and cam3 still in trigger mode
        
        # Verify specific values
        assert cam1.camera.ExposureTime.get() == 4000
        assert cam1.camera.Gain.get() == 1.5
        assert cam1.camera.TriggerMode.get() == 'On'
        
        assert cam2.camera.ExposureTime.get() == 12000
        assert cam2.camera.Gain.get() == 0.5
        assert cam2.camera.TriggerMode.get() == 'Off'
        
        assert cam3.camera.ExposureTime.get() == 25000
        assert cam3.camera.Gain.get() == 0.0
        assert cam3.camera.TriggerMode.get() == 'On'


if __name__ == "__main__":
    # Run tests with pytest
    pytest.main([__file__, "-v", "--tb=short"])