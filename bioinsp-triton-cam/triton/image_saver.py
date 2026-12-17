"""
ImageSaver Module for VmbPy Multi-Camera Driver

Handles asynchronous image saving operations including:
- Asynchronous image file I/O from save queues
- Directory management with camera-specific subfolders
- Multiple format support (PNG, TIFF, etc.)
- Filename generation with timestamps and frame numbers
- Raw Bayer + debayered image pairs
- Save queue management and overflow handling
- Trigger-aware filename generation

Preserves the exact image saving functionality from the original driver
while integrating with the modular architecture.
"""

import os
import time
import threading
import queue
import logging
from typing import Dict, List, Optional, Any, Tuple
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures
from dataclasses import dataclass
from enum import Enum

import cv2
import numpy as np

from config_manager import ConfigurationManager
from camera_manager import CameraManager, CameraInfo
from frame_processor import ProcessedFrame, ProcessingTarget


class SaveFormat(Enum):
    """Supported image save formats"""
    PNG = "png"
    TIFF = "tiff" 
    TIF = "tif"
    JPG = "jpg"
    JPEG = "jpeg"
    BMP = "bmp"


@dataclass
class SaveJob:
    """Container for image save job data"""
    camera_info: CameraInfo
    camera_index: int
    frame_id: int
    timestamp: float
    pixel_format: str
    raw_data: np.ndarray
    processed_data: Optional[np.ndarray] = None
    save_directory: Path = None
    base_filename: str = ""
    is_trigger_frame: bool = False


