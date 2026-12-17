"""
Fixed StreamingManager Module - CRITICAL FIXES for Image Saving Control

CRITICAL FIXES:
1. Image saving ONLY happens when explicitly enabled via --enable-image-saving flag
2. Fixed frame routing to separate video streaming from image saving completely
3. Proper configuration checking before routing frames to save queues
4. Clear separation between display, save, and video frame paths
"""

import time
import threading
import queue
import logging
from typing import List, Dict, Optional, Callable, Any
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures
from dataclasses import dataclass

# VmbPy imports
try:
    import vmbpy
    from vmbpy import Camera, Frame
    VMBPY_AVAILABLE = True
except ImportError:
    VMBPY_AVAILABLE = False
    class Camera:
        pass
    class Frame:
        pass

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import FrameProcessor, ProcessedFrame, ProcessingTarget
from image_saver import ImageSaver
from lcm_publisher import LCMPublisher



@dataclass
class StreamingStats:
    """Streaming performance statistics"""
    total_frames: int = 0
    total_errors: int = 0
    start_time: float = 0.0
    display_queue_overflows: int = 0
    save_queue_overflows: int = 0
    trigger_events: int = 0
    trigger_misses: int = 0
    avg_fps: float = 0.0
    processing_threads_active: int = 0
    
    def reset(self):
        """Reset all statistics"""
        self.total_frames = 0
        self.total_errors = 0
        self.start_time = time.time()
        self.display_queue_overflows = 0
        self.save_queue_overflows = 0
        self.trigger_events = 0
        self.trigger_misses = 0
        self.avg_fps = 0.0


