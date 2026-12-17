"""
Unit tests for GStreamerVideoStreamer module - FIXED

Tests the GStreamer video streaming functionality including:
- Pipeline creation and management
- RTSP server initialization
- Frame processing
- Configuration handling
- Error handling
"""

import unittest
from unittest.mock import Mock, MagicMock, patch, call
import numpy as np
import time
import queue
from pathlib import Path
import tempfile
import shutil

# Mock GStreamer imports before importing the module
import sys
sys.modules['gi'] = MagicMock()
sys.modules['gi.repository'] = MagicMock()
sys.modules['gi.repository.Gst'] = MagicMock()
sys.modules['gi.repository.GstRtspServer'] = MagicMock()
sys.modules['gi.repository.GLib'] = MagicMock()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Now import the module under test
from gstreamer import (
    GStreamerVideoStreamer, VideoCodec, HardwarePreset,
    GStreamerPipelineConfig, ProcessedFrame, ProcessingTarget
)


class TestGStreamerVideoStreamer(unittest.TestCase):
    """Test cases for GStreamerVideoStreamer"""
    
    def setUp(self):
        """Set up test fixtures"""
        # Create mock config manager
        self.mock_config_manager = Mock()
        self.mock_config_manager.get_system_config.return_value = {
            'log_level': 'INFO'
        }
        self.mock_config_manager.config = {
            'video_streaming': {
                'enabled': True,
                'codec': 'h264',
                'hardware_preset': 'hp',
                'bitrate': 8000000,
                'gop_size': 30,
                'record_to_file': True,
                'file_format': 'mp4',
                'file_location': './test_recordings',
                'segment_duration': 0,
                'rtsp_enabled': True,
                'rtsp_port_base': 8554,
                'rtsp_path_prefix': '/camera',
                'show_overlay': True,
                'overlay_rtsp_only': True,
                'use_nvmm': True,
                'num_buffers': 10,
                'cameras': 'all'
            }
        }
        
        # Create mock camera manager
        self.mock_camera_manager = Mock()
        
        # Create mock camera info objects
        self.mock_cameras = []
        for i in range(3):
            cam_info = Mock()
            cam_info.camera_id = f"cam_{i}"
            cam_info.display_name = f"Camera_{i}"
            cam_info.settings = Mock()
            cam_info.settings.width = 1920
            cam_info.settings.height = 1080
            cam_info.settings.frame_rate = 30.0
            self.mock_cameras.append(cam_info)
        
        self.mock_camera_manager.get_all_cameras.return_value = self.mock_cameras
        self.mock_camera_manager.get_camera_count.return_value = len(self.mock_cameras)

        # Prevent deployment-config branch from executing in constructor
        self.mock_config_manager.has_deployment_config.return_value = False

        # Create test instance
        self.streamer = GStreamerVideoStreamer(
            self.mock_config_manager,
            self.mock_camera_manager
        )
        
        # Create temporary directory for test recordings
        self.test_dir = tempfile.mkdtemp()
        
    def tearDown(self):
        """Clean up after tests"""
        # Clean up temporary directory
        if hasattr(self, 'test_dir'):
            shutil.rmtree(self.test_dir, ignore_errors=True)
    
    def test_initialization(self):
        """Test GStreamerVideoStreamer initialization"""
        self.assertIsNotNone(self.streamer)
        self.assertEqual(self.streamer.is_active, False)
        self.assertEqual(self.streamer.is_streaming, False)
        self.assertIsNotNone(self.streamer.video_config)
        self.assertEqual(len(self.streamer.frame_queues), 0)
    
    def test_load_video_config(self):
        """Test video configuration loading"""
        config = self.streamer._load_video_config()
        
        self.assertEqual(config['enabled'], True)
        self.assertEqual(config['codec'], 'h264')
        self.assertEqual(config['bitrate'], 8000000)
        self.assertEqual(config['rtsp_port_base'], 8554)
        self.assertEqual(config['show_overlay'], True)
        self.assertEqual(config['use_nvmm'], True)
    
    @patch('gstreamer.Path.mkdir')
    @patch('gstreamer.GLib.MainLoop')
    def test_initialize_video_system(self, mock_mainloop, mock_mkdir):
        """Test video system initialization"""
        # Mock RTSP server initialization
        with patch.object(self.streamer, '_initialize_rtsp_server', return_value=True):
            result = self.streamer.initialize_video_system()
            
            self.assertTrue(result)
            self.assertTrue(self.streamer.is_active)
            self.assertEqual(len(self.streamer.frame_queues), 3)  # 3 cameras
            self.assertEqual(len(self.streamer.camera_stats), 3)
            
            # Verify frame queues created for each camera
            for cam in self.mock_cameras:
                self.assertIn(cam.camera_id, self.streamer.frame_queues)
                self.assertIn(cam.camera_id, self.streamer.camera_stats)
    
    def test_parse_camera_selection(self):
        """Test camera selection parsing"""
        # Test "all"
        result = self.streamer._parse_camera_selection("all")
        self.assertEqual(result, [0, 1, 2])
        
        # Test "none"
        result = self.streamer._parse_camera_selection("none")
        self.assertEqual(result, [])
        
        # Test single index
        result = self.streamer._parse_camera_selection(1)
        self.assertEqual(result, [1])
        
        # Test list
        result = self.streamer._parse_camera_selection([0, 2])
        self.assertEqual(result, [0, 2])
        
        # Test camera name
        result = self.streamer._parse_camera_selection("Camera_1")
        self.assertEqual(result, [1])
        
        # Test invalid
        result = self.streamer._parse_camera_selection(99)
        self.assertEqual(result, [])
    
    def test_create_pipeline_config(self):
        """Test pipeline configuration creation"""
        cam_info = self.mock_cameras[0]
        config = self.streamer._create_pipeline_config(cam_info, 0)
        
        self.assertEqual(config.camera_info, cam_info)
        self.assertEqual(config.camera_index, 0)
        self.assertEqual(config.codec, VideoCodec.H264)
        self.assertEqual(config.preset, HardwarePreset.HP)
        self.assertEqual(config.bitrate, 8000000)
        self.assertEqual(config.width, 1920)
        self.assertEqual(config.height, 1080)
        self.assertEqual(config.fps, 30)
        self.assertEqual(config.rtsp_port, 8554)
        self.assertEqual(config.rtsp_path, "/camera0")
        self.assertTrue(config.show_overlay)
        self.assertTrue(config.use_nvmm)
        self.assertEqual(config.overlay_text, "Camera_0 | 1920x1080")
    
    def test_build_pipeline_string(self):
        """Test GStreamer pipeline string generation"""
        cam_info = self.mock_cameras[0]
        config = self.streamer._create_pipeline_config(cam_info, 0)
        
        # Update file location to test directory
        config.file_location = Path(self.test_dir)
        
        pipeline_str = self.streamer._build_pipeline_string(config)
        
        # Verify pipeline contains key elements
        self.assertIn("appsrc name=src", pipeline_str)
        self.assertIn(f"width={config.width}", pipeline_str)
        self.assertIn(f"height={config.height}", pipeline_str)
        self.assertIn(f"framerate={config.fps}/1", pipeline_str)
        self.assertIn("nvvidconv", pipeline_str)
        self.assertIn("nvv4l2h264enc", pipeline_str)
        self.assertIn(f"bitrate={config.bitrate}", pipeline_str)
        self.assertIn("tee name=t", pipeline_str)
        
        # Verify file recording branch
        self.assertIn("mp4mux", pipeline_str)
        self.assertIn("filesink", pipeline_str)
        
        # Verify RTSP branch with overlay
        self.assertIn("nvv4l2decoder", pipeline_str)
        self.assertIn("textoverlay", pipeline_str)
        self.assertIn("rtph264pay", pipeline_str)
        self.assertIn("udpsink", pipeline_str)
    
    def test_build_pipeline_string_h265(self):
        """Test pipeline string for H.265 codec"""
        cam_info = self.mock_cameras[0]
        config = self.streamer._create_pipeline_config(cam_info, 0)
        config.codec = VideoCodec.H265
        config.file_location = Path(self.test_dir)
        
        pipeline_str = self.streamer._build_pipeline_string(config)
        
        # Verify H.265 specific elements
        self.assertIn("nvv4l2h265enc", pipeline_str)
        self.assertIn("h265parse", pipeline_str)
        self.assertIn("rtph265pay", pipeline_str)
    
    def test_build_pipeline_string_no_overlay(self):
        """Test pipeline string without overlay"""
        cam_info = self.mock_cameras[0]
        config = self.streamer._create_pipeline_config(cam_info, 0)
        config.show_overlay = False
        config.file_location = Path(self.test_dir)
        
        pipeline_str = self.streamer._build_pipeline_string(config)
        
        # Should not have decoder and overlay in RTSP branch
        self.assertNotIn("textoverlay", pipeline_str)
        # Should still have RTP payloader
        self.assertIn("rtph264pay", pipeline_str)
    
    @patch('gstreamer.Gst')
    def test_start_video_streaming(self, mock_gst):
        """Test starting video streaming"""
        # Initialize system first
        self.streamer.is_active = True
        for cam in self.mock_cameras:
            self.streamer.frame_queues[cam.camera_id] = queue.Queue()
        
        # Mock pipeline creation
        with patch.object(self.streamer, '_create_camera_pipeline', return_value=True) as mock_create:
            with patch.object(self.streamer, '_log_rtsp_urls'):
                # Mock RTSP server
                self.streamer.rtsp_server = Mock()
                
                result = self.streamer.start_video_streaming()
                
                self.assertTrue(result)
                self.assertTrue(self.streamer.is_streaming)
                
                # Verify pipeline created for each camera
                self.assertEqual(mock_create.call_count, 3)
    
    def test_process_video_frame(self):
        """Test processing video frames"""
        # Set up streaming state
        self.streamer.is_streaming = True
        for cam in self.mock_cameras:
            self.streamer.frame_queues[cam.camera_id] = queue.Queue(maxsize=5)
            self.streamer.camera_stats[cam.camera_id] = {
                'frames_processed': 0,
                'frames_dropped': 0
            }

        # Create test frame
        test_frame_data = np.random.randint(0, 255, (1080, 1920, 3), dtype=np.uint8)

        processed_frame = Mock(spec=ProcessedFrame)
        processed_frame.error_message = None
        processed_frame.camera_index = 0
        processed_frame.processed_image = test_frame_data
        processed_frame.raw_data = None
        processed_frame.timestamp = time.time()
        
        # Process frame
        result = self.streamer.process_video_frame(processed_frame)
        
        self.assertTrue(result)
        self.assertEqual(self.streamer.frame_queues['cam_0'].qsize(), 1)
        
        # Verify frame data in queue (queue now stores (pixels, timestamp) tuples)
        queued_frame, queued_ts = self.streamer.frame_queues['cam_0'].get_nowait()
        self.assertEqual(queued_frame.shape, test_frame_data.shape)
        self.assertIsInstance(queued_ts, float)
    
    def test_process_video_frame_queue_full(self):
        """Test frame dropping when queue is full"""
        # Set up streaming state
        self.streamer.is_streaming = True
        cam_id = self.mock_cameras[0].camera_id
        self.streamer.frame_queues[cam_id] = queue.Queue(maxsize=1)
        self.streamer.camera_stats[cam_id] = {
            'frames_processed': 0,
            'frames_dropped': 0
        }
        
        # Fill the queue
        self.streamer.frame_queues[cam_id].put(np.zeros((100, 100, 3)))
        
        # Try to process another frame
        test_frame_data = np.random.randint(0, 255, (1080, 1920, 3), dtype=np.uint8)
        processed_frame = Mock(spec=ProcessedFrame)
        processed_frame.error_message = None
        processed_frame.camera_index = 0
        processed_frame.processed_image = test_frame_data
        processed_frame.raw_data = None
        processed_frame.timestamp = time.time()

        result = self.streamer.process_video_frame(processed_frame)
        
        self.assertFalse(result)
        self.assertEqual(self.streamer.camera_stats[cam_id]['frames_dropped'], 1)
        self.assertEqual(self.streamer.stats['total_frames_dropped'], 1)
    
    def test_get_rtsp_urls(self):
        """Test RTSP URL generation"""
        # Set up pipeline configs
        for i, cam in enumerate(self.mock_cameras):
            pipeline_id = f"{cam.display_name}_pipeline"
            config = self.streamer._create_pipeline_config(cam, i)
            self.streamer.pipeline_configs[pipeline_id] = config
        
        urls = self.streamer.get_rtsp_urls()
        
        self.assertEqual(len(urls), 3)
        self.assertIn("rtsp://localhost:8554/camera0", urls)
        self.assertIn("rtsp://localhost:8554/camera1", urls)
        self.assertIn("rtsp://localhost:8554/camera2", urls)
    
    def test_get_video_statistics(self):
        """Test video statistics generation"""
        # Set up some test statistics
        self.streamer.stats['total_frames_processed'] = 1000
        self.streamer.stats['total_frames_dropped'] = 10
        self.streamer.stats['encoding_errors'] = 2
        
        for cam in self.mock_cameras:
            self.streamer.camera_stats[cam.camera_id] = {
                'frames_processed': 300,
                'frames_dropped': 3,
                'current_fps': 29.5,
                'last_fps_time': time.time(),
                'last_fps_count': 0
            }
            self.streamer.frame_queues[cam.camera_id] = queue.Queue()
        
        stats = self.streamer.get_video_statistics()
        
        self.assertEqual(stats['total_frames_processed'], 1000)
        self.assertEqual(stats['total_frames_dropped'], 10)
        self.assertEqual(stats['encoding_errors'], 2)
        self.assertIn('avg_fps', stats)
        self.assertIn('drop_rate', stats)
        self.assertIn('cameras', stats)
        self.assertEqual(len(stats['cameras']), 3)
    
    def test_set_video_cameras(self):
        """Test setting video cameras"""
        result = self.streamer.set_video_cameras([0, 2])
        
        self.assertTrue(result)
        self.assertEqual(self.streamer.video_config['cameras'], [0, 2])
        self.assertEqual(self.mock_config_manager.config['video_streaming']['cameras'], [0, 2])
    
    def test_toggle_video_streaming(self):
        """Test toggling video streaming on/off"""
        # Initially enabled
        self.assertTrue(self.streamer.is_video_streaming_enabled())
        
        # Toggle off
        result = self.streamer.toggle_video_streaming()
        self.assertTrue(result)
        self.assertFalse(self.streamer.is_video_streaming_enabled())
        
        # Toggle on
        result = self.streamer.toggle_video_streaming()
        self.assertTrue(result)
        self.assertTrue(self.streamer.is_video_streaming_enabled())
    
    @patch('gstreamer.Gst')
    def test_cleanup_video_system(self, mock_gst):
        """Test video system cleanup"""
        # Set up active system
        self.streamer.is_active = True
        self.streamer.is_streaming = True
        
        # Add some mock pipelines
        self.streamer.pipelines = {
            'pipeline1': Mock(),
            'pipeline2': Mock()
        }
        
        # Add mock RTSP server
        self.streamer.rtsp_server = Mock()
        self.streamer.rtsp_server.get_mount_points.return_value = Mock()
        
        # Add frame queues
        for cam in self.mock_cameras:
            self.streamer.frame_queues[cam.camera_id] = queue.Queue()
            self.streamer.frame_queues[cam.camera_id].put(np.zeros((100, 100, 3)))
        
        # Clean up
        self.streamer.cleanup_video_system()
        
        self.assertFalse(self.streamer.is_active)
        self.assertFalse(self.streamer.is_streaming)
        self.assertEqual(len(self.streamer.pipelines), 0)
        self.assertIsNone(self.streamer.rtsp_server)
        self.assertEqual(len(self.streamer.frame_queues), 0)


