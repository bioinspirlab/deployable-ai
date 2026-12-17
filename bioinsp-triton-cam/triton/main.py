"""
Unified Multi-Camera Driver 

Orchestrates all modular components into a complete high-performance
VmbPy multi-camera system with external trigger support.

Integrates:
- ConfigurationManager: YAML config with profiles and runtime updates
- CameraManager: VmbPy system management with proper context handling
- FrameProcessor: Frame processing with format conversion
- StreamingManager: Complete threading architecture with queue management
- ImageSaver: Async image saving with raw Bayer + debayered pairs
- VideoStreamer: GStreamer-based RTSP and file video streaming
- LCMPublisher: LCM message publishing for external visualization
- ImageArchiver: Automatic image archival and compression
"""

import sys
import time
import signal
import logging
import os
import json
import threading
from typing import Optional, List, Dict, Any
from pathlib import Path
from datetime import datetime
import argparse

from config_manager import ConfigurationManager
from camera_manager import CameraManager
from frame_processor import FrameProcessor
from streaming_manager import StreamingManager
from image_saver import ImageSaver
from gstreamer import GStreamerVideoStreamer as VideoStreamer
from lcm_publisher import LCMPublisher
from image_archiver import ImageArchiver


class ShutdownManager:
    """
    CRITICAL: Manages coordinated shutdown of all components
    
    This prevents the infinite loop by ensuring only ONE shutdown sequence runs
    """
    
    def __init__(self):
        self.shutdown_initiated = False
        self.shutdown_lock = threading.Lock()
        self.shutdown_complete = threading.Event()
        self.logger = logging.getLogger('ShutdownManager')
    
    def initiate_shutdown(self, reason: str = "Unknown") -> bool:
        """
        Initiate shutdown sequence - only runs once
        
        Returns:
            bool: True if this call initiated shutdown, False if already in progress
        """
        with self.shutdown_lock:
            if self.shutdown_initiated:
                self.logger.debug(f"Shutdown already in progress, ignoring request: {reason}")
                return False
            
            self.shutdown_initiated = True
            self.logger.info(f"🛑 SHUTDOWN INITIATED: {reason}")
            return True
    
    def wait_for_shutdown(self, timeout: float = 30.0) -> bool:
        """Wait for shutdown to complete with timeout"""
        return self.shutdown_complete.wait(timeout)
    
    def mark_shutdown_complete(self):
        """Mark shutdown as complete"""
        self.shutdown_complete.set()
        self.logger.info("✅ SHUTDOWN COMPLETE")


class VerboseFormatter(logging.Formatter):
    """Enhanced formatter for verbose logging with component identification - FIXED"""
    
    def __init__(self, fmt=None, datefmt=None, style='%'):
        super().__init__(fmt, datefmt, style)
        
        self.colors = {
            'DEBUG': '\033[36m',    # Cyan
            'INFO': '\033[32m',     # Green
            'WARNING': '\033[33m',  # Yellow
            'ERROR': '\033[31m',    # Red
            'CRITICAL': '\033[35m', # Magenta
        }
        self.reset = '\033[0m'
    
    def format(self, record):
        # PROTECTED: Handle shutdown-related logging errors
        try:
            formatted_record = super().format(record)
            
            if not hasattr(record, 'funcName'):
                record.funcName = 'unknown'
            if not hasattr(record, 'threadName'):
                record.threadName = 'MainThread'
            
            level_color = self.colors.get(record.levelname, '')
            
            if hasattr(record, 'component'):
                component = record.component
            else:
                component = record.name.split('.')[-1]
            
            enhanced_formatted = (f"{level_color}[{record.levelname:8}]{self.reset} "
                                f"{record.asctime} | "
                                f"{component:15} | "
                                f"{record.threadName:12} | "
                                f"{record.funcName:20} | "
                                f"{record.getMessage()}")
            
            if record.exc_info:
                enhanced_formatted += '\n' + self.formatException(record.exc_info)
                
            return enhanced_formatted
        except Exception:
            # CRITICAL: If logging itself fails during shutdown, return minimal info
            return f"[LOGGING ERROR] {record.getMessage() if hasattr(record, 'getMessage') else str(record)}"


