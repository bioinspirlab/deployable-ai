"""
CameraManager Module for VmbPy Multi-Camera Driver

Handles all VmbPy system interactions including:
- VmbPy system initialization and cleanup
- Camera discovery with proper None handling
- Individual camera configuration with correct setting order
- Trigger configuration management
- Camera context management for runtime updates
- Hardware feature detection and validation

Preserves all VmbPy-specific requirements and edge cases from the original driver.
"""

import time
import logging
from typing import List, Dict, Optional, Callable, Any, Tuple
from dataclasses import dataclass, field
from contextlib import contextmanager

# VmbPy imports
try:
    import vmbpy
    from vmbpy import VmbSystem, Camera, Frame, PixelFormat
    VMBPY_AVAILABLE = True
except ImportError:
    VMBPY_AVAILABLE = False
    # Mock classes for testing without VmbPy
    class VmbSystem:
        @staticmethod
        def get_instance():
            return None
    class Camera:
        pass
    class Frame:
        pass
    class PixelFormat:
        pass

from config_manager import ConfigurationManager, CameraSettings


@dataclass
class CameraInfo:
    """Enhanced camera information with performance metrics and trigger status"""
    camera: Camera
    camera_id: str
    display_name: str
    settings: CameraSettings
    is_configured: bool = False
    is_streaming: bool = False
    context_active: bool = False
    
    # Performance tracking
    frame_count: int = 0
    fps: float = 0.0
    last_fps_time: float = 0.0
    last_frame_time: float = 0.0
    error_count: int = 0
    dropped_frames: int = 0
    
    # Trigger-related fields
    trigger_enabled: bool = False
    trigger_count: int = 0
    trigger_missed: int = 0
    last_trigger_time: float = 0.0
    
    # Hardware info
    camera_model: str = ""
    camera_serial: str = ""
    temperature: Optional[float] = None


