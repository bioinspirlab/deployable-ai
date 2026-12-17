"""
Comprehensive tests for ImageSaver module.
"""

import pytest
import tempfile
import yaml
import time
import os
import shutil
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch, call
import numpy as np

# Add parent directory to path to import modules under test
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import ProcessedFrame, ProcessingTarget
from image_saver import ImageSaver, SaveFormat, SaveJob


@pytest.fixture
def temp_save_directory():
    """Create temporary directory for save testing"""
    temp_dir = tempfile.mkdtemp(prefix="image_saver_test_")
    yield Path(temp_dir)
    # Cleanup
    if Path(temp_dir).exists():
        shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def test_config_manager(temp_save_directory):
    """Create test configuration manager"""
    config_data = {
        'active_profile': 'test',
        'system': {'log_level': 'WARNING'},
        'cameras': {'performance_mode': {'save_decimation': 1}},
        'image_saving': {
            'enabled': True,
            'cameras': 'all',
            'save_raw_images': True,
            'save_debayered': True,
            'base_directory': str(temp_save_directory),
            'save_format': 'png',
            'save_interval': 1,
            'async_saving': True,
            'subfolder_names': ['left', 'center', 'right'],
            'timestamp_format': '%Y%m%d_%H%M%S_%f',
            'include_frame_number': True,
            'include_camera_id': True,
            'include_timestamp': True
        },
        'performance': {
            'threading': {
                'save_workers': 2,
                'max_save_queue': 10
            }
        },
        'profiles': {
            'test': {
                'global_settings': {
                    'trigger_mode': 'Off',
                    'buffer_count': 4
                }
            }
        }
    }
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
        yaml.dump(config_data, f)
        temp_path = f.name
    
    config_mgr = ConfigurationManager(temp_path)
    assert config_mgr.load_config()
    yield config_mgr
    
    if Path(temp_path).exists():
        Path(temp_path).unlink(missing_ok=True)


@pytest.fixture
def mock_camera_manager(test_config_manager):
    """Create mock camera manager"""
    camera_manager = MagicMock(spec=CameraManager)
    camera_manager.config_manager = test_config_manager
    
    # Create mock cameras
    mock_cameras = []
    for i in range(3):
        cam_info = MagicMock(spec=CameraInfo)
        cam_info.camera_id = f"CAM{i:03d}"
        cam_info.display_name = f"TestCamera{i+1}"
        cam_info.trigger_enabled = (i == 0)  # First camera has trigger enabled
        mock_cameras.append(cam_info)
    
    camera_manager.get_all_cameras.return_value = mock_cameras
    camera_manager.get_camera_count.return_value = len(mock_cameras)
    
    return camera_manager


@pytest.fixture
def image_saver(test_config_manager, mock_camera_manager):
    """Create ImageSaver instance for testing"""
    return ImageSaver(test_config_manager, mock_camera_manager)


@pytest.fixture
def sample_processed_frame(mock_camera_manager):
    """Create sample ProcessedFrame for testing"""
    cam_info = mock_camera_manager.get_all_cameras()[0]
    
    # Create sample image data
    raw_data = np.random.randint(0, 255, (100, 100), dtype=np.uint8)
    processed_data = np.random.randint(0, 255, (100, 100, 3), dtype=np.uint8)
    
    frame = ProcessedFrame(
        camera_info=cam_info,
        camera_index=0,
        frame_id=42,
        timestamp=time.time(),
        raw_data=raw_data,
        processed_image=processed_data,
        pixel_format="BayerRG8",
        width=100,
        height=100,
        processing_target=ProcessingTarget.SAVE,
        processing_time=0.001
    )
    
    return frame


