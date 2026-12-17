"""
ConfigurationManager Module for VmbPy Multi-Camera Driver

Handles all configuration management including:
- YAML config loading and validation
- Profile management and resolution
- Camera-specific settings with individual profiles/overrides
- Runtime configuration updates
- Trigger configuration management

Preserves VmbPy-specific requirements and edge cases.
"""

import yaml
import logging
from typing import Dict, List, Optional, Any, Union
from pathlib import Path
from dataclasses import dataclass, field
from copy import deepcopy


@dataclass
class CameraSettings:
    """Resolved camera settings for a specific camera"""
    camera_name: str
    pixel_format: str = 'auto_bayer'
    width: int = 2160
    height: int = 1440
    offsetX: int = 352
    offsetY: int = 704
    exposure_time: float = 15000.0
    gain: float = 0.
    gamma: float = 1.0
    frame_rate: float = 30.0
    buffer_count: int = 8
    acquisition_mode: str = 'Continuous'
    
    # Trigger settings
    trigger_mode: str = 'Off'
    trigger_source: str = 'Line0'
    trigger_selector: str = 'FrameStart'
    trigger_activation: str = 'RisingEdge'
    trigger_delay: float = 0.0
    exposure_mode: str = 'Timed'
    
    # Profile and override info for debugging
    profile_used: str = 'default'
    overrides_applied: List[str] = field(default_factory=list)