class CameraManager:
    """
    Manages VmbPy camera system and individual camera operations.
    
    Handles camera discovery, configuration, and lifecycle management
    while preserving VmbPy system requirements and supporting runtime updates.
    """
    
    def __init__(self, config_manager: ConfigurationManager):
        self.config_manager = config_manager
        self.logger = self._setup_logger()
        
        # VmbPy system
        self.vmb_system: Optional[VmbSystem] = None
        self.system_initialized = False
        
        # Camera management
        self.cameras: List[CameraInfo] = []
        self.camera_lookup: Dict[str, CameraInfo] = {}  # Fast lookup by camera_id
        
        # Configuration
        self.system_config = self.config_manager.get_system_config()
        
        # Validate VmbPy availability
        if not VMBPY_AVAILABLE:
            self.logger.error("VmbPy not available - camera operations will fail")
    
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for camera manager"""
        logger = logging.getLogger('CameraManager')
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
    
    def initialize_vmb_system(self) -> bool:
        """
        Initialize VmbPy system with proper error handling.
        
        Returns:
            bool: True if successful, False otherwise
        """
        if not VMBPY_AVAILABLE:
            self.logger.error("VmbPy not available")
            return False
            
        try:
            self.logger.info("Initializing VmbPy system...")
            
            # Get VmbPy system instance
            self.vmb_system = VmbSystem.get_instance()
            if self.vmb_system is None:
                self.logger.error("Failed to get VmbPy system instance")
                return False
            
            # Enter VmbPy system context
            self.vmb_system.__enter__()
            self.system_initialized = True
            
            # Log system information
            try:
                version = self.vmb_system.get_version()
                self.logger.info(f"VmbPy version: {version}")
            except Exception as e:
                self.logger.debug(f"Could not get VmbPy version: {e}")
            
            # Wait for system stabilization (from original driver)
            startup_delay = self.system_config.get('startup_delay', 2.0)
            self.logger.info(f"Waiting {startup_delay}s for system stabilization...")
            time.sleep(startup_delay)
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to initialize VmbPy system: {e}")
            self.system_initialized = False
            return False
    
    def discover_cameras(self) -> bool:
        """
        Discover available cameras with proper None handling - FIXED
        
        Implements the VmbPy-specific edge case handling from the original driver.
        
        Returns:
            bool: True if cameras found, False otherwise
        """
        if not self.system_initialized:
            self.logger.error("VmbPy system not initialized")
            return False

        try:
            self.logger.info("Discovering cameras...")
            
            # Camera discovery with retries (from original driver)
            available_cameras = []
            discovery_attempts = 3
            
            for attempt in range(discovery_attempts):
                try:
                    discovered = self.vmb_system.get_all_cameras()
                    
                    # CRITICAL: Handle VmbPy returning None (would cause iteration errors)
                    if discovered is None:
                        self.logger.warning(f"Discovery attempt {attempt + 1}: VmbPy returned None")
                        discovered = []
                    elif not hasattr(discovered, '__iter__'):
                        self.logger.warning(f"Discovery attempt {attempt + 1}: Non-iterable result")
                        discovered = []
                    else:
                        # Convert to list and filter out None values
                        discovered = [cam for cam in discovered if cam is not None]
                    
                    if discovered:
                        available_cameras = discovered
                        break
                        
                    self.logger.warning(f"Discovery attempt {attempt + 1}/{discovery_attempts}: No cameras found")
                    if attempt < discovery_attempts - 1:
                        time.sleep(0.5)
                        
                except Exception as e:
                    self.logger.error(f"Discovery attempt {attempt + 1} failed: {e}")
                    if attempt < discovery_attempts - 1:
                        time.sleep(0.5)
            
            if not available_cameras:
                self.logger.error("No cameras discovered after all attempts")
                return False
            
            self.logger.info(f"Discovered {len(available_cameras)} cameras")
            
            # Select cameras based on configuration
            selected_cameras = self._select_cameras(available_cameras)
            if not selected_cameras:
                self.logger.error("No cameras selected after filtering")
                return False
            
            # Create CameraInfo objects with enhanced error handling
            self.cameras = []
            self.camera_lookup = {}
            
            for i, camera in enumerate(selected_cameras):
                try:
                    # Get camera information safely with detailed logging
                    self.logger.debug(f"Processing camera {i}: {type(camera)}")
                    
                    camera_id = self._safe_get_camera_id(camera)
                    self.logger.debug(f"Camera {i} ID: {camera_id}")
                    
                    # FIXED: Check for None camera_id before using in string operations
                    if camera_id is None or camera_id == "camera_is_none":
                        self.logger.error(f"Camera {i}: Invalid camera ID, skipping")
                        continue
                    
                    # Create display name with safe string operations
                    if len(camera_id) > 6:
                        display_name = f"Cam{i+1}_{camera_id[-6:]}"
                    else:
                        display_name = f"Cam{i+1}_{camera_id}"
                    
                    self.logger.debug(f"Camera {i} display name: {display_name}")
                    
                    # Get camera-specific settings
                    camera_settings = self.config_manager.get_camera_settings(display_name)
                    
                    # Get additional camera info with safe methods
                    camera_model = self._safe_get_camera_model(camera)
                    camera_serial = self._safe_get_camera_serial(camera)
                    
                    self.logger.debug(f"Camera {i} model: {camera_model}, serial: {camera_serial}")
                    
                    # FIXED: Check if model is None before using in string comparison
                    if camera_model is None:
                        camera_model = "unknown_model"
                    if camera_serial is None:
                        camera_serial = "unknown_serial"
                    
                    # Create CameraInfo
                    cam_info = CameraInfo(
                        camera=camera,
                        camera_id=camera_id,
                        display_name=display_name,
                        settings=camera_settings,
                        camera_model=camera_model,
                        camera_serial=camera_serial,
                        trigger_enabled=(camera_settings.trigger_mode == 'On')
                    )
                    
                    self.cameras.append(cam_info)
                    self.camera_lookup[camera_id] = cam_info
                    
                    self.logger.info(f"Added {display_name}: {camera_model} (ID: {camera_id})")
                    
                except Exception as e:
                    self.logger.error(f"Failed to process camera {i}: {e}")
                    # Enhanced error logging
                    import traceback
                    self.logger.debug(f"Camera {i} processing traceback:\n{traceback.format_exc()}")
                    continue
            
            if not self.cameras:
                self.logger.error("No valid cameras after processing")
                return False
            
            self.logger.info(f"Successfully processed {len(self.cameras)} cameras")
            return True
            
        except Exception as e:
            self.logger.error(f"Camera discovery failed: {e}")
            import traceback
            self.logger.debug(f"Discovery traceback:\n{traceback.format_exc()}")
            return False
    
    def _select_cameras(self, available_cameras: List[Camera]) -> List[Camera]:
        """
        Select cameras based on configuration.
        
        Args:
            available_cameras: List of discovered cameras
            
        Returns:
            List[Camera]: Selected cameras
        """
        configured_ids = self.config_manager.get_camera_ids()
        
        if not configured_ids:
            # Auto-select based on max_cameras
            max_cameras = self.system_config.get('max_cameras', 3)
            selected = available_cameras[:max_cameras]
            self.logger.info(f"Auto-selected {len(selected)} cameras (max: {max_cameras})")
            return selected
        
        # Select specific cameras by ID
        selected = []
        for cam_id in configured_ids:
            try:
                camera = self.vmb_system.get_camera_by_id(cam_id)
                if camera is not None:
                    selected.append(camera)
                    self.logger.info(f"Selected camera by ID: {cam_id}")
                else:
                    self.logger.warning(f"Camera ID not found: {cam_id}")
            except Exception as e:
                self.logger.error(f"Error selecting camera {cam_id}: {e}")
        
        return selected
    
    def _safe_get_camera_id(self, camera: Camera) -> str:
        """Safely get camera ID with fallback and detailed error logging"""
        try:
            if camera is None:
                self.logger.error("Camera object is None")
                return "camera_is_none"
                
            if not hasattr(camera, 'get_id'):
                self.logger.error("Camera has no get_id method")
                return "no_get_id_method"
                
            camera_id = camera.get_id()
            
            if camera_id is None:
                self.logger.warning("Camera.get_id() returned None")
                return "unknown_id"
                
            return str(camera_id)  # Ensure it's a string
            
        except Exception as e:
            self.logger.error(f"Error getting camera ID: {e}")
            return f"error_{int(time.time())}"
 

    def _safe_get_camera_model(self, camera: Camera) -> str:
        """Safely get camera model with fallback"""
        try:
            if camera is None:
                return "camera_is_none"
                
            if not hasattr(camera, 'get_model'):
                return "no_get_model_method"
                
            model = camera.get_model()
            
            if model is None:
                self.logger.warning("Camera.get_model() returned None")
                return "unknown_model"
                
            return str(model)
            
        except Exception as e:
            self.logger.error(f"Error getting camera model: {e}")
            return "error_model"

    def _safe_get_camera_serial(self, camera: Camera) -> str:
        """Safely get camera serial with fallback"""
        try:
            if camera is None:
                return "camera_is_none"
                
            if not hasattr(camera, 'get_serial'):
                return "no_get_serial_method"
                
            serial = camera.get_serial()
            
            if serial is None:
                self.logger.warning("Camera.get_serial() returned None")
                return "unknown_serial"
                
            return str(serial)
            
        except Exception as e:
            self.logger.error(f"Error getting camera serial: {e}")
            return "error_serial"

    
    def configure_camera(self, cam_info: CameraInfo) -> bool:
        """
        Configure individual camera with proper VmbPy setting order.
        
        Implements the exact configuration logic from the original driver
        with proper error handling and setting order.
        
        Args:
            cam_info: Camera information object
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            camera = cam_info.camera
            camera_name = cam_info.display_name
            settings = cam_info.settings
            
            self.logger.info(f"Configuring {camera_name}...")
            
            # Enter camera context
            camera.__enter__()
            cam_info.context_active = True
            
            self.logger.info(f"  Using profile: {settings.profile_used}")
            if settings.overrides_applied:
                self.logger.info(f"  Applied overrides: {settings.overrides_applied}")
            
            # Apply configuration in VmbPy-safe order
            success = self._apply_camera_settings(camera, settings, camera_name)
            
            if success:
                cam_info.is_configured = True
                self.logger.info(f"Configuration complete for {camera_name}")
                return True
            else:
                self.logger.error(f"Configuration failed for {camera_name}")
                return False
                
        except Exception as e:
            self.logger.error(f"Failed to configure {cam_info.display_name}: {e}")
            import traceback
            self.logger.debug(f"Configuration traceback: {traceback.format_exc()}")
            return False
    
    def _apply_camera_settings(self, camera: Camera, settings: CameraSettings, camera_name: str) -> bool:
        """
        Apply settings to camera with exact VmbPy order from original driver.
        
        This preserves the critical setting order and error handling.
        """
        try:
            # Step 1: GeV packet size optimization (from original driver)
            self._optimize_packet_size(camera, camera_name)
            
            # Step 2: Pixel format configuration
            self._configure_pixel_format(camera, settings, camera_name)
            
            # Step 3: Resolution configuration
            self._configure_resolution(camera, settings, camera_name)
            
            # Step 4: Trigger vs Free-running configuration
            if settings.trigger_mode == 'On':
                return self._configure_trigger_mode(camera, settings, camera_name)
            else:
                return self._configure_free_running_mode(camera, settings, camera_name)
                
        except Exception as e:
            self.logger.error(f"Error applying settings to {camera_name}: {e}")
            return False
    
    def _optimize_packet_size(self, camera: Camera, camera_name: str):
        """Optimize GeV packet size (from original driver)"""
        try:
            streams = camera.get_streams()
            if streams:
                stream = streams[0]
                if hasattr(stream, 'GVSPAdjustPacketSize'):
                    stream.GVSPAdjustPacketSize.run()
                    while not stream.GVSPAdjustPacketSize.is_done():
                        time.sleep(0.001)
                    self.logger.debug(f"  {camera_name}: Packet size optimized")
        except Exception as e:
            self.logger.debug(f"  {camera_name}: Packet optimization error: {e}")
    
    def _configure_pixel_format(self, camera: Camera, settings: CameraSettings, camera_name: str):
        """Configure pixel format with auto-selection logic from original driver"""
        try:
            pixel_format = settings.pixel_format
            available_formats = camera.get_pixel_formats()
            
            # Handle VmbPy returning None or non-iterable
            if available_formats is None:
                self.logger.warning(f"  {camera_name}: Could not get available pixel formats")
                available_formats = []
            elif not hasattr(available_formats, '__iter__'):
                available_formats = []
            else:
                # Filter out None values
                available_formats = [f for f in available_formats if f is not None]
            
            self.logger.debug(f"  {camera_name}: Available formats: {[str(f) for f in available_formats]}")
            
            if pixel_format == 'auto_bayer' and available_formats:
                # Auto-select Bayer format (from original driver logic)
                bayer_formats = [f for f in available_formats if 'Bayer' in str(f)]
                
                if bayer_formats:
                    # Prefer 8-bit Bayer formats
                    bayer_8bit = [f for f in bayer_formats if '8' in str(f)]
                    selected_format = bayer_8bit[0] if bayer_8bit else bayer_formats[0]
                    camera.set_pixel_format(selected_format)
                    self.logger.info(f"  {camera_name}: Auto-selected Bayer format: {selected_format}")
                elif available_formats:
                    selected_format = available_formats[0]
                    camera.set_pixel_format(selected_format)
                    self.logger.info(f"  {camera_name}: No Bayer format found, using: {selected_format}")
                    
        except Exception as e:
            self.logger.warning(f"  {camera_name}: Pixel format configuration error: {e}")
    
    def _configure_resolution(self, camera: Camera, settings: CameraSettings, camera_name: str):
        """Configure resolution with range validation"""
        try:
            if hasattr(camera, 'Width') and hasattr(camera, 'Height'):
                # Set width
                if hasattr(camera.Width, 'get_range'):
                    width_range = camera.Width.get_range()
                    actual_width = max(min(settings.width, width_range[1]), width_range[0])
                    camera.Width.set(actual_width)
                else:
                    camera.Width.set(settings.width)
                
                # Set height
                if hasattr(camera.Height, 'get_range'):
                    height_range = camera.Height.get_range()
                    actual_height = max(min(settings.height, height_range[1]), height_range[0])
                    camera.Height.set(actual_height)
                else:
                    camera.Height.set(settings.height)

                if hasattr(camera.OffsetX, 'get_range'):
                    offsetX_range = camera.OffsetX.get_range()
                    actual_offsetX = max(min(settings.offsetX, offsetX_range[1]),offsetX_range[0])
                    camera.OffsetX.set(actual_offsetX)
                else:
                    camera.OffsetX.set(settings.offsetX)


                if hasattr(camera.OffsetY, 'get_range'):
                    offsetY_range = camera.OffsetY.get_range()
                    actual_offsetY = max(min(settings.offsetY, offsetY_range[1]),offsetY_range[0])
                    camera.OffsetY.set(actual_offsetY)
                else:
                    camera.OffsetY.set(settings.offsetY)



                
                # Verify final resolution
                final_width = camera.Width.get()
                final_height = camera.Height.get()
                final_offsetX = camera.OffsetX.get()
                final_offsetY = camera.OffsetY.get()
                self.logger.info(f"  {camera_name}: Resolution: {final_width}x{final_height}")
                self.logger.info(f"  {camera_name}: Offsets: {final_offsetX}x{final_offsetY}")
                
        except Exception as e:
            self.logger.warning(f"  {camera_name}: Resolution configuration error: {e}")
    
    def _configure_trigger_mode(self, camera: Camera, settings: CameraSettings, camera_name: str) -> bool:
        """
        Configure external trigger mode with exact logic from original driver.
        
        Critical: Setting order matters for VmbPy trigger configuration!
        """
        try:
            self.logger.info(f"  {camera_name}: Configuring external trigger...")
            
            # Step 1: Set acquisition mode to Continuous first
            if hasattr(camera, 'AcquisitionMode'):
                camera.AcquisitionMode.set('Continuous')
                self.logger.debug(f"  {camera_name}: Acquisition mode: Continuous")
            
            # Step 2: Configure trigger selector
            if hasattr(camera, 'TriggerSelector'):
                try:
                    camera.TriggerSelector.set(settings.trigger_selector)
                    self.logger.info(f"  {camera_name}: Trigger selector: {settings.trigger_selector}")
                except Exception as e:
                    self.logger.warning(f"  {camera_name}: Trigger selector setting failed: {e}")
            
            # Step 3: Set trigger source
            if hasattr(camera, 'TriggerSource'):
                try:
                    available_sources = camera.TriggerSource.get_available_entries()
                    self.logger.debug(f"  {camera_name}: Available trigger sources: {[str(s) for s in available_sources]}")
                    
                    camera.TriggerSource.set(settings.trigger_source)
                    actual_source = camera.TriggerSource.get()
                    self.logger.info(f"  {camera_name}: Trigger source: {actual_source}")
                except Exception as e:
                    self.logger.warning(f"  {camera_name}: Trigger source setting failed: {e}")
            
            # Step 4: Set exposure mode (critical for CSI2 cameras)
            if hasattr(camera, 'ExposureMode'):
                try:
                    available_modes = camera.ExposureMode.get_available_entries()
                    self.logger.debug(f"  {camera_name}: Available exposure modes: {[str(m) for m in available_modes]}")
                    
                    camera.ExposureMode.set(settings.exposure_mode)
                    actual_mode = camera.ExposureMode.get()
                    self.logger.info(f"  {camera_name}: Exposure mode: {actual_mode}")
                except Exception as e:
                    self.logger.warning(f"  {camera_name}: Exposure mode setting failed: {e}")
            
            # Step 5: Set trigger activation
            if hasattr(camera, 'TriggerActivation'):
                try:
                    camera.TriggerActivation.set(settings.trigger_activation)
                    self.logger.info(f"  {camera_name}: Trigger activation: {settings.trigger_activation}")
                except Exception as e:
                    self.logger.warning(f"  {camera_name}: Trigger activation setting failed: {e}")
            
            # Step 6: Set trigger delay if specified
            if settings.trigger_delay > 0 and hasattr(camera, 'TriggerDelay'):
                try:
                    camera.TriggerDelay.set(settings.trigger_delay)
                    self.logger.info(f"  {camera_name}: Trigger delay: {settings.trigger_delay} µs")
                except Exception as e:
                    self.logger.warning(f"  {camera_name}: Trigger delay setting failed: {e}")
            
            # Step 7: Disable auto modes for triggered operation
            self._disable_auto_modes(camera, camera_name)
            
            # Step 8: Configure exposure and gain and gamma for trigger mode
            self._configure_trigger_exposure_gain_gamma(camera, settings, camera_name)
            
            # Step 9: Finally enable trigger mode
            if hasattr(camera, 'TriggerMode'):
                camera.TriggerMode.set('On')
                actual_trigger_mode = camera.TriggerMode.get()
                self.logger.info(f"  {camera_name}: Trigger mode enabled: {actual_trigger_mode}")
            else:
                self.logger.error(f"  {camera_name}: TriggerMode feature not available!")
                return False
            
            self.logger.info(f"  {camera_name}: External trigger configuration complete")
            return True
            
        except Exception as e:
            self.logger.error(f"  {camera_name}: Trigger configuration failed: {e}")
            return False
    
    def _configure_free_running_mode(self, camera: Camera, settings: CameraSettings, camera_name: str) -> bool:
        """Configure free-running mode with logic from original driver"""
        try:
            self.logger.info(f"  {camera_name}: Configuring free-running mode...")
            
            # Disable auto modes first
            self._disable_auto_modes(camera, camera_name)
            
            # Set acquisition and trigger modes
            if hasattr(camera, 'AcquisitionMode'):
                camera.AcquisitionMode.set(settings.acquisition_mode)
                self.logger.debug(f"  {camera_name}: Acquisition mode: {settings.acquisition_mode}")
            
            if hasattr(camera, 'TriggerMode'):
                camera.TriggerMode.set('Off')
                self.logger.debug(f"  {camera_name}: Trigger mode: Off")
            
            # Configure frame rate
            self._configure_frame_rate(camera, settings, camera_name)
            
            # Configure exposure and gain and gamma
            self._configure_exposure_gain_gamma(camera, settings, camera_name)
            
            return True
            
        except Exception as e:
            self.logger.error(f"  {camera_name}: Free-running configuration failed: {e}")
            return False
    
    def _disable_auto_modes(self, camera: Camera, camera_name: str):
        """Disable auto exposure and gain modes"""
        try:
            if hasattr(camera, 'ExposureAuto'):
                camera.ExposureAuto.set('Off')
                self.logger.debug(f"  {camera_name}: Auto exposure disabled")
        except Exception as e:
            self.logger.debug(f"  {camera_name}: Auto exposure disable failed: {e}")
            
        try:
            if hasattr(camera, 'GainAuto'):
                camera.GainAuto.set('Off')
                self.logger.debug(f"  {camera_name}: Auto gain disabled")
        except Exception as e:
            self.logger.debug(f"  {camera_name}: Auto gain disable failed: {e}")
    
    def _configure_frame_rate(self, camera: Camera, settings: CameraSettings, camera_name: str):
        """Configure frame rate for free-running mode"""
        try:
            # Enable frame rate control
            if hasattr(camera, 'AcquisitionFrameRateEnable'):
                camera.AcquisitionFrameRateEnable.set(True)
                self.logger.debug(f"  {camera_name}: Frame rate control enabled")
            
            # Set frame rate
            if hasattr(camera, 'AcquisitionFrameRate'):
                fps_feature = camera.AcquisitionFrameRate
                
                # Check if writable
                is_writable = (hasattr(fps_feature, 'is_writable') and fps_feature.is_writable()) or \
                            (hasattr(fps_feature, 'is_writeable') and fps_feature.is_writeable())
                
                if is_writable:
                    if hasattr(fps_feature, 'get_range'):
                        fps_range = fps_feature.get_range()
                        target_fps = max(min(settings.frame_rate, fps_range[1]), fps_range[0])
                    else:
                        target_fps = settings.frame_rate
                    
                    fps_feature.set(target_fps)
                    actual_fps = fps_feature.get()
                    self.logger.info(f"  {camera_name}: Frame rate: {actual_fps:.1f} FPS")
                else:
                    actual_fps = fps_feature.get()
                    self.logger.warning(f"  {camera_name}: Frame rate read-only: {actual_fps:.1f} FPS")
                    
        except Exception as e:
            self.logger.warning(f"  {camera_name}: Frame rate configuration failed: {e}")
    
    def _configure_exposure_gain_gamma(self, camera: Camera, settings: CameraSettings, camera_name: str):
        """Configure exposure and gain for free-running mode"""
        # Exposure time
        try:
            if hasattr(camera, 'ExposureTime'):
                exp_feature = camera.ExposureTime
                if hasattr(exp_feature, 'get_range'):
                    exp_range = exp_feature.get_range()
                    target_exp = max(min(settings.exposure_time, exp_range[1]), exp_range[0])
                else:
                    target_exp = settings.exposure_time
                
                exp_feature.set(target_exp)
                actual_exp = exp_feature.get()
                self.logger.info(f"  {camera_name}: Exposure: {actual_exp:.1f} µs")
                
        except Exception as e:
            self.logger.warning(f"  {camera_name}: Exposure setting failed: {e}")
        
        # Gain
        try:
            if hasattr(camera, 'Gain'):
                gain_feature = camera.Gain
                if hasattr(gain_feature, 'get_range'):
                    gain_range = gain_feature.get_range()
                    target_gain = max(min(settings.gain, gain_range[1]), gain_range[0])
                else:
                    target_gain = settings.gain
                
                gain_feature.set(target_gain)
                actual_gain = gain_feature.get()
                self.logger.info(f"  {camera_name}: Gain: {actual_gain:.1f} dB")

        except Exception as e:
            self.logger.warning(f"  {camera_name}: Gain setting failed: {e}")

        # Gamma
        try: 
            if hasattr(camera, 'Gamma'):
                gamma_feature=camera.Gamma
                if hasattr(gamma_feature, 'get_range'):
                    gamma_range = gamma_feature.get_range()
                    target_gamma = max(min(settings.gamma,gamma_range[1]),gamma_range[0])
                else:
                    target_gamma = settings.gamma
                gamma_feature.set(target_gamma)
                actual_gamma = gamma_feature.get()
                self.logger.info(f"  {camera_name}: Gamma: {actual_gamma:.1f}")

                
        except Exception as e:
            self.logger.warning(f"  {camera_name}: Gamma setting failed: {e}")
    
    def _configure_trigger_exposure_gain_gamma(self, camera: Camera, settings: CameraSettings, camera_name: str):
        """Configure exposure and gain for trigger mode"""
        # Handle exposure time in trigger mode
        try:
            if hasattr(camera, 'ExposureTime'):
                exp_feature = camera.ExposureTime
                
                # Check if writable in trigger mode
                is_writable = (hasattr(exp_feature, 'is_writable') and exp_feature.is_writable()) or \
                            (hasattr(exp_feature, 'is_writeable') and exp_feature.is_writeable())
                
                if is_writable:
                    if hasattr(exp_feature, 'get_range'):
                        exp_range = exp_feature.get_range()
                        target_exp = max(min(settings.exposure_time, exp_range[1]), exp_range[0])
                    else:
                        target_exp = settings.exposure_time
                    
                    exp_feature.set(target_exp)
                    actual_exp = exp_feature.get()
                    self.logger.info(f"  {camera_name}: Baseline exposure: {actual_exp:.1f} µs")
                else:
                    # In TriggerWidth mode, exposure is controlled by trigger pulse
                    if settings.exposure_mode == 'TriggerWidth':
                        self.logger.info(f"  {camera_name}: Exposure controlled by trigger pulse width")
                    else:
                        try:
                            current_exp = exp_feature.get()
                            self.logger.warning(f"  {camera_name}: Exposure time read-only: {current_exp:.1f} µs")
                        except:
                            self.logger.warning(f"  {camera_name}: Could not read exposure time")
                            
        except Exception as e:
            if settings.exposure_mode == 'TriggerWidth':
                self.logger.info(f"  {camera_name}: Exposure controlled by trigger pulse width")
            else:
                self.logger.warning(f"  {camera_name}: Exposure setting failed: {e}")
        
        # Configure gain (same for both modes)
        self._configure_exposure_gain_gamma(camera, settings, camera_name)
    
    def get_camera_info(self, camera_id: str) -> Optional[CameraInfo]:
        """Get camera info by ID"""
        return self.camera_lookup.get(camera_id)
    
    def get_all_cameras(self) -> List[CameraInfo]:
        """Get all camera info objects"""
        return self.cameras.copy()
    
    def update_camera_setting(self, camera_id: str, setting_key: str, value: Any) -> bool:
        """
        Update a camera setting at runtime while maintaining context.
        
        This is the key feature for live configuration updates during streaming.
        
        Args:
            camera_id: Camera ID or display name
            setting_key: Setting to update
            value: New value
            
        Returns:
            bool: True if successful, False otherwise
        """
        cam_info = self.get_camera_info(camera_id)
        if cam_info is None:
            # Try lookup by display name
            cam_info = next((cam for cam in self.cameras if cam.display_name == camera_id), None)
            
        if cam_info is None:
            self.logger.error(f"Camera not found: {camera_id}")
            return False
            
        if not cam_info.context_active:
            self.logger.error(f"Camera context not active for {cam_info.display_name}")
            return False
            
        try:
            # Update configuration first
            self.config_manager.update_camera_setting(cam_info.display_name, setting_key, value)
            
            # Get updated settings
            updated_settings = self.config_manager.get_camera_settings(cam_info.display_name)
            cam_info.settings = updated_settings
            
            # Apply the specific setting to the camera
            success = self._apply_single_setting(cam_info.camera, setting_key, value, cam_info.display_name)
            
            if success:
                self.logger.info(f"Updated {cam_info.display_name}.{setting_key} = {value}")
                
                # Update trigger status if trigger mode changed
                if setting_key == 'trigger_mode':
                    cam_info.trigger_enabled = (value == 'On')
                    
                return True
            else:
                self.logger.error(f"Failed to apply {setting_key} to {cam_info.display_name}")
                return False
                
        except Exception as e:
            self.logger.error(f"Error updating {cam_info.display_name}.{setting_key}: {e}")
            return False
    
    def _apply_single_setting(self, camera: Camera, setting_key: str, value: Any, camera_name: str) -> bool:
        """
        Apply a single setting to camera with proper handling.
        
        Args:
            camera: VmbPy Camera object
            setting_key: Setting to apply
            value: Value to set
            camera_name: Camera name for logging
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if setting_key == 'exposure_time':
                return self._apply_exposure_time(camera, value, camera_name)
            elif setting_key == 'gain':
                return self._apply_gain(camera, value, camera_name)
            elif setting_key == 'gamma':
                return self._apply_gamma(camera, value, camera_name)
            elif setting_key == 'frame_rate':
                return self._apply_frame_rate(camera, value, camera_name)
            elif setting_key == 'trigger_mode':
                return self._apply_trigger_mode(camera, value, camera_name)
            elif setting_key == 'trigger_source':
                return self._apply_trigger_source(camera, value, camera_name)
            elif setting_key == 'exposure_mode':
                return self._apply_exposure_mode(camera, value, camera_name)
            elif setting_key in ['width', 'height']:
                self.logger.warning(f"Resolution changes require camera restart for {camera_name}")
                return False
            else:
                self.logger.warning(f"Runtime update not supported for {setting_key}")
                return False
                
        except Exception as e:
            self.logger.error(f"Error applying {setting_key} to {camera_name}: {e}")
            return False
    
    def _apply_exposure_time(self, camera: Camera, value: float, camera_name: str) -> bool:
        """Apply exposure time setting"""
        try:
            if hasattr(camera, 'ExposureTime'):
                exp_feature = camera.ExposureTime
                
                # Check if writable
                is_writable = (hasattr(exp_feature, 'is_writable') and exp_feature.is_writable()) or \
                            (hasattr(exp_feature, 'is_writeable') and exp_feature.is_writeable())
                
                if is_writable:
                    if hasattr(exp_feature, 'get_range'):
                        exp_range = exp_feature.get_range()
                        target_exp = max(min(value, exp_range[1]), exp_range[0])
                    else:
                        target_exp = value
                    
                    exp_feature.set(target_exp)
                    actual_exp = exp_feature.get()
                    self.logger.info(f"  {camera_name}: Exposure updated: {actual_exp:.1f} µs")
                    return True
                else:
                    self.logger.warning(f"  {camera_name}: Exposure time is read-only")
                    return False
            else:
                self.logger.error(f"  {camera_name}: ExposureTime feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Exposure time update failed: {e}")
            return False
    
    def _apply_gain(self, camera: Camera, value: float, camera_name: str) -> bool:
        """Apply gain setting"""
        try:
            if hasattr(camera, 'Gain'):
                gain_feature = camera.Gain
                if hasattr(gain_feature, 'get_range'):
                    gain_range = gain_feature.get_range()
                    target_gain = max(min(value, gain_range[1]), gain_range[0])
                else:
                    target_gain = value
                
                gain_feature.set(target_gain)
                actual_gain = gain_feature.get()
                self.logger.info(f"  {camera_name}: Gain updated: {actual_gain:.1f} dB")
                return True
            else:
                self.logger.error(f"  {camera_name}: Gain feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Gain update failed: {e}")
            return False
        
    def _apply_gamma(self, camera: Camera, value: float, camera_name: str) -> bool:
        """Apply gamma setting"""
        try:
            if hasattr(camera, 'Gamma'):
                gamma_feature = camera.Gamma
                if hasattr(gamma_feature, 'get_range'):
                    gamma_range = gamma_feature.get_range()
                    target_gamma = max(min(value, gamma_range[1]), gamma_range[0])
                else:
                    target_gamma = value
                
                gamma_feature.set(target_gamma)
                actual_gamma = gamma_feature.get()
                self.logger.info(f"  {camera_name}: gamma updated: {actual_gamma:.1f}")
                return True
            else:
                self.logger.error(f"  {camera_name}: gamma feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Gamma update failed: {e}")
            return False
    
    def _apply_frame_rate(self, camera: Camera, value: float, camera_name: str) -> bool:
        """Apply frame rate setting"""
        try:
            if hasattr(camera, 'AcquisitionFrameRate'):
                fps_feature = camera.AcquisitionFrameRate
                
                # Check if writable
                is_writable = (hasattr(fps_feature, 'is_writable') and fps_feature.is_writable()) or \
                            (hasattr(fps_feature, 'is_writeable') and fps_feature.is_writeable())
                
                if is_writable:
                    if hasattr(fps_feature, 'get_range'):
                        fps_range = fps_feature.get_range()
                        target_fps = max(min(value, fps_range[1]), fps_range[0])
                    else:
                        target_fps = value
                    
                    fps_feature.set(target_fps)
                    actual_fps = fps_feature.get()
                    self.logger.info(f"  {camera_name}: Frame rate updated: {actual_fps:.1f} FPS")
                    return True
                else:
                    self.logger.warning(f"  {camera_name}: Frame rate is read-only")
                    return False
            else:
                self.logger.error(f"  {camera_name}: Frame rate feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Frame rate update failed: {e}")
            return False
    
    def _apply_trigger_mode(self, camera: Camera, value: str, camera_name: str) -> bool:
        """Apply trigger mode setting (complex - may require reconfiguration)"""
        try:
            if hasattr(camera, 'TriggerMode'):
                current_mode = camera.TriggerMode.get()
                
                if current_mode != value:
                    camera.TriggerMode.set(value)
                    actual_mode = camera.TriggerMode.get()
                    self.logger.info(f"  {camera_name}: Trigger mode updated: {actual_mode}")
                    
                    # Note: Switching trigger modes may require additional configuration
                    if value == 'On':
                        self.logger.warning(f"  {camera_name}: Trigger enabled - ensure trigger source is configured")
                    else:
                        self.logger.info(f"  {camera_name}: Switched to free-running mode")
                        
                    return True
                else:
                    self.logger.debug(f"  {camera_name}: Trigger mode already {value}")
                    return True
            else:
                self.logger.error(f"  {camera_name}: TriggerMode feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Trigger mode update failed: {e}")
            return False
    
    def _apply_trigger_source(self, camera: Camera, value: str, camera_name: str) -> bool:
        """Apply trigger source setting"""
        try:
            if hasattr(camera, 'TriggerSource'):
                camera.TriggerSource.set(value)
                actual_source = camera.TriggerSource.get()
                self.logger.info(f"  {camera_name}: Trigger source updated: {actual_source}")
                return True
            else:
                self.logger.error(f"  {camera_name}: TriggerSource feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Trigger source update failed: {e}")
            return False
    
    def _apply_exposure_mode(self, camera: Camera, value: str, camera_name: str) -> bool:
        """Apply exposure mode setting"""
        try:
            if hasattr(camera, 'ExposureMode'):
                camera.ExposureMode.set(value)
                actual_mode = camera.ExposureMode.get()
                self.logger.info(f"  {camera_name}: Exposure mode updated: {actual_mode}")
                return True
            else:
                self.logger.error(f"  {camera_name}: ExposureMode feature not available")
                return False
                
        except Exception as e:
            self.logger.error(f"  {camera_name}: Exposure mode update failed: {e}")
            return False
    
    @contextmanager
    def camera_context(self, camera_id: str):
        """
        Context manager for safe camera operations.
        
        Usage:
            with camera_manager.camera_context('Cam1_05D94F') as camera:
                # Perform operations on camera
                pass
        """
        cam_info = self.get_camera_info(camera_id)
        if cam_info is None:
            cam_info = next((cam for cam in self.cameras if cam.display_name == camera_id), None)
            
        if cam_info is None:
            raise ValueError(f"Camera not found: {camera_id}")
            
        try:
            if not cam_info.context_active:
                cam_info.camera.__enter__()
                cam_info.context_active = True
                was_active = False
            else:
                was_active = True
                
            yield cam_info.camera
            
        finally:
            if not was_active and cam_info.context_active:
                try:
                    cam_info.camera.__exit__(None, None, None)
                    cam_info.context_active = False
                except Exception as e:
                    self.logger.error(f"Error closing camera context for {cam_info.display_name}: {e}")
    
    def read_camera_temperature(self, camera_id: str) -> Optional[float]:
        """Read camera temperature if available"""
        cam_info = self.get_camera_info(camera_id)
        if cam_info is None:
            return None
            
        try:
            camera = cam_info.camera
            if hasattr(camera, 'DeviceTemperature'):
                temp = camera.DeviceTemperature.get()
                cam_info.temperature = temp
                return temp
            else:
                return None
                
        except Exception as e:
            self.logger.debug(f"Could not read temperature for {cam_info.display_name}: {e}")
            return None
    
    def get_camera_feature_info(self, camera_id: str, feature_name: str) -> Dict[str, Any]:
        """
        Get detailed information about a camera feature.
        
        Useful for debugging and feature discovery.
        """
        cam_info = self.get_camera_info(camera_id)
        if cam_info is None:
            return {}
            
        try:
            camera = cam_info.camera
            if not hasattr(camera, feature_name):
                return {'available': False, 'error': 'Feature not found'}
            
            feature = getattr(camera, feature_name)
            info = {'available': True}
            
            # Try to get various feature properties
            try:
                info['current_value'] = feature.get()
            except:
                info['current_value'] = 'Could not read'
            
            try:
                if hasattr(feature, 'get_range'):
                    info['range'] = feature.get_range()
            except:
                pass
            
            try:
                if hasattr(feature, 'get_available_entries'):
                    info['available_values'] = [str(v) for v in feature.get_available_entries()]
            except:
                pass
            
            try:
                info['is_writable'] = (hasattr(feature, 'is_writable') and feature.is_writable()) or \
                                   (hasattr(feature, 'is_writeable') and feature.is_writeable())
            except:
                info['is_writable'] = 'Unknown'
            
            return info
            
        except Exception as e:
            return {'available': False, 'error': str(e)}
    
    def configure_all_cameras(self) -> bool:
        """
        Configure all discovered cameras.
        
        Returns:
            bool: True if all cameras configured successfully
        """
        if not self.cameras:
            self.logger.error("No cameras to configure")
            return False
        
        success_count = 0
        
        for cam_info in self.cameras:
            if self.configure_camera(cam_info):
                success_count += 1
            else:
                self.logger.error(f"Failed to configure {cam_info.display_name}")
        
        self.logger.info(f"Configured {success_count}/{len(self.cameras)} cameras")
        return success_count == len(self.cameras)
    
    def get_configuration_summary(self) -> Dict[str, Any]:
        """Get summary of current camera configurations"""
        summary = {
            'total_cameras': len(self.cameras),
            'configured_cameras': sum(1 for cam in self.cameras if cam.is_configured),
            'trigger_cameras': sum(1 for cam in self.cameras if cam.trigger_enabled),
            'cameras': []
        }
        
        for cam_info in self.cameras:
            cam_summary = {
                'display_name': cam_info.display_name,
                'camera_id': cam_info.camera_id,
                'model': cam_info.camera_model,
                'serial': cam_info.camera_serial,
                'is_configured': cam_info.is_configured,
                'context_active': cam_info.context_active,
                'profile_used': cam_info.settings.profile_used,
                'resolution': f"{cam_info.settings.width}x{cam_info.settings.height}",
                'frame_rate': cam_info.settings.frame_rate,
                'trigger_mode': cam_info.settings.trigger_mode,
                'exposure_time': cam_info.settings.exposure_time,
                'gain': cam_info.settings.gain,
                'gamma': cam_info.settings.gamma,
                'overrides_applied': cam_info.settings.overrides_applied
            }
            summary['cameras'].append(cam_summary)
        
        return summary
    
    def cleanup_cameras(self):
        """Cleanup camera contexts"""
        self.logger.info("Cleaning up cameras...")
        
        for cam_info in self.cameras:
            if cam_info.context_active:
                try:
                    cam_info.camera.__exit__(None, None, None)
                    cam_info.context_active = False
                    self.logger.debug(f"Closed context for {cam_info.display_name}")
                except Exception as e:
                    self.logger.error(f"Error closing context for {cam_info.display_name}: {e}")
    
    def cleanup_vmb_system(self):
        """Cleanup VmbPy system"""
        if self.system_initialized and self.vmb_system:
            try:
                self.cleanup_cameras()
                self.vmb_system.__exit__(None, None, None)
                self.system_initialized = False
                self.logger.info("VmbPy system context closed")
            except Exception as e:
                self.logger.error(f"VmbPy system cleanup error: {e}")
    
    def __enter__(self):
        """Context manager entry"""
        if self.initialize_vmb_system():
            return self
        else:
            raise RuntimeError("Failed to initialize VmbPy system")
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.cleanup_vmb_system()
    
    def is_system_ready(self) -> bool:
        """Check if system is ready for camera operations"""
        return self.system_initialized and len(self.cameras) > 0
    
    def get_camera_count(self) -> int:
        """Get number of discovered cameras"""
        return len(self.cameras)
    
    def get_configured_camera_count(self) -> int:
        """Get number of successfully configured cameras"""
        return sum(1 for cam in self.cameras if cam.is_configured)