class TestImageSaverInitialization:
    def test_initialization(self, image_saver, test_config_manager, mock_camera_manager, temp_save_directory):
        """Test ImageSaver initialization"""
        saver = image_saver
        
        assert saver.config_manager == test_config_manager
        assert saver.camera_manager == mock_camera_manager
        assert saver.base_directory == temp_save_directory
        assert saver.save_format == SaveFormat.PNG
        assert saver.save_raw_images is True
        assert saver.save_debayered is True
        assert not saver.is_active
        assert saver.save_worker_threads == 2
    
    def test_camera_directories_setup(self, image_saver, temp_save_directory):
        """Test camera directory setup"""
        saver = image_saver
        
        # Check that camera directories were created
        assert len(saver.camera_directories) == 3
        
        expected_dirs = ['left', 'center', 'right']
        for i, expected_name in enumerate(expected_dirs):
            expected_path = temp_save_directory / expected_name
            assert saver.camera_directories[i] == expected_path
            assert expected_path.exists()
            assert expected_path.is_dir()
    
    def test_configuration_update(self, image_saver):
        """Test configuration update"""
        saver = image_saver
        
        # Change configuration
        saver.config_manager.config['image_saving']['save_format'] = 'tiff'
        saver.config_manager.config['image_saving']['save_raw_images'] = False
        
        # Update configuration
        saver.update_configuration()
        
        assert saver.save_format == SaveFormat.TIFF
        assert saver.save_raw_images is False


class TestImageSaverSaveSystem:
    def test_initialize_save_system(self, image_saver):
        """Test save system initialization"""
        saver = image_saver
        
        assert saver.initialize_save_system()
        assert saver.is_active
        assert saver.save_executor is not None
        assert saver.save_executor._max_workers == 2
        
        # Cleanup
        saver.cleanup_save_system()
    
    def test_cleanup_save_system(self, image_saver):
        """Test save system cleanup"""
        saver = image_saver
        
        # Initialize first
        saver.initialize_save_system()
        assert saver.is_active
        
        # Cleanup
        saver.cleanup_save_system()
        assert not saver.is_active
        assert saver.save_executor is None
    
    def test_context_manager(self, image_saver):
        """Test context manager functionality"""
        saver = image_saver
        
        with saver as s:
            assert s.is_active
            assert s.save_executor is not None
        
        assert not saver.is_active


class TestFilenameGeneration:
    def test_filename_generation_trigger_frame(self, image_saver, sample_processed_frame):
        """Test filename generation for trigger frames"""
        saver = image_saver
        
        # Set camera as trigger enabled
        sample_processed_frame.camera_info.trigger_enabled = True
        
        with patch('time.strftime', return_value='20240101_120000_123000'):
            filename = saver._generate_filename(sample_processed_frame)
        
        # Should contain camera name, 'trig', frame number, and timestamp
        assert 'TestCamera1' in filename
        assert 'trig' in filename
        assert '000042' in filename  # Frame ID 42, zero-padded
        assert '20240101_120000_123' in filename  # Should be trimmed to 3 digits
    
    def test_filename_generation_normal_frame(self, image_saver, sample_processed_frame):
        """Test filename generation for normal frames"""
        saver = image_saver
        
        # Set camera as not trigger enabled
        sample_processed_frame.camera_info.trigger_enabled = False
        
        with patch('time.strftime', return_value='20240101_120000_123000'):
            filename = saver._generate_filename(sample_processed_frame)
        
        # Should contain camera name, 'frame', frame number, and timestamp
        assert 'TestCamera1' in filename
        assert 'frame' in filename
        assert '000042' in filename
        assert '20240101_120000_123' in filename  # Should be trimmed to 3 digits
    
    def test_filename_generation_options(self, image_saver, sample_processed_frame):
        """Test filename generation with different options"""
        saver = image_saver
        
        # Set camera as NOT trigger enabled for this test
        sample_processed_frame.camera_info.trigger_enabled = False
        
        # Disable timestamp and camera ID
        saver.include_timestamp = False
        saver.include_camera_id = False
        
        filename = saver._generate_filename(sample_processed_frame)
        
        # Should only contain 'frame' and frame number
        assert 'frame' in filename
        assert '000042' in filename
        assert 'TestCamera1' not in filename