class StreamingManager:
    """
    FIXED: High-performance streaming manager with proper image saving control.
    
    CRITICAL FIXES:
    - Image saving only occurs when explicitly enabled via configuration
    - Video streaming is completely separate from image saving
    - Clear separation of frame routing paths
    """
    
    def __init__(self, config_manager: ConfigurationManager, 
                 camera_manager: CameraManager,
                 image_saver: Optional[ImageSaver] = None,
                 video_streamer = None,  # Accept any video streamer
                 lcm_publisher = None): 
        self.config_manager = config_manager
        self.camera_manager = camera_manager
        self.frame_processor = FrameProcessor(config_manager)
        self.image_saver = image_saver
        self.video_streamer = video_streamer
        self.logger = self._setup_logger()
        self.lcm_publisher = lcm_publisher
        
        # FIXED: Separate queues for different purposes
        self.display_queues: Dict[str, queue.Queue] = {}  # For display only
        self.save_queues: Dict[str, queue.Queue] = {}     # For image saving only
        # Note: Video streaming uses its own internal queues in the video streamer
        
        # Threading configuration
        self._setup_threading_config()
        
        # Streaming state
        self.is_streaming = False
        self.stop_event = threading.Event()
        
        # Thread pools for parallel processing
        self.display_executor: Optional[ThreadPoolExecutor] = None
        self.save_executor: Optional[ThreadPoolExecutor] = None
        
        # Coordinator threads
        self.save_coordinator_thread: Optional[threading.Thread] = None
        self.stats_monitor_thread: Optional[threading.Thread] = None
        
        # Frame handlers
        self.frame_handlers: Dict[str, Callable] = {}
        
        # Performance monitoring
        self.stats = StreamingStats()
        self.fps_lock = threading.Lock()
        
        # Stream configuration
        self.streaming_config = self.config_manager.get_streaming_config()
        
        # Debug counters
        self.debug_frame_counters: Dict[str, int] = {}
        
        self.logger.info("FIXED StreamingManager initialized with proper image saving control")
        
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for streaming manager"""
        logger = logging.getLogger('StreamingManager')
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
            )
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            
            # Get log level from config
            log_level = self.config_manager.get_system_config().get('log_level', 'INFO')
            logger.setLevel(getattr(logging, log_level))
            
        return logger
    
    def _setup_threading_config(self):
        """Setup threading configuration from config manager"""
        perf_config = self.config_manager.get_performance_config().get('threading', {})
        
        # Thread pool sizes
        self.display_worker_threads = perf_config.get('display_workers', 3)
        self.save_worker_threads = perf_config.get('save_workers', 4)
        
        # Queue sizes
        self.max_display_queue_size = perf_config.get('max_display_queue', 2)
        self.max_save_queue_size = perf_config.get('max_save_queue', 50)
        
        self.logger.info(f"Threading config: {self.display_worker_threads} display, "
                        f"{self.save_worker_threads} save workers")
        self.logger.info(f"Queue sizes: Display={self.max_display_queue_size}, "
                        f"Save={self.max_save_queue_size}")
    
    def initialize_streaming(self) -> bool:
        """Initialize streaming system with thread pools and queues"""
        try:
            self.logger.info("Initializing FIXED streaming system...")
            
            # Setup thread pools
            self.display_executor = ThreadPoolExecutor(
                max_workers=self.display_worker_threads,
                thread_name_prefix="DisplayWorker"
            )
            self.save_executor = ThreadPoolExecutor(
                max_workers=self.save_worker_threads,
                thread_name_prefix="SaveWorker"
            )
            
            self.logger.info(f"Thread pools initialized: {self.display_worker_threads} display, "
                           f"{self.save_worker_threads} save workers")
            
            # Create queues for each camera
            for cam_info in self.camera_manager.get_all_cameras():
                camera_id = cam_info.camera_id
                
                # Always create display queue
                self.display_queues[camera_id] = queue.Queue(maxsize=self.max_display_queue_size)
                
                # CRITICAL: Only create save queue if image saving is enabled
                if self._is_image_saving_enabled():
                    self.save_queues[camera_id] = queue.Queue(maxsize=self.max_save_queue_size)
                    self.logger.debug(f"Created save queue for {cam_info.display_name} (image saving enabled)")
                else:
                    self.logger.debug(f"Skipped save queue for {cam_info.display_name} (image saving disabled)")
                
                # Initialize debug counters
                self.debug_frame_counters[camera_id] = 0
                
                self.logger.debug(f"Created queues for {cam_info.display_name}")
            
            # Initialize ImageSaver if available and enabled
            if self.image_saver and self._is_image_saving_enabled():
                if not self.image_saver.initialize_save_system():
                    self.logger.warning("Failed to initialize ImageSaver - image saving will be disabled")
                else:
                    self.logger.info("ImageSaver system initialized")
            elif self.image_saver:
                self.logger.info("ImageSaver available but disabled in configuration")
            
            # Initialize VideoStreamer if available and enabled
            if self.video_streamer:
                if hasattr(self.video_streamer, 'is_video_streaming_enabled') and self.video_streamer.is_video_streaming_enabled():
                    if not self.video_streamer.initialize_video_system():
                        self.logger.warning("Failed to initialize VideoStreamer - video streaming will be disabled")
                    else:
                        self.logger.info("VideoStreamer system initialized")
                else:
                    self.logger.info("VideoStreamer available but disabled in configuration")
            
            # Initialize statistics
            self.stats.reset()
            self.stats.start_time = time.time()
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to initialize streaming: {e}")
            import traceback
            self.logger.debug(f"Streaming init traceback:\n{traceback.format_exc()}")
            return False
    
    def start_streaming(self) -> bool:
        """Start high-performance streaming for all cameras"""
        try:
            if self.is_streaming:
                self.logger.warning("Streaming already active")
                return True
            
            if not self.camera_manager.is_system_ready():
                self.logger.error("Camera system not ready for streaming")
                return False
            
            # Initialize streaming system
            if not self.initialize_streaming():
                self.logger.error("Failed to initialize streaming system")
                return False
            
            # Start video streaming if enabled
            if (self.video_streamer and 
                hasattr(self.video_streamer, 'is_video_streaming_enabled') and 
                self.video_streamer.is_video_streaming_enabled()):
                if not self.video_streamer.start_video_streaming():
                    self.logger.warning("Failed to start video streaming")
                else:
                    self.logger.info("Video streaming started successfully")

            if (self.lcm_publisher and 
                hasattr(self.lcm_publisher, 'is_lcm_enabled') and 
                self.lcm_publisher.is_lcm_enabled()):
                
                # First initialize the LCM system if not already done
                if not self.lcm_publisher.is_active:
                    self.logger.info("Initializing LCM system...")
                    if not self.lcm_publisher.initialize_lcm_system():
                        self.logger.error("Failed to initialize LCM system")
                    else:
                        self.logger.info("LCM system initialized successfully")
                
                # Then start publishing
                if not self.lcm_publisher.start_lcm_publishing():
                    self.logger.warning("Failed to start LCM publishing")
                else:
                    self.logger.info("LCM publishing started successfully")
                                    
            self.is_streaming = True
            self.stop_event.clear()
            
            self.logger.info("Starting FIXED high-performance streaming...")
            
            # Start streaming for each configured camera
            cameras = self.camera_manager.get_all_cameras()
            streaming_cameras = []
            
            for cam_info in cameras:
                if cam_info.is_configured:
                    if self._start_camera_streaming(cam_info):
                        streaming_cameras.append(cam_info)
                    else:
                        self.logger.error(f"Failed to start streaming: {cam_info.display_name}")
                else:
                    self.logger.warning(f"Camera not configured: {cam_info.display_name}")
            
            if not streaming_cameras:
                self.logger.error("No cameras started streaming")
                self.is_streaming = False
                return False
            
            # Start coordinator threads
            self._start_coordinator_threads()
            
            # Show streaming summary
            trigger_cameras = [cam for cam in streaming_cameras if cam.trigger_enabled]
            self.logger.info(f"FIXED streaming started: {len(streaming_cameras)} cameras")
            
            if trigger_cameras:
                self.logger.info(f"External trigger mode: {len(trigger_cameras)} cameras configured")
                for cam in trigger_cameras:
                    self.logger.info(f"  {cam.display_name}: Trigger enabled")
            
            # CRITICAL: Log image saving status clearly
            image_saving_enabled = self._is_image_saving_enabled()
            if image_saving_enabled and self.image_saver and self.image_saver.is_active:
                self.logger.info(f"ImageSaver: enabled and active")
            elif image_saving_enabled:
                self.logger.warning(f"ImageSaver: enabled but not active")
            else:
                self.logger.info(f"ImageSaver: disabled")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start streaming: {e}")
            import traceback
            self.logger.debug(f"Streaming start traceback:\n{traceback.format_exc()}")
            self.stop_streaming()
            return False
    
    def _start_camera_streaming(self, cam_info: CameraInfo) -> bool:
        """Start streaming for individual camera"""
        try:
            camera = cam_info.camera
            buffer_count = cam_info.settings.buffer_count
            
            # Create FIXED frame handler
            frame_handler = self._create_fixed_frame_handler(cam_info)
            self.frame_handlers[cam_info.camera_id] = frame_handler
            
            # Start VmbPy streaming
            camera.start_streaming(
                handler=frame_handler,
                buffer_count=buffer_count
            )
            
            cam_info.is_streaming = True
            cam_info.last_fps_time = time.time()
            
            trigger_mode = "with trigger" if cam_info.trigger_enabled else "free-running"
            self.logger.info(f"Started streaming: {cam_info.display_name} ({trigger_mode})")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start camera streaming {cam_info.display_name}: {e}")
            import traceback
            self.logger.debug(f"Camera streaming traceback:\n{traceback.format_exc()}")
            return False
    
    def _create_fixed_frame_handler(self, cam_info: CameraInfo) -> Callable:
        """
        FIXED: Create frame handler with PROPER image saving control and VIDEO ROUTING
        
        CRITICAL FIXES:
        - Only route frames to save queues if image saving is EXPLICITLY enabled
        - Video streaming is handled separately through video streamer
        - FIXED video routing logic that actually works
        - Clear logging of frame routing decisions
        """
        def fixed_frame_handler(camera: Camera, stream, frame: Frame):
            current_time = time.time()
            
            if not VMBPY_AVAILABLE:
                return
            
            if frame.get_status() == vmbpy.FrameStatus.Complete:
                try:
                    # Update camera statistics
                    cam_info.frame_count += 1
                    cam_info.last_frame_time = current_time
                    
                    # Debug counter
                    self.debug_frame_counters[cam_info.camera_id] = self.debug_frame_counters.get(cam_info.camera_id, 0) + 1
                    
                    # Track trigger events if in trigger mode
                    if cam_info.trigger_enabled:
                        cam_info.trigger_count += 1
                        cam_info.last_trigger_time = current_time
                        self.stats.trigger_events += 1
                    
                    # Update FPS (lightweight - every 30 frames)
                    if cam_info.frame_count % 30 == 0:
                        with self.fps_lock:
                            if cam_info.last_fps_time > 0:
                                time_diff = current_time - cam_info.last_fps_time
                                cam_info.fps = 30.0 / time_diff
                            cam_info.last_fps_time = current_time
                    
                    # Get camera index
                    camera_index = self._get_camera_index_fixed(cam_info)
                    if camera_index is None:
                        self.logger.error(f"Could not find camera index for {cam_info.display_name}")
                        return
                    
                    # Create clean frame data package
                    frame_data = {
                        'frame': frame,
                        'cam_info': cam_info,
                        'camera_index': camera_index,
                        'timestamp': current_time,
                        'frame_id': cam_info.frame_count
                    }
                    
                    # Debug logging (reduced frequency)
                    if self.debug_frame_counters[cam_info.camera_id] % 60 == 0:
                        self.logger.debug(f"Frame handler {cam_info.display_name}: frame {cam_info.frame_count}, "
                                        f"camera_index {camera_index}, debug_count {self.debug_frame_counters[cam_info.camera_id]}")
                    
                    # CRITICAL: Check configuration BEFORE routing frames
                    display_enabled = self._is_camera_enabled_for_display_fixed(camera_index)
                    
                    # CRITICAL: Image saving only if EXPLICITLY enabled
                    image_saving_globally_enabled = self._is_image_saving_enabled()
                    save_enabled = (image_saving_globally_enabled and 
                                self.image_saver and 
                                self.image_saver.is_active and
                                self._is_camera_enabled_for_saving_fixed(camera_index))
                    
                    # Video streaming check 
                    video_enabled = False
                    if self.video_streamer:
                        try:
                            # Check if video streamer exists and is configured
                            has_video_enabled = hasattr(self.video_streamer, 'is_video_streaming_enabled')
                            is_video_enabled = has_video_enabled and self.video_streamer.is_video_streaming_enabled()
                            
                            has_is_streaming = hasattr(self.video_streamer, 'is_streaming')
                            is_actually_streaming = has_is_streaming and self.video_streamer.is_streaming
                            
                            has_camera_check = hasattr(self.video_streamer, '_is_camera_enabled_for_video')
                            camera_enabled = has_camera_check and self.video_streamer._is_camera_enabled_for_video(camera_index)
                            
                            video_enabled = is_video_enabled and is_actually_streaming and camera_enabled
                            
                            # DEBUG:  logging for troubleshooting (every 2 minutes worth of frames)
                            if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                self.logger.info(f"🎬 Video routing check for {cam_info.display_name}:")
                                self.logger.info(f"  video_streamer exists: {self.video_streamer is not None}")
                                self.logger.info(f"  is_video_streaming_enabled(): {is_video_enabled}")
                                self.logger.info(f"  is_streaming: {is_actually_streaming}")
                                self.logger.info(f"  camera_enabled_for_video({camera_index}): {camera_enabled}")
                                self.logger.info(f"  ➡️ Final video_enabled: {video_enabled}")
                                
                        except Exception as e:
                            self.logger.error(f"Video routing check error: {e}")
                            video_enabled = False
                    
                    frames_routed = 0
                    
                    # 1. DISPLAY queue routing (always available if enabled)
                    if display_enabled:
                        display_decimation = self._get_display_decimation()
                        
                        if cam_info.frame_count % display_decimation == 0:
                            try:
                                self.display_queues[cam_info.camera_id].put_nowait(frame_data.copy())
                                frames_routed += 1
                                
                                if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                    self.logger.debug(f"Routed frame to display queue: {cam_info.display_name}")
                                    
                            except queue.Full:
                                # Drop oldest display frame
                                try:
                                    self.display_queues[cam_info.camera_id].get_nowait()
                                    self.display_queues[cam_info.camera_id].put_nowait(frame_data.copy())
                                    self.stats.display_queue_overflows += 1
                                    
                                    if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                        self.logger.debug(f"Display queue overflow for {cam_info.display_name}")
                                        
                                except queue.Empty:
                                    pass
                    
                    # 2. IMAGE SAVE queue routing (ONLY if explicitly enabled)
                    if save_enabled:
                        save_decimation = self._get_save_decimation()
                        if cam_info.frame_count % save_decimation == 0:
                            try:
                                # Only put in save queue if it exists (created only when enabled)
                                if cam_info.camera_id in self.save_queues:
                                    self.save_queues[cam_info.camera_id].put_nowait(frame_data.copy())
                                    frames_routed += 1
                                    
                                    if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                        self.logger.debug(f"Routed frame to save queue: {cam_info.display_name}")
                                else:
                                    if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                        self.logger.debug(f"Save queue not available for {cam_info.display_name}")
                                        
                            except queue.Full:
                                self.stats.save_queue_overflows += 1
                                cam_info.dropped_frames += 1
                                
                                if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                                    self.logger.debug(f"Save queue overflow for {cam_info.display_name}")
                    
                    # 3. VIDEO streaming - FIXED LOGIC HERE!
                    if video_enabled:
                        try:
                            # Process frame for video streaming
                            processed_frame = self._process_frame_for_video(frame_data)
                            if processed_frame:
                                video_success = self.video_streamer.process_video_frame(processed_frame)
                                if video_success:
                                    frames_routed += 1
                                    
                                    if self.debug_frame_counters[cam_info.camera_id] % 60 == 0:
                                        self.logger.info(f"✅ Sent frame {cam_info.frame_count} to video streamer: {cam_info.display_name}")
                                else:
                                    if self.debug_frame_counters[cam_info.camera_id] % 60 == 0:
                                        self.logger.warning(f"❌ Video streamer rejected frame: {cam_info.display_name}")
                            else:
                                if self.debug_frame_counters[cam_info.camera_id] % 60 == 0:
                                    self.logger.warning(f"❌ Frame processing failed for video: {cam_info.display_name}")
                                    
                        except Exception as e:
                            self.logger.error(f"Video frame processing error for {cam_info.display_name}: {e}")
                    else:
                        if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                            self.logger.debug(f"Video not enabled for {cam_info.display_name}")
                    
                    # Update global statistics
                    self.stats.total_frames += 1
                    
                    # Enhanced debug summary with video info (every 2 minutes)
                    if self.debug_frame_counters[cam_info.camera_id] % 120 == 0:
                        queue_sizes = {
                            'display': self.display_queues[cam_info.camera_id].qsize(),
                            'save': self.save_queues[cam_info.camera_id].qsize() if cam_info.camera_id in self.save_queues else -1
                        }
                        self.logger.info(f"📊 Frame routing summary {cam_info.display_name}: "
                                        f"routed={frames_routed}, queues={queue_sizes}, "
                                        f"display_enabled={display_enabled}, save_enabled={save_enabled}, video_enabled={video_enabled}")
                    

                    # 4. LCM publishing 
                    lcm_enabled = False
                    if self.lcm_publisher:
                        try:
                            has_lcm_enabled = hasattr(self.lcm_publisher, 'is_lcm_enabled')
                            is_lcm_enabled = has_lcm_enabled and self.lcm_publisher.is_lcm_enabled()
                            
                            has_is_publishing = hasattr(self.lcm_publisher, 'is_publishing')
                            is_actually_publishing = has_is_publishing and self.lcm_publisher.is_publishing
                            
                            has_camera_check = hasattr(self.lcm_publisher, '_is_camera_enabled_for_lcm')
                            camera_enabled = has_camera_check and self.lcm_publisher._is_camera_enabled_for_lcm(camera_index)
                            
                            lcm_enabled = is_lcm_enabled and is_actually_publishing and camera_enabled

                        except Exception as e:
                            self.logger.error(f"LCM routing check error: {e}")
                            lcm_enabled = False
                    lcm_enabled = True
                    if lcm_enabled:
                        try:
                            # Use same processed frame as video
                            processed_frame = self._process_frame_for_video(frame_data)
                            if processed_frame:
                                self.logger.info("process_frame is not None")
                                lcm_success = self.lcm_publisher.process_lcm_frame(processed_frame)
                                if lcm_success:
                                    self.logger.info("lcm_success is not none")
                                    frames_routed += 1
                                    
                                    if self.debug_frame_counters[cam_info.camera_id] % 60 == 0:
                                        self.logger.info(f"✅ Sent frame {cam_info.frame_count} to LCM: {cam_info.display_name}")
                                        
                        except Exception as e:
                            self.logger.error(f"LCM frame processing error for {cam_info.display_name}: {e}")

                except Exception as e:
                    self.logger.error(f"Frame handler error for {cam_info.display_name}: {e}")
                    import traceback
                    self.logger.debug(f"Frame handler traceback:\n{traceback.format_exc()}")
                    cam_info.error_count += 1
                    self.stats.total_errors += 1
            else:
                # Handle frame errors
                cam_info.error_count += 1
                self.stats.total_errors += 1
                
                # Track trigger misses for triggered cameras
                if cam_info.trigger_enabled:
                    cam_info.trigger_missed += 1
                    self.stats.trigger_misses += 1
                    
                self.logger.debug(f"Frame error for {cam_info.display_name}: {frame.get_status()}")
            
            # Always requeue frame (critical for VmbPy)
            try:
                camera.queue_frame(frame)
            except Exception as e:
                self.logger.error(f"Frame requeue error for {cam_info.display_name}: {e}")
        
        return fixed_frame_handler
    
    def _get_camera_index_fixed(self, cam_info: CameraInfo) -> Optional[int]:
        """Get camera index with proper error handling"""
        try:
            cameras = self.camera_manager.get_all_cameras()
            for i, camera_info in enumerate(cameras):
                if camera_info.camera_id == cam_info.camera_id:
                    return i
            
            # Fallback: try by display name
            for i, camera_info in enumerate(cameras):
                if camera_info.display_name == cam_info.display_name:
                    self.logger.warning(f"Camera index found by display name for {cam_info.display_name}")
                    return i
            
            self.logger.error(f"Camera index not found for {cam_info.display_name} (ID: {cam_info.camera_id})")
            return None
            
        except Exception as e:
            self.logger.error(f"Error getting camera index for {cam_info.display_name}: {e}")
            return None
    
    def _process_frame_for_video(self, frame_data: Dict[str, Any]) -> Optional[ProcessedFrame]:
        """Process frame for video streaming"""
        try:
            if not self.frame_processor.validate_frame_data(frame_data):
                return None
            
            frame = frame_data['frame']
            cam_info = frame_data['cam_info']
            camera_index = frame_data['camera_index']
            frame_id = frame_data['frame_id']
            
            # Process frame specifically for video (might be different from save processing)
            processed_frame = self.frame_processor.process_frame_for_video(
                frame, cam_info, camera_index, frame_id,
                timestamp=frame_data['timestamp']
            )
            
            return processed_frame
            
        except Exception as e:
            self.logger.error(f"Video frame processing error: {e}")
            return None
    
    def _start_coordinator_threads(self):
        """Start coordinator threads for save operations and monitoring"""
        try:
            # CRITICAL: Only start save coordinator if image saving is enabled
            if (self._is_image_saving_enabled() and 
                self.image_saver and 
                self.image_saver.is_active and 
                self.config_manager.get_image_saving_config().get('async_saving', True)):
                self.save_coordinator_thread = threading.Thread(
                    target=self._save_coordinator_loop,
                    daemon=True,
                    name="SaveCoordinator"
                )
                self.save_coordinator_thread.start()
                self.logger.info("Save coordinator started (image saving enabled)")
            else:
                self.logger.info("Save coordinator NOT started (image saving disabled)")
            
            # Start performance monitoring
            if self.config_manager.get_system_config().get('performance_monitoring', True):
                self.stats_monitor_thread = threading.Thread(
                    target=self._performance_monitoring_loop,
                    daemon=True,
                    name="StatsMonitor"
                )
                self.stats_monitor_thread.start()
                self.logger.info("Performance monitor started")
                
        except Exception as e:
            self.logger.error(f"Failed to start coordinator threads: {e}")
            import traceback
            self.logger.debug(f"Coordinator start traceback:\n{traceback.format_exc()}")
    
    def _save_coordinator_loop(self):
        """FIXED save coordinator loop - only processes frames when image saving is enabled"""
        try:
            self.logger.info("Save coordinator loop started")
            
            while self.is_streaming and not self.stop_event.is_set():
                frames_processed = 0
                
                # CRITICAL: Double-check that image saving is still enabled
                if not self._is_image_saving_enabled():
                    self.logger.info("Image saving disabled during operation, save coordinator exiting")
                    break
                
                for cam_info in self.camera_manager.get_all_cameras():
                    # Only process if save queue exists for this camera
                    if cam_info.camera_id not in self.save_queues:
                        continue
                        
                    try:
                        # Process save frames (image saving only)
                        frame_data = self.save_queues[cam_info.camera_id].get_nowait()
                        
                        # Process frame for image saving
                        processed_frame = self._process_save_frame(frame_data)
                        
                        if processed_frame:
                            # Send to ImageSaver
                            if self.image_saver:
                                save_success = self.image_saver.process_save_frame(processed_frame)
                                if save_success:
                                    frames_processed += 1
                            
                    except queue.Empty:
                        continue
                    except Exception as e:
                        self.logger.error(f"Save coordinator error for {cam_info.display_name}: {e}")
                
                # Small sleep if no frames processed
                if frames_processed == 0:
                    time.sleep(0.01)
                
        except Exception as e:
            self.logger.error(f"Save coordinator error: {e}")
            import traceback
            self.logger.debug(f"Save coordinator traceback:\n{traceback.format_exc()}")
        finally:
            self.logger.info("Save coordinator loop finished")
    
    def _performance_monitoring_loop(self):
        """Performance monitoring loop with enhanced debugging"""
        stats_interval = self.config_manager.get_system_config().get('stats_interval', 5.0)
        
        self.logger.info(f"Performance monitoring started (interval: {stats_interval}s)")
        
        while self.is_streaming and not self.stop_event.is_set():
            time.sleep(stats_interval)
            
            if not self.is_streaming:
                break
            
            try:
                current_time = time.time()
                elapsed = current_time - self.stats.start_time
                
                # Calculate performance metrics
                total_frames = sum(cam.frame_count for cam in self.camera_manager.get_all_cameras())
                total_errors = sum(cam.error_count for cam in self.camera_manager.get_all_cameras())
                total_dropped = sum(cam.dropped_frames for cam in self.camera_manager.get_all_cameras())
                self.stats.avg_fps = total_frames / elapsed if elapsed > 0 else 0
                
                # Trigger statistics
                trigger_cameras = [cam for cam in self.camera_manager.get_all_cameras() if cam.trigger_enabled]
                total_triggers = sum(cam.trigger_count for cam in trigger_cameras)
                total_trigger_misses = sum(cam.trigger_missed for cam in trigger_cameras)
                
                # Queue statistics
                display_queue_sizes = [self.display_queues[cam.camera_id].qsize() 
                                     for cam in self.camera_manager.get_all_cameras()]
                save_queue_sizes = [self.save_queues[cam.camera_id].qsize() 
                                  for cam in self.camera_manager.get_all_cameras() 
                                  if cam.camera_id in self.save_queues]
                
                # Enhanced logging
                if trigger_cameras:
                    self.logger.info(f"PERFORMANCE: {elapsed:.1f}s uptime, {self.stats.avg_fps:.1f} avg FPS, "
                                   f"{total_frames} frames, {total_errors} errors, {total_dropped} dropped, "
                                   f"{total_triggers} triggers, {total_trigger_misses} trigger misses")
                else:
                    self.logger.info(f"PERFORMANCE: {elapsed:.1f}s uptime, {self.stats.avg_fps:.1f} avg FPS, "
                                   f"{total_frames} frames, {total_errors} errors, {total_dropped} dropped")
                
                self.logger.info(f"QUEUES: Display {display_queue_sizes}, Save {save_queue_sizes}, "
                               f"Overflows: D={self.stats.display_queue_overflows}, "
                               f"S={self.stats.save_queue_overflows}")
                
                # CRITICAL: Log image saving status clearly
                image_saving_enabled = self._is_image_saving_enabled()
                if image_saving_enabled and self.image_saver and self.image_saver.is_active:
                    save_stats = self.image_saver.get_save_statistics()
                    self.logger.info(f"IMAGESAVER: ENABLED - {save_stats['successful_saves']}/{save_stats['total_saves']} saves "
                                   f"({save_stats['success_rate']:.1f}% success), "
                                   f"{save_stats['avg_save_time_ms']:.1f}ms avg")
                else:
                    self.logger.info(f"IMAGESAVER: DISABLED")
                
                # VideoStreamer statistics
                if self.video_streamer and hasattr(self.video_streamer, 'get_video_statistics'):
                    try:
                        video_stats = self.video_streamer.get_video_statistics()
                        is_streaming = video_stats.get('is_streaming', False)
                        active_streams = video_stats.get('active_streams', 0)
                        hardware_accel = video_stats.get('hardware_acceleration', False)
                        
                        self.logger.info(f"VIDEOSTREAMER: Streaming={is_streaming}, "
                                    f"Streams={active_streams}, HW_Accel={hardware_accel}")
                    except Exception as e:
                        self.logger.debug(f"Video statistics error: {e}")
                
                # Debug: Per-camera frame routing
                for cam_info in self.camera_manager.get_all_cameras():
                    if cam_info.is_streaming:
                        debug_count = self.debug_frame_counters.get(cam_info.camera_id, 0)
                        display_queue_size = self.display_queues[cam_info.camera_id].qsize()
                        save_queue_size = self.save_queues[cam_info.camera_id].qsize() if cam_info.camera_id in self.save_queues else -1
                        
                        self.logger.debug(f"{cam_info.display_name}: {cam_info.fps:.1f} fps, "
                                        f"{cam_info.frame_count} frames, debug_frames: {debug_count}, "
                                        f"queues: D={display_queue_size}, S={save_queue_size}")
                
            except Exception as e:
                self.logger.error(f"Performance monitoring error: {e}")
                import traceback
                self.logger.debug(f"Performance monitoring traceback:\n{traceback.format_exc()}")
    
    def _process_save_frame(self, frame_data: Dict[str, Any]) -> Optional[ProcessedFrame]:
        """Process frame for saving using FrameProcessor"""
        try:
            if not self.frame_processor.validate_frame_data(frame_data):
                return None
            
            frame = frame_data['frame']
            cam_info = frame_data['cam_info']
            camera_index = frame_data['camera_index']
            frame_id = frame_data['frame_id']
            
            processed_frame = self.frame_processor.process_frame_for_save(
                frame, cam_info, camera_index, frame_id
            )
            
            return processed_frame
            
        except Exception as e:
            self.logger.error(f"Save frame processing error: {e}")
            return None
    
    def stop_streaming(self):
        """Stop streaming with proper cleanup"""
        if not self.is_streaming:
            return
        
        self.logger.info("Stopping FIXED streaming...")
        self.is_streaming = False
        self.stop_event.set()
        
        # Stop camera streaming first
        for cam_info in self.camera_manager.get_all_cameras():
            if cam_info.is_streaming:
                try:
                    cam_info.camera.stop_streaming()
                    cam_info.is_streaming = False
                    self.logger.info(f"Stopped streaming: {cam_info.display_name}")
                except Exception as e:
                    self.logger.error(f"Error stopping {cam_info.display_name}: {e}")

        # Stop video streaming
        if self.video_streamer and hasattr(self.video_streamer, 'is_streaming') and self.video_streamer.is_streaming:
            try:
                self.video_streamer.stop_video_streaming()
                self.logger.info("Video streaming stopped")
            except Exception as e:
                self.logger.error(f"Video streaming stop error: {e}")

        if self.lcm_publisher and hasattr(self.lcm_publisher, 'is_publishing') and self.lcm_publisher.is_publishing:
            try:
                self.lcm_publisher.stop_lcm_publishing()
                self.logger.info("LCM publishing stopped")
            except Exception as e:
                self.logger.error(f"LCM publishing stop error: {e}")
        
        # Give threads time to finish
        time.sleep(0.5)
        
        # Cleanup ImageSaver
        if self.image_saver and self.image_saver.is_active:
            try:
                self.image_saver.cleanup_save_system()
                self.logger.info("ImageSaver cleanup complete")
            except Exception as e:
                self.logger.error(f"ImageSaver cleanup error: {e}")
        
        # Cleanup VideoStreamer
        if self.video_streamer and hasattr(self.video_streamer, 'is_active') and self.video_streamer.is_active:
            try:
                self.video_streamer.cleanup_video_system()
                self.logger.info("VideoStreamer cleanup complete")
            except Exception as e:
                self.logger.error(f"VideoStreamer cleanup error: {e}")
        
        # Shutdown thread pools
        if self.display_executor:
            try:
                self.display_executor.shutdown(wait=False)
                self.logger.info("Display executor shutdown initiated")
            except Exception as e:
                self.logger.error(f"Display executor shutdown error: {e}")
        
        if self.save_executor:
            try:
                self.save_executor.shutdown(wait=False)
                self.logger.info("Save executor shutdown initiated")
            except Exception as e:
                self.logger.error(f"Save executor shutdown error: {e}")
        
        # Wait for coordinator threads to finish
        threads_to_wait = [
            (self.save_coordinator_thread, "SaveCoordinator"),
            (self.stats_monitor_thread, "StatsMonitor")
        ]
        
        for thread, name in threads_to_wait:
            if thread and thread.is_alive():
                try:
                    thread.join(timeout=2.0)
                    if thread.is_alive():
                        self.logger.warning(f"{name} thread did not stop cleanly")
                    else:
                        self.logger.info(f"{name} thread stopped")
                except Exception as e:
                    self.logger.error(f"Error joining {name} thread: {e}")
        
        # Clear queues
        self._clear_all_queues()
        
        self.logger.info("FIXED streaming stopped")
    
    def _clear_all_queues(self):
        """Clear all processing queues"""
        try:
            for q_dict in [self.display_queues, self.save_queues]:
                for camera_id in q_dict:
                    while not q_dict[camera_id].empty():
                        try:
                            q_dict[camera_id].get_nowait()
                        except queue.Empty:
                            break
            self.logger.debug("All queues cleared")
        except Exception as e:
            self.logger.error(f"Error clearing queues: {e}")
    
    # Helper methods for configuration queries
    def _is_camera_enabled_for_display_fixed(self, camera_index: int) -> bool:
        """Check if camera is enabled for display"""
        try:
            display_config = self.config_manager.get_display_config()
            camera_selection = display_config.get('cameras', 'all')
            
            if camera_selection == 'all':
                return True
            elif camera_selection == 'none':
                return False
            elif isinstance(camera_selection, list):
                return camera_index in camera_selection
            elif isinstance(camera_selection, int):
                return camera_index == camera_selection
            else:
                return True
        except Exception as e:
            self.logger.error(f"Error checking display camera selection: {e}")
            return True  # Default to enabled on error
    
    def _is_camera_enabled_for_saving_fixed(self, camera_index: int) -> bool:
        """Check if camera is enabled for saving"""
        try:
            # Delegate to ImageSaver if available
            if self.image_saver:
                return self.image_saver._is_camera_enabled_for_saving(camera_index)
            
            # Fallback to config check
            save_config = self.config_manager.get_image_saving_config()
            camera_selection = save_config.get('cameras', 'all')
            
            if camera_selection == 'all':
                return True
            elif camera_selection == 'none':
                return False
            elif isinstance(camera_selection, list):
                return camera_index in camera_selection
            elif isinstance(camera_selection, int):
                return camera_index == camera_selection
            else:
                return True
        except Exception as e:
            self.logger.error(f"Error checking save camera selection: {e}")
            return True  # Default to enabled on error
    
    def _is_image_saving_enabled(self) -> bool:
        """CRITICAL: Check if image saving is globally enabled"""
        try:
            # CRITICAL: Check the actual configuration flag
            image_config = self.config_manager.get_image_saving_config()
            enabled = image_config.get('enabled', False)
            
            if self.debug_frame_counters and any(count % 300 == 0 for count in self.debug_frame_counters.values()):
                self.logger.debug(f"Image saving enabled check: {enabled}")
            
            return enabled
            
        except Exception as e:
            self.logger.error(f"Error checking image saving enabled: {e}")
            return False
    
    def _get_display_decimation(self) -> int:
        """Get display decimation factor"""
        try:
            perf_mode = self.config_manager.get_config_section('cameras').get('performance_mode', {})
            return perf_mode.get('display_decimation', 1)
        except Exception as e:
            self.logger.error(f"Error getting display decimation: {e}")
            return 1
    
    def _get_save_decimation(self) -> int:
        """Get save decimation factor"""
        try:
            perf_mode = self.config_manager.get_config_section('cameras').get('performance_mode', {})
            return perf_mode.get('save_decimation', 1)
        except Exception as e:
            self.logger.error(f"Error getting save decimation: {e}")
            return 1
    
    def get_streaming_statistics(self) -> Dict[str, Any]:
        """Get comprehensive streaming statistics"""
        current_time = time.time()
        elapsed = current_time - self.stats.start_time
        
        # Calculate current performance
        total_frames = sum(cam.frame_count for cam in self.camera_manager.get_all_cameras())
        total_errors = sum(cam.error_count for cam in self.camera_manager.get_all_cameras())
        total_dropped = sum(cam.dropped_frames for cam in self.camera_manager.get_all_cameras())
        
        # Trigger statistics
        trigger_cameras = [cam for cam in self.camera_manager.get_all_cameras() if cam.trigger_enabled]
        total_triggers = sum(cam.trigger_count for cam in trigger_cameras)
        total_trigger_misses = sum(cam.trigger_missed for cam in trigger_cameras)
        
        # Queue status
        display_queue_sizes = {cam.camera_id: self.display_queues[cam.camera_id].qsize() 
                             for cam in self.camera_manager.get_all_cameras()}
        save_queue_sizes = {cam.camera_id: self.save_queues[cam.camera_id].qsize() 
                          for cam in self.camera_manager.get_all_cameras() 
                          if cam.camera_id in self.save_queues}
        
        # Per-camera statistics
        camera_stats = []
        for cam_info in self.camera_manager.get_all_cameras():
            cam_stat = {
                'display_name': cam_info.display_name,
                'camera_id': cam_info.camera_id,
                'is_streaming': cam_info.is_streaming,
                'trigger_enabled': cam_info.trigger_enabled,
                'frame_count': cam_info.frame_count,
                'fps': cam_info.fps,
                'error_count': cam_info.error_count,
                'dropped_frames': cam_info.dropped_frames,
                'trigger_count': cam_info.trigger_count,
                'trigger_missed': cam_info.trigger_missed,
                'display_queue_size': display_queue_sizes.get(cam_info.camera_id, 0),
                'save_queue_size': save_queue_sizes.get(cam_info.camera_id, -1),
                'debug_frame_count': self.debug_frame_counters.get(cam_info.camera_id, 0)
            }
            camera_stats.append(cam_stat)
        
        stats_dict = {
            'is_streaming': self.is_streaming,
            'elapsed_time': elapsed,
            'total_frames': total_frames,
            'total_errors': total_errors,
            'total_dropped': total_dropped,
            'avg_fps': total_frames / elapsed if elapsed > 0 else 0,
            'total_triggers': total_triggers,
            'total_trigger_misses': total_trigger_misses,
            'trigger_success_rate': ((total_triggers - total_trigger_misses) / max(1, total_triggers)) * 100,
            'display_queue_overflows': self.stats.display_queue_overflows,
            'save_queue_overflows': self.stats.save_queue_overflows,
            'threading': {
                'display_workers': self.display_worker_threads,
                'save_workers': self.save_worker_threads,
                'max_display_queue': self.max_display_queue_size,
                'max_save_queue': self.max_save_queue_size
            },
            'frame_processor_stats': self.frame_processor.get_processing_statistics(),
            'cameras': camera_stats
        }
        
        # Add ImageSaver statistics if available
        if self.image_saver:
            stats_dict['image_saver_stats'] = self.image_saver.get_save_statistics()

        # Add VideoStreamer statistics if available
        if self.video_streamer and hasattr(self.video_streamer, 'get_video_statistics'):
            stats_dict['video_streaming'] = self.video_streamer.get_video_statistics()
        
        return stats_dict
    
    def update_configuration(self):
        """Update streaming configuration from config manager"""
        try:
            # Update threading configuration
            self._setup_threading_config()
            
            # Update frame processor configuration
            self.frame_processor.update_configuration()
            
            # Update streaming configuration
            self.streaming_config = self.config_manager.get_streaming_config()
            
            # Update ImageSaver configuration if available
            if self.image_saver:
                self.image_saver.update_configuration()
            
            # Update VideoStreamer configuration if available
            if self.video_streamer and hasattr(self.video_streamer, 'update_configuration'):
                self.video_streamer.update_configuration()
            
            self.logger.info("FIXED StreamingManager configuration updated")
            
        except Exception as e:
            self.logger.error(f"Configuration update failed: {e}")
    
    # ImageSaver integration methods
    def toggle_image_saving(self) -> bool:
        """Toggle image saving on/off"""
        try:
            current_state = self._is_image_saving_enabled()
            
            if current_state:
                # Disable image saving
                self.config_manager.config['image_saving']['enabled'] = False
                self.logger.info("Image saving disabled")
                return True
            else:
                # Enable image saving
                self.config_manager.config['image_saving']['enabled'] = True
                self.logger.info("Image saving enabled")
                
                # If streaming is active, need to restart to create save queues
                if self.is_streaming:
                    self.logger.warning("Image saving enabled during streaming - restart required for full effect")
                
                return True
                
        except Exception as e:
            self.logger.error(f"Toggle image saving error: {e}")
            return False
    
    def set_save_cameras(self, selection) -> bool:
        """Set which cameras should save images"""
        try:
            if self.image_saver:
                return self.image_saver.set_save_cameras(selection)
            else:
                # Fallback to config update
                self.config_manager.config['image_saving']['cameras'] = selection
                self.logger.info(f"Save cameras set to: {selection} (ImageSaver not available)")
                return True
        except Exception as e:
            self.logger.error(f"Error setting save cameras: {e}")
            return False
    
    # VideoStreamer integration methods
    def toggle_video_streaming(self) -> bool:
        """Toggle video streaming on/off"""
        try:
            if self.video_streamer and hasattr(self.video_streamer, 'toggle_video_streaming'):
                result = self.video_streamer.toggle_video_streaming()
                if result:
                    if (hasattr(self.video_streamer, 'is_video_streaming_enabled') and 
                        self.video_streamer.is_video_streaming_enabled()):
                        # Start video streaming if system is already running
                        if self.is_streaming:
                            self.video_streamer.start_video_streaming()
                    else:
                        # Stop video streaming
                        if hasattr(self.video_streamer, 'is_streaming') and self.video_streamer.is_streaming:
                            self.video_streamer.stop_video_streaming()
                return result
            return False
        except Exception as e:
            self.logger.error(f"Toggle video streaming error: {e}")
            return False

    def set_video_cameras(self, selection) -> bool:
        """Set which cameras should stream video"""
        try:
            if self.video_streamer and hasattr(self.video_streamer, 'set_video_cameras'):
                return self.video_streamer.set_video_cameras(selection)
            return False
        except Exception as e:
            self.logger.error(f"Error setting video cameras: {e}")
            return False

    def get_rtsp_urls(self) -> List[str]:
        """Get active RTSP streaming URLs"""
        try:
            if self.video_streamer and hasattr(self.video_streamer, 'get_rtsp_urls'):
                return self.video_streamer.get_rtsp_urls()
            return []
        except Exception as e:
            self.logger.error(f"Error getting RTSP URLs: {e}")
            return []
    
    # Status methods
    def is_streaming_active(self) -> bool:
        """Check if streaming is currently active"""
        return self.is_streaming
    
    def get_active_camera_count(self) -> int:
        """Get number of cameras currently streaming"""
        return sum(1 for cam in self.camera_manager.get_all_cameras() if cam.is_streaming)
    
    def has_image_saver(self) -> bool:
        """Check if ImageSaver is available and active"""
        return self.image_saver is not None and self.image_saver.is_active