class ImageSaver:
    """
    High-performance asynchronous image saver for multi-camera system.
    
    Handles image saving with the exact functionality from the original driver:
    - Raw Bayer + debayered image pairs
    - Camera-specific subdirectories
    - Trigger-aware filename generation
    - Async saving with queue management
    """
    
    def __init__(self, config_manager: ConfigurationManager, 
                 camera_manager: CameraManager):
        self.config_manager = config_manager
        self.camera_manager = camera_manager
        self.logger = self._setup_logger()
        
        # Configuration - FIXED: Load properly
        self.save_config = self.config_manager.get_image_saving_config()

        # Directory management - use deployment config if available
        self.base_directory = self.config_manager.get_resolved_image_directory(camera_manager)
        self.camera_directories: Dict[int, Path] = {}
        self.update_configuration()  # This will set self.save_format properly
        # Don't create directories here - wait until initialize_save_system()
        # This allows CLI overrides to be applied before directory creation
        
        # Threading for async saves
        self.save_executor: Optional[ThreadPoolExecutor] = None
        self.save_worker_threads = self._get_save_worker_count()
        
        # Statistics
        self.stats = {
            'total_saves': 0,
            'successful_saves': 0,
            'failed_saves': 0,
            'raw_saves': 0,
            'processed_saves': 0,
            'queue_overflows': 0,
            'avg_save_time': 0.0,
            'start_time': time.time()
        }
        
        # State management
        self.is_active = False
        self.stop_event = threading.Event()
        
        self.logger.info("FIXED ImageSaver initialized")
        self.logger.info(f"Save format configured: {self.save_format.value}")
        
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for image saver"""
        logger = logging.getLogger('ImageSaver')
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
            # Reload config from manager
            self.save_config = self.config_manager.get_image_saving_config()
            
            # FIXED: Proper save format handling with validation
            config_format = self.save_config.get('save_format', 'jpeg').lower()
            self.logger.debug(f"Config save_format value: '{config_format}'")
            
            # Handle format variations and validate
            format_mapping = {
                'jpg': SaveFormat.JPG,
                'jpeg': SaveFormat.JPEG,
                'png': SaveFormat.PNG,
                'tiff': SaveFormat.TIFF,
                'tif': SaveFormat.TIF,
                'bmp': SaveFormat.BMP
            }
            
            if config_format in format_mapping:
                self.save_format = format_mapping[config_format]
                self.logger.info(f"✓ Save format set to: {self.save_format.value}")
            else:
                self.logger.warning(f"Invalid save format '{config_format}', using JPEG as default")
                self.save_format = SaveFormat.JPEG
            
            # Update other save settings
            self.save_raw_images = self.save_config.get('save_raw_images', True)
            self.save_debayered = self.save_config.get('save_debayered', True)
            self.include_timestamp = self.save_config.get('include_timestamp', True)
            self.include_frame_number = self.save_config.get('include_frame_number', True)
            self.include_camera_id = self.save_config.get('include_camera_id', True)
            self.timestamp_format = self.save_config.get('timestamp_format', '%Y%m%dT%H%M%SZ')
            
            # Decimation settings
            self.save_interval = self.save_config.get('save_interval', 1)

            # Update base directory from deployment config if changed
            new_base_directory = self.config_manager.get_resolved_image_directory(self.camera_manager)
            camera_count = self.camera_manager.get_camera_count()
            if new_base_directory != self.base_directory:
                self.logger.info(f"Base directory changed: {self.base_directory} -> {new_base_directory}")
                self.base_directory = new_base_directory
                self._setup_camera_directories()
            elif not self.camera_directories or len(self.camera_directories) < camera_count:
                # First time setup, or new cameras joined since last setup
                self._setup_camera_directories()

            self.logger.debug("✓ ImageSaver configuration updated successfully")
            self.logger.debug(f"  - Save format: {self.save_format.value}")
            self.logger.debug(f"  - Save raw: {self.save_raw_images}")
            self.logger.debug(f"  - Save debayered: {self.save_debayered}")
            self.logger.debug(f"  - Base directory: {self.base_directory}")
            
        except Exception as e:
            self.logger.error(f"Configuration update failed: {e}")
            # Fallback to safe defaults
            self.save_format = SaveFormat.JPEG
            self.save_raw_images = True
            self.save_debayered = True
            self.include_timestamp = True
            self.include_frame_number = True
            self.include_camera_id = True
            # self.timestamp_format = '%Y%m%d_%H%M%S_%f'
            self.timestamp_format = "%Y%m%dT%H%M%SZ"
            self.save_interval = 1
    


    def set_save_format(self, format_str: str) -> bool:
        """
        NEW: Manually set save format with validation
        
        Args:
            format_str: Format string (jpg, png, tiff, etc.)
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            format_str = format_str.lower()
            
            format_mapping = {
                'jpg': SaveFormat.JPG,
                'jpeg': SaveFormat.JPEG,
                'png': SaveFormat.PNG,
                'tiff': SaveFormat.TIFF,
                'tif': SaveFormat.TIF,
                'bmp': SaveFormat.BMP
            }
            
            if format_str in format_mapping:
                old_format = self.save_format.value
                self.save_format = format_mapping[format_str]
                
                # Update the config as well
                self.save_config['save_format'] = format_str
                self.config_manager.config['image_saving']['save_format'] = format_str
                
                self.logger.info(f"Save format changed: {old_format} → {self.save_format.value}")
                return True
            else:
                self.logger.error(f"Invalid save format: {format_str}")
                self.logger.info(f"Valid formats: {list(format_mapping.keys())}")
                return False
                
        except Exception as e:
            self.logger.error(f"Error setting save format: {e}")
            return False
        

    
    def get_current_save_format(self) -> str:
        """Get current save format as string"""
        return self.save_format.value
    
    def _get_save_worker_count(self) -> int:
        """Get number of save worker threads from configuration"""
        perf_config = self.config_manager.get_performance_config()
        return perf_config.get('threading', {}).get('save_workers', 4)
    
    def _setup_camera_directories(self):
        """Setup camera-specific save directories"""
        try:
            # Create base directory
            self.base_directory.mkdir(parents=True, exist_ok=True)

            # Get subfolder names - use deployment config if available
            if self.config_manager.has_deployment_config():
                subfolder_names = self.config_manager.generate_camera_subfolder_names(self.camera_manager)
                self.logger.info(f"Using deployment-based subfolder names: {subfolder_names}")
            else:
                # Legacy mode: use explicit subfolder_names from config
                subfolder_names = self.save_config.get('subfolder_names', ['1', '2', '3'])
                self.logger.info(f"Using legacy subfolder names: {subfolder_names}")

            # Create directories for each camera
            cameras = self.camera_manager.get_all_cameras()

            for i, cam_info in enumerate(cameras):
                if i < len(subfolder_names):
                    subfolder_name = subfolder_names[i]
                else:
                    # Fallback if not enough subfolder names
                    if self.config_manager.has_deployment_config():
                        deployment = self.config_manager.get_deployment_config()
                        prefix = deployment['prefix']
                        subfolder_name = f"{prefix}_{cam_info.display_name}" if prefix else cam_info.display_name
                    else:
                        subfolder_name = f"camera_{i}"

                camera_dir = self.base_directory / subfolder_name
                camera_dir.mkdir(exist_ok=True)

                self.camera_directories[i] = camera_dir

                self.logger.info(f"Setup save directory for {cam_info.display_name}: {camera_dir}")

            self.logger.info(f"Camera directories setup complete: {self.base_directory}")

        except Exception as e:
            self.logger.error(f"Failed to setup camera directories: {e}")
            # Fallback to base directory for all cameras
            for i in range(self.camera_manager.get_camera_count()):
                self.camera_directories[i] = self.base_directory
    
    def initialize_save_system(self) -> bool:
        """Initialize the asynchronous save system"""
        try:
            if self.is_active:
                self.logger.warning("Save system already active")
                return True

            # Don't create directories here - they are created lazily in _write_image_file()
            # This allows CLI overrides to be applied before any directories exist

            # Create thread pool for async saves
            self.save_executor = ThreadPoolExecutor(
                max_workers=self.save_worker_threads,
                thread_name_prefix="ImageSaver"
            )
            
            self.is_active = True
            self.stop_event.clear()
            
            # Reset statistics
            self.stats['start_time'] = time.time()
            
            self.logger.info(f"Image save system initialized with {self.save_worker_threads} workers")
            self.logger.info(f"✓ Save format: {self.save_format.value}")
            self.logger.info(f"✓ Base directory: {self.base_directory}")
            self.logger.info(f"✓ Raw images: {'enabled' if self.save_raw_images else 'disabled'}")
            self.logger.info(f"✓ Debayered images: {'enabled' if self.save_debayered else 'disabled'}")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to initialize save system: {e}")
            return False
    
    def process_save_frame(self, processed_frame: ProcessedFrame) -> bool:
        """
        Process a frame for saving by submitting to the thread pool.
        
        Args:
            processed_frame: ProcessedFrame from FrameProcessor
            
        Returns:
            bool: True if save job was submitted successfully
        """
        try:
            if not self.is_active:
                return False
            
            if processed_frame.error_message:
                self.logger.debug(f"Skipping save for frame with error: {processed_frame.error_message}")
                return False
            
            # Check if this camera is enabled for saving
            if not self._is_camera_enabled_for_saving(processed_frame.camera_index):
                return False
            
            # Check save decimation
            if processed_frame.frame_id % self.save_interval != 0:
                return False
            
            # Create save job
            save_job = self._create_save_job(processed_frame)
            if not save_job:
                return False
            
            # Submit to thread pool
            future = self.save_executor.submit(self._save_image_async, save_job)
            
            # Don't wait for completion - let it run async
            self.stats['total_saves'] += 1
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error processing save frame: {e}")
            self.stats['failed_saves'] += 1
            return False
    
    def _create_save_job(self, processed_frame: ProcessedFrame) -> Optional[SaveJob]:
        """Create a save job from processed frame data"""
        try:
            # Get camera directory
            camera_index = processed_frame.camera_index
            save_directory = self.camera_directories.get(camera_index)
            
            if not save_directory:
                self.logger.error(f"No save directory for camera index {camera_index}")
                return None
            
            # Generate base filename
            base_filename = self._generate_filename(processed_frame)
            
            # Determine if this is a trigger frame
            is_trigger_frame = processed_frame.camera_info.trigger_enabled
            
            save_job = SaveJob(
                camera_info=processed_frame.camera_info,
                camera_index=camera_index,
                frame_id=processed_frame.frame_id,
                timestamp=processed_frame.timestamp,
                pixel_format=processed_frame.pixel_format or "Unknown",
                raw_data=processed_frame.raw_data.copy() if processed_frame.raw_data is not None else None,
                processed_data=processed_frame.processed_image.copy() if processed_frame.processed_image is not None else None,
                save_directory=save_directory,
                base_filename=base_filename,
                is_trigger_frame=is_trigger_frame
            )
            
            return save_job
            
        except Exception as e:
            self.logger.error(f"Error creating save job: {e}")
            return None
    
    def _generate_filename(self, processed_frame: ProcessedFrame) -> str:
        """Generate filename using the exact logic from original driver"""
        try:
            parts = []
            
            # Camera ID
            if self.include_camera_id:
                parts.append(processed_frame.camera_info.display_name)
            
            # Trigger vs frame prefix
            if processed_frame.camera_info.trigger_enabled:
                parts.append("trig")
            else:
                parts.append("frame")

             # Timestamp
            if self.include_timestamp:
                # Use custom timestamp format
                timestamp_str = time.strftime(self.timestamp_format)
                # Trim microseconds to reasonable length if %f is present
                if '%f' in self.timestamp_format:
                    # strftime %f gives 6 digits, trim to 3
                    if timestamp_str.endswith('000'):
                        timestamp_str = timestamp_str[:-3]
                parts.append(timestamp_str)
            
            # Frame number
            if self.include_frame_number:
                parts.append(f"{processed_frame.frame_id:06d}")
            
            return "_".join(parts)
            
        except Exception as e:
            self.logger.error(f"Error generating filename: {e}")
            return f"frame_{processed_frame.frame_id:06d}_{int(time.time())}"
    
    def _save_image_async(self, save_job: SaveJob):
        """
        Asynchronously save image with raw + debayered pairs.
        
        Implements the exact save logic from the original driver.
        """
        start_time = time.time()
        saved_files = []
        
        try:
            # Debug the format being used
            self.logger.debug(f"Saving with format: {self.save_format.value}")
            
            # Handle Bayer formats (from original driver logic)
            if 'Bayer' in save_job.pixel_format and save_job.raw_data is not None:
                # Save raw Bayer data
                if self.save_raw_images:
                    raw_filename = f"{save_job.base_filename}_raw_bayer.{self.save_format.value}"
                    raw_filepath = save_job.save_directory / raw_filename
                    
                    # Ensure 2D array for raw Bayer
                    raw_data = save_job.raw_data
                    if len(raw_data.shape) == 3:
                        raw_data = raw_data[:, :, 0]
                    
                    success = self._write_image_file(raw_filepath, raw_data)
                    if success:
                        saved_files.append(raw_filename)
                        self.stats['raw_saves'] += 1
                        self.logger.debug(f"✓ Saved raw: {raw_filename}")
                
                # Save debayered version
                if self.save_debayered:
                    # Use processed data if available, otherwise debayer raw data
                    if save_job.processed_data is not None:
                        debayered_data = save_job.processed_data
                    else:
                        debayered_data = self._debayer_image(save_job.raw_data, save_job.pixel_format)
                    
                    if debayered_data is not None:
                        debayered_filename = f"{save_job.base_filename}_debayered.{self.save_format.value}"
                        debayered_filepath = save_job.save_directory / debayered_filename
                        
                        success = self._write_image_file(debayered_filepath, debayered_data)
                        if success:
                            saved_files.append(debayered_filename)
                            self.stats['processed_saves'] += 1
                            self.logger.debug(f"✓ Saved debayered: {debayered_filename}")
            
            else:
                # Handle non-Bayer formats
                data_to_save = save_job.processed_data if save_job.processed_data is not None else save_job.raw_data
                
                if data_to_save is not None:
                    filename = f"{save_job.base_filename}.{self.save_format.value}"
                    filepath = save_job.save_directory / filename
                    
                    # Ensure proper format for saving
                    if len(data_to_save.shape) == 3 and data_to_save.shape[2] == 1:
                        data_to_save = data_to_save[:, :, 0]
                    
                    success = self._write_image_file(filepath, data_to_save)
                    if success:
                        saved_files.append(filename)
                        self.stats['processed_saves'] += 1
                        self.logger.debug(f"✓ Saved: {filename}")
            
            # Update statistics
            processing_time = time.time() - start_time
            self._update_avg_save_time(processing_time)
            
            if saved_files:
                self.stats['successful_saves'] += 1
                self.logger.info(f"💾 Saved {len(saved_files)} files for {save_job.camera_info.display_name} "
                               f"frame {save_job.frame_id} in {processing_time*1000:.1f}ms (format: {self.save_format.value})")
            else:
                self.stats['failed_saves'] += 1
                self.logger.warning(f"No files saved for {save_job.camera_info.display_name} frame {save_job.frame_id}")
            
        except Exception as e:
            self.logger.error(f"Async save error for {save_job.camera_info.display_name}: {e}")
            self.stats['failed_saves'] += 1
    
    def _debayer_image(self, raw_data: np.ndarray, pixel_format: str) -> Optional[np.ndarray]:
        """Debayer raw Bayer image using OpenCV"""
        try:
            if len(raw_data.shape) == 3:
                bayer_data = raw_data[:, :, 0]
            else:
                bayer_data = raw_data
            
            # Debayer based on pixel format 
            if 'BayerRG' in pixel_format:
                return cv2.cvtColor(bayer_data, cv2.COLOR_BayerRG2RGB)
            elif 'BayerGB' in pixel_format:
                return cv2.cvtColor(bayer_data, cv2.COLOR_BayerGB2RGB)
            elif 'BayerGR' in pixel_format:
                return cv2.cvtColor(bayer_data, cv2.COLOR_BayerGR2RGB)
            elif 'BayerBG' in pixel_format:
                return cv2.cvtColor(bayer_data, cv2.COLOR_BayerBG2RGB)
            else:
                # Default to RG if pattern unknown (this handles "BayerUnknown8")
                return cv2.cvtColor(bayer_data, cv2.COLOR_BayerRG2RGB)
                
        except Exception as e:
            self.logger.error(f"Debayering error: {e}")
            return None
    
    def _write_image_file(self, filepath: Path, image_data: np.ndarray) -> bool:
        """Write image data to file with error handling"""
        try:
            # Ensure directory exists
            filepath.parent.mkdir(parents=True, exist_ok=True)
            
            # Write image file
            success = cv2.imwrite(str(filepath), image_data)
            
            if not success:
                self.logger.error(f"OpenCV failed to write: {filepath}")
                return False
            
            # Verify file was created
            if not filepath.exists():
                self.logger.error(f"File not created: {filepath}")
                return False
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error writing image file {filepath}: {e}")
            return False
    
    def _is_camera_enabled_for_saving(self, camera_index: int) -> bool:
        """Check if camera is enabled for saving"""
        save_cameras = self._get_save_cameras()
        return camera_index in save_cameras
    
    def _get_save_cameras(self) -> List[int]:
        """Get list of camera indices that should save images"""
        camera_selection = self.save_config.get('cameras', 'all')
        return self._parse_camera_selection(camera_selection)
    
    def _parse_camera_selection(self, selection) -> List[int]:
        """Parse camera selection specification"""
        camera_count = self.camera_manager.get_camera_count()
        
        if selection == "all":
            return list(range(camera_count))
        elif selection == "none" or selection is None:
            return []
        
        # Handle list of selections
        if isinstance(selection, list):
            selected_indices = []
            for item in selection:
                indices = self._parse_camera_selection(item)
                selected_indices.extend(indices)
            return list(dict.fromkeys(selected_indices))  # Remove duplicates
        
        # Handle single selections
        if isinstance(selection, int):
            if 0 <= selection < camera_count:
                return [selection]
            else:
                self.logger.warning(f"Camera index {selection} out of range (0-{camera_count-1})")
                return []
        
        if isinstance(selection, str):
            cameras = self.camera_manager.get_all_cameras()
            for i, cam_info in enumerate(cameras):
                if cam_info.display_name == selection or cam_info.camera_id == selection:
                    return [i]
            self.logger.warning(f"Camera '{selection}' not found")
            return []
        
        self.logger.warning(f"Invalid camera selection format: {selection}")
        return []
    
    def _update_avg_save_time(self, save_time: float):
        """Update average save time with exponential moving average"""
        if self.stats['avg_save_time'] == 0.0:
            self.stats['avg_save_time'] = save_time
        else:
            # Exponential moving average with alpha = 0.1
            alpha = 0.1
            self.stats['avg_save_time'] = (
                alpha * save_time + 
                (1 - alpha) * self.stats['avg_save_time']
            )
    
    def get_save_statistics(self) -> Dict[str, Any]:
        """Get comprehensive save statistics"""
        current_time = time.time()
        elapsed = current_time - self.stats['start_time']
        
        return {
            'is_active': self.is_active,
            'elapsed_time': elapsed,
            'total_saves': self.stats['total_saves'],
            'successful_saves': self.stats['successful_saves'],
            'failed_saves': self.stats['failed_saves'],
            'success_rate': (self.stats['successful_saves'] / max(1, self.stats['total_saves'])) * 100,
            'raw_saves': self.stats['raw_saves'],
            'processed_saves': self.stats['processed_saves'],
            'queue_overflows': self.stats['queue_overflows'],
            'avg_save_time_ms': self.stats['avg_save_time'] * 1000,
            'saves_per_second': self.stats['successful_saves'] / max(1, elapsed),
            'save_worker_threads': self.save_worker_threads,
            'base_directory': str(self.base_directory),
            'save_format': self.save_format.value,
            'camera_directories': {i: str(path) for i, path in self.camera_directories.items()}
        }
    
    def set_save_cameras(self, selection) -> bool:
        """Set which cameras should save images"""
        try:
            old_selection = self.save_config.get('cameras', 'all')
            self.save_config['cameras'] = selection
            
            # Update the config manager as well
            self.config_manager.config['image_saving']['cameras'] = selection
            
            selected_cameras = self._get_save_cameras()
            camera_names = []
            cameras = self.camera_manager.get_all_cameras()
            for i in selected_cameras:
                if i < len(cameras):
                    camera_names.append(cameras[i].display_name)
            
            self.logger.info(f"Save cameras changed from '{old_selection}' to '{selection}': {camera_names}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error setting save cameras: {e}")
            return False
    
    def enable_saving(self) -> bool:
        """Enable image saving"""
        try:
            self.save_config['enabled'] = True
            self.config_manager.config['image_saving']['enabled'] = True
            self.logger.info("Image saving enabled")
            return True
        except Exception as e:
            self.logger.error(f"Error enabling saving: {e}")
            return False
    
    def disable_saving(self) -> bool:
        """Disable image saving"""
        try:
            self.save_config['enabled'] = False
            self.config_manager.config['image_saving']['enabled'] = False
            self.logger.info("Image saving disabled")
            return True
        except Exception as e:
            self.logger.error(f"Error disabling saving: {e}")
            return False
    
    def is_saving_enabled(self) -> bool:
        """Check if image saving is enabled"""
        return self.save_config.get('enabled', False)
    
    def cleanup_save_system(self):
        """Cleanup save system and shutdown thread pool"""
        if not self.is_active:
            return
        
        self.logger.info("Cleaning up image save system...")
        self.is_active = False
        self.stop_event.set()
        
        # Shutdown thread pool
        if self.save_executor:
            try:
                # Wait for current save operations to complete
                # Note: timeout parameter was added in Python 3.9
                self.save_executor.shutdown(wait=True)
                self.logger.info("Save thread pool shutdown complete")
            except Exception as e:
                self.logger.error(f"Save thread pool shutdown error: {e}")
        
        # Set executor to None after shutdown
        self.save_executor = None
        
        # Log final statistics
        stats = self.get_save_statistics()
        self.logger.info(f"Save statistics: {stats['successful_saves']}/{stats['total_saves']} successful "
                        f"({stats['success_rate']:.1f}% success rate)")
        
        self.logger.info("Image save system cleanup complete")
    
    def __enter__(self):
        """Context manager entry"""
        if self.initialize_save_system():
            return self
        else:
            raise RuntimeError("Failed to initialize save system")
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.cleanup_save_system()