class TestSaveJobCreation:
    def test_create_save_job(self, image_saver, sample_processed_frame):
        """Test save job creation"""
        saver = image_saver
        
        save_job = saver._create_save_job(sample_processed_frame)
        
        assert save_job is not None
        assert save_job.camera_info == sample_processed_frame.camera_info
        assert save_job.camera_index == 0
        assert save_job.frame_id == 42
        assert save_job.pixel_format == "BayerRG8"
        assert save_job.is_trigger_frame  # First camera has trigger enabled
        assert save_job.save_directory == saver.camera_directories[0]
        assert save_job.base_filename is not None
        assert np.array_equal(save_job.raw_data, sample_processed_frame.raw_data)
    
    def test_create_save_job_invalid_camera(self, image_saver, sample_processed_frame):
        """Test save job creation with invalid camera index"""
        saver = image_saver
        
        # Set invalid camera index
        sample_processed_frame.camera_index = 999
        
        save_job = saver._create_save_job(sample_processed_frame)
        
        assert save_job is None


class TestImageWriting:
    def test_write_image_file(self, image_saver, temp_save_directory):
        """Test image file writing"""
        saver = image_saver
        
        # Create test image
        test_image = np.random.randint(0, 255, (50, 50, 3), dtype=np.uint8)
        test_path = temp_save_directory / "test_image.png"
        
        # Mock cv2.imwrite and pathlib.Path.exists method
        with patch('cv2.imwrite', return_value=True), \
             patch('pathlib.Path.exists', return_value=True):
            success = saver._write_image_file(test_path, test_image)
        
        assert success
    
    def test_write_image_file_failure(self, image_saver, temp_save_directory):
        """Test image file writing failure"""
        saver = image_saver
        
        test_image = np.random.randint(0, 255, (50, 50, 3), dtype=np.uint8)
        test_path = temp_save_directory / "test_image.png"
        
        with patch('cv2.imwrite', return_value=False):
            success = saver._write_image_file(test_path, test_image)
        
        assert not success
    
    def test_debayer_image(self, image_saver):
        """Test Bayer image debayering"""
        saver = image_saver
        
        # Create test Bayer image
        bayer_data = np.random.randint(0, 255, (50, 50), dtype=np.uint8)
        
        with patch('cv2.cvtColor') as mock_cvtColor:
            mock_cvtColor.return_value = np.random.randint(0, 255, (50, 50, 3), dtype=np.uint8)
            
            # Test different Bayer patterns
            result = saver._debayer_image(bayer_data, "BayerRG8")
            assert result is not None
            assert mock_cvtColor.call_count == 1
            
            # Test other patterns (reset and test individually)
            mock_cvtColor.reset_mock()
            saver._debayer_image(bayer_data, "BayerGB8")
            assert mock_cvtColor.call_count == 1
            
            mock_cvtColor.reset_mock()
            saver._debayer_image(bayer_data, "BayerGR8")
            assert mock_cvtColor.call_count == 1
            
            mock_cvtColor.reset_mock()
            saver._debayer_image(bayer_data, "BayerBG8")
            assert mock_cvtColor.call_count == 1
            
            mock_cvtColor.reset_mock()
            saver._debayer_image(bayer_data, "BayerUnknown8")  # Should default to RG
            assert mock_cvtColor.call_count == 1


