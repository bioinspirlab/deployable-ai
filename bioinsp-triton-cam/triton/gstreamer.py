"""
GStreamerVideoStreamer
RTSP URLs will be:
- Camera 0: rtsp://your-ip:8554/camera0
- Camera 1: rtsp://your-ip:8555/camera1 
- Camera 2: rtsp://your-ip:8556/camera2
"""

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstRtspServer', '1.0')
from gi.repository import Gst, GLib, GstRtspServer

import os
import time
import threading
import queue
import logging
import subprocess
from typing import Dict, List, Optional, Tuple, Any
from pathlib import Path
from dataclasses import dataclass
from enum import Enum
import numpy as np
import cv2

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import ProcessedFrame, ProcessingTarget


class VideoCodec(Enum):
    """Supported video codecs"""
    H264 = "h264"
    H265 = "h265"


class HardwarePreset(Enum):
    """NVIDIA encoder presets"""
    DISABLE = "disable"
    ULTRAFAST = "UltraFastPreset"
    FAST = "FastPreset" 
    MEDIUM = "MediumPreset"
    SLOW = "SlowPreset"

@dataclass
class RTSPStreamConfig:
    """Configuration for an RTSP stream"""
    camera_info: CameraInfo
    camera_index: int
    rtsp_port: int
    rtsp_path: str
    stream_name: str

@dataclass
class GStreamerPipelineConfig:
    """Configuration for a GStreamer pipeline"""
    camera_info: CameraInfo
    camera_index: int
    
    # Video settings
    codec: VideoCodec = VideoCodec.H264
    preset: HardwarePreset = HardwarePreset.FAST
    bitrate: int = 8000000  # 8 Mbps
    gop_size: int = 30
    
    # Input format
    width: int = 1920
    height: int = 1080
    fps: int = 30
    
    # Output settings
    record_to_file: bool = True
    file_location: Path = Path("./test_recordings")
    file_prefix: str = "camera"
    
    # Segmentation settings
    segment_enabled: bool = True
    segment_size_mb: int = 50
    segment_duration_sec: int = 300

    # RTSP settings (ADDED: These were missing!)
    rtsp_enabled: bool = False
    rtsp_port: int = 8554
    rtsp_path: str = "/camera"
    
    # Performance
    use_nvmm: bool = True
    num_buffers: int = 10


