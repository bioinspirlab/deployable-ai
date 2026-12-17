"""
LCMPublisher Module for VmbPy Multi-Camera Driver

Broadcasts camera frames over LCM (Lightweight Communications and Marshalling)
using the mwt.image_t message format.

Features:
- Asynchronous publishing with queue management
- Format conversion to LCM-compatible pixel formats
- Per-camera channels (UMANTA_{Camera_ID})
- Configurable decimation and camera selection
- Performance monitoring and statistics
- Raw Bayer and debayered image support
"""

import sys
import os
import time
import threading
import queue
import logging
from typing import Dict, List, Optional, Any
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum

import numpy as np
import cv2

# Add mwt-lcm-types to Python path
# Go up one directory from triton/ to reach the main repo root
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
mwt_path = os.path.join(parent_dir, 'mwt-lcm-types')
if os.path.exists(mwt_path):
    sys.path.insert(0, mwt_path)
else:
    # Fallback for different execution contexts
    alt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mwt-lcm-types')
    if os.path.exists(alt_path):
        sys.path.insert(0, alt_path)

try:
    import lcm
    from mwt import image_t
    LCM_AVAILABLE = True
except ImportError:
    LCM_AVAILABLE = False
    class image_t:
        pass

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import ProcessedFrame, ProcessingTarget


class PixelFormatMapper:
    """Maps VmbPy pixel formats to LCM pixel format constants"""
    
    # Mapping from VmbPy format strings to LCM constants
    FORMAT_MAP = {
        # Bayer formats
        'BayerRG8': image_t.PIXEL_FORMAT_BAYER_RGGB if LCM_AVAILABLE else 0,
        'BayerGB8': image_t.PIXEL_FORMAT_BAYER_GBRG if LCM_AVAILABLE else 0,
        'BayerGR8': image_t.PIXEL_FORMAT_BAYER_GRBG if LCM_AVAILABLE else 0,
        'BayerBG8': image_t.PIXEL_FORMAT_BAYER_BGGR if LCM_AVAILABLE else 0,
        
        # Grayscale
        'Mono8': image_t.PIXEL_FORMAT_GRAY if LCM_AVAILABLE else 0,
        
        # Color formats
        'RGB8': image_t.PIXEL_FORMAT_RGB if LCM_AVAILABLE else 0,
        'BGR8': image_t.PIXEL_FORMAT_BGR if LCM_AVAILABLE else 0,
        'Rgb8': image_t.PIXEL_FORMAT_RGB if LCM_AVAILABLE else 0,
        'Bgr8': image_t.PIXEL_FORMAT_BGR if LCM_AVAILABLE else 0,
        
        # Default for unknown formats
        'Unknown': image_t.PIXEL_FORMAT_INVALID if LCM_AVAILABLE else -2
    }
    
    @classmethod
    def get_lcm_format(cls, vmbpy_format: str) -> int:
        """Convert VmbPy format string to LCM pixel format constant"""
        # Handle None or empty
        if not vmbpy_format:
            return image_t.PIXEL_FORMAT_INVALID if LCM_AVAILABLE else -2
            
        # Direct lookup
        if vmbpy_format in cls.FORMAT_MAP:
            return cls.FORMAT_MAP[vmbpy_format]
        
        # Handle variations (e.g., "BayerRG" without bit depth)
        for key, value in cls.FORMAT_MAP.items():
            if vmbpy_format.startswith(key[:-1]):  # Remove trailing digit
                return value
        
        # Default for unknown
        return image_t.PIXEL_FORMAT_INVALID


@dataclass
class LCMPublishJob:
    """Container for LCM publish job data"""
    camera_info: CameraInfo
    camera_index: int
    frame_id: int
    timestamp: float
    pixel_format: str
    image_data: np.ndarray
    width: int
    height: int
    is_raw: bool = False
    channel_name: str = ""