class TestAsyncSaving:
    def test_save_image_async_bayer(self, image_saver, temp_save_directory):
        """Test async saving of Bayer images"""
        saver = image_saver
        
        # Create test save job for Bayer image
        cam_info = saver.camera_manager.get_all_cameras()[0]
        raw_data = np.random.randint(0, 255, (50, 50), dtype=np.uint8)
        processed_data = np.random.randint(0, 255, (50, 50, 3), dtype=np.uint8)
        
        save_job = SaveJob(
            camera_info=cam_info,
            camera_index=0,
            frame_id=1,
            timestamp=time.time(),
            pixel_format="BayerRG8",
            raw_data=raw_data,
            processed_data=processed_data,
            save_directory=temp_save_directory,
            base_filename="test_frame_001",
            is_trigger_frame=False
        )
        
        with patch.object(saver, '_write_image_file', return_value=True) as mock_write:
            saver._save_image_async(save_job)
        
        # Should write both raw and debayered files
        assert mock_write.call_count == 2
        
        # Check that raw and debayered files were attempted
        call_args = [call[0][0].name for call in mock_write.call_args_list]
        assert any('raw_bayer' in name for name in call_args)
        assert any('debayered' in name for name in call_args)
    
    def test_save_image_async_non_bayer(self, image_saver, temp_save_directory):
        """Test async saving of non-Bayer images"""
        saver = image_saver
        
        # Create test save job for non-Bayer image
        cam_info = saver.camera_manager.get_all_cameras()[0]
        processed_data = np.random.randint(0, 255, (50, 50, 3), dtype=np.uint8)
        
        save_job = SaveJob(
            camera_info=cam_info,
            camera_index=0,
            frame_id=1,
            timestamp=time.time(),
            pixel_format="Mono8",
            raw_data=None,
            processed_data=processed_data,
            save_directory=temp_save_directory,
            base_filename="test_frame_001",
            is_trigger_frame=False
        )
        
        with patch.object(saver, '_write_image_file', return_value=True) as mock_write:
            saver._save_image_async(save_job)
        
        # Should write only one file
        assert mock_write.call_count == 1
    
    def test_process_save_frame(self, image_saver, sample_processed_frame):
        """Test processing save frame"""
        saver = image_saver
        
        # Initialize save system
        saver.initialize_save_system()
        
        with patch.object(saver.save_executor, 'submit') as mock_submit:
            result = saver.process_save_frame(sample_processed_frame)
        
        assert result is True
        mock_submit.assert_called_once()
        
        # Cleanup
        saver.cleanup_save_system()
    
    def test_process_save_frame_error(self, image_saver, sample_processed_frame):
        """Test processing save frame with error"""
        saver = image_saver
        
        # Set error message
        sample_processed_frame.error_message = "Test error"
        
        saver.initialize_save_system()
        result = saver.process_save_frame(sample_processed_frame)
        
        assert result is False
        saver.cleanup_save_system()
    
    def test_process_save_frame_decimation(self, image_saver, sample_processed_frame):
        """Test save decimation"""
        saver = image_saver
        saver.save_interval = 2  # Save every 2nd frame
        
        saver.initialize_save_system()
        
        # Frame 42 should not be saved (42 % 2 != 0)
        sample_processed_frame.frame_id = 41
        result1 = saver.process_save_frame(sample_processed_frame)
        assert result1 is False
        
        # Frame 42 should be saved (42 % 2 == 0)
        sample_processed_frame.frame_id = 42
        with patch.object(saver.save_executor, 'submit'):
            result2 = saver.process_save_frame(sample_processed_frame)
        assert result2 is True
        
        saver.cleanup_save_system()


class TestCameraSelection:
    def test_parse_camera_selection(self, image_saver):
        """Test camera selection parsing"""
        saver = image_saver
        
        # Test 'all' selection
        assert saver._parse_camera_selection('all') == [0, 1, 2]
        
        # Test 'none' selection
        assert saver._parse_camera_selection('none') == []
        assert saver._parse_camera_selection(None) == []
        
        # Test integer selection
        assert saver._parse_camera_selection(1) == [1]
        assert saver._parse_camera_selection(5) == []  # Out of range
        
        # Test list selection
        assert saver._parse_camera_selection([0, 2]) == [0, 2]
        
        # Test string selection (camera name)
        assert saver._parse_camera_selection('TestCamera1') == [0]
        assert saver._parse_camera_selection('NonexistentCamera') == []
    
    def test_is_camera_enabled_for_saving(self, image_saver):
        """Test camera enabled for saving check"""
        saver = image_saver
        
        # All cameras enabled by default
        assert saver._is_camera_enabled_for_saving(0)
        assert saver._is_camera_enabled_for_saving(1)
        assert saver._is_camera_enabled_for_saving(2)
        
        # Change to only camera 1
        saver.save_config['cameras'] = 1
        assert not saver._is_camera_enabled_for_saving(0)
        assert saver._is_camera_enabled_for_saving(1)
        assert not saver._is_camera_enabled_for_saving(2)
    
    def test_set_save_cameras(self, image_saver):
        """Test setting save cameras"""
        saver = image_saver
        
        result = saver.set_save_cameras([0, 2])
        assert result is True
        assert saver.save_config['cameras'] == [0, 2]
        assert saver.config_manager.config['image_saving']['cameras'] == [0, 2]


