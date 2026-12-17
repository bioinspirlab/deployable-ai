"""
Comprehensive tests for Phase 3 modules: FrameProcessor and StreamingManager

Tests cover:
- Frame processing for display and save
- High-performance streaming coordination
- Threading architecture and queue management
- Performance monitoring and statistics
- Integration between all modules
"""

import pytest
import tempfile
import yaml
import time
import threading
import queue
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch
import numpy as np

# Add parent directory to path to import modules under test
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import FrameProcessor, ProcessedFrame, ProcessingTarget
from streaming_manager import StreamingManager, StreamingStats


class MockFrame:
    """Mock VmbPy Frame for testing"""
    def __init__(self, width=1424, height=1424, pixel_format='BayerRG8', status='Complete'):
        self.width = width
        self.height = height
        self.pixel_format = pixel_format
        self.status = status
        self.data = np.random.randint(0, 255, (height, width), dtype=np.uint8)
        
    def get_width(self):
        return self.width
        
    def get_height(self):
        return self.height
        
    def get_pixel_format(self):
        return self.pixel_format
        
    def get_status(self):
        # Mock FrameStatus enum
        if self.status == 'Complete':
            return MockFrameStatus.Complete
        else:
            return MockFrameStatus.Incomplete
    
    def as_numpy_ndarray(self):
        return self.data.copy()
    
    def as_opencv_image(self):
        # Simple conversion for testing
        if len(self.data.shape) == 2:
            return np.stack([self.data] * 3, axis=-1)
        return self.data


class MockFrameStatus:
    """Mock VmbPy FrameStatus enum"""
    Complete = "Complete"
    Incomplete = "Incomplete"


