"""
FrameProcessor Module for VmbPy Multi-Camera Driver

Handles high-performance frame processing including:
- Frame format conversion and validation
- Debayering algorithms for Bayer formats
- Performance-optimized image transformations
- Display and save format preparation
- Frame validation and error handling

Preserves the exact frame processing logic from the original driver
with optimizations for different output purposes.
"""

import logging
import time
from typing import Optional, Dict, Any, Tuple
from dataclasses import dataclass
from enum import Enum

import cv2
import numpy as np
from typing import Optional

# VmbPy imports
try:
    import vmbpy
    from vmbpy import Frame, PixelFormat
    VMBPY_AVAILABLE = True
except ImportError:
    VMBPY_AVAILABLE = False
    # Mock classes for testing without VmbPy
    class Frame:
        pass
    class PixelFormat:
        Mono8 = "Mono8"

from camera_manager import CameraInfo


class ProcessingTarget(Enum):
    """Target output for frame processing"""
    DISPLAY = "display"
    SAVE = "save"
    ANALYSIS = "analysis"
    VIDEO = "video"


@dataclass
class ProcessedFrame:
    """Container for processed frame data"""
    camera_info: CameraInfo
    camera_index: int
    frame_id: int
    timestamp: float
    processed_image: Optional[np.ndarray] = None
    raw_data: Optional[np.ndarray] = None
    pixel_format: Optional[str] = None
    width: int = 0
    height: int = 0
    processing_target: ProcessingTarget = ProcessingTarget.DISPLAY
    processing_time: float = 0.0
    error_message: Optional[str] = None