class TestSaveControl:
    def test_enable_disable_saving(self, image_saver):
        """Test enabling and disabling saving"""
        saver = image_saver
        
        # Test enable
        result = saver.enable_saving()
        assert result is True
        assert saver.is_saving_enabled()
        
        # Test disable
        result = saver.disable_saving()
        assert result is True
        assert not saver.is_saving_enabled()
    
    def test_is_saving_enabled(self, image_saver):
        """Test checking if saving is enabled"""
        saver = image_saver
        
        # Should be enabled by default in test config
        assert saver.is_saving_enabled()
        
        # Disable and check
        saver.save_config['enabled'] = False
        assert not saver.is_saving_enabled()


class TestStatistics:
    def test_get_save_statistics(self, image_saver):
        """Test getting save statistics"""
        saver = image_saver
        
        stats = saver.get_save_statistics()
        
        assert 'is_active' in stats
        assert 'elapsed_time' in stats
        assert 'total_saves' in stats
        assert 'successful_saves' in stats
        assert 'failed_saves' in stats
        assert 'success_rate' in stats
        assert 'raw_saves' in stats
        assert 'processed_saves' in stats
        assert 'avg_save_time_ms' in stats
        assert 'saves_per_second' in stats
        assert 'save_worker_threads' in stats
        assert 'base_directory' in stats
        assert 'save_format' in stats
        assert 'camera_directories' in stats
        
        assert stats['save_worker_threads'] == 2
        assert stats['save_format'] == 'png'
        assert stats['is_active'] is False
    
    def test_update_avg_save_time(self, image_saver):
        """Test updating average save time"""
        saver = image_saver
        
        # First update
        saver._update_avg_save_time(0.1)
        assert saver.stats['avg_save_time'] == 0.1
        
        # Second update (should use exponential moving average)
        saver._update_avg_save_time(0.2)
        expected = 0.1 * 0.9 + 0.2 * 0.1  # alpha = 0.1
        assert abs(saver.stats['avg_save_time'] - expected) < 1e-10


class TestErrorHandling:
    def test_invalid_save_directory(self, test_config_manager, mock_camera_manager):
        """Test handling invalid save directory"""
        # Set invalid directory
        test_config_manager.config['image_saving']['base_directory'] = '/invalid/path/that/does/not/exist'
        
        # Should not raise exception, should use fallback
        saver = ImageSaver(test_config_manager, mock_camera_manager)
        assert saver.camera_directories  # Should have fallback directories
    
    def test_save_job_creation_error(self, image_saver, sample_processed_frame):
        """Test save job creation with missing data"""
        saver = image_saver
        
        # Remove raw data
        sample_processed_frame.raw_data = None
        sample_processed_frame.processed_image = None
        
        save_job = saver._create_save_job(sample_processed_frame)
        
        # Should still create save job, but with None data
        assert save_job is not None
        assert save_job.raw_data is None
    
    def test_debayer_error_handling(self, image_saver):
        """Test debayering error handling"""
        saver = image_saver
        
        with patch('cv2.cvtColor', side_effect=Exception("OpenCV error")):
            result = saver._debayer_image(np.ones((10, 10)), "BayerRG8")
            assert result is None


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=long", "-s"])