def setup_enhanced_logging(log_level: str = 'INFO', verbose: bool = False, 
                          log_file: Optional[str] = None) -> logging.Logger:
    """Setup enhanced logging system with shutdown protection"""
    
    # Clear any existing handlers
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
    
    # Set root level
    if verbose:
        root_logger.setLevel(logging.DEBUG)
        effective_level = 'DEBUG'
    else:
        root_logger.setLevel(getattr(logging, log_level.upper()))
        effective_level = log_level.upper()
    
    # Console handler with protection
    console_handler = logging.StreamHandler(sys.stdout)
    
    if verbose:
        console_formatter = VerboseFormatter(
            fmt='%(asctime)s.%(msecs)03d | %(name)-20s | %(threadName)-12s | %(funcName)-20s | %(levelname)-8s | %(message)s',
            datefmt='%H:%M:%S'
        )
    else:
        console_formatter = logging.Formatter(
            '%(asctime)s - %(name)-15s - %(levelname)-8s - %(message)s',
            datefmt='%H:%M:%S'
        )
    
    console_handler.setFormatter(console_formatter)
    console_handler.setLevel(getattr(logging, effective_level))
    root_logger.addHandler(console_handler)
    
    # File handler if specified
    if log_file:
        try:
            log_path = Path(log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            
            file_handler = logging.FileHandler(log_file, mode='w')
            file_formatter = logging.Formatter(
                '%(asctime)s.%(msecs)03d | %(name)-25s | %(threadName)-15s | %(funcName)-25s | %(levelname)-8s | %(message)s',
                datefmt='%Y-%m-%d %H:%M:%S'
            )
            file_handler.setFormatter(file_formatter)
            file_handler.setLevel(logging.DEBUG)
            root_logger.addHandler(file_handler)
            
            print(f"Logging to file: {log_file}")
            
        except Exception as e:
            print(f"Failed to setup file logging: {e}")
    
    logger = logging.getLogger('LoggingSetup')
    logger.info(f"Enhanced logging initialized: Level={effective_level}, Verbose={verbose}, File={log_file}")
    
    return root_logger


class UnifiedCameraDriver:
    """
    Unified multi-camera driver with enhanced debugging.
    
    Orchestrates all modular components to provide the complete functionality
    of the original driver with clean separation of concerns and comprehensive
    logging for debugging.
    """
    
    def __init__(self, config_path: str = "camera_config.yaml", verbose: bool = False, pre_init_overrides: Optional[dict] = None):
        self.config_path = config_path
        self.verbose = verbose
        # CLI overrides that must reach the config BEFORE the cameras are configured
        # (e.g. frame_rate, profile). Applied in initialize() between config-load (Step 1)
        # and camera setup (Step 2) — overrides applied post-init in main() never reach the
        # already-configured camera hardware.
        self.pre_init_overrides = pre_init_overrides or {}
        self.logger = logging.getLogger('UnifiedCameraDriver')

        # CRITICAL: Single shutdown manager to coordinate all cleanup
        self.shutdown_manager = ShutdownManager()

        # Module instances
        self.config_manager: Optional[ConfigurationManager] = None
        self.camera_manager: Optional[CameraManager] = None
        self.image_saver: Optional[ImageSaver] = None
        self.video_streamer: Optional[VideoStreamer] = None
        self.streaming_manager: Optional[StreamingManager] = None
        self.lcm_publisher: Optional[LCMPublisher] = None
        self.image_archiver: Optional[ImageArchiver] = None

        # State
        self.is_initialized = False
        self.is_running = False

        # Performance tracking
        self.init_start_time = time.time()
        self.startup_metrics = {}
        self._stats_written = False

        # CRITICAL: Setup single signal handler
        self._setup_unified_signal_handlers()

        self.logger.info("UnifiedCameraDriver created with FIXED clean exit handling")
        self.logger.info("Display: disabled (headless mode)")

        if verbose:
            self.logger.debug("Verbose mode enabled - detailed debugging information will be logged")
    
    def initialize(self) -> bool:
        """
        Initialize all driver components in correct dependency order with enhanced logging.
        
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            self.logger.info("="*80)
            self.logger.info("INITIALIZING UNIFIED MULTI-CAMERA DRIVER")
            self.logger.info("="*80)


            # Check if shutdown was initiated during startup
            if self.shutdown_manager.shutdown_initiated:
                self.logger.warning("Shutdown initiated during initialization")
                return False
            
            # Pre-initialization diagnostics
            self._log_system_diagnostics()
            
            # Step 1: Configuration Manager (foundation)
            step_start = time.time()
            self.logger.info("Step 1/8 - Initializing ConfigurationManager...")
            self.logger.debug(f"Loading configuration from: {self.config_path}")
            
            self.config_manager = ConfigurationManager(self.config_path)
            if not self.config_manager.load_config():
                self.logger.error("Failed to load configuration")
                self._log_initialization_failure("ConfigurationManager", "Configuration load failed")
                return False
            
            # Update all logger levels from config
            config_log_level = self.config_manager.get_system_config().get('log_level', 'INFO')
            if not self.verbose:  # Don't override verbose mode
                self._update_logger_levels(config_log_level)
            
            self.startup_metrics['config_manager'] = time.time() - step_start
            self.logger.info(f"✓ ConfigurationManager initialized ({self.startup_metrics['config_manager']:.3f}s)")
            self.logger.debug(f"Active profile: {self.config_manager.get_active_profile()}")

            # Apply capture-affecting CLI overrides NOW — after the config is loaded but BEFORE
            # the cameras are configured (Step 2). Applied post-init (in main) they never reach
            # the hardware (cameras are already configured from the profile).
            _ovr = getattr(self, 'pre_init_overrides', {}) or {}
            if _ovr.get('profile'):
                self.logger.info(f"Pre-init: setting active profile to '{_ovr['profile']}'")
                self.config_manager.set_active_profile(_ovr['profile'])
            if _ovr.get('frame_rate') is not None:
                self.config_manager.config.setdefault('cameras', {}).setdefault('global_settings', {})['frame_rate'] = _ovr['frame_rate']
                self.logger.info(f"Pre-init: frame_rate set to {_ovr['frame_rate']} FPS")
            # Deployment path overrides MUST also be applied pre-init: ImageSaver (Step 3) and
            # VideoStreamer (Step 4) resolve their output dirs from deployment config at init, so
            # applying these post-init (in main) would split camera outputs from the LCM logs.
            if _ovr.get('deployment_prefix') or _ovr.get('base_path'):
                _dep = self.config_manager.config.setdefault('deployment', {})
                if _ovr.get('deployment_prefix'):
                    _dep['prefix'] = _ovr['deployment_prefix']
                    self.logger.info(f"Pre-init: deployment prefix set to '{_ovr['deployment_prefix']}'")
                if _ovr.get('base_path'):
                    _dep['base_path'] = _ovr['base_path']
                    self.logger.info(f"Pre-init: base_path set to '{_ovr['base_path']}'")
                # regenerate video_streaming paths so the savers/streamer pick up the new prefix
                self.config_manager._apply_deployment_paths_to_video_config()
            # Video recording on/off must be applied pre-init too — VideoStreamer reads
            # video_streaming.enabled at init (Step 4); a post-init override wouldn't take.
            if _ovr.get('video_streaming_enabled') is not None:
                self.config_manager.config.setdefault('video_streaming', {})['enabled'] = _ovr['video_streaming_enabled']
                self.logger.info(f"Pre-init: video_streaming.enabled set to {_ovr['video_streaming_enabled']}")

            #check shutdown status after config load
            if self.shutdown_manager.shutdown_initiated:
                return False

            # Step 2: Camera Manager (VmbPy system)
            step_start = time.time()
            self.logger.info("Step 2/8 - Initializing CameraManager...")
            self.logger.debug("Initializing VmbPy system and discovering cameras")
            
            self.camera_manager = CameraManager(self.config_manager)
            
            # Initialize VmbPy system and discover cameras with detailed logging
            vmb_start = time.time()
            if not self.camera_manager.initialize_vmb_system():
                self.logger.error("Failed to initialize VmbPy system")
                self._log_initialization_failure("CameraManager", "VmbPy system initialization failed")
                return False
            
            vmb_time = time.time() - vmb_start
            self.logger.debug(f"VmbPy system initialized in {vmb_time:.3f}s")
            
            discover_start = time.time()
            if not self.camera_manager.discover_cameras():
                self.logger.error("Failed to discover cameras")
                # camera discovery debugging
                self._debug_camera_discovery_failure()
                self._log_initialization_failure("CameraManager", "Camera discovery failed")
                return False
            
            discover_time = time.time() - discover_start
            self.logger.debug(f"Camera discovery completed in {discover_time:.3f}s")
            
            config_start = time.time()
            if not self.camera_manager.configure_all_cameras():
                self.logger.error("Failed to configure cameras")
                self._log_initialization_failure("CameraManager", "Camera configuration failed")
                return False
            
            config_time = time.time() - config_start
            self.logger.debug(f"Camera configuration completed in {config_time:.3f}s")
            
            self.startup_metrics['camera_manager'] = time.time() - step_start
            self.logger.info(f"✓ CameraManager initialized ({self.startup_metrics['camera_manager']:.3f}s)")
            
            # Log camera details
            config_summary = self.camera_manager.get_configuration_summary()
            self.logger.info(f"Cameras configured: {config_summary['configured_cameras']}/{config_summary['total_cameras']}")
            if self.verbose:
                for cam in config_summary['cameras']:
                    self.logger.debug(f"  {cam['display_name']}: {cam['model']} "
                                    f"({cam['resolution']}, {cam['trigger_mode']})")
            
            # Step 3: Image Saver (async saving)
            step_start = time.time()
            self.logger.info("Step 3/8 - Initializing ImageSaver...")
            self.logger.debug("Setting up asynchronous image saving system")
            
            self.image_saver = ImageSaver(self.config_manager, self.camera_manager)
            if not self.image_saver.initialize_save_system():
                self.logger.warning("ImageSaver initialization failed - image saving will be disabled")
                # Don't fail completely, just warn
            
            self.startup_metrics['image_saver'] = time.time() - step_start
            self.logger.info(f"✓ ImageSaver initialized ({self.startup_metrics['image_saver']:.3f}s)")
            if self.verbose:
                save_stats = self.image_saver.get_save_statistics()
                self.logger.debug(f"Save directories: {len(save_stats['camera_directories'])} configured")
                self.logger.debug(f"Save format: {save_stats['save_format']}")
            
            # Step 3.5: Image Archiver
            if self.image_saver:
                try:
                    step_start = time.time()
                    self.logger.info("Step 3.5/8 - Initializing ImageArchiver...")
                    self.image_archiver = ImageArchiver(self.config_manager, self.image_saver)
                    
                    if self.image_archiver.enabled:
                        if self.image_archiver.start():
                            archive_info = (
                                f"interval: {self.image_archiver.archive_interval}s, "
                                f"grouping: {self.image_archiver.group_by_hours}h, "
                                f"compression: {self.image_archiver.compression}"
                            )
                            self.logger.info(f"✓ ImageArchiver started ({archive_info})")
                        else:
                            self.logger.warning("ImageArchiver failed to start")
                            self.image_archiver = None
                    else:
                        self.logger.info("✓ ImageArchiver initialized (disabled in config)")
                    
                    self.startup_metrics['image_archiver'] = time.time() - step_start
                except Exception as e:
                    self.logger.error(f"Failed to initialize ImageArchiver: {e}")
                    self.image_archiver = None
            
            # Step 4: Video Streamer
            step_start = time.time()
            self.logger.info("Step 4/8 - Initializing VideoStreamer...")
            self.video_streamer = VideoStreamer(self.config_manager, self.camera_manager)
            
            if hasattr(self.video_streamer, '_setup_signal_handlers'):
                self.logger.debug("Disabling VideoStreamer signal handlers to prevent conflicts")
                # Don't call _setup_signal_handlers - let our unified handler manage shutdown

            self.startup_metrics['video_streamer'] = time.time() - step_start
            self.logger.info(f"✓ VideoStreamer initialized ({self.startup_metrics['video_streamer']:.3f}s)")

            step_start = time.time()
            self.logger.info("Step 5/8 - Initializing LCMPublisher...")
            self.lcm_publisher = LCMPublisher(self.config_manager, self.camera_manager)

            self.startup_metrics['lcm_publisher'] = time.time() - step_start
            self.logger.info(f"✅ LCMPublisher initialized ({self.startup_metrics['lcm_publisher']:.3f}s)")

            
            # Step 6: Streaming Manager
            step_start = time.time()
            self.logger.info("Step 6/8 - Initializing StreamingManager...")
            self.streaming_manager = StreamingManager(
                self.config_manager,
                self.camera_manager,
                self.image_saver,
                self.video_streamer,
                self.lcm_publisher
            )
            
            self.startup_metrics['streaming_manager'] = time.time() - step_start
            self.logger.info(f"✓ StreamingManager initialized ({self.startup_metrics['streaming_manager']:.3f}s)")
            if self.verbose:
                self.logger.debug(f"Display workers: {self.streaming_manager.display_worker_threads}")
                self.logger.debug(f"Save workers: {self.streaming_manager.save_worker_threads}")
                self.logger.debug(f"Queue sizes: Display={self.streaming_manager.max_display_queue_size}, "
                                f"Save={self.streaming_manager.max_save_queue_size}")
            
            # Step 7: Final validation
            step_start = time.time()
            self.logger.info("Step 7/7 - Validating system integration...")
            if not self._validate_system():
                self.logger.error("System validation failed")
                self._log_initialization_failure("SystemValidation", "System validation failed")
                return False
            
            self.startup_metrics['validation'] = time.time() - step_start
            self.logger.info(f"✓ System validation passed ({self.startup_metrics['validation']:.3f}s)")
            
            self.is_initialized = True
            
            # Log comprehensive system summary
            total_init_time = time.time() - self.init_start_time
            self.startup_metrics['total'] = total_init_time
            self._log_system_summary()
            self._log_initialization_success()
            
            return True
            
        except Exception as e:
            self.logger.error(f"Initialization failed with exception: {e}")
            if self.verbose:
                import traceback
                self.logger.debug(f"Initialization traceback:\n{traceback.format_exc()}")
            self._log_initialization_failure("Exception", str(e))
            return False
    
    def _debug_camera_discovery_failure(self):
        """NEW: Debug camera discovery failures with detailed VmbPy inspection"""
        try:
            self.logger.error("=== CAMERA DISCOVERY DEBUG ===")
            
            if not self.camera_manager or not self.camera_manager.vmb_system:
                self.logger.error("VmbPy system not available for debugging")
                return
            
            # Raw VmbPy camera discovery
            try:
                raw_cameras = self.camera_manager.vmb_system.get_all_cameras()
                self.logger.info(f"Raw VmbPy discovery: {type(raw_cameras)} with {len(raw_cameras) if raw_cameras else 0} cameras")
                
                if raw_cameras:
                    for i, camera in enumerate(raw_cameras):
                        self.logger.info(f"Raw Camera {i}: {type(camera)}")
                        
                        # Try to get camera properties safely
                        try:
                            cam_id = camera.get_id() if hasattr(camera, 'get_id') else "NO_GET_ID_METHOD"
                            self.logger.info(f"  ID: {cam_id} (type: {type(cam_id)})")
                        except Exception as e:
                            self.logger.error(f"  ID Error: {e}")
                        
                        try:
                            cam_name = camera.get_name() if hasattr(camera, 'get_name') else "NO_GET_NAME_METHOD"
                            self.logger.info(f"  Name: {cam_name} (type: {type(cam_name)})")
                        except Exception as e:
                            self.logger.error(f"  Name Error: {e}")
                        
                        try:
                            cam_model = camera.get_model() if hasattr(camera, 'get_model') else "NO_GET_MODEL_METHOD"
                            self.logger.info(f"  Model: {cam_model} (type: {type(cam_model)})")
                        except Exception as e:
                            self.logger.error(f"  Model Error: {e}")
                        
                        try:
                            cam_serial = camera.get_serial() if hasattr(camera, 'get_serial') else "NO_GET_SERIAL_METHOD"
                            self.logger.info(f"  Serial: {cam_serial} (type: {type(cam_serial)})")
                        except Exception as e:
                            self.logger.error(f"  Serial Error: {e}")
                            
                        # Try to identify which property is None
                        properties = {
                            'id': cam_id if 'cam_id' in locals() else None,
                            'name': cam_name if 'cam_name' in locals() else None,
                            'model': cam_model if 'cam_model' in locals() else None,
                            'serial': cam_serial if 'cam_serial' in locals() else None
                        }
                        
                        none_props = [k for k, v in properties.items() if v is None]
                        if none_props:
                            self.logger.error(f"  None properties detected: {none_props}")
                
            except Exception as e:
                self.logger.error(f"Raw VmbPy discovery failed: {e}")
                import traceback
                self.logger.debug(f"Raw discovery traceback:\n{traceback.format_exc()}")
            
            self.logger.error("=== END CAMERA DISCOVERY DEBUG ===")
            
        except Exception as e:
            self.logger.error(f"Camera discovery debugging failed: {e}")
    
    def _log_system_diagnostics(self):
        """Log comprehensive system diagnostics for debugging"""
        self.logger.info("Pre-initialization system diagnostics:")
        
        try:
            # Python environment
            self.logger.info(f"Python version: {sys.version}")
            self.logger.info(f"Platform: {sys.platform}")
            
            # File system
            config_path = Path(self.config_path)
            self.logger.info(f"Config file: {config_path.absolute()} (exists: {config_path.exists()})")
            self.logger.info(f"Working directory: {Path.cwd()}")
            
            # Memory and system info
            if self.verbose:
                try:
                    import psutil
                    memory = psutil.virtual_memory()
                    self.logger.debug(f"System memory: {memory.total // (1024**3)}GB total, "
                                    f"{memory.available // (1024**3)}GB available")
                    self.logger.debug(f"CPU cores: {psutil.cpu_count()} logical")
                except ImportError:
                    self.logger.debug("psutil not available for system info")
                
                # Environment variables
                vmbpy_vars = {k: v for k, v in os.environ.items() if 'VMB' in k.upper()}
                if vmbpy_vars:
                    self.logger.debug(f"VmbPy environment variables: {vmbpy_vars}")
            
        except Exception as e:
            self.logger.warning(f"System diagnostics error: {e}")
    
    def _update_logger_levels(self, log_level: str):
        """Update all logger levels from configuration"""
        try:
            level = getattr(logging, log_level.upper())
            
            # Update root logger
            root_logger = logging.getLogger()
            root_logger.setLevel(level)
            
            # Update console handler level
            for handler in root_logger.handlers:
                if isinstance(handler, logging.StreamHandler) and handler.stream == sys.stdout:
                    handler.setLevel(level)
            
            self.logger.debug(f"Logger levels updated to: {log_level}")
            
        except Exception as e:
            self.logger.warning(f"Failed to update logger levels: {e}")
    
    def _validate_system(self) -> bool:
        """Validate that all components are properly initialized with detailed checks"""
        try:
            self.logger.debug("Performing comprehensive system validation...")
            
            # Check component availability
            components = {
                'config_manager': self.config_manager,
                'camera_manager': self.camera_manager,
                'image_saver': self.image_saver,
                'video_streamer': self.video_streamer,
                'streaming_manager': self.streaming_manager
            }
            
            missing_components = [name for name, comp in components.items() if comp is None]
            if missing_components:
                self.logger.error(f"Missing required components: {missing_components}")
                return False
            
            self.logger.debug("✓ All components instantiated")
            
            # Check camera system
            if not self.camera_manager.is_system_ready():
                self.logger.error("Camera system not ready")
                return False
            
            camera_count = self.camera_manager.get_camera_count()
            configured_count = self.camera_manager.get_configured_camera_count()
            
            if camera_count == 0:
                self.logger.error("No cameras available")
                return False
            
            if configured_count == 0:
                self.logger.error("No cameras configured")
                return False
            
            self.logger.debug(f"✓ Camera system ready: {configured_count}/{camera_count} cameras")
            
            # Check configuration consistency
            try:
                active_profile = self.config_manager.get_active_profile()
                available_profiles = self.config_manager.get_available_profiles()
                if active_profile not in available_profiles:
                    self.logger.warning(f"Active profile '{active_profile}' not in available profiles: {available_profiles}")
                
                self.logger.debug(f"✓ Configuration valid: profile '{active_profile}'")
                
            except Exception as e:
                self.logger.warning(f"Configuration validation warning: {e}")
            
            # Check ImageSaver
            if self.image_saver and not self.image_saver.is_active:
                self.logger.warning("ImageSaver not active - image saving will be disabled")
            else:
                self.logger.debug("✓ ImageSaver ready")
            
            self.logger.info(f"System validation passed: {configured_count}/{camera_count} cameras ready")
            return True
            
        except Exception as e:
            self.logger.error(f"System validation error: {e}")
            if self.verbose:
                import traceback
                self.logger.debug(f"Validation traceback:\n{traceback.format_exc()}")
            return False
    
    def _log_system_summary(self):
        """Log comprehensive system summary with all details"""
        try:
            self.logger.info("="*80)
            self.logger.info("UNIFIED CAMERA DRIVER SYSTEM SUMMARY")
            self.logger.info("="*80)
            
            # Configuration summary
            active_profile = self.config_manager.get_active_profile()
            self.logger.info(f"Configuration File: {self.config_path}")
            self.logger.info(f"Active Profile: {active_profile}")
            
            # Camera summary with details
            config_summary = self.camera_manager.get_configuration_summary()
            self.logger.info(f"Cameras: {config_summary['configured_cameras']}/{config_summary['total_cameras']} configured")
            
            if config_summary['trigger_cameras'] > 0:
                self.logger.info(f"External Trigger: {config_summary['trigger_cameras']} cameras in trigger mode")
                if self.verbose:
                    trigger_cameras = [cam for cam in config_summary['cameras'] if cam['trigger_mode'] == 'On']
                    for cam in trigger_cameras:
                        self.logger.debug(f"  Trigger camera: {cam['display_name']} "
                                        f"(source: {cam.get('trigger_source', 'N/A')})")
            
            # Component status
            save_enabled = self.image_saver.is_saving_enabled() if self.image_saver else False
            display_enabled = self.config_manager.get_display_config().get('enabled', True)
            
            self.logger.info(f"ImageSaver: {'Active' if self.image_saver and self.image_saver.is_active else 'Inactive'} "
                           f"({'enabled' if save_enabled else 'disabled'})")
            self.logger.info(f"Display: {'enabled' if display_enabled else 'disabled'}")
            
            # Performance settings
            perf_config = self.config_manager.get_performance_config().get('threading', {})
            self.logger.info(f"Threading: {perf_config.get('display_workers', 3)} display workers, "
                           f"{perf_config.get('save_workers', 4)} save workers")
            
            # Initialization timing
            if self.verbose and self.startup_metrics:
                self.logger.info("Initialization Timing:")
                for component, timing in self.startup_metrics.items():
                    if component != 'total':
                        self.logger.info(f"  {component}: {timing:.3f}s")
                self.logger.info(f"  Total: {self.startup_metrics['total']:.3f}s")
            
            self.logger.info("="*80)
            
        except Exception as e:
            self.logger.error(f"Error generating system summary: {e}")
    
    def _log_initialization_success(self):
        """Log initialization success with performance metrics"""
        total_time = self.startup_metrics.get('total', 0)
        self.logger.info("🎉 INITIALIZATION COMPLETED SUCCESSFULLY!")
        self.logger.info(f"⏱️  Total initialization time: {total_time:.3f} seconds")
        
        if self.verbose:
            self.logger.debug("Initialization breakdown:")
            for component, timing in self.startup_metrics.items():
                if component != 'total':
                    percentage = (timing / total_time * 100) if total_time > 0 else 0
                    self.logger.debug(f"  {component:20}: {timing:6.3f}s ({percentage:5.1f}%)")
    
    def _log_initialization_failure(self, component: str, reason: str):
        """Log initialization failure with debugging information"""
        self.logger.error("❌ INITIALIZATION FAILED!")
        self.logger.error(f"Failed component: {component}")
        self.logger.error(f"Failure reason: {reason}")
        
        if self.verbose:
            self.logger.debug("Initialization state at failure:")
            components = {
                'config_manager': self.config_manager,
                'camera_manager': self.camera_manager,
                'image_saver': self.image_saver,
                'video_streamer': self.video_streamer,
                'streaming_manager': self.streaming_manager
            }
            
            for name, comp in components.items():
                status = "✓ OK" if comp is not None else "❌ FAILED"
                self.logger.debug(f"  {name:20}: {status}")
    
    def start(self) -> bool:
        """
        Start the complete camera system with enhanced logging.
        
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if not self.is_initialized:
                self.logger.error("Driver not initialized - call initialize() first")
                return False
            
            if self.is_running:
                self.logger.warning("Driver already running")
                return True
            
            self.logger.info("="*60)
            self.logger.info("STARTING UNIFIED CAMERA DRIVER")
            self.logger.info("="*60)
            
            start_time = time.time()
            
            # Start streaming system
            stream_start = time.time()
            self.logger.info("Starting streaming system...")
            if not self.streaming_manager.start_streaming():
                self.logger.error("Failed to start streaming")
                return False
            
            stream_time = time.time() - stream_start
            self.logger.info(f"✓ Streaming system started ({stream_time:.3f}s)")
            self.logger.info("Display disabled - running in headless mode, use RTSP stream")

            total_start_time = time.time() - start_time
            self.is_running = True
            
            self.logger.info("="*60)
            self.logger.info("🚀 UNIFIED CAMERA DRIVER STARTED SUCCESSFULLY!")
            self.logger.info(f"⏱️  Total startup time: {total_start_time:.3f} seconds")
            self.logger.info("="*60)
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start driver: {e}")
            if self.verbose:
                import traceback
                self.logger.debug(f"Startup traceback:\n{traceback.format_exc()}")
            return False
    
    def stop(self):
        """Stop the complete camera system with proper cleanup order and enhanced logging"""
        if not self.is_running:
            self.logger.debug("Driver not running - no cleanup needed")
            return
        
        self.logger.info("="*60)
        self.logger.info("STOPPING UNIFIED CAMERA DRIVER")
        self.logger.info("="*60)
        
        self.is_running = False
        stop_start = time.time()
        
        try:
            # Stop in reverse order of startup with timing

            # 1. Stop streaming (frame processing)
            if self.streaming_manager:
                stream_stop_start = time.time()
                self.logger.info("Stopping streaming manager...")
                self.streaming_manager.stop_streaming()
                stream_stop_time = time.time() - stream_stop_start
                self.logger.info(f"✓ Streaming manager stopped ({stream_stop_time:.3f}s)")

            # 2. Stop image archiver (before image saver cleanup)
            if self.image_archiver and self.image_archiver.is_running:
                archiver_stop_start = time.time()
                self.logger.info("Stopping image archiver...")
                try:
                    self.image_archiver.stop()
                    archiver_stop_time = time.time() - archiver_stop_start
                    self.logger.info(f"✓ Image archiver stopped ({archiver_stop_time:.3f}s)")
                except Exception as e:
                    self.logger.error(f"Error stopping image archiver: {e}")
            
            # 3. Cleanup image saver (file operations)
            if self.image_saver and self.image_saver.is_active:
                save_stop_start = time.time()
                self.logger.info("Cleaning up image saver...")
                self.image_saver.cleanup_save_system()
                save_stop_time = time.time() - save_stop_start
                self.logger.info(f"✓ Image saver cleanup complete ({save_stop_time:.3f}s)")
            
            # 4. Cleanup video streamer
            if self.video_streamer and self.video_streamer.is_active:
                video_stop_start = time.time()
                self.logger.info("Cleaning up video streamer...")
                self.video_streamer.cleanup_video_system()
                video_stop_time = time.time() - video_stop_start
                self.logger.info(f"✓ Video streamer cleanup complete ({video_stop_time:.3f}s)")
            
            # 5. Cleanup LCM publisher
            if self.lcm_publisher and self.lcm_publisher.is_active:
                lcm_stop_start = time.time()
                self.logger.info("Cleaning up LCM publisher...")
                self.lcm_publisher.cleanup_lcm_system()
                lcm_stop_time = time.time() - lcm_stop_start
                self.logger.info(f"✅ LCM publisher cleanup complete ({lcm_stop_time:.3f}s)")

            # Write session stats (frame counts finalized)
            self.logger.info("Writing session statistics...")
            self._write_session_stats()

            # 6. Cleanup camera manager (VmbPy system)
            if self.camera_manager:
                cam_stop_start = time.time()
                self.logger.info("Cleaning up camera manager...")
                self.camera_manager.cleanup_vmb_system()
                cam_stop_time = time.time() - cam_stop_start
                self.logger.info(f"✓ Camera manager cleanup complete ({cam_stop_time:.3f}s)")
            
            total_stop_time = time.time() - stop_start
            self.logger.info("="*60)
            self.logger.info("🏁 UNIFIED CAMERA DRIVER STOPPED SUCCESSFULLY")
            self.logger.info(f"⏱️  Total shutdown time: {total_stop_time:.3f} seconds")
            self.logger.info("="*60)
            
        except Exception as e:
            self.logger.error(f"Error during driver shutdown: {e}")
            if self.verbose:
                import traceback
                self.logger.debug(f"Shutdown traceback:\n{traceback.format_exc()}")
    
    def run(self) -> bool:
        """
        Complete run cycle with enhanced logging: initialize -> start -> wait -> stop
        
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Initialize and start
            if not self.initialize():
                self.logger.error("Initialization failed")
                return False
            
            if not self.start():
                self.logger.error("Startup failed")
                return False
            
            # Show user controls
            self._show_user_controls()
            
            # Main run loop with shutdown monitoring
            self.logger.info("Entering main run loop...")
            last_status_time = time.time()
            status_interval = 30.0
            
            try:
                while self.is_running and not self.shutdown_manager.shutdown_initiated:
                    time.sleep(0.1)
                    
                    if self.verbose and time.time() - last_status_time > status_interval:
                        self._log_runtime_status()
                        last_status_time = time.time()
                        
            except KeyboardInterrupt:
                # This should not happen due to signal handlers, but just in case
                self.logger.info("Keyboard interrupt in main loop")
                if self.shutdown_manager.initiate_shutdown("Keyboard interrupt in main loop"):
                    self._execute_coordinated_shutdown()
            
            # Wait for shutdown to complete
            self.logger.info("Waiting for shutdown to complete...")
            shutdown_completed = self.shutdown_manager.wait_for_shutdown(timeout=30.0)
            
            if not shutdown_completed:
                self.logger.error("Shutdown did not complete within timeout!")
                return False
            
            self.logger.info("Clean exit completed successfully")
            return True
            
        except Exception as e:
            self.logger.error(f"Runtime error: {e}")
            if self.verbose:
                import traceback
                self.logger.debug(f"Runtime traceback:\n{traceback.format_exc()}")
            return False

    
    def _log_runtime_status(self):
        """Log periodic runtime status for monitoring"""
        try:
            if self.streaming_manager:
                stats = self.streaming_manager.get_streaming_statistics()
                self.logger.debug(f"Runtime status: {stats['avg_fps']:.1f} FPS, "
                                f"{stats['total_frames']} frames, "
                                f"{stats['total_errors']} errors")
        except Exception as e:
            self.logger.debug(f"Error getting runtime status: {e}")
    
    # def _setup_signal_handlers(self):
    #     """Setup signal handlers for graceful shutdown"""
    #     def signal_handler(signum, frame):
    #         signal_name = {
    #             signal.SIGINT: 'SIGINT',
    #             signal.SIGTERM: 'SIGTERM'
    #         }.get(signum, f'Signal {signum}')
            
    #         self.logger.info(f"Received {signal_name} - initiating graceful shutdown...")
    #         self.is_running = False
        
    #     signal.signal(signal.SIGINT, signal_handler)
    #     signal.signal(signal.SIGTERM, signal_handler)
        
    #     if self.verbose:
    #         self.logger.debug("Signal handlers configured for graceful shutdown")


    def _setup_unified_signal_handlers(self):
        """
        CRITICAL: Setup single signal handler to prevent conflicts
        
        This replaces multiple signal handlers in different modules
        """
        def unified_signal_handler(signum, frame):
            signal_name = {
                signal.SIGINT: 'SIGINT (Ctrl+C)',
                signal.SIGTERM: 'SIGTERM'
            }.get(signum, f'Signal {signum}')
            
            # CRITICAL: Only initiate shutdown once
            if self.shutdown_manager.initiate_shutdown(f"Signal: {signal_name}"):
                self.logger.info(f"🛑 Received {signal_name} - initiating coordinated shutdown...")
                self._execute_coordinated_shutdown()
        
        # Register UNIFIED signal handlers
        signal.signal(signal.SIGINT, unified_signal_handler)
        signal.signal(signal.SIGTERM, unified_signal_handler)
        
        self.logger.debug("UNIFIED signal handlers configured")
    
    def _execute_coordinated_shutdown(self):
        """
        CRITICAL: Execute coordinated shutdown sequence
        
        This is the key fix - all components shut down in proper order with timeouts
        """
        try:
            self.logger.info("="*60)
            self.logger.info("🛑 COORDINATED SHUTDOWN SEQUENCE INITIATED")
            self.logger.info("="*60)
            
            self.is_running = False
            shutdown_start = time.time()

            # Step 1: Stop streaming system (frame acquisition)
            if self.streaming_manager:
                self.logger.info("Step 1/5: Stopping streaming manager...")
                try:
                    self.streaming_manager.stop_streaming()
                    self.logger.info("✅ Streaming manager stopped")
                except Exception as e:
                    self.logger.error(f"❌ Streaming manager stop error: {e}")

            # Step 2: CRITICAL - Stop video streaming with timeout
            if self.video_streamer:
                self.logger.info("Step 2/5: Stopping video streamer (CRITICAL)...")
                try:
                    # DISABLE the video streamer's own signal handlers first
                    if hasattr(self.video_streamer, 'shutdown_in_progress'):
                        self.video_streamer.shutdown_in_progress = True

                    # Use video streamer's graceful shutdown
                    if hasattr(self.video_streamer, '_graceful_shutdown'):
                        self.video_streamer._graceful_shutdown()
                    else:
                        self.video_streamer.stop_video_streaming()
                        self.video_streamer.cleanup_video_system()

                    self.logger.info("✅ Video streamer stopped")
                except Exception as e:
                    self.logger.error(f"❌ Video streamer stop error: {e}")

            # Step 3: Stop image saver
            if self.image_saver and self.image_saver.is_active:
                self.logger.info("Step 3/5: Stopping image saver...")
                try:
                    self.image_saver.cleanup_save_system()
                    self.logger.info("✅ Image saver stopped")
                except Exception as e:
                    self.logger.error(f"❌ Image saver stop error: {e}")

            # Write session stats (frame counts finalized)
            self.logger.info("Writing session statistics...")
            self._write_session_stats()

            # Step 4: Stop camera system
            if self.camera_manager:
                self.logger.info("Step 4/5: Stopping camera manager...")
                try:
                    self.camera_manager.cleanup_vmb_system()
                    self.logger.info("✅ Camera manager stopped")
                except Exception as e:
                    self.logger.error(f"❌ Camera manager stop error: {e}")

            # Step 5: Final cleanup
            self.logger.info("Step 5/5: Final cleanup...")
            try:
                # Small delay to let everything settle
                time.sleep(0.5)
                
                total_shutdown_time = time.time() - shutdown_start
                self.logger.info(f"✅ Coordinated shutdown complete in {total_shutdown_time:.3f}s")
            except Exception as e:
                self.logger.error(f"❌ Final cleanup error: {e}")
            
        except Exception as e:
            self.logger.error(f"❌ CRITICAL: Coordinated shutdown error: {e}")
        finally:
            # CRITICAL: Mark shutdown complete to release any waiting threads
            self.shutdown_manager.mark_shutdown_complete()
            self.logger.info("="*60)

    def _write_session_stats(self):
        """Write session statistics JSON file during shutdown."""
        if self._stats_written:
            self.logger.debug("Session stats already written, skipping")
            return
        self._stats_written = True

        try:
            start_dt = datetime.fromtimestamp(self.init_start_time)
            end_dt = datetime.now()

            # Per-camera stats
            cameras = []
            if self.camera_manager:
                for cam_info in self.camera_manager.get_all_cameras():
                    cameras.append({
                        "camera_name": cam_info.display_name,
                        "camera_id": cam_info.camera_id,
                        "frame_rate_hz": cam_info.settings.frame_rate,
                        "frames_processed": cam_info.frame_count,
                    })

            # Storage locations
            storage = {}
            if self.config_manager:
                try:
                    storage["image_directory"] = str(
                        self.config_manager.get_resolved_image_directory()
                    )
                except Exception:
                    storage["image_directory"] = "unknown"
                try:
                    storage["video_directory"] = str(
                        self.config_manager.get_resolved_video_directory()
                    )
                except Exception:
                    storage["video_directory"] = "unknown"

            stats = {
                "date": start_dt.strftime("%Y-%m-%d"),
                "start_time": start_dt.isoformat(),
                "end_time": end_dt.isoformat(),
                "cameras": cameras,
                "data_storage": storage,
            }

            # Write to deployment base_path, fallback to cwd
            if self.config_manager:
                try:
                    deployment = self.config_manager.get_deployment_config()
                    stats_dir = Path(deployment["base_path"])
                except Exception:
                    stats_dir = Path(".")
            else:
                stats_dir = Path(".")

            stats_dir.mkdir(parents=True, exist_ok=True)
            filename = f"session_stats_{start_dt.strftime('%Y%m%dT%H%M%S')}.json"
            stats_path = stats_dir / filename

            with open(stats_path, "w") as f:
                json.dump(stats, f, indent=2)

            self.logger.info(f"Session stats written to {stats_path}")

        except Exception as e:
            self.logger.error(f"Failed to write session stats: {e}")

    def _show_user_controls(self):
        """Show user control information"""
        print("\n" + "="*70)
        print("MULTI-CAMERA DRIVER (HEADLESS MODE)")
        print("="*70)
        print("Available Controls:")
        print("S          - Save screenshot")
        print("I          - Toggle image saving")
        print("P          - Print detailed performance statistics")
        print("V          - Cycle save cameras")
        print("")
        print("Features:")
        print("• Multi-camera streaming via RTSP and LCM")
        print("• threading with separate display/save queues")
        print("• Runtime camera selection and configuration updates")
        print("• External trigger support with statistics")
        print("• Asynchronous image saving (raw Bayer + debayered pairs)")
        print("• Image archiving with automatic compression")
        print("• Enhanced logging and debugging capabilities")
        print("")
        print("Note: Display is disabled. Use RTSP stream or LCM for visualization")
        print("="*70)
    
    # Runtime control methods
    def toggle_image_saving(self) -> bool:
        """Toggle image saving on/off"""
        if self.streaming_manager:
            result = self.streaming_manager.toggle_image_saving()
            status = "enabled" if self.image_saver and self.image_saver.is_saving_enabled() else "disabled"
            self.logger.info(f"Image saving {status}")
            return result
        return False
    
    def set_active_profile(self, profile_name: str) -> bool:
        """
        Set active configuration profile.
        
        Note: This is a basic implementation. Full runtime profile switching
        requires maintaining camera contexts, which is complex with VmbPy.
        """
        if self.config_manager:
            self.logger.info(f"Attempting to set active profile to: {profile_name}")
            result = self.config_manager.set_active_profile(profile_name)
            if result:
                self.logger.info(f"Profile changed to: {profile_name}")
            else:
                self.logger.error(f"Failed to change profile to: {profile_name}")
            return result
        return False
    
    def get_performance_statistics(self) -> dict:
        """Get comprehensive performance statistics"""
        stats = {
            'is_running': self.is_running,
            'is_initialized': self.is_initialized,
            'startup_metrics': self.startup_metrics
        }
        
        if self.streaming_manager:
            stats['streaming'] = self.streaming_manager.get_streaming_statistics()

        if self.image_saver:
            stats['image_saver'] = self.image_saver.get_save_statistics()
        
        if self.image_archiver:
            stats['image_archiver'] = self.image_archiver.get_archive_statistics()
        
        if self.camera_manager:
            stats['cameras'] = self.camera_manager.get_configuration_summary()
        
        if self.video_streamer:
            stats['video_streamer'] = self.video_streamer.get_video_statistics()
        
        return stats

    def set_save_cameras(self, selection) -> bool:
        """Set which cameras to save images from"""
        if self.streaming_manager:
            self.logger.info(f"Setting save cameras to: {selection}")
            result = self.streaming_manager.set_save_cameras(selection)
            if result:
                self.logger.info(f"Save cameras updated")
            return result
        return False
    
    def toggle_video_streaming(self) -> bool:
        """Toggle video streaming on/off"""
        if self.streaming_manager:
            result = self.streaming_manager.toggle_video_streaming()
            status = "enabled" if (self.video_streamer and 
                                 self.video_streamer.is_video_streaming_enabled()) else "disabled"
            self.logger.info(f"Video streaming {status}")
            return result
        return False

    def set_video_cameras(self, selection) -> bool:
        """Set which cameras to stream video from"""
        if self.streaming_manager:
            self.logger.info(f"Setting video cameras to: {selection}")
            result = self.streaming_manager.set_video_cameras(selection)
            if result:
                self.logger.info(f"Video cameras updated")
            return result
        return False

    def get_rtsp_urls(self) -> List[str]:
        """Get active RTSP streaming URLs"""
        if self.streaming_manager:
            return self.streaming_manager.get_rtsp_urls()
        return []
    
    # Context manager support
    def __enter__(self):
        """Context manager entry"""
        if self.initialize():
            return self
        else:
            raise RuntimeError("Failed to initialize unified camera driver")
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.stop()
    
    # Status methods
    def is_system_ready(self) -> bool:
        """Check if the complete system is ready"""
        return (self.is_initialized and 
                self.camera_manager and 
                self.camera_manager.is_system_ready())
    
    def get_camera_count(self) -> int:
        """Get total number of cameras"""
        if self.camera_manager:
            return self.camera_manager.get_camera_count()
        return 0
    
    def get_active_profile(self) -> str:
        """Get current active configuration profile"""
        if self.config_manager:
            return self.config_manager.get_active_profile()
        return "unknown"
    
    def force_archive_now(self) -> bool:
        """Force immediate archival of images"""
        if self.image_archiver:
            return self.image_archiver.force_archive_now()
        else:
            self.logger.error("Image archiver not initialized")
            return False

    def list_archives(self) -> List[Dict]:
        """List all created archives"""
        if self.image_archiver:
            return self.image_archiver.list_archives()
        else:
            return []

    def set_archival_enabled(self, enabled: bool) -> bool:
        """Enable or disable archival system"""
        if self.image_archiver:
            if enabled and not self.image_archiver.is_running:
                return self.image_archiver.start()
            elif not enabled and self.image_archiver.is_running:
                self.image_archiver.stop()
                return True
            return True
        return False
    
    def get_archival_status(self) -> Dict:
        """Get archival system status"""
        if self.image_archiver:
            return {
                'enabled': self.image_archiver.enabled,
                'running': self.image_archiver.is_running,
                'stats': self.image_archiver.get_archive_statistics()
            }
        else:
            return {
                'enabled': False,
                'running': False,
                'stats': None
            }


def list_available_cameras():
    """List available cameras for discovery"""
    print("Discovering available cameras...")
    try:
        # Try to import VmbPy
        try:
            import vmbpy
            from vmbpy import VmbSystem
        except ImportError:
            print("Error: VmbPy not available. Please install VmbPy.")
            return False
        
        with VmbSystem.get_instance() as vmb:
            time.sleep(1)  # Brief wait for system stabilization
            cameras = vmb.get_all_cameras()
            
            if not cameras:
                print("No cameras found.")
                return True
            
            print(f"\nFound {len(cameras)} camera(s):")
            print("-" * 80)
            
            for i, cam in enumerate(cameras):
                try:
                    camera_id = cam.get_id()
                    camera_name = cam.get_name()
                    camera_model = cam.get_model()
                    camera_serial = cam.get_serial()
                    
                    print(f"Camera {i}:")
                    print(f"  ID:     {camera_id}")
                    print(f"  Name:   {camera_name}")
                    print(f"  Model:  {camera_model}")
                    print(f"  Serial: {camera_serial}")
                    print()
                    
                except Exception as e:
                    print(f"Camera {i}: Error reading camera info - {e}")
                    print()
            
            print("-" * 80)
            return True
            
    except Exception as e:
        print(f"Error during camera discovery: {e}")
        return False


def main():
    """
    Enhanced main entry point with comprehensive CLI support from original driver.
    """
    parser = argparse.ArgumentParser(
        description='Unified Multi-Camera Driver with External Trigger Support',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py                                    # Default config with balanced profile
  python main.py --verbose                         # Enable detailed logging
  python main.py --config my_config.yaml --profile high_speed
  python main.py --list-cameras                    # List available cameras
  python main.py --trigger-mode --trigger-source Line1
  python main.py --no-display --enable-image-saving
  python main.py --verbose --log-file driver.log   # Log to file with verbose output
  python main.py --single-camera 0 --high-speed    # High-speed single camera mode
        """
    )
    
    # Configuration options
    config_group = parser.add_argument_group('Configuration')
    config_group.add_argument('--config', default='camera_config.yaml',
                             help='Configuration file path (default: camera_config.yaml)')
    config_group.add_argument('--profile',
                             help='Override active profile (deployment = hardware trigger, testing = free-run)')
    config_group.add_argument('--deployment-prefix', metavar='PREFIX',
                             help='Deployment prefix for unified naming (e.g., Triton48, overrides config)')
    config_group.add_argument('--base-path', metavar='PATH',
                             help='Base path for all outputs (overrides config)')
    config_group.add_argument('--list-cameras', action='store_true',
                             help='List available cameras and exit')
    
    # Logging options
    logging_group = parser.add_argument_group('Logging and Debugging')
    logging_group.add_argument('--verbose', '-v', action='store_true',
                              help='Enable verbose/debug logging with detailed component information')
    logging_group.add_argument('--log-level', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'], default='INFO',
                              help='Set base logging level (default: INFO)')
    logging_group.add_argument('--log-file', metavar='FILE',
                              help='Log to file in addition to console (enables DEBUG level for file)')
    logging_group.add_argument('--quiet', '-q', action='store_true',
                              help='Suppress console output except errors')

    # Image saving options
    saving_group = parser.add_argument_group('Image Saving')
    saving_group.add_argument('--enable-image-saving', action='store_true',
                             help='Enable image saving on startup')
    saving_group.add_argument('--save-cameras', metavar='SELECTION',
                             help='Cameras to save: "all", "none", camera indices (0,1,2), or names')
    saving_group.add_argument('--save-directory', metavar='DIR',
                             help='Base directory for saved images')
    saving_group.add_argument('--save-format', choices=['png', 'tiff', 'jpeg', 'bmp'],
                             help='Image save format')
    
    #Archival Options

    parser.add_argument('--archive-now', action='store_true',
                        help='Force immediate archival of existing images')
    parser.add_argument('--list-archives', action='store_true',
                        help='List all created archives and exit')
    parser.add_argument('--disable-archival', action='store_true',
                        help='Disable archival system even if enabled in config')
    
    # LCM publishing options
    lcm_group = parser.add_argument_group('LCM Publishing')
    lcm_group.add_argument('--enable-lcm', action='store_true',
                        help='Enable LCM publishing on startup')
    lcm_group.add_argument('--lcm-cameras', metavar='SELECTION',
                        help='Cameras to publish: "all", "none", camera indices (0,1,2), or names')
    lcm_group.add_argument('--lcm-decimation', type=int, metavar='N',
                        help='Publish every Nth frame (default: 1)')
    lcm_group.add_argument('--lcm-raw', action='store_true',
                        help='Publish raw Bayer images')
    lcm_group.add_argument('--lcm-debayered', action='store_true',
                        help='Publish debayered RGB/BGR images (default)')

    
    # Performance options
    performance_group = parser.add_argument_group('Performance Tuning')
    performance_group.add_argument('--high-speed', action='store_true',
                                  help='Enable high-speed mode (reduced resolution for higher FPS)')
    performance_group.add_argument('--display-workers', type=int, metavar='N',
                                  help='Number of display worker threads (default: 3)')
    performance_group.add_argument('--save-workers', type=int, metavar='N',
                                  help='Number of save worker threads (default: 4)')
    performance_group.add_argument('--max-display-queue', type=int, metavar='N',
                                  help='Maximum display queue size (default: 2)')
    performance_group.add_argument('--max-save-queue', type=int, metavar='N',
                                  help='Maximum save queue size (default: 50)')
    
    # Camera selection options
    camera_group = parser.add_argument_group('Camera Selection')
    camera_group.add_argument('--single-camera', type=int, metavar='INDEX',
                             help='Display and save only this camera (by index)')
    camera_group.add_argument('--camera-ids', metavar='ID1,ID2,ID3',
                             help='Specific camera IDs to use (comma-separated)')
    camera_group.add_argument('--max-cameras', type=int, metavar='N',
                             help='Maximum number of cameras to use (default: 3)')
    
    # Trigger options
    trigger_group = parser.add_argument_group('External Trigger Control')
    trigger_group.add_argument('--trigger-mode', action='store_true',
                              help='Enable external trigger mode for all cameras')
    trigger_group.add_argument('--trigger-source', default='Line0', metavar='SOURCE',
                              help='Trigger source (Line0, Line1, etc.) (default: Line0)')
    trigger_group.add_argument('--exposure-mode', choices=['TriggerWidth', 'Timed'], default='TriggerWidth',
                              help='Exposure mode for trigger (default: TriggerWidth)')
    trigger_group.add_argument('--trigger-activation', choices=['RisingEdge', 'FallingEdge'], default='RisingEdge',
                              help='Trigger activation edge (default: RisingEdge)')
    trigger_group.add_argument('--trigger-delay', type=float, default=0.0, metavar='MICROSECONDS',
                              help='Trigger delay in microseconds (default: 0.0)')
    
    # Resolution and timing options
    capture_group = parser.add_argument_group('Capture Settings')
    capture_group.add_argument('--resolution', metavar='WIDTHxHEIGHT',
                              help='Camera resolution (e.g., 1424x1424)')
    capture_group.add_argument('--frame-rate', type=float, metavar='FPS',
                              help='Frame rate (not used in trigger mode)')
    capture_group.add_argument('--exposure-time', type=float, metavar='MICROSECONDS',
                              help='Exposure time in microseconds')
    capture_group.add_argument('--gain', type=float, metavar='DB',
                              help='Camera gain in dB')
    capture_group.add_argument('--gamma',type=float, metavar='ABS',help='Gamma value')
    capture_group.add_argument('--pixel-format', choices=['auto_bayer', 'mono8'],
                              help='Pixel format selection')
    
    # Video streaming options
    video_group = parser.add_argument_group('Video Streaming')
    video_group.add_argument('--enable-video-streaming', action='store_true',
                            help='Enable video streaming on startup')
    video_group.add_argument('--video-streaming', choices=['on', 'off'], default=None,
                            help='Force video recording on/off (applied pre-init, overrides config)')
    video_group.add_argument('--video-format', choices=['h264', 'h265', 'vp8', 'vp9'], default='h265',
                            help='Video encoding format (default: h265)')
    video_group.add_argument('--video-bitrate', type=int, metavar='BPS',
                            help='Video bitrate in bits per second (default: 8000000)')
    video_group.add_argument('--video-quality', choices=['low', 'medium', 'high', 'ultra'], default='medium',
                            help='Video quality preset (default: medium)')
    video_group.add_argument('--video-fps', type=float, metavar='FPS',
                            help='Video frame rate (default: 30.0)')
    video_group.add_argument('--video-cameras', metavar='SELECTION',
                            help='Cameras to stream: "all", "none", camera indices (0,1,2), or names')
    video_group.add_argument('--video-directory', metavar='DIR',
                            help='Directory for saved video files')
    video_group.add_argument('--enable-rtsp', action='store_true',
                            help='Enable RTSP streaming')
    video_group.add_argument('--rtsp-port', type=int, metavar='PORT', default=8554,
                            help='RTSP server port (default: 8554)')
    video_group.add_argument('--disable-video-hardware-accel', action='store_true',
                            help='Disable hardware video acceleration')

    args = parser.parse_args()
    
    # Handle camera listing
    if args.list_cameras:
        success = list_available_cameras()
        sys.exit(0 if success else 1)
    
    # Setup enhanced logging first
    if args.quiet:
        log_level = 'ERROR'
        verbose = False
    else:
        log_level = args.log_level
        verbose = args.verbose
    
    setup_enhanced_logging(log_level, verbose, args.log_file)
    logger = logging.getLogger('Main')
    
    try:
        logger.info("="*80)
        logger.info("UNIFIED MULTI-CAMERA DRIVER")
        logger.info("="*80)
        logger.info("Starting with enhanced CLI support and comprehensive logging")
        
        if verbose:
            logger.debug("Verbose mode enabled - detailed debugging information will be logged")
            logger.debug(f"Command line arguments: {vars(args)}")

        # Parse resolution
        capture_width, capture_height = None, None
        if args.resolution:
            try:
                width_str, height_str = args.resolution.split('x')
                capture_width, capture_height = int(width_str), int(height_str)
                logger.info(f"Capture resolution set to: {capture_width}x{capture_height}")
            except ValueError:
                logger.warning(f"Invalid resolution format: {args.resolution}")
        
        # Create unified driver. Capture-affecting overrides (profile, frame_rate) are passed
        # in so they apply BEFORE the cameras are configured; everything else is applied as a
        # post-init override below.
        logger.info(f"Creating UnifiedCameraDriver with config: {args.config}")
        driver = UnifiedCameraDriver(args.config, verbose=verbose, pre_init_overrides={
            'profile': args.profile,
            'frame_rate': args.frame_rate,
            'deployment_prefix': args.deployment_prefix,
            'base_path': args.base_path,
            'video_streaming_enabled': (None if args.video_streaming is None else args.video_streaming == 'on'),
        })
        
        # Initialize and configure
        with driver as d:
            logger.info("Driver created successfully, applying configuration overrides...")
            # NOTE: --profile is applied PRE-init (pre_init_overrides in initialize()) so it
            # reconfigures the cameras. Do NOT re-apply it here — set_active_profile() re-reads
            # the config file and would clobber the pre-init overrides for settings consumed
            # later (e.g. video_streaming.enabled, read at start), re-enabling video even with off.

            # Apply command line configuration overrides
            config = d.config_manager.config

            # Deployment configuration overrides
            if args.deployment_prefix or args.base_path:
                if 'deployment' not in config:
                    config['deployment'] = {
                        'prefix': '',
                        'base_path': './',
                        'image_subdir': 'images',
                        'video_subdir': 'recordings',
                        'archive_subdir': 'archives'
                    }

                if args.deployment_prefix:
                    config['deployment']['prefix'] = args.deployment_prefix
                    logger.info(f"Deployment prefix set to: {args.deployment_prefix}")

                if args.base_path:
                    config['deployment']['base_path'] = args.base_path
                    logger.info(f"Base path set to: {args.base_path}")

                # Re-apply deployment paths after CLI override
                d.config_manager._apply_deployment_paths_to_video_config()
                logger.info(f"Deployment paths re-applied after CLI override")

            # Image saving settings
            # Only override config if CLI flag is explicitly provided
            if args.enable_image_saving:
                if 'image_saving' not in config:
                    config['image_saving'] = {}
                config['image_saving']['enabled'] = True
                logger.info("Image saving enabled via command line")
            else:
                # Respect the config file value if CLI flag not provided
                if 'image_saving' not in config:
                    config['image_saving'] = {}
                enabled_from_config = config['image_saving'].get('enabled', False)
                logger.info(f"Image saving from config: {enabled_from_config}")

            if args.save_cameras:

                config['image_saving']['cameras'] = args.save_cameras
                logger.info(f"Save cameras set to: {args.save_cameras}")
            

            if args.save_directory:

                config['image_saving']['base_directory'] = args.save_directory
                logger.info(f"Save directory set to: {args.save_directory}")
            
            if args.save_format:  # This will be None if not provided
                config['image_saving']['save_format'] = args.save_format
                logger.info(f"Save format OVERRIDE set to: {args.save_format}")
            else:
                # Don't override - let config file value be used
                current_format = config.get('image_saving', {}).get('save_format', 'NOT_SET')
                logger.info(f"Save format from config file: {current_format}")
            
            # Handle archive operations
            if args.list_archives:
                archives = d.list_archives()
                if archives:
                    print("\nCreated Archives:")
                    for archive in archives:
                        print(f"  {archive['path']} ({archive['size_mb']:.1f} MB)")
                else:
                    print("No archives found")
                return
            
            if args.disable_archival:
                d.set_archival_enabled(False)
                logger.info("Archival system disabled via command line")
            
            if args.archive_now:
                logger.info("Forcing immediate archival...")
                if d.force_archive_now():
                    logger.info("Archival completed successfully")
                else:
                    logger.error("Archival failed") 
            
            #lcm options

            if args.enable_lcm:
                config.setdefault('lcm_publishing', {})['enabled'] = True
                logger.info("LCM publishing enabled via command line")
                driver.lcm_publisher.force_enable_lcm()

            if args.lcm_cameras:
                config.setdefault('lcm_publishing', {})['cameras'] = args.lcm_cameras
                logger.info(f"LCM cameras set to: {args.lcm_cameras}")

            if args.lcm_decimation:
                config.setdefault('lcm_publishing', {})['decimation'] = args.lcm_decimation
                logger.info(f"LCM decimation set to: {args.lcm_decimation}")

            # Performance settings

            if args.high_speed:
                config['cameras']['performance_mode']['high_speed'] = True
                config['cameras']['global_settings']['width'] = 1424
                config['cameras']['global_settings']['height'] = 1424
                config['cameras']['global_settings']['frame_rate'] = 60.0
                logger.info("High-speed mode enabled (reduced resolution for 60fps)")
          

            if args.display_workers:
                config['performance']['threading']['display_workers'] = args.display_workers
                logger.info(f"Display workers set to: {args.display_workers}")

          
            if args.save_workers:
                config['performance']['threading']['save_workers'] = args.save_workers
                logger.info(f"Save workers set to: {args.save_workers}")

           
            if args.max_display_queue:
                config['performance']['threading']['max_display_queue'] = args.max_display_queue
                logger.info(f"Max display queue set to: {args.max_display_queue}")

            
            if args.max_save_queue:
                config['performance']['threading']['max_save_queue'] = args.max_save_queue
                logger.info(f"Max save queue set to: {args.max_save_queue}")

            
            # Camera selection

            if args.single_camera is not None:
                config['display']['cameras'] = args.single_camera
                config['image_saving']['cameras'] = args.single_camera
                logger.info(f"Single camera mode: camera {args.single_camera}")
           

            if args.camera_ids:
                camera_ids = [id.strip() for id in args.camera_ids.split(',')]
                config['cameras']['camera_ids'] = camera_ids
                logger.info(f"Camera IDs set to: {camera_ids}")
            

            if args.max_cameras:
                config['system']['max_cameras'] = args.max_cameras
                logger.info(f"Max cameras set to: {args.max_cameras}")

            # Video streaming settings

            if args.enable_video_streaming:
                config.setdefault('video_streaming', {})['enabled'] = True
                logger.info("Video streaming enabled via command line")
            else:
                # Video streaming should be controlled by config file, not automatically enabled
                # Only log if explicitly enabling
                pass
           
            if args.video_format:
                config.setdefault('video_streaming', {})['format'] = args.video_format
                logger.info(f"Video format set to: {args.video_format}")
            
            if args.video_bitrate:
                config.setdefault('video_streaming', {})['bitrate'] = args.video_bitrate
                logger.info(f"Video bitrate set to: {args.video_bitrate}")
            

            if args.video_quality:
                config.setdefault('video_streaming', {})['quality'] = args.video_quality
                logger.info(f"Video quality set to: {args.video_quality}")
            

            if args.video_fps:
                config.setdefault('video_streaming', {})['fps'] = args.video_fps
                logger.info(f"Video FPS set to: {args.video_fps}")
            

            if args.video_cameras:
                config.setdefault('video_streaming', {})['cameras'] = args.video_cameras
                logger.info(f"Video cameras set to: {args.video_cameras}")
            

            # Trigger configuration 
            if args.trigger_mode:
                logger.info("Enabling external trigger mode via command line")
                config['cameras']['global_settings']['trigger_mode'] = 'On'
                config['cameras']['global_settings']['trigger_source'] = args.trigger_source
                config['cameras']['global_settings']['exposure_mode'] = args.exposure_mode
                config['cameras']['global_settings']['trigger_selector'] = 'FrameStart'
                config['cameras']['global_settings']['trigger_activation'] = args.trigger_activation
                config['cameras']['global_settings']['trigger_delay'] = args.trigger_delay
                logger.info(f"Trigger source: {args.trigger_source}")
                logger.info(f"Exposure mode: {args.exposure_mode}")
                logger.info(f"Trigger activation: {args.trigger_activation}")

                if args.trigger_delay > 0:
                    logger.info(f"Trigger delay: {args.trigger_delay} µs")

            

            # Capture settings
            if capture_width and capture_height:
                config['cameras']['global_settings']['width'] = capture_width
                config['cameras']['global_settings']['height'] = capture_height

            
            if args.frame_rate:
                config['cameras']['global_settings']['frame_rate'] = args.frame_rate
                logger.info(f"Frame rate set to: {args.frame_rate} FPS")

          
            if args.exposure_time:
                config['cameras']['global_settings']['exposure_time'] = args.exposure_time
                logger.info(f"Exposure time set to: {args.exposure_time} µs")

          
            if args.gain is not None:
                config['cameras']['global_settings']['gain'] = args.gain
                logger.info(f"Gain set to: {args.gain} dB")

            if args.gamma is not None: 
                config['cameras']['global_settings']['gamma'] = args.gamma
                logger.info("Gamma set to: {args.gamma}")

            
            if args.pixel_format:
                config['cameras']['global_settings']['pixel_format'] = args.pixel_format
                logger.info(f"Pixel format set to: {args.pixel_format}")
            
            # Update all components with new configuration
            logger.info("Configuration overrides applied, updating components...")

            # Update streaming manager configuration
            if hasattr(d, 'streaming_manager') and d.streaming_manager:
                d.streaming_manager.update_configuration()
           
            # Update image saver configuration
            if hasattr(d, 'image_saver') and d.image_saver:
                d.image_saver.update_configuration()
                final_format = d.image_saver.get_current_save_format()
                logger.info(f"Final save format: {final_format}")

         
            logger.info("All configuration overrides applied successfully")

            def start_republisher(decimation=1):
                """Start the camera republisher in a separate thread"""
                from manta_republisher import CameraRepublisher
                import threading
                
                republisher = CameraRepublisher(decimation_factor=decimation)
                
                # Run in a separate thread
                thread = threading.Thread(target=republisher.run)
                thread.daemon = True
                thread.start()
                
                return republisher

            republisher = start_republisher(decimation=1)

            # Start the driver
            logger.info("Starting unified camera driver...")
            if not d.start():
                logger.error("Failed to start driver")
                print("Failed to start driver")
                sys.exit(1)

           
            # Run until interrupted
            logger.info("Unified camera driver running - press Ctrl+C to stop")
            try:
                while d.is_running:
                    time.sleep(0.1)
            except KeyboardInterrupt:
                logger.info("Keyboard interrupt received")
                print("\nKeyboard interrupt received - shutting down...")



        logger.info("Unified camera driver stopped successfully")
        print("Unified camera driver stopped successfully")
        sys.exit(0)

       
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        if verbose:
            import traceback
            logger.debug(f"Fatal error traceback:\n{traceback.format_exc()}")

        print(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()