class LCMPublisher:
    """
    High-performance LCM publisher for multi-camera system.
    
    Broadcasts camera frames over LCM network using mwt.image_t format
    with asynchronous publishing and queue management.
    """
    
    def __init__(self, config_manager: ConfigurationManager,
                 camera_manager: CameraManager):
        self.config_manager = config_manager
        self.camera_manager = camera_manager
        self.logger = self._setup_logger()
        
        # Check LCM availability
        if not LCM_AVAILABLE:
            self.logger.error("LCM not available - LCM publishing will be disabled")
            self.is_available = False
            self.enabled = False
            return
        else:
            self.is_available = True
        
        # Configuration
        self.lcm_config = self.config_manager.get_config_section('lcm_publishing')
        self.update_configuration()
        
        # LCM instance
        self.lcm = None
        self.lcm_thread = None
        
        # Channel mapping: camera_id -> channel_name
        self.channels: Dict[str, str] = {}
        self._setup_channels()
        
        # Publishing queues
        self.publish_queues: Dict[str, queue.Queue] = {}
        self.max_queue_size = self.lcm_config.get('queue_size', 10)
        
        # Threading
        self.publish_executor: Optional[ThreadPoolExecutor] = None
        self.publisher_threads: Dict[str, threading.Thread] = {}
        
        # State
        self.is_active = False
        self.is_publishing = False
        self.stop_event = threading.Event()
        
        # Statistics
        self.stats = {
            'total_frames_queued': 0,
            'total_frames_published': 0,
            'total_publish_errors': 0,
            'queue_overflows': 0,
            'avg_publish_time': 0.0,
            'start_time': time.time(),
            'total_bytes_published': 0,
            'total_bytes_uncompressed': 0,
        }
        
        # Per-camera statistics
        self.camera_stats: Dict[str, Dict[str, Any]] = {}
        self._init_camera_stats()
        
        self.logger.info("LCMPublisher initialized")
        self.logger.info(f"LCM available: {self.is_available}")
        
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for LCM publisher"""
        logger = logging.getLogger('LCMPublisher')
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
    
    def update_configuration(self):
        """Update configuration from config manager"""
        try:
            # Reload config
            self.lcm_config = self.config_manager.get_config_section('lcm_publishing')
            
            # Update settings
            self.enabled = self.lcm_config.get('enabled', False)
            self.publish_raw = self.lcm_config.get('publish_raw', False)
            self.publish_debayered = self.lcm_config.get('publish_debayered', True)
            self.decimation = self.lcm_config.get('decimation', 1)
            self.max_queue_size = self.lcm_config.get('queue_size', 10)
            self.publish_mjpeg = self.lcm_config.get('publish_mjpeg', False)
            self.mjpeg_quality = max(1, min(100, self.lcm_config.get('mjpeg_quality', 90)))

            self.logger.debug("LCMPublisher configuration updated")
            self.logger.debug(f"  Enabled: {self.enabled}")
            self.logger.debug(f"  Publish raw: {self.publish_raw}")
            self.logger.debug(f"  Publish debayered: {self.publish_debayered}")
            self.logger.debug(f"  Decimation: {self.decimation}")
            self.logger.debug(f"  MJPEG compression: {self.publish_mjpeg} (quality={self.mjpeg_quality})")
            
        except Exception as e:
            self.logger.error(f"Configuration update failed: {e}")
    
    def _setup_channels(self):
        """Setup LCM channel names for each camera"""
        try:
            cameras = self.camera_manager.get_all_cameras()
            
            for cam_info in cameras:
                # Extract last 6 characters of camera ID for channel name
                camera_id_suffix = cam_info.camera_id[-6:] if len(cam_info.camera_id) > 6 else cam_info.camera_id
                channel_name = f"UMANTA_{camera_id_suffix}"
                
                self.channels[cam_info.camera_id] = channel_name
                self.logger.info(f"LCM channel for {cam_info.display_name}: {channel_name}")
                
        except Exception as e:
            self.logger.error(f"Failed to setup channels: {e}")
    
    def _init_camera_stats(self):
        """Initialize per-camera statistics"""
        for cam_info in self.camera_manager.get_all_cameras():
            self.camera_stats[cam_info.camera_id] = {
                'frames_queued': 0,
                'frames_published': 0,
                'publish_errors': 0,
                'last_publish_time': 0.0,
                'avg_publish_time': 0.0
            }
    
    def initialize_lcm_system(self) -> bool:
        """Initialize LCM publishing system"""
        try:
            if not self.is_available:
                self.logger.warning("LCM not available, cannot initialize")
                return False
                
            if self.is_active:
                self.logger.warning("LCM system already active")
                return True
            
            self.logger.info("Initializing LCM publishing system...")
            
            # Create LCM instance
            #self.lcm = lcm.LCM()
            #if not self.lcm.good():
            #    self.logger.error("Failed to create LCM instance")
             #   return False
            
            # Create LCM instance
            try:
                lcm_url = "udpm://239.255.76.67:7667?ttl=0&recv_buf_size=134217728"
                #self.logger.info(f"creating LCM instance with URL: (lcm_url)")
                self.lcm = lcm.LCM(lcm_url)
                # Test LCM by getting file descriptor - this will throw if LCM init failed
                self.lcm.fileno()
                self.logger.info("LCM instance created successfully")
            except Exception as e:
                self.logger.error(f"Failed to create LCM instance: {e}")
                self.logger.error("Make sure LCM is properly installed and network is configured")
                self.logger.error("Try setting: export LCM_DEFAULT_URL=udpm://239.255.76.67:7667?ttl=1")
                return False
            
            # Create publish queues for each camera
            for cam_info in self.camera_manager.get_all_cameras():
                camera_id = cam_info.camera_id
                self.publish_queues[camera_id] = queue.Queue(maxsize=self.max_queue_size)
                self.logger.debug(f"Created publish queue for {cam_info.display_name}")
            
            # Create thread pool for publishers
            self.publish_executor = ThreadPoolExecutor(
                max_workers=len(self.channels),
                thread_name_prefix="LCMPublisher"
            )
            
            # Start LCM handler thread
            self.lcm_thread = threading.Thread(
                target=self._lcm_handler_loop,
                daemon=True,
                name="LCMHandler"
            )
            self.lcm_thread.start()
            
            # Reset statistics
            self.stats['start_time'] = time.time()
            
            self.is_active = True
            self.logger.info(f"LCM publishing system initialized with {len(self.channels)} channels")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to initialize LCM system: {e}")
            return False
    
    def start_lcm_publishing(self) -> bool:
        """Start LCM publishing for configured cameras"""
        try:
            if not self.is_active:
                self.logger.error("LCM system not initialized")
                return False
                
            if self.is_publishing:
                self.logger.warning("LCM publishing already active")
                return True
            
            self.logger.info("Starting LCM publishing...")
            self.is_publishing = True
            self.stop_event.clear()
            
            # Start publisher thread for each camera
            cameras_to_publish = self._get_cameras_to_publish()
            
            for camera_index in cameras_to_publish:
                cameras = self.camera_manager.get_all_cameras()
                if camera_index < len(cameras):
                    cam_info = cameras[camera_index]
                    
                    publisher_thread = threading.Thread(
                        target=self._publisher_loop,
                        args=(cam_info.camera_id,),
                        daemon=True,
                        name=f"LCMPub_{cam_info.display_name}"
                    )
                    publisher_thread.start()
                    self.publisher_threads[cam_info.camera_id] = publisher_thread
                    
                    self.logger.info(f"Started LCM publisher for {cam_info.display_name} on {self.channels[cam_info.camera_id]}")
            
            self.logger.info(f"LCM publishing started for {len(self.publisher_threads)} cameras")
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start LCM publishing: {e}")
            self.is_publishing = False
            return False
    
    def process_lcm_frame(self, processed_frame: ProcessedFrame) -> bool:
        """
        Process a frame for LCM publishing by adding to queue.
        
        Args:
            processed_frame: ProcessedFrame from FrameProcessor
            
        Returns:
            bool: True if frame was queued successfully
            """
        try:
            self.logger.debug(f"Processing LCM frame {processed_frame.frame_id} from {processed_frame.camera_info.display_name}")
            if not self.is_publishing:
                self.logger.debug("LCM publishing not active yet")
                return False
                
            if not self.enabled:
                self.logger.debug("LCM publishing not enabled")
                return False
            
            if processed_frame.error_message:
                self.logger.debug(f"Skipping frame with error: {processed_frame.error_message}")
                return False
            
            # Check decimation
            if processed_frame.frame_id % self.decimation != 0:
                return False
            
            # Check if this camera is enabled for LCM
            if not self._is_camera_enabled_for_lcm(processed_frame.camera_index):
                return False
            
            # Create publish job
            publish_job = self._create_publish_job(processed_frame)
            if not publish_job:
                return False
            
            # Queue for publishing
            camera_id = processed_frame.camera_info.camera_id
            
            # Check if queue exists for this camera
            if camera_id not in self.publish_queues:
                self.logger.error(f"No publish queue for camera {camera_id}")
                self.logger.debug(f"Available queues: {list(self.publish_queues.keys())}")
                return False
            
            self.logger.debug(f"Queuing frame {processed_frame.frame_id} for {camera_id}, queue size: {self.publish_queues[camera_id].qsize()}")

            try:
                self.publish_queues[camera_id].put_nowait(publish_job)
                self.stats['total_frames_queued'] += 1
                self.camera_stats[camera_id]['frames_queued'] += 1
                self.logger.debug(f"✅ Frame {processed_frame.frame_id} queued successfully, total queued: {self.stats['total_frames_queued']}")

                return True
                
            except queue.Full:
                self.stats['queue_overflows'] += 1
                self.logger.debug(f"LCM queue full for {processed_frame.camera_info.display_name}")
                return False
                
        except Exception as e:
            self.logger.error(f"Error processing LCM frame: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            return False
        
    def force_enable_lcm(self):
        """Force enable LCM publishing for testing"""
        self.enabled = True
        self.lcm_config['enabled'] = True
        self.logger.info("LCM publishing force-enabled")
    
    def _create_publish_job(self, processed_frame: ProcessedFrame) -> Optional[LCMPublishJob]:
        """Create LCM publish job from processed frame"""
        try:
            camera_id = processed_frame.camera_info.camera_id
            channel_name = self.channels.get(camera_id, f"UMANTA_{camera_id}")
            
            # Determine which image to publish
            image_data = None
            is_raw = False
            
            # Handle Bayer formats
            if 'Bayer' in processed_frame.pixel_format:
                if self.publish_raw and processed_frame.raw_data is not None:
                    # Publish raw Bayer data
                    image_data = processed_frame.raw_data
                    if len(image_data.shape) == 3:
                        image_data = image_data[:, :, 0]  # Ensure 2D for Bayer
                    is_raw = True
                    
                elif self.publish_debayered and processed_frame.processed_image is not None:
                    # Publish debayered RGB/BGR
                    image_data = processed_frame.processed_image
                    is_raw = False
            else:
                # Non-Bayer formats
                if processed_frame.processed_image is not None:
                    image_data = processed_frame.processed_image
                elif processed_frame.raw_data is not None:
                    image_data = processed_frame.raw_data
            
            if image_data is None:
                self.logger.debug(f"No image data available for LCM publish")
                return None
            
            # Create publish job
            publish_job = LCMPublishJob(
                camera_info=processed_frame.camera_info,
                camera_index=processed_frame.camera_index,
                frame_id=processed_frame.frame_id,
                timestamp=processed_frame.timestamp,
                pixel_format=processed_frame.pixel_format,
                image_data=image_data.copy(),
                width=processed_frame.width,
                height=processed_frame.height,
                is_raw=is_raw,
                channel_name=channel_name
            )
            
            return publish_job
            
        except Exception as e:
            self.logger.error(f"Error creating publish job: {e}")
            return None
    
    def _publisher_loop(self, camera_id: str):
        """Publisher loop for a specific camera"""
        try:
            self.logger.debug(f"Publisher loop started for camera {camera_id}")
            frames_processed = 0
            
            while self.is_publishing and not self.stop_event.is_set():
                try:
                    # Log queue check
                    queue_size = self.publish_queues[camera_id].qsize()
                    if queue_size > 0:
                        self.logger.debug(f"Queue has {queue_size} frames waiting")
                    
                    # Get publish job from queue
                    publish_job = self.publish_queues[camera_id].get(timeout=1.0)
                    frames_processed += 1
                    self.logger.debug(f"🔄 Got frame {publish_job.frame_id} from queue (#{frames_processed})")
                    
                    # Convert and publish
                    start_time = time.time()
                    success = self._publish_frame(publish_job)
                    publish_time = time.time() - start_time
                    
                    if success:
                        self.stats['total_frames_published'] += 1
                        self.camera_stats[camera_id]['frames_published'] += 1
                        self._update_avg_publish_time(camera_id, publish_time)
                        self.logger.debug(f"✅ Published frame {publish_job.frame_id}, total published: {self.stats['total_frames_published']}")
                    else:
                        self.stats['total_publish_errors'] += 1
                        self.camera_stats[camera_id]['publish_errors'] += 1
                        self.logger.error(f"❌ Failed to publish frame {publish_job.frame_id}")
                        
                except queue.Empty:
                    # Log periodically that we're waiting
                    if frames_processed > 0 and frames_processed % 10 == 0:
                        self.logger.debug(f"Waiting for frames... (processed {frames_processed} so far)")
                    continue
        except Exception as e:
            self.logger.error(f"Publisher loop error: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            time.sleep(0.01)
    
    def _publish_frame(self, publish_job: LCMPublishJob) -> bool:
        """Convert frame to LCM format and publish"""
        try:
            self.logger.debug(f"Publishing frame {publish_job.frame_id} on channel {publish_job.channel_name}")
            
            # Create LCM image message
            lcm_image = self._convert_to_lcm_image(publish_job)
            if not lcm_image:
                self.logger.error("Failed to convert image to LCM format")
                return False
            
            # Log message details
            self.logger.debug(f"LCM message: {lcm_image.width}x{lcm_image.height}, "
                            f"format: {lcm_image.pixelformat}, size: {lcm_image.size}")
            
            # Track byte stats for A/B size comparison
            self.stats['total_bytes_published'] += lcm_image.size
            self.stats['total_bytes_uncompressed'] += publish_job.image_data.nbytes

            # Publish on LCM
            self.lcm.publish(publish_job.channel_name, lcm_image.encode())

            # Always log first few publishes
            if publish_job.frame_id < 5 or publish_job.frame_id % 60 == 0:
                self.logger.debug(f"📡 Published frame {publish_job.frame_id} on {publish_job.channel_name}")

            return True
            
        except Exception as e:
            self.logger.error(f"Error publishing frame: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            return False
    
    def _convert_to_lcm_image(self, publish_job: LCMPublishJob) -> Optional[image_t]:
        """Convert publish job to LCM image_t message"""
        try:
            msg = image_t()

            # Timestamp in microseconds
            msg.utime = int(publish_job.timestamp * 1e6)

            image_data = publish_job.image_data

            if len(image_data.shape) == 2:
                msg.height, msg.width = image_data.shape
                channels = 1
            elif len(image_data.shape) == 3:
                msg.height, msg.width, channels = image_data.shape
            else:
                self.logger.error(f"Unsupported image shape: {image_data.shape}")
                return None

            # MJPEG compression path — only for debayered (non-raw) frames
            if self.publish_mjpeg and not publish_job.is_raw:
                encode_params = [cv2.IMWRITE_JPEG_QUALITY, self.mjpeg_quality]
                success, encoded = cv2.imencode('.jpg', image_data, encode_params)
                if not success:
                    self.logger.error("JPEG encoding failed, falling back to uncompressed")
                else:
                    msg.row_stride = 0  # not meaningful for compressed data
                    msg.pixelformat = image_t.PIXEL_FORMAT_MJPEG
                    msg.data = encoded.tobytes()
                    msg.size = len(msg.data)
                    return msg

            # Uncompressed path
            msg.row_stride = msg.width if channels == 1 else msg.width * channels

            if publish_job.is_raw and 'Bayer' in publish_job.pixel_format:
                msg.pixelformat = PixelFormatMapper.get_lcm_format(publish_job.pixel_format)
            else:
                if channels == 1:
                    msg.pixelformat = image_t.PIXEL_FORMAT_GRAY
                elif channels == 3:
                    msg.pixelformat = image_t.PIXEL_FORMAT_BGR
                else:
                    msg.pixelformat = image_t.PIXEL_FORMAT_INVALID

            msg.data = image_data.tobytes()
            msg.size = len(msg.data)

            return msg

        except Exception as e:
            self.logger.error(f"Error converting to LCM format: {e}")
            return None
    
    def _lcm_handler_loop(self):
        """LCM handler loop for processing incoming messages (if needed)"""
        try:
            self.logger.debug("LCM handler loop started")
            
            while self.is_active and not self.stop_event.is_set():
                # Handle LCM with timeout
                rfds, wfds, efds = self.lcm.fileno(), [], []
                import select
                
                # Use select with timeout
                readable, _, _ = select.select([rfds], wfds, efds, 0.1)
                
                if readable:
                    self.lcm.handle()
                    
        except Exception as e:
            self.logger.error(f"LCM handler loop error: {e}")
        finally:
            self.logger.debug("LCM handler loop ended")
    
    def _update_avg_publish_time(self, camera_id: str, publish_time: float):
        """Update average publish time for a camera"""
        stats = self.camera_stats[camera_id]
        if stats['avg_publish_time'] == 0.0:
            stats['avg_publish_time'] = publish_time
        else:
            # Exponential moving average
            alpha = 0.1
            stats['avg_publish_time'] = alpha * publish_time + (1 - alpha) * stats['avg_publish_time']
        
        # Update global average
        total_avg = sum(s['avg_publish_time'] for s in self.camera_stats.values())
        self.stats['avg_publish_time'] = total_avg / max(1, len(self.camera_stats))
    
    def _get_cameras_to_publish(self) -> List[int]:
        """Get list of camera indices that should publish to LCM"""
        camera_selection = self.lcm_config.get('cameras', 'all')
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
    
    def _is_camera_enabled_for_lcm(self, camera_index: int) -> bool:
        """Check if camera is enabled for LCM publishing"""
        cameras_to_publish = self._get_cameras_to_publish()
        return camera_index in cameras_to_publish
    
    def get_lcm_statistics(self) -> Dict[str, Any]:
        """Get comprehensive LCM publishing statistics"""
        current_time = time.time()
        elapsed = current_time - self.stats['start_time']
        
        bytes_pub = self.stats['total_bytes_published']
        bytes_raw = self.stats['total_bytes_uncompressed']
        compression_ratio = bytes_raw / bytes_pub if bytes_pub > 0 else 1.0

        return {
            'is_active': self.is_active,
            'is_publishing': self.is_publishing,
            'is_available': self.is_available,
            'elapsed_time': elapsed,
            'total_frames_queued': self.stats['total_frames_queued'],
            'total_frames_published': self.stats['total_frames_published'],
            'total_publish_errors': self.stats['total_publish_errors'],
            'queue_overflows': self.stats['queue_overflows'],
            'publish_rate': self.stats['total_frames_published'] / max(1, elapsed),
            'avg_publish_time_ms': self.stats['avg_publish_time'] * 1000,
            'enabled_cameras': len(self._get_cameras_to_publish()),
            'channels': list(self.channels.values()),
            'cameras': self.camera_stats,
            'publish_mjpeg': self.publish_mjpeg,
            'mjpeg_quality': self.mjpeg_quality,
            'total_bytes_published': bytes_pub,
            'total_bytes_uncompressed': bytes_raw,
            'compression_ratio': compression_ratio,
            'data_rate_MBps': bytes_pub / max(1, elapsed) / 1e6,
        }
    
    def set_lcm_cameras(self, selection) -> bool:
        """Set which cameras should publish to LCM"""
        try:
            old_selection = self.lcm_config.get('cameras', 'all')
            self.lcm_config['cameras'] = selection
            
            # Update config manager
            if 'lcm_publishing' not in self.config_manager.config:
                self.config_manager.config['lcm_publishing'] = {}
            self.config_manager.config['lcm_publishing']['cameras'] = selection
            
            selected_cameras = self._get_cameras_to_publish()
            camera_names = []
            cameras = self.camera_manager.get_all_cameras()
            for i in selected_cameras:
                if i < len(cameras):
                    camera_names.append(cameras[i].display_name)
            
            self.logger.info(f"LCM cameras changed from '{old_selection}' to '{selection}': {camera_names}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error setting LCM cameras: {e}")
            return False
    
    def enable_lcm_publishing(self) -> bool:
        """Enable LCM publishing"""
        try:
            self.lcm_config['enabled'] = True
            if 'lcm_publishing' not in self.config_manager.config:
                self.config_manager.config['lcm_publishing'] = {}
            self.config_manager.config['lcm_publishing']['enabled'] = True
            self.enabled = True
            self.logger.info("LCM publishing enabled")
            return True
        except Exception as e:
            self.logger.error(f"Error enabling LCM: {e}")
            return False
    
    def disable_lcm_publishing(self) -> bool:
        """Disable LCM publishing"""
        try:
            self.lcm_config['enabled'] = False
            if 'lcm_publishing' not in self.config_manager.config:
                self.config_manager.config['lcm_publishing'] = {}
            self.config_manager.config['lcm_publishing']['enabled'] = False
            self.enabled = False
            self.logger.info("LCM publishing disabled")
            return True
        except Exception as e:
            self.logger.error(f"Error disabling LCM: {e}")
            return False
    
    def is_lcm_enabled(self) -> bool:
        """Check if LCM publishing is enabled"""
        return self.enabled and self.is_available
    
    def stop_lcm_publishing(self):
        """Stop LCM publishing"""
        if not self.is_publishing:
            return
        
        self.logger.info("Stopping LCM publishing...")
        self.is_publishing = False
        self.stop_event.set()
        
        # Wait for publisher threads
        for camera_id, thread in self.publisher_threads.items():
            if thread.is_alive():
                thread.join(timeout=2.0)
                if thread.is_alive():
                    self.logger.warning(f"Publisher thread for {camera_id} did not stop cleanly")
        
        self.publisher_threads.clear()
        self.logger.info("LCM publishing stopped")
    
    def cleanup_lcm_system(self):
        """Cleanup LCM system and resources"""
        if not self.is_active:
            return
        
        self.logger.info("Cleaning up LCM system...")
        
        # Stop publishing first
        if self.is_publishing:
            self.stop_lcm_publishing()
        
        self.is_active = False
        self.stop_event.set()
        
        # Stop LCM handler thread
        if self.lcm_thread and self.lcm_thread.is_alive():
            self.lcm_thread.join(timeout=2.0)
            if self.lcm_thread.is_alive():
                self.logger.warning("LCM handler thread did not stop cleanly")
        
        # Shutdown thread pool
        if self.publish_executor:
            try:
                self.publish_executor.shutdown(wait=False)
                self.logger.info("LCM thread pool shutdown initiated")
            except Exception as e:
                self.logger.error(f"Thread pool shutdown error: {e}")
        
        # Clear queues
        for queue_obj in self.publish_queues.values():
            while not queue_obj.empty():
                try:
                    queue_obj.get_nowait()
                except:
                    break
        
        # Log final statistics
        stats = self.get_lcm_statistics()
        self.logger.info(f"LCM statistics: {stats['total_frames_published']}/{stats['total_frames_queued']} published")
        
        self.logger.info("LCM system cleanup complete")
    
    def __enter__(self):
        """Context manager entry"""
        if self.initialize_lcm_system():
            return self
        else:
            raise RuntimeError("Failed to initialize LCM system")
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.cleanup_lcm_system()