class FrameProcessor:
    """
    High-performance frame processor for multi-camera system.
    
    Handles frame format conversion, debayering, and optimization
    for different output targets while preserving the exact processing
    logic from the original driver.
    """
    
    def __init__(self, config_manager):
        self.config_manager = config_manager
        self.logger = self._setup_logger()
        
        # Processing configuration
        self.display_config = self.config_manager.get_display_config()
        self.save_config = self.config_manager.get_image_saving_config()
        self.performance_config = self.config_manager.get_performance_config()
        
        # Performance optimization settings
        perf_mode = self.config_manager.get_config_section('cameras').get('performance_mode', {})
        self.reduce_display_resolution = perf_mode.get('reduce_display_resolution', True)
        self.display_decimation = perf_mode.get('display_decimation', 2)
        self.save_decimation = perf_mode.get('save_decimation', 1)
        
        # Processing statistics
        self.stats = {
            'frames_processed': 0,
            'processing_errors': 0,
            'avg_processing_time': 0.0,
            'display_frames': 0,
            'save_frames': 0
        }
        
        self.logger.info("FrameProcessor initialized")
        
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for frame processor"""
        logger = logging.getLogger('FrameProcessor')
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




    def process_frame_for_video(self, frame: Frame, camera_info: CameraInfo,
                           camera_index: int, frame_id: int,
                           timestamp: Optional[float] = None) -> ProcessedFrame:
        """
        Process frame specifically for video streaming.
        
        This is similar to process_frame_for_save but optimized for video encoding.
        Video encoders prefer BGR format for compatibility with GStreamer.
        """
        start_time = time.time()
        
        try:
            if not VMBPY_AVAILABLE:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                            "VmbPy not available")
            
            # Validate frame
            if frame.get_status() != vmbpy.FrameStatus.Complete:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                            f"Incomplete frame: {frame.get_status()}")
            
            # Get frame properties
            pixel_format = frame.get_pixel_format()
            width = frame.get_width()
            height = frame.get_height()
            
            # Convert frame for video (similar to display but ensures BGR format)
            processed_image = self._convert_frame_for_display(frame, pixel_format)
            
            if processed_image is None:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                            "Frame conversion failed for video")
            
            # Ensure BGR format for video encoding (GStreamer expects BGR)
            if len(processed_image.shape) == 2:
                # Convert grayscale to BGR
                processed_image = cv2.cvtColor(processed_image, cv2.COLOR_GRAY2BGR)
            elif len(processed_image.shape) == 3:
                if processed_image.shape[2] == 1:
                    # Single channel to BGR
                    processed_image = cv2.cvtColor(processed_image[:,:,0], cv2.COLOR_GRAY2BGR)
                # If already 3 channels, assume it's already BGR from _convert_frame_for_display
            
            # Get raw data for backup
            raw_data = frame.as_numpy_ndarray().copy()
            
            processing_time = time.time() - start_time
            
            # Update statistics
            self.stats['frames_processed'] += 1
            self._update_avg_processing_time(processing_time)
            
            return ProcessedFrame(
                camera_info=camera_info,
                camera_index=camera_index,
                frame_id=frame_id,
                timestamp=timestamp if timestamp is not None else time.time(),
                processed_image=processed_image,
                raw_data=raw_data,
                pixel_format=str(pixel_format),
                width=width,
                height=height,
                processing_target=ProcessingTarget.VIDEO,
                processing_time=processing_time
            )
            
        except Exception as e:
            self.logger.error(f"Video processing error for {camera_info.display_name}: {e}")
            self.stats['processing_errors'] += 1
            return self._create_error_frame(camera_info, camera_index, frame_id, str(e))

    
    def process_frame_for_display(self, frame: Frame, camera_info: CameraInfo, 
                                camera_index: int, frame_id: int) -> ProcessedFrame:
        """
        Process frame for display with performance optimizations.
        
        Implements the exact display processing logic from the original driver.
        
        Args:
            frame: VmbPy Frame object
            camera_info: Camera information
            camera_index: Camera index for identification
            frame_id: Frame sequence number
            
        Returns:
            ProcessedFrame: Processed frame data for display
        """
        start_time = time.time()
        
        try:
            if not VMBPY_AVAILABLE:
                return self._create_error_frame(camera_info, camera_index, frame_id, 
                                              "VmbPy not available")
            
            # Validate frame
            if frame.get_status() != vmbpy.FrameStatus.Complete:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                              f"Incomplete frame: {frame.get_status()}")
            
            # Get frame properties
            pixel_format = frame.get_pixel_format()
            width = frame.get_width()
            height = frame.get_height()
            
            # Convert frame for display (from original driver logic)
            processed_image = self._convert_frame_for_display(frame, pixel_format)
            
            if processed_image is None:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                              "Frame conversion failed")
            
            # Apply display optimizations
            if self.reduce_display_resolution:
                display_width = self.display_config.get('window_width', 400)
                display_height = self.display_config.get('window_height', 400)
                processed_image = cv2.resize(processed_image, (display_width, display_height))
            
            processing_time = time.time() - start_time
            
            # Update statistics
            self.stats['frames_processed'] += 1
            self.stats['display_frames'] += 1
            self._update_avg_processing_time(processing_time)
            
            return ProcessedFrame(
                camera_info=camera_info,
                camera_index=camera_index,
                frame_id=frame_id,
                timestamp=time.time(),
                processed_image=processed_image,
                pixel_format=str(pixel_format),
                width=width,
                height=height,
                processing_target=ProcessingTarget.DISPLAY,
                processing_time=processing_time
            )
            
        except Exception as e:
            self.logger.error(f"Display processing error for {camera_info.display_name}: {e}")
            self.stats['processing_errors'] += 1
            return self._create_error_frame(camera_info, camera_index, frame_id, str(e))
    
    def process_frame_for_save(self, frame: Frame, camera_info: CameraInfo,
                             camera_index: int, frame_id: int) -> ProcessedFrame:
        """
        Process frame for saving with format preservation.
        
        Implements the exact save processing logic from the original driver.
        
        Args:
            frame: VmbPy Frame object
            camera_info: Camera information
            camera_index: Camera index for identification
            frame_id: Frame sequence number
            
        Returns:
            ProcessedFrame: Processed frame data for saving
        """
        start_time = time.time()
        
        try:
            if not VMBPY_AVAILABLE:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                              "VmbPy not available")
            
            # Validate frame
            if frame.get_status() != vmbpy.FrameStatus.Complete:
                return self._create_error_frame(camera_info, camera_index, frame_id,
                                              f"Incomplete frame: {frame.get_status()}")
            
            # Get frame properties
            pixel_format = frame.get_pixel_format()
            width = frame.get_width()
            height = frame.get_height()
            
            # Get raw frame data (preserves original format)
            raw_data = frame.as_numpy_ndarray().copy()
            
            # Process for saving based on format
            save_data = self._prepare_frame_for_save(raw_data, pixel_format)
            
            processing_time = time.time() - start_time
            
            # Update statistics
            self.stats['frames_processed'] += 1
            self.stats['save_frames'] += 1
            self._update_avg_processing_time(processing_time)
            
            return ProcessedFrame(
                camera_info=camera_info,
                camera_index=camera_index,
                frame_id=frame_id,
                timestamp=time.time(),
                raw_data=save_data['raw'],
                processed_image=save_data.get('processed'),
                pixel_format=str(pixel_format),
                width=width,
                height=height,
                processing_target=ProcessingTarget.SAVE,
                processing_time=processing_time
            )
            
        except Exception as e:
            self.logger.error(f"Save processing error for {camera_info.display_name}: {e}")
            self.stats['processing_errors'] += 1
            return self._create_error_frame(camera_info, camera_index, frame_id, str(e))
    
    def _convert_frame_for_display(self, frame: Frame, pixel_format) -> Optional[np.ndarray]:
        """
        FIXED: Convert frame for display using exact logic from original driver.
        
        Key fixes:
        1. Proper RGB8 to BGR conversion using get_buffer() method
        2. Better error handling for VmbPy conversion failures
        3. Correct channel ordering for OpenCV display
        
        Args:
            frame: VmbPy Frame object
            pixel_format: Frame pixel format
            
        Returns:
            np.ndarray: BGR image for display, or None if conversion failed
        """
        try:
            pixel_format_str = str(pixel_format)
            self.logger.debug(f"Converting frame with format: {pixel_format_str}")
            
            # Handle RGB8 format directly (this is what's causing your error)
            if pixel_format_str == 'Rgb8':
                try:
                    # Method 1: Try VmbPy's built-in conversion first
                    try:
                        display_image = frame.as_opencv_image()
                        self.logger.debug(f"VmbPy Rgb8 conversion successful: {display_image.shape}")
                        return display_image
                    except Exception as e:
                        self.logger.debug(f"VmbPy Rgb8 conversion failed: {e}")
                    
                    # Method 2: Manual conversion using buffer
                    buffer = frame.get_buffer()
                    width = frame.get_width()
                    height = frame.get_height()
                    
                    # Convert buffer to numpy array
                    image = np.frombuffer(buffer, dtype=np.uint8)
                    image = image.reshape((height, width, 3))
                    
                    # Convert RGB to BGR for OpenCV (CRITICAL!)
                    display_image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
                    self.logger.debug(f"Manual Rgb8 conversion successful: {display_image.shape}")
                    return display_image
                        
                except Exception as e:
                    self.logger.error(f"All Rgb8 conversion methods failed: {e}")
                    return None
            
            # Handle Mono8 format
            elif pixel_format_str == 'Mono8':
                try:
                    # Try VmbPy conversion first
                    image = frame.as_opencv_image()
                    if len(image.shape) == 3:
                        # Already in correct format
                        return image
                    else:
                        # Convert grayscale to BGR
                        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
                except Exception as e:
                    self.logger.debug(f"VmbPy Mono8 conversion failed: {e}")
                    # Fallback to numpy array
                    image = frame.as_numpy_ndarray()
                    if len(image.shape) == 3:
                        image = image[:, :, 0]
                    display_image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
                    return display_image
            
            # Handle Bayer formats
            elif 'Bayer' in pixel_format_str:
                try:
                    # Try VmbPy conversion first for Bayer
                    display_image = frame.as_opencv_image()
                    self.logger.debug(f"VmbPy Bayer conversion successful: {display_image.shape}")
                    return display_image
                except Exception as e:
                    self.logger.debug(f"VmbPy Bayer conversion failed: {e}")
                    # Manual Bayer conversion
                    bayer_image = frame.as_numpy_ndarray()
                    if len(bayer_image.shape) == 3:
                        bayer_image = bayer_image[:, :, 0]
                    
                    # Fast debayering with format detection
                    if 'BayerRG' in pixel_format_str:
                        display_image = cv2.cvtColor(bayer_image, cv2.COLOR_BayerRG2RGB)
                    elif 'BayerGB' in pixel_format_str:
                        display_image = cv2.cvtColor(bayer_image, cv2.COLOR_BayerGB2RGB)
                    elif 'BayerGR' in pixel_format_str:
                        display_image = cv2.cvtColor(bayer_image, cv2.COLOR_BayerGR2RGB)
                    elif 'BayerBG' in pixel_format_str:
                        display_image = cv2.cvtColor(bayer_image, cv2.COLOR_BayerBG2RGB)
                    else:
                        # Default to RG if pattern unknown
                        display_image = cv2.cvtColor(bayer_image, cv2.COLOR_BayerRG2RGB)
                    
                    self.logger.debug(f"Manual Bayer conversion successful: {display_image.shape}")
                    return display_image
            
            # Handle BGR8 format (should work directly with VmbPy)
            elif pixel_format_str == 'Bgr8':
                try:
                    display_image = frame.as_opencv_image()
                    self.logger.debug(f"VmbPy Bgr8 conversion successful: {display_image.shape}")
                    return display_image
                except Exception as e:
                    self.logger.debug(f"VmbPy Bgr8 conversion failed: {e}")
                    # Fallback to manual conversion
                    buffer = frame.get_buffer()
                    width = frame.get_width()
                    height = frame.get_height()
                    image = np.frombuffer(buffer, dtype=np.uint8)
                    image = image.reshape((height, width, 3))
                    # BGR format - already correct for OpenCV
                    return image
            
            # Handle other formats using VmbPy's built-in conversion
            else:
                try:
                    display_image = frame.as_opencv_image()
                    self.logger.debug(f"VmbPy conversion successful for {pixel_format_str}: {display_image.shape}")
                    return display_image
                except Exception as e:
                    self.logger.debug(f"VmbPy OpenCV conversion failed for {pixel_format_str}: {e}")
                    # Fallback to raw data
                    try:
                        raw_data = frame.as_numpy_ndarray()
                        if len(raw_data.shape) == 2:
                            return cv2.cvtColor(raw_data, cv2.COLOR_GRAY2BGR)
                        elif len(raw_data.shape) == 3:
                            if raw_data.shape[2] == 3:
                                # Assume BGR format if 3 channels
                                return raw_data
                            elif raw_data.shape[2] == 1:
                                return cv2.cvtColor(raw_data[:,:,0], cv2.COLOR_GRAY2BGR)
                        else:
                            self.logger.error(f"Unsupported raw data shape: {raw_data.shape}")
                            return None
                    except Exception as e2:
                        self.logger.error(f"Fallback conversion also failed: {e2}")
                        return None
                            
        except Exception as e:
            self.logger.error(f"Frame conversion error: {e}")
            import traceback
            self.logger.debug(f"Conversion traceback:\n{traceback.format_exc()}")
            return None

    def debug_frame_format(self, frame: Frame, camera_name: str):
        """Debug method to log frame format information"""
        try:
            pixel_format = frame.get_pixel_format()
            width = frame.get_width()
            height = frame.get_height()
            buffer_size = len(frame.get_buffer())
            
            self.logger.info(f"{camera_name} frame info:")
            self.logger.info(f"  Format: {pixel_format}")
            self.logger.info(f"  Dimensions: {width}x{height}")
            self.logger.info(f"  Buffer size: {buffer_size} bytes")
            
            # Expected sizes for different formats
            if 'Rgb8' in str(pixel_format) or 'Bgr8' in str(pixel_format):
                expected_size = width * height * 3
                self.logger.info(f"  Expected size: {expected_size} bytes (for RGB/BGR)")
            elif 'Mono8' in str(pixel_format):
                expected_size = width * height
                self.logger.info(f"  Expected size: {expected_size} bytes (for Mono8)")
            elif 'Bayer' in str(pixel_format):
                expected_size = width * height
                self.logger.info(f"  Expected size: {expected_size} bytes (for Bayer)")
            
            # Check if buffer size matches expectation
            if 'expected_size' in locals():
                if buffer_size == expected_size:
                    self.logger.info(f"  ✓ Buffer size matches expected size")
                else:
                    self.logger.warning(f"  ⚠ Buffer size mismatch! Got {buffer_size}, expected {expected_size}")
            
        except Exception as e:
            self.logger.error(f"Error getting frame info for {camera_name}: {e}")
    
    def _prepare_frame_for_save(self, raw_data: np.ndarray, pixel_format) -> Dict[str, Any]:
        """
        Prepare frame data for saving with format preservation.
        
        Implements the save preparation logic from the original driver.
        
        Args:
            raw_data: Raw frame data
            pixel_format: Frame pixel format
            
        Returns:
            Dict containing raw and optionally processed data
        """
        save_data = {'raw': raw_data}
        
        try:
            # Handle Bayer formats for saving
            if 'Bayer' in str(pixel_format):
                # Ensure 2D array for raw Bayer
                if len(raw_data.shape) == 3:
                    save_data['raw'] = raw_data[:, :, 0]
                
                # Optionally create debayered version for saving
                if self.save_config.get('save_debayered', True):
                    bayer_2d = save_data['raw']
                    
                    if 'BayerRG' in str(pixel_format):
                        debayered = cv2.cvtColor(bayer_2d, cv2.COLOR_BayerRG2RGB)
                    elif 'BayerGB' in str(pixel_format):
                        debayered = cv2.cvtColor(bayer_2d, cv2.COLOR_BayerGB2RGB)
                    elif 'BayerGR' in str(pixel_format):
                        debayered = cv2.cvtColor(bayer_2d, cv2.COLOR_BayerGR2RGB)
                    elif 'BayerBG' in str(pixel_format):
                        debayered = cv2.cvtColor(bayer_2d, cv2.COLOR_BayerBG2RGB)
                    else:
                        debayered = cv2.cvtColor(bayer_2d, cv2.COLOR_BayerRG2RGB)
                    
                    save_data['processed'] = debayered
            
            # Handle other formats
            else:
                # Ensure proper format for saving
                if len(raw_data.shape) == 3 and raw_data.shape[2] == 1:
                    save_data['raw'] = raw_data[:, :, 0]
                
            return save_data
            
        except Exception as e:
            self.logger.error(f"Save preparation error: {e}")
            return {'raw': raw_data}
    
    def _create_error_frame(self, camera_info: CameraInfo, camera_index: int, 
                          frame_id: int, error_message: str) -> ProcessedFrame:
        """Create error frame for failed processing"""
        return ProcessedFrame(
            camera_info=camera_info,
            camera_index=camera_index,
            frame_id=frame_id,
            timestamp=time.time(),
            processing_target=ProcessingTarget.DISPLAY,
            error_message=error_message
        )
    
    def _update_avg_processing_time(self, processing_time: float):
        """Update average processing time with exponential moving average"""
        if self.stats['avg_processing_time'] == 0.0:
            self.stats['avg_processing_time'] = processing_time
        else:
            # Exponential moving average with alpha = 0.1
            alpha = 0.1
            self.stats['avg_processing_time'] = (
                alpha * processing_time + 
                (1 - alpha) * self.stats['avg_processing_time']
            )
    
    def create_error_placeholder_image(self, camera_info: CameraInfo, 
                                     error_message: str) -> np.ndarray:
        """
        Create error placeholder image for display.
        
        Args:
            camera_info: Camera information
            error_message: Error message to display
            
        Returns:
            np.ndarray: Error placeholder image
        """
        try:
            # Get display dimensions
            width = self.display_config.get('window_width', 400)
            height = self.display_config.get('window_height', 400)
            
            # Create black image
            error_image = np.zeros((height, width, 3), dtype=np.uint8)
            
            # Add text
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 0.6
            color = (0, 0, 255)  # Red
            thickness = 1
            
            # Camera name
            cv2.putText(error_image, camera_info.display_name, 
                       (20, height//2 - 30), font, font_scale, color, thickness)
            
            # Error message
            cv2.putText(error_image, "ERROR:", 
                       (20, height//2), font, font_scale, color, thickness)
            
            # Wrap long error messages
            if len(error_message) > 30:
                error_message = error_message[:27] + "..."
            
            cv2.putText(error_image, error_message, 
                       (20, height//2 + 20), font, font_scale * 0.8, color, thickness)
            
            return error_image
            
        except Exception as e:
            self.logger.error(f"Error creating placeholder image: {e}")
            # Return minimal error image
            return np.zeros((400, 400, 3), dtype=np.uint8)
    
    def create_no_signal_placeholder(self, camera_info: CameraInfo) -> np.ndarray:
        """
        Create no-signal placeholder image.
        
        Args:
            camera_info: Camera information
            
        Returns:
            np.ndarray: No-signal placeholder image
        """
        try:
            width = self.display_config.get('window_width', 400)
            height = self.display_config.get('window_height', 400)
            
            # Create dark gray image
            placeholder = np.full((height, width, 3), 32, dtype=np.uint8)
            
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 0.8
            color = (128, 128, 128)  # Gray
            thickness = 1
            
            # Camera name
            cv2.putText(placeholder, camera_info.display_name, 
                       (20, height//2 - 15), font, font_scale, color, thickness)
            
            # No signal message
            cv2.putText(placeholder, "No Signal", 
                       (20, height//2 + 15), font, font_scale * 0.8, (0, 255, 255), thickness)
            
            return placeholder
            
        except Exception as e:
            self.logger.error(f"Error creating no-signal placeholder: {e}")
            return np.zeros((400, 400, 3), dtype=np.uint8)
    
    def validate_frame_data(self, frame_data: Dict[str, Any]) -> bool:
        """
        Validate frame data structure.
        
        Args:
            frame_data: Frame data dictionary
            
        Returns:
            bool: True if valid, False otherwise
        """
        try:
            required_keys = ['frame', 'cam_info', 'camera_index', 'timestamp', 'frame_id']
            
            for key in required_keys:
                if key not in frame_data:
                    self.logger.warning(f"Missing required frame data key: {key}")
                    return False
            
            # Validate frame object
            frame = frame_data['frame']
            if not hasattr(frame, 'get_status'):
                self.logger.warning("Invalid frame object - missing get_status method")
                return False
            
            # Validate camera info
            cam_info = frame_data['cam_info']
            if not hasattr(cam_info, 'display_name'):
                self.logger.warning("Invalid camera info - missing display_name")
                return False
            
            return True
            
        except Exception as e:
            self.logger.error(f"Frame validation error: {e}")
            return False
    
    def get_processing_statistics(self) -> Dict[str, Any]:
        """Get frame processing statistics"""
        return {
            'frames_processed': self.stats['frames_processed'],
            'processing_errors': self.stats['processing_errors'],
            'error_rate': (self.stats['processing_errors'] / max(1, self.stats['frames_processed'])) * 100,
            'avg_processing_time_ms': self.stats['avg_processing_time'] * 1000,
            'display_frames': self.stats['display_frames'],
            'save_frames': self.stats['save_frames'],
            'display_decimation': self.display_decimation,
            'save_decimation': self.save_decimation,
            'reduce_display_resolution': self.reduce_display_resolution
        }
    
    def reset_statistics(self):
        """Reset processing statistics"""
        self.stats = {
            'frames_processed': 0,
            'processing_errors': 0,
            'avg_processing_time': 0.0,
            'display_frames': 0,
            'save_frames': 0
        }
        self.logger.info("Processing statistics reset")
    
    def update_configuration(self):
        """Update processor configuration from config manager"""
        try:
            # Reload configurations
            self.display_config = self.config_manager.get_display_config()
            self.save_config = self.config_manager.get_image_saving_config()
            self.performance_config = self.config_manager.get_performance_config()
            
            # Update performance settings
            perf_mode = self.config_manager.get_config_section('cameras').get('performance_mode', {})
            self.reduce_display_resolution = perf_mode.get('reduce_display_resolution', True)
            self.display_decimation = perf_mode.get('display_decimation', 2)
            self.save_decimation = perf_mode.get('save_decimation', 1)
            
            self.logger.info("FrameProcessor configuration updated")
            
        except Exception as e:
            self.logger.error(f"Configuration update failed: {e}")
    
    def get_optimal_processing_params(self, camera_info: CameraInfo, 
                                    target: ProcessingTarget) -> Dict[str, Any]:
        """
        Get optimal processing parameters for a camera and target.
        
        Args:
            camera_info: Camera information
            target: Processing target
            
        Returns:
            Dict containing optimal processing parameters
        """
        params = {
            'decimation': 1,
            'resize': False,
            'target_width': camera_info.settings.width,
            'target_height': camera_info.settings.height,
            'quality_priority': False
        }
        
        if target == ProcessingTarget.DISPLAY:
            params['decimation'] = self.display_decimation
            params['resize'] = self.reduce_display_resolution
            params['target_width'] = self.display_config.get('window_width', 400)
            params['target_height'] = self.display_config.get('window_height', 400)
            params['quality_priority'] = False
            
        elif target == ProcessingTarget.SAVE:
            params['decimation'] = self.save_decimation
            params['resize'] = False  # Preserve original resolution for saving
            params['quality_priority'] = True
            
        return params