class TestGStreamerPipelineConfig(unittest.TestCase):
    """Test cases for GStreamerPipelineConfig"""
    
    def test_default_values(self):
        """Test default configuration values"""
        cam_info = Mock()
        config = GStreamerPipelineConfig(
            camera_info=cam_info,
            camera_index=0
        )
        
        self.assertEqual(config.codec, VideoCodec.H264)
        self.assertEqual(config.preset, HardwarePreset.HP)
        self.assertEqual(config.bitrate, 8000000)
        self.assertEqual(config.gop_size, 30)
        self.assertTrue(config.record_to_file)
        self.assertTrue(config.rtsp_enabled)
        self.assertTrue(config.show_overlay)
        self.assertTrue(config.use_nvmm)
    
    def test_custom_values(self):
        """Test custom configuration values"""
        cam_info = Mock()
        config = GStreamerPipelineConfig(
            camera_info=cam_info,
            camera_index=1,
            codec=VideoCodec.H265,
            preset=HardwarePreset.HQ,
            bitrate=12000000,
            width=3840,
            height=2160,
            fps=60
        )
        
        self.assertEqual(config.codec, VideoCodec.H265)
        self.assertEqual(config.preset, HardwarePreset.HQ)
        self.assertEqual(config.bitrate, 12000000)
        self.assertEqual(config.width, 3840)
        self.assertEqual(config.height, 2160)
        self.assertEqual(config.fps, 60)