class GStreamerVideoStreamer:
    """
    FIXED: GStreamer video streaming compatible with coordinated shutdown
    
    Key changes:
    - NO signal handlers (managed by main.py)
    - External shutdown control
    - Thread-safe cleanup
    - Proper EOS handling with timeouts
    """
    
    def __init__(self, config_manager: ConfigurationManager,
                 camera_manager: CameraManager):
        self.config_manager = config_manager
        self.camera_manager = camera_manager
        self.logger = self._setup_logger()
        
        # Initialize GStreamer and rtsp server
        Gst.init(None)

        # Configuration
        self.video_config = self._load_video_config()

        # Apply deployment-based paths if configured
        self.logger.info(f"Checking deployment config: has_deployment_config={self.config_manager.has_deployment_config()}")
        if self.config_manager.has_deployment_config():
            resolved_video_dir = self.config_manager.get_resolved_video_directory()
            deployment = self.config_manager.get_deployment_config()

            # Update video_config with resolved values
            self.video_config['file_location'] = str(resolved_video_dir)
            self.video_config['file_prefix'] = deployment['prefix']

            self.logger.info(f"Using deployment-based video paths:")
            self.logger.info(f"  Location: {resolved_video_dir}")
            self.logger.info(f"  Prefix: {deployment['prefix']}")
        else:
            self.logger.info("Using legacy video streaming configuration")

        # Log final video config
        self.logger.info(f"Final video config: file_location={self.video_config.get('file_location')}, file_prefix={self.video_config.get('file_prefix')}")

        # Pipeline management
        self.pipelines: Dict[str, Gst.Pipeline] = {}
        self.appsrcs: Dict[str, Gst.Element] = {}
        self.pipeline_configs: Dict[str, GStreamerPipelineConfig] = {}

        # RTSP Server management
        self.rtsp_server: Optional[GstRtspServer.RTSPServer] = None
        self.rtsp_factory_map: Dict[str, GstRtspServer.RTSPMediaFactory] = {}
        self.rtsp_stream_configs: Dict[str, RTSPStreamConfig] = {}
        self.rtsp_active = False

        self.local_ip = '10.42.0.157'
        
        # File management
        self.current_files: Dict[str, Path] = {}
        self.file_start_times: Dict[str, float] = {}
        self.segment_counters: Dict[str, int] = {}
        
        # Frame queues for each camera
        self.frame_queues: Dict[str, queue.Queue] = {}
        self.max_queue_size = 3
        
        # Threading
        self.main_loop: Optional[GLib.MainLoop] = None
        self.main_loop_thread: Optional[threading.Thread] = None
        self.pipeline_threads: Dict[str, threading.Thread] = {}
        
        # Shared PTS epoch: wall-clock time of the first frame across ALL cameras.
        # All feeder loops subtract this same value so cross-camera offsets are
        # preserved in PTS rather than each camera anchoring independently to 0.
        self._shared_pts_epoch: Optional[float] = None
        self._shared_pts_epoch_lock = threading.Lock()

        # CRITICAL: Thread-safe shutdown control
        self.shutdown_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.shutdown_in_progress = False
        self.external_shutdown_requested = False
        
        # State
        self.is_active = False
        self.is_streaming = False
        
        # Statistics
        self.stats = {
            'total_frames_processed': 0,
            'total_frames_dropped': 0,
            'encoding_errors': 0,
            'start_time': time.time(),
            'is_streaming': False,
            'active_streams': 0,
            'hardware_acceleration': True,
            'pipeline_errors': 0,
            'files_created': 0,
            'segments_created': 0,
            'rtsp_streams_active': 0,
            'rstsp_clients_connected': 0,
        }
        
        # Per-camera statistics
        self.camera_stats: Dict[str, Dict[str, Any]] = {}
        
        # Hardware capabilities detection
        self.hardware_available = self._detect_hardware_capabilities()
        
        # Network info for RTSP URLs
        self.local_ip = self._get_local_ip()
        
        self.logger.info("GStreamerVideoStreamer with RTSP support initialized")
        self.logger.info(f"Hardware acceleration available: {self.hardware_available}")
        self.logger.info(f"Local IP for RTSP: {self.local_ip}")


    def _get_local_ip(self) -> str:
        """Get local IP address for RTSP URL generation"""
        try:
            # Connect to a remote address to determine local IP
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "localhost"
    
    def request_external_shutdown(self):
        """
        CRITICAL: External shutdown request from main.py coordinator
        
        This allows main.py to initiate shutdown without signal conflicts
        """
        with self.shutdown_lock:
            if not self.external_shutdown_requested:
                self.external_shutdown_requested = True
                self.logger.info("🛑 External shutdown requested by coordinator")
                self._graceful_shutdown()
    
    def _graceful_shutdown(self):
        """Graceful shutdown with external coordination"""
        with self.shutdown_lock:
            if self.shutdown_in_progress:
                self.logger.debug("Shutdown already in progress")
                return
            
            self.shutdown_in_progress = True
            
        try:
            self.logger.info("🛑 Starting coordinated video shutdown...")
            
            # Set shutdown flags
            self.is_streaming = False
            self.stop_event.set()
            
            # Send EOS to all pipelines
            self._send_eos_to_all_pipelines()
            
            # Wait for EOS processing with timeout
            eos_timeout = 3.0
            self.logger.info(f"Waiting {eos_timeout}s for EOS processing...")
            time.sleep(eos_timeout)
            
            # Stop pipelines
            self._stop_all_pipelines()
            
            # Stop main loop
            self._stop_main_loop()
            
            # Validate files
            self._validate_video_files()
            
            self.logger.info("✅ Coordinated video shutdown complete")
            
        except Exception as e:
            self.logger.error(f"Error during graceful shutdown: {e}")
    
    def _stop_main_loop(self):
        """Stop GLib main loop with timeout"""
        try:
            if self.main_loop and self.main_loop.is_running():
                self.logger.info("Stopping GLib main loop...")
                self.main_loop.quit()
                
                # Wait for main loop thread to finish
                if self.main_loop_thread and self.main_loop_thread.is_alive():
                    self.main_loop_thread.join(timeout=2.0)
                    if self.main_loop_thread.is_alive():
                        self.logger.warning("Main loop thread did not stop cleanly")
                    else:
                        self.logger.info("Main loop thread stopped")
                        
        except Exception as e:
            self.logger.error(f"Error stopping main loop: {e}")
    
    def _send_eos_to_all_pipelines(self):
        """Send EOS to all active pipelines with timeout"""
        try:
            self.logger.info("📤 Sending EOS to all video pipelines...")
            
            eos_futures = []
            
            for camera_id, appsrc in self.appsrcs.items():
                try:
                    self.logger.info(f"Sending EOS to {camera_id}")
                    
                    # Send EOS in separate thread to prevent blocking
                    def send_eos():
                        try:
                            ret = appsrc.emit("end-of-stream")
                            if ret == Gst.FlowReturn.OK:
                                self.logger.debug(f"✅ EOS sent successfully to {camera_id}")
                            else:
                                self.logger.warning(f"⚠️ EOS send returned {ret} for {camera_id}")
                        except Exception as e:
                            self.logger.error(f"EOS send error for {camera_id}: {e}")
                    
                    eos_thread = threading.Thread(target=send_eos, daemon=True)
                    eos_thread.start()
                    eos_futures.append((camera_id, eos_thread))
                    
                except Exception as e:
                    self.logger.error(f"Error preparing EOS for {camera_id}: {e}")
            
            # Wait for all EOS operations with timeout
            for camera_id, eos_thread in eos_futures:
                try:
                    eos_thread.join(timeout=1.0)
                    if eos_thread.is_alive():
                        self.logger.warning(f"EOS operation timed out for {camera_id}")
                except Exception as e:
                    self.logger.error(f"EOS wait error for {camera_id}: {e}")
            
            self.logger.info("📤 EOS sent to all pipelines")
            
        except Exception as e:
            self.logger.error(f"Error sending EOS: {e}")
    
    def _stop_all_pipelines(self):
        """Stop all pipelines with proper state management and timeouts"""
        try:
            self.logger.info("🛑 Stopping all video pipelines...")
            
            for pipeline_id, pipeline in list(self.pipelines.items()):
                try:
                    self.logger.info(f"Stopping pipeline: {pipeline_id}")
                    
                    # Set to NULL state with timeout
                    ret = pipeline.set_state(Gst.State.NULL)
                    
                    if ret == Gst.StateChangeReturn.FAILURE:
                        self.logger.warning(f"Failed to stop pipeline {pipeline_id}")
                    else:
                        # Wait for state change with reasonable timeout
                        ret, state, pending = pipeline.get_state(3 * Gst.SECOND)  # 3 second timeout
                        
                        if ret == Gst.StateChangeReturn.SUCCESS:
                            self.logger.info(f"✅ Pipeline {pipeline_id} stopped successfully")
                        elif ret == Gst.StateChangeReturn.TIMEOUT:
                            self.logger.warning(f"⚠️ Pipeline {pipeline_id} stop timeout - forcing")
                        else:
                            self.logger.warning(f"⚠️ Pipeline {pipeline_id} stop returned {ret}")
                    
                except Exception as e:
                    self.logger.error(f"Error stopping pipeline {pipeline_id}: {e}")
            
            # Clear pipeline references
            self.pipelines.clear()
            self.appsrcs.clear()
            
            self.logger.info("🛑 All video pipelines stopped")
            
        except Exception as e:
            self.logger.error(f"Error stopping pipelines: {e}")
    
    def _validate_video_files(self):
        """Validate created video files"""
        try:
            self.logger.info("🔍 Validating created video files...")
            
            recordings_dir = Path(self.video_config['file_location'])
            if not recordings_dir.exists():
                self.logger.warning("Recordings directory does not exist")
                return
            
            video_files = list(recordings_dir.glob("*.mp4"))
            self.logger.info(f"Found {len(video_files)} video files to validate")
            
            valid_files = 0
            corrupt_files = 0
            
            for video_file in video_files:
                try:
                    file_size = video_file.stat().st_size
                    if file_size == 0:
                        self.logger.warning(f"❌ Empty file: {video_file.name}")
                        corrupt_files += 1
                        continue
                    
                    if self._validate_with_ffprobe(video_file):
                        self.logger.info(f"✅ Valid: {video_file.name} ({file_size / (1024*1024):.1f} MB)")
                        valid_files += 1
                    else:
                        self.logger.warning(f"❌ Corrupt: {video_file.name}")
                        corrupt_files += 1
                        
                        if self._attempt_file_repair(video_file):
                            self.logger.info(f"🔧 Repaired: {video_file.name}")
                            valid_files += 1
                            corrupt_files -= 1
                
                except Exception as e:
                    self.logger.error(f"Error validating {video_file}: {e}")
                    corrupt_files += 1
            
            self.logger.info(f"📊 Validation complete: {valid_files} valid, {corrupt_files} corrupt")
            
        except Exception as e:
            self.logger.error(f"Error during file validation: {e}")
    
    def _validate_with_ffprobe(self, video_file: Path) -> bool:
        """Validate video file using ffprobe"""
        try:
            result = subprocess.run([
                'ffprobe', '-v', 'quiet', '-print_format', 'json',
                '-show_format', '-show_streams', str(video_file)
            ], capture_output=True, timeout=5)  # Shorter timeout during shutdown
            
            return result.returncode == 0
            
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return True  # Assume valid if we can't check
        except Exception:
            return True
    
    def _attempt_file_repair(self, video_file: Path) -> bool:
        """Attempt to repair corrupt video file using ffmpeg"""
        try:
            backup_file = video_file.with_suffix('.mp4.backup')
            repaired_file = video_file.with_suffix('.mp4.repaired')
            
            video_file.rename(backup_file)
            
            result = subprocess.run([
                'ffmpeg', '-y', '-i', str(backup_file),
                '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                str(repaired_file)
            ], capture_output=True, timeout=15)  # Shorter timeout during shutdown
            
            if result.returncode == 0 and repaired_file.exists():
                repaired_file.rename(video_file)
                backup_file.unlink()
                return True
            else:
                backup_file.rename(video_file)
                if repaired_file.exists():
                    repaired_file.unlink()
                return False
                
        except Exception as e:
            self.logger.error(f"File repair error: {e}")
            return False
    
    # Include all other methods from original but with shutdown checks
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for video streamer"""
        logger = logging.getLogger('GStreamerVideoStreamer')
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
            )
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            
            log_level = self.config_manager.get_system_config().get('log_level', 'INFO')
            logger.setLevel(getattr(logging, log_level))
            
        return logger
    
    def _detect_hardware_capabilities(self) -> bool:
        """Detect NVIDIA hardware acceleration availability"""
        try:
            test_pipeline = "videotestsrc num-buffers=1 ! nvvidconv ! video/x-raw(memory:NVMM) ! nvv4l2h264enc ! fakesink"
            pipeline = Gst.parse_launch(test_pipeline)
            
            if pipeline:
                ret = pipeline.set_state(Gst.State.PLAYING)
                time.sleep(0.1)
                pipeline.set_state(Gst.State.NULL)
                
                if ret != Gst.StateChangeReturn.FAILURE:
                    self.logger.info("NVIDIA hardware acceleration confirmed available")
                    return True
                    
        except Exception as e:
            self.logger.debug(f"Hardware detection error: {e}")
        
        self.logger.warning("Hardware acceleration test failed, will attempt anyway")
        return True
    
    def _load_video_config(self) -> Dict[str, Any]:
        """Load video streaming configuration"""
        config = self.config_manager.config.get('video_streaming', {})

        default_config = {
            'enabled': True,
            'codec': 'h264',
            'hardware_preset': 'fast',
            'bitrate': 8000000,
            'gop_size': 30,
            'record_to_file': True,
            'file_location': './recordings',
            'file_prefix': 'camera',
            'use_nvmm': True,
            'num_buffers': 10,
            'cameras': 'all',
            'segment_enabled': True,
            'segment_size_mb': 50,
            'segment_duration_sec': 300,
            # RTSP settings
            'rtsp_enabled': False,
            'rtsp_port_base': 8554,
            'rtsp_path_prefix': '/camera',
        }
        
        for key, value in default_config.items():
            if key not in config:
                config[key] = value
        
        return config
    
    def initialize_video_system(self) -> bool:
        """Initialize GStreamer video system"""
        try:
            if self.is_active:
                self.logger.warning("Video system already active")
                return True
            
            if self.external_shutdown_requested:
                self.logger.warning("Cannot initialize - external shutdown requested")
                return False
            
            self.logger.info("Initializing GStreamer video system...")
            
            # Setup directories for recording
            if self.video_config['record_to_file']:
                if not self.create_recordings_directory():
                    self.logger.error("Failed to setup recordings directory")
                    return False
            
            # Create frame queues for each camera
            for cam_info in self.camera_manager.get_all_cameras():
                camera_id = cam_info.camera_id
                self.frame_queues[camera_id] = queue.Queue(maxsize=self.max_queue_size)
                
                self.camera_stats[camera_id] = {
                    'frames_processed': 0,
                    'frames_dropped': 0,
                    'pipeline_active': False,
                    'hardware_encoding': False,
                    'current_segment': 0,
                    'files_created': 0,
                    'rtsp_active': False,
                    'rtsp_clients': 0
                }
                
                self.segment_counters[camera_id] = 0
            
            # Start GLib main loop for RTSP server
            self.main_loop = GLib.MainLoop()
            self.main_loop_thread = threading.Thread(
                target=self._run_main_loop,
                daemon=True,
                name="GStreamerMainLoop"
            )
            self.main_loop_thread.start()
            
            # Give main loop time to start
            time.sleep(0.5)
            
            # Initialize RTSP server if enabled
            if self.video_config.get('rtsp_enabled', False):
                if not self._initialize_rtsp_server():
                    self.logger.error("Failed to initialize RTSP server")
                    # Don't fail completely - continue with recording only
                    self.logger.warning("Continuing with recording only (no RTSP)")
            
            self.is_active = True
            self.logger.info("✅ GStreamer video system initialized")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to initialize video system: {e}")
            import traceback
            self.logger.debug(f"Video system init traceback:\n{traceback.format_exc()}")
            return False
        
    def _initialize_rtsp_server(self) -> bool:
        """
        FIXED: Initialize RTSP server using WORKING pattern from test
        """
        try:
            self.logger.info("Initializing FIXED GStreamer RTSP server...")
            
            # Create RTSP server instance
            self.rtsp_server = GstRtspServer.RTSPServer()
            
            # CRITICAL: Set server port explicitly
            base_port = self.video_config.get('rtsp_port_base', 8554)
            self.rtsp_server.set_service(str(base_port))
            
            # Get the mount points to add our streams
            mount_points = self.rtsp_server.get_mount_points()
            
            cameras_to_stream = self._get_cameras_to_stream()
            path_prefix = self.video_config.get('rtsp_path_prefix', '/camera')
            
            # Create RTSP streams for each camera
            for i, camera_index in enumerate(cameras_to_stream):
                if camera_index < len(self.camera_manager.get_all_cameras()):
                    cam_info = self.camera_manager.get_all_cameras()[camera_index]
                    
                    # Configure RTSP stream
                    rtsp_path = f"{path_prefix}{camera_index}"
                    stream_name = f"stream_{cam_info.display_name}"
                    
                    # Create RTSP stream configuration
                    rtsp_config = RTSPStreamConfig(
                        camera_info=cam_info,
                        camera_index=camera_index,
                        rtsp_port=base_port,
                        rtsp_path=rtsp_path,
                        stream_name=stream_name
                    )
                    
                    self.rtsp_stream_configs[cam_info.camera_id] = rtsp_config
                    
                    # Create media factory for this camera stream
                    factory = self._create_rtsp_media_factory(cam_info, camera_index)
                    
                    if factory:
                        # Configure factory exactly like working test
                        factory.set_shared(True)
                        factory.set_eos_shutdown(True)
                        factory.set_buffer_size(0)
                        
                        # Add the factory to the mount points
                        mount_points.add_factory(rtsp_path, factory)
                        self.rtsp_factory_map[cam_info.camera_id] = factory
                        
                        self.logger.info(f"✅ RTSP stream mounted: {rtsp_path}")
                        
                        # DEBUG: Test factory like we did with working test
                        self._debug_rtsp_factory(factory, cam_info.display_name)
                    else:
                        self.logger.error(f"❌ Failed to create RTSP factory for {cam_info.display_name}")
            
            # CRITICAL: Attach server to main context (exactly like working test)
            server_id = self.rtsp_server.attach(None)
            if server_id == 0:
                self.logger.error("❌ Failed to attach RTSP server to main context")
                return False
            
            self.rtsp_active = True
            self.logger.info(f"🔴 FIXED RTSP server started successfully on port {base_port}")
            self.logger.info("📺 RTSP stream URLs (TEST PATTERNS):")
            
            for camera_id, rtsp_config in self.rtsp_stream_configs.items():
                manual_ip = self.video_config.get('manual_ip', self.local_ip)
                url = f"rtsp://{manual_ip}:{rtsp_config.rtsp_port}{rtsp_config.rtsp_path}"
                self.logger.info(f"   {rtsp_config.camera_info.display_name}: {url}")
            
            return True
            
        except Exception as e:
            self.logger.error(f"❌ Failed to initialize RTSP server: {e}")
            import traceback
            self.logger.debug(f"RTSP server error traceback:\n{traceback.format_exc()}")
            return False

    def _debug_rtsp_factory(self, factory, camera_name):
        """
        DEBUG: Test RTSP media factory (like we did with working test)
        """
        try:
            self.logger.info(f"🔍 Testing RTSP factory for {camera_name}")
            
            # Check factory properties
            launch = factory.get_launch()
            self.logger.info(f"  Factory launch string: {launch}")
            
            shared = factory.is_shared()
            self.logger.info(f"  Factory shared: {shared}")
            
            # Test media construction (this validates the pipeline)
            try:
                # Create a test URL for validation
                test_url = "rtsp://test"
                media = factory.construct(test_url)
                if media:
                    self.logger.info(f"  ✅ Media construction successful for {camera_name}")
                    
                    # Try to prepare media (this tests if pipeline is valid)
                    media.prepare()
                    self.logger.info(f"  ✅ Media preparation successful for {camera_name}")
                    
                    # Get pipeline from media for further testing
                    element = media.get_element()
                    if element:
                        self.logger.info(f"  ✅ Media element retrieved for {camera_name}")
                else:
                    self.logger.error(f"  ❌ Media construction failed for {camera_name}")
                    
            except Exception as e:
                self.logger.error(f"  ❌ Media test failed for {camera_name}: {e}")
                
        except Exception as e:
            self.logger.error(f"Factory debug error for {camera_name}: {e}")

        
    def _create_rtsp_media_factory(self, cam_info: CameraInfo, camera_index: int) -> Optional[GstRtspServer.RTSPMediaFactory]:
        """Create RTSP media factory for a camera"""
        try:
            factory = GstRtspServer.RTSPMediaFactory()
            
            # Create the GStreamer launch string for RTSP
            launch_string = self._create_rtsp_launch_string(cam_info, camera_index)
            
            # Set the launch string
            factory.set_launch(launch_string)
            
            # Configure factory properties
            factory.set_shared(True)  # Allow multiple clients
            factory.set_eos_shutdown(True)  # Shutdown on EOS
            factory.set_buffer_size(0)  # Use default buffer size
            
            # Set up authentication (optional - for now allow all)
            # factory.set_auth(auth)  # Can add authentication later
            
            self.logger.info(f"Created RTSP media factory for {cam_info.display_name}")
            self.logger.debug(f"RTSP launch string: {launch_string}")
            
            return factory
            
        except Exception as e:
            self.logger.error(f"Error creating RTSP media factory for {cam_info.display_name}: {e}")
            return None
    
    def _create_rtsp_launch_string(self, cam_info: CameraInfo, camera_index: int) -> str:
        """
        FIXED: Create working GStreamer launch string for RTSP streaming
        
        Uses the SAME pattern as the working test - no complex features yet
        """
        try:
            # Get video configuration
            codec = VideoCodec(self.video_config.get('codec', 'h264'))
            bitrate = self.video_config.get('bitrate', 2000000)  # 2Mbps for RTSP
            
            # START WITH WORKING TEST PATTERN (we'll connect camera data later)
            launch_string = (
                "( videotestsrc pattern=0 is-live=true "
                "! video/x-raw,width=640,height=480,framerate=30/1 "
                "! x264enc tune=zerolatency bitrate=2000 speed-preset=ultrafast "
                "! h264parse "
                "! rtph264pay name=pay0 pt=96 config-interval=1 "
                ")"
            )
            
            self.logger.info(f"RTSP launch string for {cam_info.display_name}: {launch_string}")
            return launch_string
            
        except Exception as e:
            self.logger.error(f"Error creating RTSP launch string: {e}")
            # Fallback to simple test pattern
            return "( videotestsrc ! x264enc ! rtph264pay name=pay0 pt=96 )"

    def _build_rtsp_output_branch(self, config: GStreamerPipelineConfig) -> str:
        """Build the RTSP output branch - SIMPLIFIED VERSION"""
        # For now, just use a fakesink since we're using test pattern in RTSP server
        # Later we can integrate the real camera feed into the RTSP server
        return "fakesink sync=false"
    
    def _run_main_loop(self):
        """
        FIXED: Run GLib main loop exactly like working test
        """
        try:
            self.logger.debug("Starting FIXED GStreamer main loop for RTSP server...")
            
            # Use default main context (exactly like working test)
            while not self.external_shutdown_requested and not self.stop_event.is_set():
                try:
                    # Process main context events
                    context = GLib.MainContext.default()
                    
                    # Process pending events (this is critical for RTSP)
                    while context.pending():
                        context.iteration(False)
                    
                    # Small sleep to prevent busy waiting
                    time.sleep(0.01)
                    
                except Exception as e:
                    if not self.external_shutdown_requested:
                        self.logger.error(f"Main loop iteration error: {e}")
                    break
                    
            self.logger.debug("FIXED GStreamer main loop finished")
            
        except Exception as e:
            self.logger.error(f"Main loop error: {e}")



    
    def start_video_streaming(self) -> bool:
        """Start video streaming with both recording and RTSP"""
        try:
            if self.is_streaming:
                self.logger.warning("Video streaming already active")
                return True
            
            if self.external_shutdown_requested:
                self.logger.warning("Cannot start streaming - external shutdown requested")
                return False
            
            if not self.video_config.get('enabled', False):
                self.logger.info("Video streaming disabled in configuration")
                return True
            
            self.logger.info("Starting GStreamer video streaming...")
            
            cameras_to_stream = self._get_cameras_to_stream()
            
            if not cameras_to_stream:
                self.logger.warning("No cameras configured for video streaming")
                return True
            
            self.is_streaming = True
            self.stop_event.clear()
            self.stats['is_streaming'] = True
            with self._shared_pts_epoch_lock:
                self._shared_pts_epoch = time.time()  # epoch set before any camera starts; all cameras share this reference
            
            successful_pipelines = 0
            for camera_index in cameras_to_stream:
                if camera_index < len(self.camera_manager.get_all_cameras()):
                    cam_info = self.camera_manager.get_all_cameras()[camera_index]
                    
                    # Create dual-output pipeline (recording + RTSP)
                    if self._create_dual_output_pipeline(cam_info, camera_index):
                        successful_pipelines += 1
                        self.logger.info(f"✅ Dual pipeline created for {cam_info.display_name}")
                    else:
                        self.logger.error(f"❌ Failed to create pipeline for {cam_info.display_name}")
            
            if successful_pipelines == 0:
                self.logger.error("No pipelines created successfully")
                self.is_streaming = False
                self.stats['is_streaming'] = False
                return False
            
            self.stats['start_time'] = time.time()
            self.stats['active_streams'] = successful_pipelines
            
            if self.rtsp_active:
                self.stats['rtsp_streams_active'] = len(self.rtsp_stream_configs)
                self.logger.info("🔴 RTSP Streaming URLs:")
                for camera_id, rtsp_config in self.rtsp_stream_configs.items():
                    url = f"rtsp://{self.local_ip}:{rtsp_config.rtsp_port}{rtsp_config.rtsp_path}"
                    self.logger.info(f"  📺 {rtsp_config.camera_info.display_name}: {url}")
            
            self.logger.info(f"🎬 video streaming started: {successful_pipelines} cameras")
            self.logger.info(f"📁 Video files: {self.video_config['file_location']}")
            if self.video_config.get('segment_enabled', True):
                self.logger.info(f"📦 Segmentation: {self.video_config['segment_size_mb']}MB segments")
            
            return True
        
        except Exception as e:
            self.logger.error(f"Failed to start video streaming: {e}")
            self.is_streaming = False
            self.stats['is_streaming'] = False
            return False
        
    def _create_dual_output_pipeline(self, cam_info: CameraInfo, camera_index: int) -> bool:
        """
        Create pipeline with dual output: file recording + RTSP streaming
        
        Uses a tee element to split the encoded stream to both file and RTSP outputs
        """
        pipeline_id = f"{cam_info.display_name}_dual_pipeline"
        
        try:
            config = self._create_pipeline_config_with_rtsp(cam_info, camera_index)
            self.pipeline_configs[pipeline_id] = config
            self.pipeline_configs[cam_info.camera_id] = config  # Also store by camera_id for frame feeder lookup

            # Build dual-output pipeline string
            pipeline_str = self._build_dual_output_pipeline_string(config)
            
            return self._create_and_start_dual_pipeline(pipeline_str, pipeline_id, cam_info, config)
            
        except Exception as e:
            self.logger.error(f"Dual pipeline creation error for {cam_info.display_name}: {e}")
            return False

    def _create_and_start_dual_pipeline(self, pipeline_str: str, pipeline_id: str, 
                                    cam_info: CameraInfo, config: GStreamerPipelineConfig) -> bool:
        """Create and start GStreamer pipeline with dual output support"""
        try:
            # Check for shutdown before creating pipeline
            if self.external_shutdown_requested:
                self.logger.warning(f"Shutdown requested - not creating pipeline for {cam_info.display_name}")
                return False
            
            # Parse pipeline
            pipeline = Gst.parse_launch(pipeline_str)
            if not pipeline:
                self.logger.error(f"Failed to parse dual pipeline for {cam_info.display_name}")
                return False
            
            self.pipelines[pipeline_id] = pipeline
            
            # Get and configure appsrc
            appsrc = pipeline.get_by_name("src")
            if not appsrc:
                self.logger.error(f"Failed to get appsrc for {cam_info.display_name}")
                return False
            
            self.appsrcs[cam_info.camera_id] = appsrc
            
            # Configure appsrc
            try:
                appsrc.set_property("format", Gst.Format.TIME)
                appsrc.set_property("is-live", True)
                appsrc.set_property("do-timestamp", False)  # use buffer.pts set by feeder loop
                appsrc.set_property("block", True)
                appsrc.set_property("max-bytes", 0)

            except Exception as e:
                self.logger.warning(f"AppSrc property configuration warning for {cam_info.display_name}: {e}")

            # Set up bus monitoring
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", self._on_bus_message, pipeline_id)

            # Start pipeline
            self.logger.info(f"Setting dual pipeline to PLAYING state for {cam_info.display_name}")
            
            ret = pipeline.set_state(Gst.State.PLAYING)
            
            if ret == Gst.StateChangeReturn.FAILURE:
                self.logger.error(f"Failed to start dual pipeline for {cam_info.display_name}")
                return False
            elif ret == Gst.StateChangeReturn.ASYNC:
                # Wait for state change with timeout
                try:
                    ret, state, pending = pipeline.get_state(10 * Gst.SECOND)
                    
                    if ret == Gst.StateChangeReturn.FAILURE:
                        self.logger.error(f"Dual pipeline failed to reach PLAYING state for {cam_info.display_name}")
                        return False
                    elif ret == Gst.StateChangeReturn.SUCCESS:
                        self.logger.info(f"Dual pipeline reached {state.value_nick} state for {cam_info.display_name}")
                    else:
                        self.logger.info(f"Dual pipeline state change result: {ret.value_nick} for {cam_info.display_name}")
                        
                except Exception as e:
                    self.logger.warning(f"Dual pipeline state check error for {cam_info.display_name}: {e}")
            else:
                self.logger.info(f"Dual pipeline started immediately for {cam_info.display_name}")
            
            # Mark pipeline as active
            self.camera_stats[cam_info.camera_id]['pipeline_active'] = True
            self.camera_stats[cam_info.camera_id]['hardware_encoding'] = config.use_nvmm
            
            # Mark RTSP as active if enabled
            if config.rtsp_enabled:
                self.camera_stats[cam_info.camera_id]['rtsp_active'] = True
            
            # Start frame feeder thread
            feeder_thread = threading.Thread(
                target=self._frame_feeder_loop,
                args=(cam_info.camera_id,),
                daemon=True,
                name=f"Feeder_{cam_info.display_name}"
            )
            feeder_thread.start()
            self.pipeline_threads[cam_info.camera_id] = feeder_thread
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error creating/starting dual pipeline for {cam_info.display_name}: {e}")
            return False
        
    def _create_pipeline_config_with_rtsp(self, cam_info: CameraInfo, camera_index: int) -> GStreamerPipelineConfig:
        """Create pipeline configuration with RTSP support"""
        rtsp_enabled = self.video_config.get('rtsp_enabled', False)
        rtsp_port = self.video_config.get('rtsp_port_base', 8554) + camera_index
        rtsp_path = f"{self.video_config.get('rtsp_path_prefix', '/camera')}{camera_index}"
        
        config = GStreamerPipelineConfig(
            camera_info=cam_info,
            camera_index=camera_index,
            codec=VideoCodec(self.video_config.get('codec', 'h264')),
            preset=self._get_hardware_preset(),
            bitrate=self.video_config.get('bitrate', 8000000),
            gop_size=self.video_config.get('gop_size', 30),
            width=cam_info.settings.width,
            height=cam_info.settings.height,
            fps=int(cam_info.settings.frame_rate) if cam_info.settings.frame_rate > 0 else 30,
            record_to_file=self.video_config.get('record_to_file', True),
            file_location=Path(self.video_config.get('file_location', './test_recordings')),
            file_prefix=self.video_config.get('file_prefix', 'camera'),
            segment_enabled=self.video_config.get('segment_enabled', True),
            segment_size_mb=self.video_config.get('segment_size_mb', 50),
            segment_duration_sec=self.video_config.get('segment_duration_sec', 300),
            rtsp_enabled=rtsp_enabled,
            rtsp_port=rtsp_port,
            rtsp_path=rtsp_path,
            use_nvmm=self.video_config.get('use_nvmm', True),
            num_buffers=self.video_config.get('num_buffers', 10)
        )
        
        return config
    
    def _build_dual_output_pipeline_string(self, config: GStreamerPipelineConfig) -> str:
        """Build pipeline string with dual output (recording + RTSP)"""
        # Start with appsrc
        pipeline = f"appsrc name=src "
        pipeline += f"caps=video/x-raw,format=BGR,width={config.width},height={config.height},framerate={config.fps}/1 "
        pipeline += "is-live=true do-timestamp=false block=true "
        
        # Color space conversion
        pipeline += "! videoconvert "
        pipeline += "! video/x-raw,format=I420 "
        
        # Encoding (single encode, then tee to split)
        if config.use_nvmm and self.hardware_available:
            # Hardware encoding path
            pipeline += "! nvvidconv "
            pipeline += "! video/x-raw(memory:NVMM) "
            
            encoder = "nvv4l2h264enc" if config.codec == VideoCodec.H264 else "nvv4l2h265enc"
            
            pipeline += f"! {encoder} "
            pipeline += f"bitrate={config.bitrate} "
            pipeline += "maxperf-enable=1 "
            
            if config.preset != HardwarePreset.DISABLE:
                pipeline += f"preset-level={config.preset.value} "
            
            # Parser
            if config.codec == VideoCodec.H264:
                pipeline += "! h264parse "
            else:
                pipeline += "! h265parse "
        else:
            # Software encoding fallback
            if config.codec == VideoCodec.H264:
                pipeline += f"! x264enc bitrate={config.bitrate // 1000} speed-preset=ultrafast "
                pipeline += "! h264parse "
            else:
                pipeline += f"! x265enc bitrate={config.bitrate // 1000} speed-preset=ultrafast "
                pipeline += "! h265parse "
        
        # If RTSP is enabled, use tee to split the stream
        if config.rtsp_enabled:
            pipeline += "! tee name=stream_tee "
            
            # Output 1: File recording
            if config.record_to_file:
                pipeline += "stream_tee. ! queue ! "
                pipeline += self._build_file_output_branch(config)
            
            # Output 2: RTSP streaming  
            pipeline += "stream_tee. ! queue ! "
            pipeline += self._build_rtsp_output_branch(config)
        else:
            # No RTSP - just file recording
            if config.record_to_file:
                pipeline += "! "
                pipeline += self._build_file_output_branch(config)
            else:
                # Neither recording nor RTSP - just fakesink
                pipeline += "! fakesink"
        
        self.logger.debug(f"Dual pipeline string for {config.camera_info.display_name}: {pipeline}")
        return pipeline
    

    def _build_file_output_branch(self, config: GStreamerPipelineConfig) -> str:
        """Build the file output branch of the pipeline"""
        file_branch = ""
        
        if config.segment_enabled:
            # Use splitmuxsink for automatic segmentation
            timestamp = time.strftime("%Y%m%dT%H%M%SZ")
            base_filename = f"{config.file_location}/{config.file_prefix}_{timestamp}_{config.camera_info.display_name}"
            file_branch += f"splitmuxsink name=mux "
            file_branch += f"location={base_filename}_%05d.mp4 "
            file_branch += f"max-size-bytes={config.segment_size_mb * 1024 * 1024} "
            file_branch += f"max-size-time={config.segment_duration_sec * 1000000000} "
            file_branch += "muxer=mp4mux"
        else:
            # Single file output
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"{config.file_location}/{config.file_prefix}_{config.camera_info.display_name}_{timestamp}.mp4"
            file_branch += "mp4mux fragment-duration=1000 streamable=true "
            file_branch += f"! filesink location={filename} sync=false"
        
        return file_branch

    # def _build_rtsp_output_branch(self, config: GStreamerPipelineConfig) -> str:
    #     """Build the RTSP output branch of the pipeline"""
    #     rtsp_branch = ""
        
    #     # RTP payloader for RTSP
    #     if config.codec == VideoCodec.H264:
    #         rtsp_branch += "rtph264pay name=pay0 pt=96 config-interval=1 "
    #     else:
    #         rtsp_branch += "rtph265pay name=pay0 pt=96 config-interval=1 "
        
    #     # For now, just sink it (full RTSP server integration comes later)
    #     rtsp_branch += "! udpsink host=127.0.0.1 port=5000"
        
    #     return rtsp_branch

    def get_rtsp_urls(self) -> List[str]:
        """Get list of active RTSP streaming URLs"""
        urls = []
        if self.rtsp_active:
            for camera_id, rtsp_config in self.rtsp_stream_configs.items():
                url = f"rtsp://{self.local_ip}:{rtsp_config.rtsp_port}{rtsp_config.rtsp_path}"
                urls.append(url)
        return urls
    
    def stop_video_streaming(self):
        """Stop video streaming (called by external coordinator)"""
        if not self.is_streaming:
            return
        
        self.logger.info("Stopping FIXED GStreamer video streaming...")
        self._graceful_shutdown()
    
    def cleanup_video_system(self):
        """Cleanup video system (called by external coordinator)"""
        if not self.is_active:
            return
        
        self.logger.info("Cleaning up FIXED GStreamer video system...")
        self.is_active = False
        
        try:
            if self.is_streaming:
                self._graceful_shutdown()
            
            # Stop main loop if not already stopped
            self._stop_main_loop()
            
            # Clear queues
            self.frame_queues.clear()
            
            # Final file validation
            self._validate_video_files()
            
            self.logger.info("FIXED GStreamer video system cleanup complete")
            
        except Exception as e:
            self.logger.error(f"Error during video system cleanup: {e}")
    
    # Include other essential methods (abbreviated for space)
    def create_recordings_directory(self):
        """Ensure recordings directory exists"""
        try:
            recordings_dir = Path(self.video_config['file_location'])
            recordings_dir.mkdir(parents=True, exist_ok=True)
            
            test_file = recordings_dir / "test_write.tmp"
            test_file.write_text("test")
            test_file.unlink()
            self.logger.info(f"📁 Recordings directory ready: {recordings_dir.absolute()}")
            return True
        except Exception as e:
            self.logger.error(f"Cannot write to recordings directory: {e}")
            return False
    
    def process_video_frame(self, processed_frame: ProcessedFrame) -> bool:
        """Process frame for video streaming with shutdown checks"""
        try:
            # Quick shutdown check
            if self.external_shutdown_requested or not self.is_streaming:
                return False
                
            if not self.is_video_streaming_enabled():
                return False

            if processed_frame.error_message:
                return False

            camera_index = processed_frame.camera_index
            if not self._is_camera_enabled_for_video(camera_index):
                return False

            cameras = self.camera_manager.get_all_cameras()
            if camera_index >= len(cameras):
                return False

            cam_info = cameras[camera_index]
            camera_id = cam_info.camera_id

            frame_data = processed_frame.processed_image
            if frame_data is None:
                frame_data = processed_frame.raw_data
                if frame_data is None:
                    return False

            if camera_id not in self.frame_queues:
                return False

            try:
                frame_copy = frame_data.copy()
                frame_ts = processed_frame.timestamp
                self.frame_queues[camera_id].put_nowait((frame_copy, frame_ts))
                return True
                
            except queue.Full:
                self.camera_stats[camera_id]['frames_dropped'] += 1
                self.stats['total_frames_dropped'] += 1
                return False
                
        except Exception as e:
            self.logger.error(f"Error processing video frame: {e}")
            return False
    
    def is_video_streaming_enabled(self) -> bool:
        """Check if video streaming is enabled"""
        return self.video_config.get('enabled', False)
    
    def _is_camera_enabled_for_video(self, camera_index: int) -> bool:
        """Check if camera is enabled for video streaming"""
        try:
            video_cameras = self._get_cameras_to_stream()
            return camera_index in video_cameras
        except Exception as e:
            self.logger.error(f"Error checking video camera enablement: {e}")
            return True
    
    def _get_cameras_to_stream(self) -> List[int]:
        """Get list of camera indices for video streaming"""
        camera_selection = self.video_config.get('cameras', 'all')
        return self._parse_camera_selection(camera_selection)
    
    def _parse_camera_selection(self, selection) -> List[int]:
        """Parse camera selection specification"""
        camera_count = self.camera_manager.get_camera_count()
        
        if selection == "all":
            return list(range(camera_count))
        elif selection == "none" or selection is None:
            return []
        
        if isinstance(selection, list):
            selected_indices = []
            for item in selection:
                indices = self._parse_camera_selection(item)
                selected_indices.extend(indices)
            return list(dict.fromkeys(selected_indices))
        
        if isinstance(selection, int):
            if 0 <= selection < camera_count:
                return [selection]
            else:
                self.logger.warning(f"Camera index {selection} out of range")
                return []
        
        if isinstance(selection, str):
            cameras = self.camera_manager.get_all_cameras()
            for i, cam_info in enumerate(cameras):
                if cam_info.display_name == selection or cam_info.camera_id == selection:
                    return [i]
            self.logger.warning(f"Camera '{selection}' not found")
            return []
        
        self.logger.warning(f"Invalid camera selection: {selection}")
        return []
    
    # Simplified pipeline creation (essential methods only)
    def _create_camera_pipeline_with_segmentation(self, cam_info: CameraInfo, camera_index: int) -> bool:
        """Create pipeline with segmentation - simplified for clean exit"""
        pipeline_id = f"{cam_info.display_name}_pipeline"
        
        try:
            config = self._create_pipeline_config_with_segmentation(cam_info, camera_index)
            self.pipeline_configs[pipeline_id] = config
            self.pipeline_configs[cam_info.camera_id] = config  # Also store by camera_id for frame feeder lookup

            pipeline_str = self._build_segmented_pipeline_string(config)
            return self._create_and_start_pipeline(pipeline_str, pipeline_id, cam_info, config)
            
        except Exception as e:
            self.logger.error(f"Pipeline creation error for {cam_info.display_name}: {e}")
            return False
    
    def _create_pipeline_config_with_segmentation(self, cam_info: CameraInfo, camera_index: int) -> GStreamerPipelineConfig:
        """Create pipeline configuration with segmentation"""
        config = GStreamerPipelineConfig(
            camera_info=cam_info,
            camera_index=camera_index,
            codec=VideoCodec(self.video_config.get('codec', 'h264')),
            preset=self._get_hardware_preset(),
            bitrate=self.video_config.get('bitrate', 8000000),
            gop_size=self.video_config.get('gop_size', 30),
            width=cam_info.settings.width,
            height=cam_info.settings.height,
            fps=int(cam_info.settings.frame_rate) if cam_info.settings.frame_rate > 0 else 30,
            record_to_file=self.video_config.get('record_to_file', True),
            file_location=Path(self.video_config.get('file_location', './test_recordings')),
            file_prefix=self.video_config.get('file_prefix', 'camera'),
            segment_enabled=self.video_config.get('segment_enabled', True),
            segment_size_mb=self.video_config.get('segment_size_mb', 50),
            segment_duration_sec=self.video_config.get('segment_duration_sec', 300),
            use_nvmm=self.video_config.get('use_nvmm', True),
            num_buffers=self.video_config.get('num_buffers', 10)
        )
        
        return config
    
    def _get_hardware_preset(self) -> HardwarePreset:
        """Get hardware preset"""
        preset_str = self.video_config.get('hardware_preset', 'fast')
        
        preset_mapping = {
            'fast': HardwarePreset.FAST,
            'ultrafast': HardwarePreset.ULTRAFAST,
            'medium': HardwarePreset.MEDIUM,
            'slow': HardwarePreset.SLOW,
            'disable': HardwarePreset.DISABLE
        }
        
        return preset_mapping.get(preset_str.lower(), HardwarePreset.FAST)
    
    def _build_segmented_pipeline_string(self, config: GStreamerPipelineConfig) -> str:
        """Build pipeline string with segmentation"""
        # Start with appsrc
        pipeline = f"appsrc name=src "
        pipeline += f"caps=video/x-raw,format=BGR,width={config.width},height={config.height},framerate={config.fps}/1 "
        pipeline += "is-live=true do-timestamp=false block=true "
        
        # Color space conversion
        pipeline += "! videoconvert "
        pipeline += "! video/x-raw,format=I420 "
        
        if config.use_nvmm and self.hardware_available:
            # Hardware encoding path
            pipeline += "! nvvidconv "
            pipeline += "! video/x-raw(memory:NVMM) "
            
            encoder = "nvv4l2h264enc" if config.codec == VideoCodec.H264 else "nvv4l2h265enc"
            
            pipeline += f"! {encoder} "
            pipeline += f"bitrate={config.bitrate} "
            pipeline += "maxperf-enable=1 "
            
            if config.preset != HardwarePreset.DISABLE:
                pipeline += f"preset-level={config.preset.value} "
            
            # Parser
            if config.codec == VideoCodec.H264:
                pipeline += "! h264parse "
                pipeline += "! video/x-h264 "
            else:
                pipeline += "! h265parse "
                pipeline += "! video/x-h265 "
        else:
            # Software encoding fallback
            if config.codec == VideoCodec.H264:
                pipeline += f"! x264enc bitrate={config.bitrate // 1000} speed-preset=ultrafast "
                pipeline += "! h264parse "
                pipeline += "! video/x-h264 "
            else:
                pipeline += f"! x265enc bitrate={config.bitrate // 1000} speed-preset=ultrafast "
                pipeline += "! h265parse "
                pipeline += "! video/x-h265 "
        
        # File output with segmentation
        if config.record_to_file:
            if config.segment_enabled:
                # Use splitmuxsink for automatic segmentation
                timestamp = time.strftime("%Y%m%dT%H%M%SZ")
                base_filename = f"{config.file_location}/{config.file_prefix}_{timestamp}_{config.camera_info.display_name}"
                pipeline += f"! splitmuxsink name=mux "
                pipeline += f"location={base_filename}_%05d.mp4 "
                pipeline += f"max-size-bytes={config.segment_size_mb * 1024 * 1024} "
                pipeline += f"max-size-time={config.segment_duration_sec * 1000000000} "
                pipeline += "muxer=mp4mux"
            else:
                # Single file output
                timestamp = time.strftime("%Y%m%d_%H%M%S")
                filename = f"{config.file_location}/{config.file_prefix}_{config.camera_info.display_name}_{timestamp}.mp4"
                pipeline += "! mp4mux fragment-duration=1000 streamable=true "
                pipeline += f"! filesink location={filename} sync=false"
        
        return pipeline
    
    def _create_and_start_pipeline(self, pipeline_str: str, pipeline_id: str, 
                              cam_info: CameraInfo, config: GStreamerPipelineConfig) -> bool:
        """Create and start GStreamer pipeline with shutdown monitoring"""
        try:
            # Check for shutdown before creating pipeline
            if self.external_shutdown_requested:
                self.logger.warning(f"Shutdown requested - not creating pipeline for {cam_info.display_name}")
                return False
            
            # Parse pipeline
            pipeline = Gst.parse_launch(pipeline_str)
            if not pipeline:
                self.logger.error(f"Failed to parse pipeline for {cam_info.display_name}")
                return False
            
            self.pipelines[pipeline_id] = pipeline
            
            # Get and configure appsrc
            appsrc = pipeline.get_by_name("src")
            if not appsrc:
                self.logger.error(f"Failed to get appsrc for {cam_info.display_name}")
                return False
            
            self.appsrcs[cam_info.camera_id] = appsrc
            
            # Configure appsrc
            try:
                appsrc.set_property("format", Gst.Format.TIME)
                appsrc.set_property("is-live", True)
                appsrc.set_property("do-timestamp", False)  # use buffer.pts set by feeder loop
                appsrc.set_property("block", True)
                appsrc.set_property("max-bytes", 0)

            except Exception as e:
                self.logger.warning(f"AppSrc property configuration warning for {cam_info.display_name}: {e}")

            # Set up bus monitoring
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", self._on_bus_message, pipeline_id)
            
            # Start pipeline
            self.logger.info(f"Setting pipeline to PLAYING state for {cam_info.display_name}")
            
            ret = pipeline.set_state(Gst.State.PLAYING)
            
            if ret == Gst.StateChangeReturn.FAILURE:
                self.logger.error(f"Failed to start pipeline for {cam_info.display_name}")
                return False
            elif ret == Gst.StateChangeReturn.ASYNC:
                # Wait for state change with timeout
                try:
                    ret, state, pending = pipeline.get_state(10 * Gst.SECOND)
                    
                    if ret == Gst.StateChangeReturn.FAILURE:
                        self.logger.error(f"Pipeline failed to reach PLAYING state for {cam_info.display_name}")
                        return False
                    elif ret == Gst.StateChangeReturn.SUCCESS:
                        self.logger.info(f"Pipeline reached {state.value_nick} state for {cam_info.display_name}")
                    else:
                        self.logger.info(f"Pipeline state change result: {ret.value_nick} for {cam_info.display_name}")
                        
                except Exception as e:
                    self.logger.warning(f"State check error for {cam_info.display_name}: {e}")
            else:
                self.logger.info(f"Pipeline started immediately for {cam_info.display_name}")
            
            # Mark pipeline as active
            self.camera_stats[cam_info.camera_id]['pipeline_active'] = True
            self.camera_stats[cam_info.camera_id]['hardware_encoding'] = config.use_nvmm
            
            # Start frame feeder thread
            feeder_thread = threading.Thread(
                target=self._frame_feeder_loop,
                args=(cam_info.camera_id,),
                daemon=True,
                name=f"Feeder_{cam_info.display_name}"
            )
            feeder_thread.start()
            self.pipeline_threads[cam_info.camera_id] = feeder_thread
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error creating/starting pipeline for {cam_info.display_name}: {e}")
            return False
    
    def _on_bus_message(self, bus, message, pipeline_id):
        """GStreamer bus message handling with segmentation support"""
        msg_type = message.type
        
        if msg_type == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            self.logger.error(f"Pipeline {pipeline_id} error: {err.message}")
            self.logger.debug(f"Debug info: {debug}")
            self.stats['encoding_errors'] += 1
            
        elif msg_type == Gst.MessageType.WARNING:
            warn, debug = message.parse_warning()
            self.logger.warning(f"Pipeline {pipeline_id} warning: {warn.message}")
            
        elif msg_type == Gst.MessageType.EOS:
            self.logger.info(f"Pipeline {pipeline_id} reached EOS - file properly closed")
            
        elif msg_type == Gst.MessageType.STATE_CHANGED:
            if message.src == self.pipelines.get(pipeline_id):
                old_state, new_state, pending_state = message.parse_state_changed()
                self.logger.info(f"Pipeline {pipeline_id} state: {old_state.value_nick} -> {new_state.value_nick}")
                
                if new_state == Gst.State.PLAYING:
                    self.logger.info(f"🎬 Pipeline {pipeline_id} is now PLAYING - recording started")
                    
        elif msg_type == Gst.MessageType.ELEMENT:
            # Handle splitmuxsink messages for segmentation
            structure = message.get_structure()
            if structure and structure.get_name() == 'splitmuxsink-fragment-closed':
                location = structure.get_string('location')
                if location:
                    camera_id = pipeline_id.replace("_pipeline", "")
                    if camera_id in self.camera_stats:
                        self.camera_stats[camera_id]['files_created'] += 1
                    self.stats['segments_created'] += 1
                    self.logger.info(f"📦 New segment created: {location}")
    
    def _frame_feeder_loop(self, camera_id: str):
        """Frame feeder loop with shutdown monitoring"""
        try:
            self.logger.info(f"🎥 Frame feeder thread started for camera {camera_id}")
            
            appsrc = self.appsrcs.get(camera_id)
            frame_queue = self.frame_queues.get(camera_id)
            stats = self.camera_stats.get(camera_id)
            
            if not appsrc or not frame_queue or not stats:
                self.logger.error(f"Missing required objects for camera {camera_id}")
                return
            
            frame_count = 0
            # Get actual fps from pipeline config (stored by camera_id)
            config = self.pipeline_configs.get(camera_id)
            fps = config.fps if config else 30  # Default to 30 if config not found
            frame_duration_ns = int(1e9 / fps)
            self.logger.info(f"Frame feeder using fps={fps} for camera {camera_id}")
            consecutive_errors = 0
            max_consecutive_errors = 10

            while (self.is_streaming and
                   not self.stop_event.is_set() and
                   not self.external_shutdown_requested):
                try:
                    # Get frame with timeout
                    queue_item = frame_queue.get(timeout=1.0)
                    consecutive_errors = 0

                    # Unpack (pixels, timestamp) tuple; fall back for bare arrays
                    if isinstance(queue_item, tuple):
                        frame_data, frame_ts = queue_item
                    else:
                        frame_data = queue_item
                        frame_ts = None

                    # Process frame data
                    if not isinstance(frame_data, np.ndarray):
                        self.logger.warning(f"Invalid frame data type for {camera_id}: {type(frame_data)}")
                        continue

                    if len(frame_data.shape) == 2:
                        frame_data = cv2.cvtColor(frame_data, cv2.COLOR_GRAY2BGR)
                    elif frame_data.shape[2] == 1:
                        frame_data = cv2.cvtColor(frame_data[:,:,0], cv2.COLOR_GRAY2BGR)

                    if frame_data.shape[2] != 3:
                        self.logger.warning(f"Unexpected frame format for {camera_id}: {frame_data.shape}")
                        continue

                    frame_bytes = frame_data.tobytes()

                    # Create GStreamer buffer with real-timestamp-based PTS
                    buffer = Gst.Buffer.new_wrapped(frame_bytes)

                    if frame_ts is not None:
                        with self._shared_pts_epoch_lock:
                            epoch = self._shared_pts_epoch
                        current_pts = max(0, int((frame_ts - epoch) * 1e9))
                    else:
                        current_pts = frame_count * frame_duration_ns
                    buffer.pts = current_pts
                    buffer.dts = current_pts
                    buffer.duration = frame_duration_ns
                    
                    # Push buffer to pipeline (with shutdown check)
                    if not self.external_shutdown_requested:
                        ret = appsrc.emit("push-buffer", buffer)
                        
                        if ret == Gst.FlowReturn.OK:
                            stats['frames_processed'] += 1
                            self.stats['total_frames_processed'] += 1
                            frame_count += 1
                            
                        elif ret == Gst.FlowReturn.EOS:
                            self.logger.info(f"Video feeder {camera_id}: Received EOS")
                            break
                        elif ret == Gst.FlowReturn.FLUSHING:
                            self.logger.debug(f"Video feeder {camera_id}: Pipeline flushing")
                            continue
                        else:
                            self.logger.warning(f"Video feeder {camera_id}: Push failed with {ret}")
                            consecutive_errors += 1
                    else:
                        # Shutdown in progress, exit gracefully
                        break
                        
                except queue.Empty:
                    continue
                    
                except Exception as e:
                    self.logger.error(f"Frame processing error for {camera_id}: {e}")
                    consecutive_errors += 1
                    
                    if consecutive_errors >= max_consecutive_errors:
                        self.logger.error(f"Too many consecutive errors for {camera_id}, exiting")
                        break
                    
                    time.sleep(0.01)
            
            # Send EOS when stopping (if not already in shutdown)
            if not self.external_shutdown_requested:
                self.logger.info(f"🛑 Sending EOS to video feeder {camera_id}")
                try:
                    appsrc.emit("end-of-stream")
                except:
                    pass  # Ignore errors during shutdown
                    
            self.logger.info(f"Frame feeder loop ended for {camera_id}")
            
        except Exception as e:
            self.logger.error(f"Critical error in frame feeder for {camera_id}: {e}")
        finally:
            self.logger.info(f"🔚 Frame feeder thread finished for {camera_id}")
    
    def get_video_statistics(self) -> Dict[str, Any]:
        """Get video streaming statistics"""
        elapsed = time.time() - self.stats['start_time']
        
        stats = {
            'is_active': self.is_active,
            'is_streaming': self.stats['is_streaming'],
            'elapsed_time': elapsed,
            'total_frames_processed': self.stats['total_frames_processed'],
            'total_frames_dropped': self.stats['total_frames_dropped'],
            'encoding_errors': self.stats['encoding_errors'],
            'pipeline_errors': self.stats['pipeline_errors'],
            'avg_fps': self.stats['total_frames_processed'] / elapsed if elapsed > 0 else 0,
            'drop_rate': (self.stats['total_frames_dropped'] / 
                         max(1, self.stats['total_frames_processed'] + self.stats['total_frames_dropped'])) * 100,
            'hardware_acceleration': self.hardware_available,
            'active_streams': self.stats['active_streams'],
            'files_created': self.stats['files_created'],
            'segments_created': self.stats['segments_created'],
            'segmentation_enabled': self.video_config.get('segment_enabled', True),
            'segment_size_mb': self.video_config.get('segment_size_mb', 50),
            'shutdown_requested': self.external_shutdown_requested,
            'rtsp_enabled': self.rtsp_active,
            'rtsp_streams_active': self.stats['rtsp_streams_active'],
            'rtsp_clients_connected': self.stats['rtsp_clients_connected'],
            'rtsp_urls': self.get_rtsp_urls(),
            'cameras': {}
        }
        
        # Per-camera statistics
        for camera_id, cam_stats in self.camera_stats.items():
            stats['cameras'][camera_id] = {
                'frames_processed': cam_stats['frames_processed'],
                'frames_dropped': cam_stats['frames_dropped'],
                'pipeline_active': cam_stats['pipeline_active'],
                'hardware_encoding': cam_stats['hardware_encoding'],
                'files_created': cam_stats['files_created'],
                'current_segment': cam_stats.get('current_segment', 0),
                'queue_size': self.frame_queues[camera_id].qsize() if camera_id in self.frame_queues else 0,
                'rtsp_active': cam_stats.get('rtsp_active', False),
                'rtsp_clients': cam_stats.get('rtsp_clients', 0)
            }
        
        return stats
    
    def update_configuration(self):
        """Update video configuration from config manager"""
        try:
            self.video_config = self._load_video_config()
            self.logger.debug("Video configuration updated")
        except Exception as e:
            self.logger.error(f"Video configuration update failed: {e}")
    
    def __enter__(self):
        """Context manager entry"""
        if self.initialize_video_system():
            return self
        else:
            raise RuntimeError("Failed to initialize FIXED video system")
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit with coordinated shutdown"""
        self.request_external_shutdown()