class TestFrameProcessor:
    """Test suite for FrameProcessor"""
    
    @pytest.fixture
    def config_manager(self):
        """Create test configuration manager"""
        config_data = {
            'active_profile': 'test',
            'system': {'log_level': 'INFO'},
            'cameras': {
                'performance_mode': {
                    'reduce_display_resolution': True,
                    'display_decimation': 2,
                    'save_decimation': 1
                }
            },
            'display': {
                'window_width': 400,
                'window_height': 400,
                'enabled': True
            },
            'image_saving': {
                'enabled': True,
                'save_debayered': True,
                'save_format': 'png'
            },
            'performance': {
                'threading': {
                    'display_workers': 3,
                    'save_workers': 4
                }
            },
            'profiles': {
                'test': {
                    'global_settings': {
                        'width': 1424,
                        'height': 1424,
                        'trigger_mode': 'Off'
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
    def mock_camera_info(self, config_manager):
        """Create mock camera info"""
        camera_settings = config_manager.get_camera_settings("TestCamera")
        camera_info = Mock()
        camera_info.camera_id = "TEST001"
        camera_info.display_name = "TestCamera"
        camera_info.settings = camera_settings
        camera_info.trigger_enabled = False
        return camera_info
    
    @pytest.fixture
    def frame_processor(self, config_manager):
        """Create FrameProcessor instance"""
        return FrameProcessor(config_manager)
    
    def test_initialization(self, config_manager):
        """Test FrameProcessor initialization"""
        processor = FrameProcessor(config_manager)
        
        assert processor.config_manager == config_manager
        assert processor.reduce_display_resolution is True
        assert processor.display_decimation == 2
        assert processor.save_decimation == 1
        assert processor.stats['frames_processed'] == 0
    
    @patch('frame_processor.VMBPY_AVAILABLE', True)
    @patch('frame_processor.vmbpy')
    def test_process_frame_for_display_bayer(self, mock_vmbpy, frame_processor, mock_camera_info):
        """Test processing Bayer frame for display"""
        # Setup mock
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        
        # Create mock frame
        mock_frame = MockFrame(pixel_format='BayerRG8')
        
        # Process frame
        result = frame_processor.process_frame_for_display(
            mock_frame, mock_camera_info, 0, 1
        )
        
        assert isinstance(result, ProcessedFrame)
        assert result.camera_info == mock_camera_info
        assert result.camera_index == 0
        assert result.frame_id == 1
        assert result.processing_target == ProcessingTarget.DISPLAY
        assert result.processed_image is not None
        assert result.error_message is None
        assert len(result.processed_image.shape) == 3  # Should be BGR
    
    @patch('frame_processor.VMBPY_AVAILABLE', True)
    @patch('frame_processor.vmbpy')
    def test_process_frame_for_display_mono(self, mock_vmbpy, frame_processor, mock_camera_info):
        """Test processing Mono8 frame for display"""
        # Setup mock
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        mock_vmbpy.PixelFormat.Mono8 = 'Mono8'
        
        # Create mock frame
        mock_frame = MockFrame(pixel_format='Mono8')
        
        # Process frame
        result = frame_processor.process_frame_for_display(
            mock_frame, mock_camera_info, 0, 1
        )
        
        assert isinstance(result, ProcessedFrame)
        assert result.processed_image is not None
        assert len(result.processed_image.shape) == 3  # Should be converted to BGR
    
    @patch('frame_processor.VMBPY_AVAILABLE', True)
    @patch('frame_processor.vmbpy')
    def test_process_frame_for_save_bayer(self, mock_vmbpy, frame_processor, mock_camera_info):
        """Test processing Bayer frame for saving"""
        # Setup mock
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        
        # Create mock frame
        mock_frame = MockFrame(pixel_format='BayerRG8')
        
        # Process frame
        result = frame_processor.process_frame_for_save(
            mock_frame, mock_camera_info, 0, 1
        )
        
        assert isinstance(result, ProcessedFrame)
        assert result.processing_target == ProcessingTarget.SAVE
        assert result.raw_data is not None
        assert result.processed_image is not None  # Should have debayered version
        assert len(result.raw_data.shape) == 2  # Raw should be 2D
        assert len(result.processed_image.shape) == 3  # Debayered should be 3D
    
    @patch('frame_processor.VMBPY_AVAILABLE', True)
    @patch('frame_processor.vmbpy')
    def test_process_frame_error_handling(self, mock_vmbpy, frame_processor, mock_camera_info):
        """Test frame processing error handling"""
        # Setup mock with incomplete frame
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        
        # Create mock frame with error status
        mock_frame = MockFrame(status='Incomplete')
        
        # Process frame
        result = frame_processor.process_frame_for_display(
            mock_frame, mock_camera_info, 0, 1
        )
        
        assert isinstance(result, ProcessedFrame)
        assert result.error_message is not None
        assert "Incomplete frame" in result.error_message
        assert result.processed_image is None
    
    def test_process_frame_vmbpy_unavailable(self, frame_processor, mock_camera_info):
        """Test frame processing when VmbPy is unavailable"""
        with patch('frame_processor.VMBPY_AVAILABLE', False):
            mock_frame = MockFrame()
            
            result = frame_processor.process_frame_for_display(
                mock_frame, mock_camera_info, 0, 1
            )
            
            assert isinstance(result, ProcessedFrame)
            assert result.error_message == "VmbPy not available"
    
    def test_create_error_placeholder_image(self, frame_processor, mock_camera_info):
        """Test creating error placeholder image"""
        error_image = frame_processor.create_error_placeholder_image(
            mock_camera_info, "Test error message"
        )
        
        assert isinstance(error_image, np.ndarray)
        assert len(error_image.shape) == 3
        assert error_image.shape[2] == 3  # BGR
        assert error_image.shape[0] == 400  # Height from config
        assert error_image.shape[1] == 400  # Width from config
    
    def test_create_no_signal_placeholder(self, frame_processor, mock_camera_info):
        """Test creating no-signal placeholder image"""
        placeholder = frame_processor.create_no_signal_placeholder(mock_camera_info)
        
        assert isinstance(placeholder, np.ndarray)
        assert len(placeholder.shape) == 3
        assert placeholder.shape[2] == 3  # BGR
    
    def test_validate_frame_data_valid(self, frame_processor):
        """Test frame data validation with valid data"""
        frame_data = {
            'frame': MockFrame(),
            'cam_info': Mock(display_name="Test"),
            'camera_index': 0,
            'timestamp': time.time(),
            'frame_id': 1
        }
        frame_data['frame'].get_status = Mock(return_value="Complete")
        
        result = frame_processor.validate_frame_data(frame_data)
        assert result is True
    
    def test_validate_frame_data_invalid(self, frame_processor):
        """Test frame data validation with invalid data"""
        frame_data = {
            'frame': MockFrame(),
            # Missing required keys
            'camera_index': 0,
        }
        
        result = frame_processor.validate_frame_data(frame_data)
        assert result is False
    
    def test_processing_statistics(self, frame_processor, mock_camera_info):
        """Test processing statistics tracking"""
        # Initial stats
        stats = frame_processor.get_processing_statistics()
        assert stats['frames_processed'] == 0
        assert stats['processing_errors'] == 0
        
        # Process some frames
        with patch('frame_processor.VMBPY_AVAILABLE', True), \
             patch('frame_processor.vmbpy') as mock_vmbpy:
            
            mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
            
            for i in range(5):
                frame_processor.process_frame_for_display(
                    MockFrame(), mock_camera_info, 0, i
                )
        
        # Check updated stats
        stats = frame_processor.get_processing_statistics()
        assert stats['frames_processed'] == 5
        assert stats['display_frames'] == 5
        assert stats['avg_processing_time_ms'] > 0
    
    def test_configuration_update(self, frame_processor):
        """Test configuration update"""
        # Update configuration
        frame_processor.config_manager.update_global_setting('width', 2048)
        frame_processor.update_configuration()
        
        # Configuration should be reloaded
        # This test mainly ensures no exceptions are thrown


class TestStreamingManager:
    """Test suite for StreamingManager"""
    
    @pytest.fixture
    def test_config_manager(self):
        """Create test configuration manager for streaming"""
        config_data = {
            'active_profile': 'test',
            'system': {
                'log_level': 'INFO',
                'performance_monitoring': True,
                'stats_interval': 1.0
            },
            'cameras': {
                'performance_mode': {
                    'display_decimation': 1,
                    'save_decimation': 1
                }
            },
            'display': {
                'enabled': True,
                'cameras': 'all'
            },
            'image_saving': {
                'enabled': True,
                'async_saving': True,
                'cameras': 'all'
            },
            'performance': {
                'threading': {
                    'display_workers': 2,
                    'save_workers': 2,
                    'max_display_queue': 2,
                    'max_save_queue': 10
                }
            },
            'streaming': {
                'timeout_ms': 3000,
                'allocation_mode': 'AnnounceFrame'
            },
            'profiles': {
                'test': {
                    'global_settings': {
                        'width': 1424,
                        'height': 1424,
                        'trigger_mode': 'Off',
                        'buffer_count': 8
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
    def mock_camera_manager(self, test_config_manager):
        """Create mock camera manager with test cameras"""
        camera_manager = Mock()
        camera_manager.config_manager = test_config_manager
        
        # Create mock camera infos
        mock_cameras = []
        for i in range(2):
            cam_info = Mock()
            cam_info.camera_id = f"CAM{i:03d}"
            cam_info.display_name = f"TestCamera{i+1}"
            cam_info.is_configured = True
            cam_info.is_streaming = False
            cam_info.trigger_enabled = False
            cam_info.frame_count = 0
            cam_info.fps = 0.0
            cam_info.error_count = 0
            cam_info.dropped_frames = 0
            cam_info.trigger_count = 0
            cam_info.trigger_missed = 0
            cam_info.last_fps_time = 0.0
            
            # Mock camera settings
            cam_info.settings = test_config_manager.get_camera_settings(cam_info.display_name)
            
            # Mock camera object
            cam_info.camera = Mock()
            cam_info.camera.start_streaming = Mock()
            cam_info.camera.stop_streaming = Mock()
            
            mock_cameras.append(cam_info)
        
        camera_manager.get_all_cameras.return_value = mock_cameras
        camera_manager.is_system_ready.return_value = True
        
        return camera_manager
    
    @pytest.fixture
    def streaming_manager(self, test_config_manager, mock_camera_manager):
        """Create StreamingManager instance"""
        return StreamingManager(test_config_manager, mock_camera_manager)
    
    def test_initialization(self, test_config_manager, mock_camera_manager):
        """Test StreamingManager initialization"""
        manager = StreamingManager(test_config_manager, mock_camera_manager)
        
        assert manager.config_manager == test_config_manager
        assert manager.camera_manager == mock_camera_manager
        assert isinstance(manager.frame_processor, FrameProcessor)
        assert not manager.is_streaming
        assert manager.display_worker_threads == 2
        assert manager.save_worker_threads == 2
        assert manager.max_display_queue_size == 2
        assert manager.max_save_queue_size == 10
    
    def test_initialize_streaming(self, streaming_manager):
        """Test streaming system initialization"""
        result = streaming_manager.initialize_streaming()
        
        assert result is True
        assert streaming_manager.display_executor is not None
        assert streaming_manager.save_executor is not None
        assert len(streaming_manager.display_queues) == 2  # Two test cameras
        assert len(streaming_manager.save_queues) == 2
    
    def test_start_streaming_success(self, streaming_manager):
        """Test successful streaming start"""
        result = streaming_manager.start_streaming()
        
        assert result is True
        assert streaming_manager.is_streaming is True
        
        # Check that camera streaming was started
        cameras = streaming_manager.camera_manager.get_all_cameras()
        for cam_info in cameras:
            cam_info.camera.start_streaming.assert_called_once()
        
        # Cleanup
        streaming_manager.stop_streaming()
    
    def test_start_streaming_system_not_ready(self, streaming_manager):
        """Test streaming start when system not ready"""
        streaming_manager.camera_manager.is_system_ready.return_value = False
        
        result = streaming_manager.start_streaming()
        
        assert result is False
        assert streaming_manager.is_streaming is False
    
    def test_stop_streaming(self, streaming_manager):
        """Test streaming stop"""
        # Start streaming first
        streaming_manager.start_streaming()
        assert streaming_manager.is_streaming is True
        
        # Stop streaming
        streaming_manager.stop_streaming()
        
        assert streaming_manager.is_streaming is False
        assert streaming_manager.stop_event.is_set()
        
        # Check that camera streaming was stopped
        cameras = streaming_manager.camera_manager.get_all_cameras()
        for cam_info in cameras:
            cam_info.camera.stop_streaming.assert_called_once()
    
    @patch('streaming_manager.VMBPY_AVAILABLE', True)
    @patch('streaming_manager.vmbpy')
    def test_frame_handler_creation(self, mock_vmbpy, streaming_manager):
        """Test frame handler creation and execution"""
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        
        # Get test camera
        cameras = streaming_manager.camera_manager.get_all_cameras()
        cam_info = cameras[0]
        
        # Initialize streaming to create queues
        streaming_manager.initialize_streaming()
        
        # Create frame handler
        handler = streaming_manager._create_frame_handler(cam_info)
        
        # Create mock frame and execute handler
        mock_frame = MockFrame()
        mock_camera = Mock()
        mock_stream = Mock()
        
        # Mock queue_frame method
        mock_camera.queue_frame = Mock()
        
        # Execute handler
        handler(mock_camera, mock_stream, mock_frame)
        
        # Verify frame was processed
        assert cam_info.frame_count == 1
        mock_camera.queue_frame.assert_called_once_with(mock_frame)
    
    def test_streaming_statistics(self, streaming_manager):
        """Test streaming statistics collection"""
        # Initialize streaming
        streaming_manager.initialize_streaming()
        
        # Get initial statistics
        stats = streaming_manager.get_streaming_statistics()
        
        assert 'is_streaming' in stats
        assert 'elapsed_time' in stats
        assert 'total_frames' in stats
        assert 'avg_fps' in stats
        assert 'threading' in stats
        assert 'cameras' in stats
        
        # Check threading info
        assert stats['threading']['display_workers'] == 2
        assert stats['threading']['save_workers'] == 2
    
    def test_configuration_update(self, streaming_manager):
        """Test configuration update"""
        # Update configuration
        streaming_manager.config_manager.update_global_setting('buffer_count', 16)
        streaming_manager.update_configuration()
        
        # Configuration should be updated
        # This test mainly ensures no exceptions are thrown
    
    def test_camera_selection_helpers(self, streaming_manager):
        """Test camera selection helper methods"""
        # Test display camera selection
        assert streaming_manager._is_camera_enabled_for_display(0) is True
        assert streaming_manager._is_camera_enabled_for_display(1) is True
        
        # Test save camera selection
        assert streaming_manager._is_camera_enabled_for_saving(0) is True
        assert streaming_manager._is_camera_enabled_for_saving(1) is True
        
        # Test image saving enabled
        assert streaming_manager._is_image_saving_enabled() is True
    
    def test_queue_management(self, streaming_manager):
        """Test queue management and overflow handling"""
        streaming_manager.initialize_streaming()
        
        cameras = streaming_manager.camera_manager.get_all_cameras()
        cam_info = cameras[0]
        
        # Test queue sizes
        display_queue = streaming_manager.display_queues[cam_info.camera_id]
        save_queue = streaming_manager.save_queues[cam_info.camera_id]
        
        assert display_queue.maxsize == 2
        assert save_queue.maxsize == 10
        
        # Test queue clearing
        # Add some items to queues
        test_data = {'test': 'data'}
        try:
            display_queue.put_nowait(test_data)
            save_queue.put_nowait(test_data)
        except queue.Full:
            pass
        
        # Clear queues
        streaming_manager._clear_all_queues()
        
        # Queues should be empty
        assert display_queue.empty()
        assert save_queue.empty()


class TestIntegration:
    """Integration tests for Phase 3 modules"""
    
    @pytest.fixture
    def full_system(self):
        """Create full system with all components"""
        config_data = {
            'active_profile': 'integration_test',
            'system': {
                'log_level': 'INFO',
                'performance_monitoring': True,
                'stats_interval': 0.5
            },
            'cameras': {
                'individual_profiles': {
                    'TestCamera1': 'high_speed'
                },
                'performance_mode': {
                    'display_decimation': 1,
                    'save_decimation': 2
                }
            },
            'display': {
                'enabled': True,
                'cameras': [0, 1]  # First two cameras
            },
            'image_saving': {
                'enabled': True,
                'cameras': [1]  # Only second camera
            },
            'performance': {
                'threading': {
                    'display_workers': 2,
                    'save_workers': 2,
                    'max_display_queue': 3,
                    'max_save_queue': 15
                }
            },
            'profiles': {
                'integration_test': {
                    'global_settings': {
                        'width': 1424,
                        'height': 1424,
                        'trigger_mode': 'Off',
                        'buffer_count': 8
                    }
                },
                'high_speed': {
                    'global_settings': {
                        'width': 1024,
                        'height': 1024,
                        'frame_rate': 60.0
                    }
                }
            }
        }
        
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name
        
        # Create components
        config_manager = ConfigurationManager(temp_path)
        config_manager.load_config()
        
        # Mock camera manager
        camera_manager = Mock()
        camera_manager.config_manager = config_manager
        
        # Create test cameras with different configurations
        cameras = []
        for i in range(3):
            cam_info = Mock()
            cam_info.camera_id = f"CAM{i:03d}"
            cam_info.display_name = f"TestCamera{i+1}"
            cam_info.is_configured = True
            cam_info.is_streaming = False
            cam_info.trigger_enabled = False
            cam_info.frame_count = 0
            cam_info.fps = 0.0
            cam_info.error_count = 0
            cam_info.dropped_frames = 0
            cam_info.trigger_count = 0
            cam_info.trigger_missed = 0
            cam_info.last_fps_time = 0.0
            
            # Get camera-specific settings
            cam_info.settings = config_manager.get_camera_settings(cam_info.display_name)
            
            cam_info.camera = Mock()
            cam_info.camera.start_streaming = Mock()
            cam_info.camera.stop_streaming = Mock()
            
            cameras.append(cam_info)
        
        camera_manager.get_all_cameras.return_value = cameras
        camera_manager.is_system_ready.return_value = True
        
        # Create streaming manager
        streaming_manager = StreamingManager(config_manager, camera_manager)
        
        yield {
            'config_manager': config_manager,
            'camera_manager': camera_manager,
            'streaming_manager': streaming_manager,
            'temp_path': temp_path
        }
        
        # Cleanup
        if streaming_manager.is_streaming:
            streaming_manager.stop_streaming()
        Path(temp_path).unlink()
    
    def test_full_system_initialization(self, full_system):
        """Test full system initialization"""
        config_manager = full_system['config_manager']
        camera_manager = full_system['camera_manager']
        streaming_manager = full_system['streaming_manager']
        
        # Verify configuration
        assert config_manager.get_active_profile() == 'integration_test'
        
        # Verify camera configurations
        cameras = camera_manager.get_all_cameras()
        assert len(cameras) == 3
        
        # First camera should use high_speed profile
        cam1_settings = cameras[0].settings
        assert cam1_settings.profile_used == 'high_speed'
        assert cam1_settings.width == 1024  # From high_speed profile
        
        # Verify streaming manager configuration
        assert streaming_manager.display_worker_threads == 2
        assert streaming_manager.save_worker_threads == 2
    
    def test_selective_camera_processing(self, full_system):
        """Test that only selected cameras are processed for display/save"""
        streaming_manager = full_system['streaming_manager']
        
        # Initialize streaming
        streaming_manager.initialize_streaming()
        
        # Test camera selection
        assert streaming_manager._is_camera_enabled_for_display(0) is True   # Camera 1
        assert streaming_manager._is_camera_enabled_for_display(1) is True   # Camera 2
        assert streaming_manager._is_camera_enabled_for_display(2) is False  # Camera 3
        
        assert streaming_manager._is_camera_enabled_for_saving(0) is False  # Camera 1
        assert streaming_manager._is_camera_enabled_for_saving(1) is True   # Camera 2
        assert streaming_manager._is_camera_enabled_for_saving(2) is False  # Camera 3
    
    def test_performance_monitoring_integration(self, full_system):
        """Test performance monitoring with real statistics"""
        streaming_manager = full_system['streaming_manager']
        
        # Start streaming
        result = streaming_manager.start_streaming()
        assert result is True
        
        # Simulate some frame processing
        cameras = streaming_manager.camera_manager.get_all_cameras()
        for cam_info in cameras:
            cam_info.frame_count = 100
            cam_info.fps = 30.0
            cam_info.error_count = 2
        
        # Get statistics
        stats = streaming_manager.get_streaming_statistics()
        
        assert stats['is_streaming'] is True
        assert stats['total_frames'] == 300  # 100 frames per camera
        assert stats['total_errors'] == 6    # 2 errors per camera
        assert stats['avg_fps'] > 0
        
        # Check per-camera statistics
        assert len(stats['cameras']) == 3
        for cam_stat in stats['cameras']:
            assert cam_stat['frame_count'] == 100
            assert cam_stat['fps'] == 30.0
            assert cam_stat['error_count'] == 2
        
        # Stop streaming
        streaming_manager.stop_streaming()
    
    @patch('streaming_manager.VMBPY_AVAILABLE', True)
    @patch('streaming_manager.vmbpy')
    def test_frame_processing_pipeline(self, mock_vmbpy, full_system):
        """Test complete frame processing pipeline"""
        mock_vmbpy.FrameStatus.Complete = MockFrameStatus.Complete
        
        streaming_manager = full_system['streaming_manager']
        
        # Start streaming
        streaming_manager.start_streaming()
        
        # Get test camera and create frame handler
        cameras = streaming_manager.camera_manager.get_all_cameras()
        cam_info = cameras[0]
        
        handler = streaming_manager._create_frame_handler(cam_info)
        
        # Create mock frame and process it
        mock_frame = MockFrame(pixel_format='BayerRG8')
        mock_camera = Mock()
        mock_camera.queue_frame = Mock()
        mock_stream = Mock()
        
        # Execute frame handler
        handler(mock_camera, mock_stream, mock_frame)
        
        # Verify frame was processed
        assert cam_info.frame_count == 1
        
        # Check that frame was added to appropriate queues
        display_queue = streaming_manager.display_queues[cam_info.camera_id]
        save_queue = streaming_manager.save_queues[cam_info.camera_id]
        
        # Display queue should have frame (camera 0 is enabled for display)
        assert not display_queue.empty()
        
        # Save queue should be empty (camera 0 not enabled for save)
        assert save_queue.empty()
        
        # Stop streaming
        streaming_manager.stop_streaming()
    
    def test_configuration_runtime_update(self, full_system):
        """Test runtime configuration updates affect streaming"""
        config_manager = full_system['config_manager']
        streaming_manager = full_system['streaming_manager']
        
        # Start streaming
        streaming_manager.start_streaming()
        
        # Get initial decimation
        initial_decimation = streaming_manager._get_display_decimation()
        assert initial_decimation == 1
        
        # Update configuration
        config_manager.config['cameras']['performance_mode']['display_decimation'] = 3
        streaming_manager.update_configuration()
        
        # Verify update
        updated_decimation = streaming_manager._get_display_decimation()
        assert updated_decimation == 3
        
        # Stop streaming
        streaming_manager.stop_streaming()


if __name__ == "__main__":
    # Run tests with pytest
    pytest.main([__file__, "-v", "--tb=short"])