class TestVideoEnums(unittest.TestCase):
    """Test cases for video enums"""
    
    def test_video_codec_enum(self):
        """Test VideoCodec enum values"""
        self.assertEqual(VideoCodec.H264.value, "h264")
        self.assertEqual(VideoCodec.H265.value, "h265")
    
    def test_hardware_preset_enum(self):
        """Test HardwarePreset enum values"""
        self.assertEqual(HardwarePreset.HP.value, "hp")
        self.assertEqual(HardwarePreset.HQ.value, "hq")
        self.assertEqual(HardwarePreset.LL_HP.value, "ll_hp")
        self.assertEqual(HardwarePreset.LL_HQ.value, "ll_hq")


class TestIntegrationScenarios(unittest.TestCase):
    """Integration test scenarios"""
    
    def setUp(self):
        """Set up for integration tests"""
        # Create mock config manager with minimal config
        self.mock_config_manager = Mock()
        self.mock_config_manager.get_system_config.return_value = {'log_level': 'INFO'}
        self.mock_config_manager.config = {
            'video_streaming': {
                'cameras': 'all'  # This is important - enable all cameras for video
            }
        }
        
        # Create mock camera manager with one camera
        self.mock_camera_manager = Mock()
        cam_info = Mock()
        cam_info.camera_id = "test_cam"
        cam_info.display_name = "TestCamera"
        cam_info.settings = Mock(width=1920, height=1080, frame_rate=30.0)
        
        self.mock_camera_manager.get_all_cameras.return_value = [cam_info]
        self.mock_camera_manager.get_camera_count.return_value = 1

        self.mock_config_manager.has_deployment_config.return_value = False

        self.streamer = GStreamerVideoStreamer(
            self.mock_config_manager,
            self.mock_camera_manager
        )
        
        # Add logger for test debugging
        import logging
        self.logger = logging.getLogger('TestIntegrationScenarios')
        self.logger.setLevel(logging.INFO)
    
    @patch('gstreamer.Gst')
    @patch('gstreamer.GLib')
    def test_full_streaming_workflow(self, mock_glib, mock_gst):
        """Test complete streaming workflow - FIXED"""
        # Initialize
        with patch.object(self.streamer, '_initialize_rtsp_server', return_value=True):
            self.assertTrue(self.streamer.initialize_video_system())
        
        # Start streaming
        with patch.object(self.streamer, '_create_camera_pipeline', return_value=True):
            self.assertTrue(self.streamer.start_video_streaming())
        
        # Need to set up frame queue and stats for the camera
        cam_id = "test_cam"
        # Use larger queue to prevent blocking, or use unlimited queue
        self.streamer.frame_queues[cam_id] = queue.Queue()  # Unlimited size
        self.streamer.camera_stats[cam_id] = {
            'frames_processed': 0,
            'frames_dropped': 0,
            'last_fps_time': time.time(),
            'last_fps_count': 0,
            'current_fps': 0.0  # Add missing current_fps key
        }
        
        # Mock the camera enabled check to always return True
        with patch.object(self.streamer, '_is_camera_enabled_for_video', return_value=True):
            # Also need to ensure stats dict is initialized
            self.streamer.stats = {
                'total_frames_processed': 0,
                'total_frames_dropped': 0,
                'encoding_errors': 0,
                'start_time': time.time()
            }
            
            # Process some frames - FIXED: Handle queue behavior
            successful_frames = 0
            dropped_frames = 0
            
            for i in range(10):
                # Create a mock frame that behaves like numpy array but can be mocked
                mock_frame_data = Mock()
                mock_frame_data.shape = (1080, 1920, 3)
                mock_frame_data.copy.return_value = mock_frame_data  # Mock the copy method
                
                processed_frame = Mock(
                    error_message=None,
                    camera_index=0,
                    processed_image=mock_frame_data,
                    raw_data=None
                )
                
                result = self.streamer.process_video_frame(processed_frame)
                if result:
                    successful_frames += 1
                else:
                    dropped_frames += 1
                    # Consume a frame from queue to make space
                    try:
                        self.streamer.frame_queues[cam_id].get_nowait()
                    except queue.Empty:
                        pass
            
            # Verify at least some frames were processed successfully
            self.assertGreater(successful_frames, 0, "No frames were processed successfully")
            print(f"Test: Processed {successful_frames} frames, dropped {dropped_frames}")
        
        # Check statistics
        stats = self.streamer.get_video_statistics()
        self.assertTrue(stats['is_streaming'])
        
        # Stop streaming
        self.streamer.stop_video_streaming()
        self.assertFalse(self.streamer.is_streaming)
        
        # Cleanup
        self.streamer.cleanup_video_system()
        self.assertFalse(self.streamer.is_active)


if __name__ == '__main__':
    unittest.main()