class ConfigurationManager:
    """
    Manages all configuration aspects of the camera driver.
    
    Handles profile resolution, camera-specific settings, and runtime updates
    while preserving VmbPy system requirements.
    """
    
    def __init__(self, config_path: str = "camera_config.yaml"):
        self.config_path = Path(config_path)
        self.config: Dict[str, Any] = {}
        self.logger = self._setup_logger()
        self._config_loaded = False
        
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for configuration manager"""
        logger = logging.getLogger('ConfigurationManager')
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
            )
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
        return logger
        
    def load_config(self, config_path: Optional[str] = None) -> bool:
        """
        Load configuration from YAML file with validation.
        
        Args:
            config_path: Optional path override
            
        Returns:
            bool: True if successful, False otherwise
        """
        if config_path:
            self.config_path = Path(config_path)
            
        try:
            if not self.config_path.exists():
                self.logger.error(f"Config file not found: {self.config_path}")
                self.config = self._get_default_config()
                return False
                
            with open(self.config_path, 'r') as f:
                raw_config = yaml.safe_load(f)
                
            if not raw_config:
                self.logger.error("Config file is empty or invalid")
                self.config = self._get_default_config()
                return False
                
            # Get active profile and merge with base config
            active_profile = raw_config.get('active_profile', 'balanced')
            profiles = raw_config.get('profiles', {})
            
            if active_profile not in profiles:
                self.logger.warning(f"Profile '{active_profile}' not found, using 'balanced'")
                active_profile = 'balanced'
                
            # Merge profile with base configuration
            self.config = self._merge_profile_config(raw_config, profiles, active_profile)

            # Apply deployment paths to video_streaming config
            self._apply_deployment_paths_to_video_config()

            # Validate the merged configuration
            if not self._validate_config():
                self.logger.error("Configuration validation failed")
                return False
                
            self._config_loaded = True
            self.logger.info(f"Configuration loaded successfully using profile: {active_profile}")
            return True
            
        except yaml.YAMLError as e:
            self.logger.error(f"YAML parsing error: {e}")
            self.config = self._get_default_config()
            return False
        except Exception as e:
            self.logger.error(f"Unexpected error loading config: {e}")
            self.config = self._get_default_config()
            return False
            
    def _merge_profile_config(self, raw_config: Dict, profiles: Dict, active_profile: str) -> Dict:
        """
        Merge profile settings with base configuration - WITH VIDEO STREAMING SUPPORT.
        
        Preserves the exact merging logic from the original driver.
        """
        # Start with default config structure
        merged_config = self._get_default_config()
        
        # Override with common settings from config file
        for section in ['system', 'streaming', 'display', 'image_saving', 'performance', 'video_streaming', 'deployment']:
            if section in raw_config:
                if raw_config[section] is not None:
                    merged_config[section].update(raw_config[section])
                
        # Handle cameras section carefully
        if 'cameras' in raw_config and raw_config['cameras'] is not None:
            if 'camera_ids' in raw_config['cameras'] and raw_config['cameras']['camera_ids'] is not None:
                merged_config['cameras']['camera_ids'] = raw_config['cameras']['camera_ids']
                
        # Apply profile-specific settings
        if active_profile in profiles:
            profile_settings = profiles[active_profile]
            
            if 'global_settings' in profile_settings and profile_settings['global_settings'] is not None:
                merged_config['cameras']['global_settings'].update(profile_settings['global_settings'])
                
            if 'performance_mode' in profile_settings and profile_settings['performance_mode'] is not None:
                if 'performance_mode' not in merged_config['cameras']:
                    merged_config['cameras']['performance_mode'] = {}
                merged_config['cameras']['performance_mode'].update(profile_settings['performance_mode'])
                
            if 'threading' in profile_settings and profile_settings['threading'] is not None:
                if 'threading' not in merged_config['performance']:
                    merged_config['performance']['threading'] = {}
                merged_config['performance']['threading'].update(profile_settings['threading'])
                
            # NEW: Support video_streaming in profiles
            if 'video_streaming' in profile_settings and profile_settings['video_streaming'] is not None:
                merged_config['video_streaming'].update(profile_settings['video_streaming'])
                
            for section in ['display', 'image_saving']:
                if section in profile_settings and profile_settings[section] is not None:
                    merged_config[section].update(profile_settings[section])
        
        # Store metadata for camera-specific resolution
        cameras_section_from_raw = raw_config.get('cameras', {})
        if cameras_section_from_raw is None:
            cameras_section_from_raw = {}

        merged_config['individual_profiles'] = cameras_section_from_raw.get('individual_profiles')
        if merged_config['individual_profiles'] is None:
            merged_config['individual_profiles'] = {}

        merged_config['individual_overrides'] = cameras_section_from_raw.get('individual_overrides')
        if merged_config['individual_overrides'] is None:
            merged_config['individual_overrides'] = {}
            
        merged_config['profiles'] = profiles
        
        merged_config['trigger_overrides'] = raw_config.get('trigger')
        if merged_config['trigger_overrides'] is None:
            merged_config['trigger_overrides'] = {}
            
        merged_config['active_profile'] = active_profile

        # Copy any top-level sections from the raw config that aren't explicitly
        # handled above (e.g. lcm_publishing, archival, clean_exit).  This makes
        # the merge future-proof without requiring a hardcoded allowlist.
        _explicitly_handled = {
            'system', 'streaming', 'display', 'image_saving', 'performance',
            'video_streaming', 'deployment', 'cameras', 'profiles',
            'active_profile', 'trigger',
        }
        for section in raw_config:
            if section not in _explicitly_handled and section not in merged_config:
                if raw_config[section] is not None:
                    merged_config[section] = raw_config[section]

        return merged_config
        
    def _get_default_config(self) -> Dict[str, Any]:
        """
        Return performance-optimized default configuration.
        
        Matches the original driver's default configuration exactly.
        """
        return {
            'system': {
                'log_level': 'INFO',
                'max_cameras': 3,
                'startup_delay': 2.0,
                'performance_monitoring': True,
                'stats_interval': 5.0
            },
            'cameras': {
                'camera_ids': [],
                'global_settings': {
                    'pixel_format': 'auto_bayer',
                    'width': 2160, 'height': 1440, 
                    'offsetX': 352, 'offsetY': 704,
                    'exposure_time': 15000,
                    'gain': 0.0,
                    'gamma':1.0,
                    'frame_rate': 30.0,
                    'buffer_count': 12,
                    'acquisition_mode': 'Continuous',
                    'trigger_mode': 'Off'
                },
                'performance_mode': {
                    'high_speed': True,
                    'reduce_display_resolution': True,
                    'display_decimation': 2,
                    'save_decimation': 1
                }
            },
            'streaming': {
                'timeout_ms': 3000,
                'allocation_mode': 'AnnounceFrame',
                'queue_size': 4
            },
            'display': {
                'enabled': True,
                'cameras': 'all',
                'layout': 'grid',
                'window_width': 400, 'window_height': 400,
                'show_camera_id': True, 'show_fps': True,
                'show_frame_count': True, 'show_pixel_format': False,
                'show_trigger_status': False,
                'font_scale': 0.5, 'font_thickness': 1,
                'text_color': [0, 255, 0],
                'update_rate_limit': 30
            },
            'image_saving': {
                'enabled': False,
                'cameras': 'all',
                'save_raw_images': True,
                'save_debayered': True,
                'base_directory': './RAW/Images',
                'save_format': 'png',
                'save_interval': 1,
                'async_saving': True,
                'subfolder_names': ['1', '2', '3'],
                'timestamp_format': '%Y%m%d_%H%M%S_%f',
                'include_frame_number': True,
                'include_camera_id': True
            },

            'video_streaming': {
            'enabled': False,
            'codec': 'h265',  # ← DEFAULT TO H.265!
            'hardware_preset': 'fast',
            'bitrate': 8000000,
            'gop_size': 30,
            'record_to_file': True,
            'file_location': './recordings',
            'file_prefix': 'camera',
            'segment_enabled': True,
            'segment_size_mb': 50,
            'segment_duration_sec': 300,
            'rtsp_enabled': False,
            'rtsp_port_base': 8554,
            'rtsp_path_prefix': '/camera',
            'show_overlay': False,
            'overlay_on_recording': False,
            'overlay_rtsp_only': False,
            'use_nvmm': True,
            'num_buffers': 10,
            'max_queue_size': 5,
            'cameras': 'all',
            'cleanup_settings': {
                'validate_files_on_shutdown': True,
                'attempt_file_repair': True,
                'cleanup_empty_files': True,
                'eos_timeout': 3.0,
                'pipeline_stop_timeout': 5.0,
                'graceful_shutdown': True,
                'external_shutdown_control': True
                }
            },

            'performance': {
                'threading': {
                    'display_workers': 3,
                    'save_workers': 4,
                    'max_display_queue': 2,
                    'max_save_queue': 50
                },
                'memory_optimization': True,
                'cpu_monitoring': True
            },
            'deployment': {
                'prefix': '',
                'base_path': './',
                'image_subdir': 'images',
                'video_subdir': 'recordings',
                'archive_subdir': 'archives'
            },
            'individual_profiles': {},
            'individual_overrides': {},
            'profiles': {},
            'trigger_overrides': {},
            'active_profile': 'balanced'
        }
        
    def _validate_config(self) -> bool:
        """
        Validate configuration structure and values - WITH VIDEO STREAMING VALIDATION.
        
        Ensures all required sections and keys exist with valid values.
        """
        try:
            required_sections = ['system', 'cameras', 'streaming', 'display', 'image_saving', 'performance', 'video_streaming']  # ← ADD video_streaming
            for section in required_sections:
                if section not in self.config:
                    self.logger.error(f"Missing required section: {section}")
                    return False
                    
            # Validate camera global_settings
            global_settings = self.config['cameras']['global_settings']
            required_camera_keys = [
                'pixel_format', 'width', 'height', 'offsetX', 'offsetY', 'exposure_time', 
                'gain','gamma', 'frame_rate', 'buffer_count', 'acquisition_mode', 'trigger_mode'
            ]
            
            for key in required_camera_keys:
                if key not in global_settings:
                    self.logger.error(f"Missing required camera setting: {key}")
                    return False
                    
            # Validate value ranges
            if global_settings['width'] <= 0 or global_settings['height'] <= 0:
                self.logger.error("Invalid resolution values")
                return False
                
            if global_settings['frame_rate'] <= 0:
                self.logger.error("Invalid frame rate")
                return False
                
            if global_settings['buffer_count'] < 1:
                self.logger.error("Buffer count must be at least 1")
                return False
                
            # NEW: Validate video streaming configuration
            video_config = self.config['video_streaming']
            if 'codec' in video_config:
                valid_codecs = ['h264', 'h265']
                if video_config['codec'] not in valid_codecs:
                    self.logger.error(f"Invalid video codec: {video_config['codec']}. Must be one of: {valid_codecs}")
                    return False
            
            if 'bitrate' in video_config:
                if video_config['bitrate'] <= 0:
                    self.logger.error("Video bitrate must be positive")
                    return False
                    
            # Validate trigger settings if trigger mode is On
            if global_settings.get('trigger_mode') == 'On':
                trigger_keys = ['trigger_source', 'trigger_selector', 'trigger_activation', 'exposure_mode']
                for key in trigger_keys:
                    if key not in global_settings:
                        self.logger.warning(f"Trigger mode enabled but missing {key}, will use default")
                        
            return True
            
        except Exception as e:
            self.logger.error(f"Configuration validation error: {e}")
            return False

    
    def get_video_streaming_config(self) -> Dict[str, Any]:
        """Get video streaming configuration"""
        return self.get_config_section('video_streaming')

    def update_video_setting(self, setting_key: str, value: Any) -> bool:
        """
        Update a video streaming setting.
        
        Args:
            setting_key: Setting to update (e.g., 'codec', 'bitrate')
            value: New value
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if 'video_streaming' not in self.config:
                self.config['video_streaming'] = {}
                
            old_value = self.config['video_streaming'].get(setting_key, 'not_set')
            self.config['video_streaming'][setting_key] = value
            self.logger.info(f"Updated video {setting_key}: {old_value} -> {value}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error updating video setting {setting_key}: {e}")
            return False
            
    def set_active_profile(self, profile_name: str) -> bool:
        """
        Change the active profile and reload configuration.
        
        Args:
            profile_name: Name of the profile to activate
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if not self._config_loaded:
                self.logger.error("No configuration loaded")
                return False
                
            # Re-read the raw config file
            with open(self.config_path, 'r') as f:
                raw_config = yaml.safe_load(f)
                
            profiles = raw_config.get('profiles', {})
            if profile_name not in profiles:
                available_profiles = list(profiles.keys())
                self.logger.error(f"Profile '{profile_name}' not found. Available: {available_profiles}")
                return False
                
            # Update active profile and re-merge
            raw_config['active_profile'] = profile_name
            self.config = self._merge_profile_config(raw_config, profiles, profile_name)

            # Re-apply deployment paths after profile switch
            self._apply_deployment_paths_to_video_config()

            if not self._validate_config():
                self.logger.error("Profile validation failed")
                return False

            self.logger.info(f"Active profile changed to: {profile_name}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error setting profile '{profile_name}': {e}")
            return False

    def get_archival_config(self) -> Dict[str, Any]:
        """Get archival configuration"""
        # First check if it's in the merged config
        archival_config = self.get_config_section('archival')
        
        if archival_config:
            return archival_config
        
        # If not found, try to load from raw config file
        # This handles the case where archival section isn't merged
        try:
            with open(self.config_path, 'r') as f:
                raw_config = yaml.safe_load(f)
                return raw_config.get('archival', {})
        except Exception as e:
            self.logger.warning(f"Could not load archival config: {e}")
            return {}


    def get_camera_settings(self, camera_name: str) -> CameraSettings:
        """
        Get resolved settings for a specific camera.
        
        Applies individual profiles and overrides following the exact logic
        from the original driver.
        
        Args:
            camera_name: Name/ID of the camera
            
        Returns:
            CameraSettings: Resolved settings object
        """
        if not self._config_loaded:
            self.logger.warning("Configuration not loaded, using defaults")
            return CameraSettings(camera_name=camera_name)
            
        # Start with global settings from active profile
        camera_settings = deepcopy(self.config['cameras']['global_settings'])
        profile_used = self.config.get('active_profile', 'default')
        overrides_applied = []
        
        # Check for individual profile assignment
        individual_profiles = self.config.get('individual_profiles', {})
        if camera_name in individual_profiles:
            individual_profile_name = individual_profiles[camera_name]
            profile_used = individual_profile_name
            
            all_profiles = self.config.get('profiles', {})
            if individual_profile_name in all_profiles:
                profile_settings = all_profiles[individual_profile_name]
                
                # Create temporary config with individual profile
                temp_config = self._merge_profile_config(
                    self.config, all_profiles, individual_profile_name
                )
                camera_settings = deepcopy(temp_config['cameras']['global_settings'])
                
                self.logger.debug(f"Applied individual profile '{individual_profile_name}' for {camera_name}")
            else:
                self.logger.warning(f"Individual profile '{individual_profile_name}' not found for {camera_name}")
                
        # Apply individual overrides
        individual_overrides = self.config.get('individual_overrides', {})
        if camera_name in individual_overrides:
            overrides = individual_overrides[camera_name]
            camera_settings.update(overrides)
            overrides_applied.extend(overrides.keys())
            self.logger.debug(f"Applied individual overrides for {camera_name}: {list(overrides.keys())}")
            
        # Apply global trigger overrides
        trigger_overrides = self.config.get('trigger_overrides', {})
        if trigger_overrides:
            trigger_mapping = {
                'mode': 'trigger_mode',
                'source': 'trigger_source',
                'selector': 'trigger_selector',
                'activation': 'trigger_activation',
                'delay': 'trigger_delay',
                'exposure_mode': 'exposure_mode'
            }
            
            for config_key, setting_key in trigger_mapping.items():
                if config_key in trigger_overrides:
                    camera_settings[setting_key] = trigger_overrides[config_key]
                    overrides_applied.append(setting_key)
                    
        # Ensure all required keys exist with defaults
        defaults = {
            'pixel_format': 'auto_bayer',
            'width': 2160, 'height': 1440, 'offsetX':352, 'offsetY':704,
            'exposure_time': 15000, 'gain': 0.0, 'gamma':1.0,
            'frame_rate': 30.0, 'buffer_count': 8,
            'acquisition_mode': 'Continuous', 'trigger_mode': 'Off',
            'trigger_source': 'Line0', 'trigger_selector': 'FrameStart',
            'trigger_activation': 'RisingEdge', 'trigger_delay': 0.0,
            'exposure_mode': 'Timed'
        }
        
        for key, default_value in defaults.items():
            if key not in camera_settings:
                camera_settings[key] = default_value
                self.logger.debug(f"Using default for {camera_name}.{key}: {default_value}")
                
        # Create CameraSettings object
        return CameraSettings(
            camera_name=camera_name,
            pixel_format=camera_settings['pixel_format'],
            width=int(camera_settings['width']),
            height=int(camera_settings['height']),
            offsetX = int(camera_settings['offsetX']),
            offsetY = int(camera_settings['offsetY']),
            exposure_time=float(camera_settings['exposure_time']),
            gain=float(camera_settings['gain']),
            gamma=float(camera_settings['gamma']),
            frame_rate=float(camera_settings['frame_rate']),
            buffer_count=int(camera_settings['buffer_count']),
            acquisition_mode=camera_settings['acquisition_mode'],
            trigger_mode=camera_settings['trigger_mode'],
            trigger_source=camera_settings['trigger_source'],
            trigger_selector=camera_settings['trigger_selector'],
            trigger_activation=camera_settings['trigger_activation'],
            trigger_delay=float(camera_settings['trigger_delay']),
            exposure_mode=camera_settings['exposure_mode'],
            profile_used=profile_used,
            overrides_applied=overrides_applied
        )
        
    def update_camera_setting(self, camera_name: str, setting_key: str, value: Any) -> bool:
        """
        Update a specific setting for a camera at runtime.
        
        This enables live configuration updates while cameras are streaming.
        
        Args:
            camera_name: Name/ID of the camera
            setting_key: Setting to update
            value: New value
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Ensure individual overrides section exists
            if 'individual_overrides' not in self.config:
                self.config['individual_overrides'] = {}
                
            if camera_name not in self.config['individual_overrides']:
                self.config['individual_overrides'][camera_name] = {}
                
            # Update the setting
            self.config['individual_overrides'][camera_name][setting_key] = value
            
            self.logger.info(f"Updated {camera_name}.{setting_key} = {value}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error updating setting {camera_name}.{setting_key}: {e}")
            return False
            
    def update_global_setting(self, setting_key: str, value: Any) -> bool:
        """
        Update a global setting that affects all cameras.
        
        Args:
            setting_key: Setting to update
            value: New value
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if setting_key in self.config['cameras']['global_settings']:
                old_value = self.config['cameras']['global_settings'][setting_key]
                self.config['cameras']['global_settings'][setting_key] = value
                self.logger.info(f"Updated global {setting_key}: {old_value} -> {value}")
                return True
            else:
                self.logger.error(f"Unknown global setting: {setting_key}")
                return False
                
        except Exception as e:
            self.logger.error(f"Error updating global setting {setting_key}: {e}")
            return False
            
    def get_available_profiles(self) -> List[str]:
        """Get list of available profiles"""
        return list(self.config.get('profiles', {}).keys())
        
    def get_active_profile(self) -> str:
        """Get current active profile name"""
        return self.config.get('active_profile', 'unknown')
        
    def get_config_section(self, section: str) -> Dict[str, Any]:
        """Get a complete configuration section"""
        return deepcopy(self.config.get(section, {}))
        
    def get_system_config(self) -> Dict[str, Any]:
        """Get system configuration"""
        return self.get_config_section('system')
        
    def get_streaming_config(self) -> Dict[str, Any]:
        """Get streaming configuration"""
        return self.get_config_section('streaming')
        
    def get_display_config(self) -> Dict[str, Any]:
        """Get display configuration"""
        return self.get_config_section('display')
        
    def get_image_saving_config(self) -> Dict[str, Any]:
        """Get image saving configuration"""
        return self.get_config_section('image_saving')
        
    def get_performance_config(self) -> Dict[str, Any]:
        """Get performance configuration"""
        return self.get_config_section('performance')
        
    def is_trigger_enabled_for_camera(self, camera_name: str) -> bool:
        """Check if trigger mode is enabled for a specific camera"""
        settings = self.get_camera_settings(camera_name)
        return settings.trigger_mode == 'On'
        
    def get_camera_ids(self) -> List[str]:
        """Get configured camera IDs (empty list means auto-detect)"""
        return self.config['cameras'].get('camera_ids', [])

    def get_deployment_config(self) -> Dict[str, Any]:
        """
        Get deployment configuration with defaults.

        Returns unified deployment settings for prefix-based naming.
        """
        return {
            'prefix': self.config.get('deployment', {}).get('prefix', ''),
            'base_path': self.config.get('deployment', {}).get('base_path', './'),
            'image_subdir': self.config.get('deployment', {}).get('image_subdir', 'images'),
            'video_subdir': self.config.get('deployment', {}).get('video_subdir', 'recordings'),
            'archive_subdir': self.config.get('deployment', {}).get('archive_subdir', 'archives')
        }

    def has_deployment_config(self) -> bool:
        """Check if new deployment config exists"""
        return 'deployment' in self.config and self.config['deployment'] is not None

    def _apply_deployment_paths_to_video_config(self) -> None:
        """
        Apply deployment-based paths directly to video_streaming config.

        This ensures video streaming uses deployment paths without requiring
        gstreamer.py to do the override. Called both during initial load_config()
        and after set_active_profile() to maintain deployment paths.
        """
        if not self.has_deployment_config():
            return

        deployment = self.get_deployment_config()
        prefix = deployment.get('prefix', '')

        if not prefix:
            # No prefix defined, skip override
            return

        if 'video_streaming' not in self.config:
            self.config['video_streaming'] = {}

        # Apply resolved paths to video_streaming config
        resolved_video_dir = self.get_resolved_video_directory()
        self.config['video_streaming']['file_location'] = str(resolved_video_dir)
        self.config['video_streaming']['file_prefix'] = prefix

        self.logger.info(f"Applied deployment paths to video_streaming: {resolved_video_dir}, prefix={prefix}")

    def generate_camera_subfolder_names(self, camera_manager) -> List[str]:
        """
        Generate subfolder names from prefix + camera display names.

        Args:
            camera_manager: CameraManager instance to get camera info

        Returns:
            List of subfolder names in format: {prefix}_{camera_display_name}
        """
        deployment = self.get_deployment_config()
        prefix = deployment['prefix']
        cameras = camera_manager.get_all_cameras()

        if not prefix:
            # No prefix, use camera display names only
            return [cam.display_name for cam in cameras]

        # Pattern: {prefix}_{camera_display_name}
        return [f"{prefix}_{cam.display_name}" for cam in cameras]

    def get_resolved_image_directory(self, camera_manager=None) -> Path:
        """
        Get fully resolved image directory path.

        Uses deployment config if available, otherwise falls back to legacy config.
        If prefix is defined, prepends it to the subdirectory name.

        Args:
            camera_manager: Optional CameraManager instance (not used currently)

        Returns:
            Resolved Path for image base directory
        """
        if self.has_deployment_config():
            deployment = self.get_deployment_config()
            prefix = deployment['prefix']
            subdir = deployment['image_subdir']
            # Prepend prefix to subdirectory name if prefix exists
            if prefix:
                subdir = f"{prefix}_{subdir}"
            return Path(deployment['base_path']) / subdir
        else:
            # Legacy mode - get from profile or common image_saving config
            image_saving = self.config.get('image_saving', {})
            base_dir = image_saving.get('base_directory', './RAW/Images')
            return Path(base_dir)

    def get_resolved_video_directory(self) -> Path:
        """
        Get fully resolved video directory path.

        Uses deployment config if available, otherwise falls back to legacy config.
        If prefix is defined, prepends it to the subdirectory name.

        Returns:
            Resolved Path for video directory
        """
        if self.has_deployment_config():
            deployment = self.get_deployment_config()
            prefix = deployment['prefix']
            subdir = deployment['video_subdir']
            # Prepend prefix to subdirectory name if prefix exists
            if prefix:
                subdir = f"{prefix}_{subdir}"
            return Path(deployment['base_path']) / subdir
        else:
            # Legacy mode
            video_config = self.config.get('video_streaming', {})
            file_location = video_config.get('file_location', './recordings')
            return Path(file_location)

    def get_resolved_archive_directory(self) -> Path:
        """
        Get fully resolved archive directory path.

        Uses deployment config if available, otherwise falls back to legacy config.

        Returns:
            Resolved Path for archive directory
        """
        if self.has_deployment_config():
            deployment = self.get_deployment_config()
            return Path(deployment['base_path']) / deployment['archive_subdir']
        else:
            # Legacy mode
            archival_config = self.config.get('archival', {})
            archive_dir = archival_config.get('archive_directory', './archives')
            return Path(archive_dir)

    def save_config(self, save_path: Optional[str] = None) -> bool:
        """
        Save current configuration to YAML file.
        
        Args:
            save_path: Optional path to save to (defaults to original path)
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            save_path = Path(save_path) if save_path else self.config_path
            
            # Create a clean config for saving (remove runtime metadata)
            clean_config = deepcopy(self.config)
            
            # Remove internal metadata
            for key in ['profiles', 'individual_profiles', 'individual_overrides', 'trigger_overrides']:
                if key in clean_config:
                    del clean_config[key]
                    
            with open(save_path, 'w') as f:
                yaml.dump(clean_config, f, default_flow_style=False, sort_keys=False)
                
            self.logger.info(f"Configuration saved to: {save_path}")
            return True
            
        except Exception as e:
            self.logger.error(f"Error saving configuration: {e}")
            return False