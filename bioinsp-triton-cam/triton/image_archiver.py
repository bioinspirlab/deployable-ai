#!/usr/bin/env python3
"""
ImageArchiver Module for VmbPy Multi-Camera Driver

Handles periodic archival of saved images:
- Groups images by timestamp into tar archives
- Tracks archived files in a manifest
- Optionally compresses and deletes originals
- Runs independently in its own thread
"""

import os
import time
import json
import tarfile
import threading
import logging
from typing import Dict, List, Optional, Set, Tuple
from pathlib import Path
from datetime import datetime, timedelta
from collections import defaultdict
import re

from config_manager import ConfigurationManager
from image_saver import ImageSaver


class ImageArchiver:
    """
    Periodic archival system for saved images.
    Groups and archives images by timestamp into tar files.
    """

    # Single source of truth for compression → (file extension, tarfile mode)
    COMPRESSION_MAP = {
        'gzip':  ('.gz',  'w:gz'),
        'bzip2': ('.bz2', 'w:bz2'),
        'xz':    ('.xz',  'w:xz'),
    }

    def __init__(self, config_manager: ConfigurationManager, image_saver: ImageSaver):
        self.config_manager = config_manager
        self.image_saver = image_saver
        self.logger = self._setup_logger()
        
        # Load configuration
        self.archival_config = self._load_archival_config()
        
        # Archive settings
        self.enabled = self.archival_config.get('enabled', False)
        self.archive_interval = self.archival_config.get('archive_interval', 3600)  # seconds
        self.group_by_hours = self.archival_config.get('group_by_hours', 1)  # hour chunks
        self.compression = self.archival_config.get('compression', 'gzip')
        self.delete_after_archive = self.archival_config.get('delete_after_archive', False)
        self.min_age_minutes = self.archival_config.get('min_age_minutes', 5)
        self.max_archive_size_mb = self.archival_config.get('max_archive_size_mb', 1000)
        
        # Directories
        self.base_directory = Path(self.image_saver.base_directory)
        self.archive_directory = Path(self.config_manager.get_resolved_archive_directory())
        self.manifest_file = Path(self.archival_config.get('manifest_file', './archive_manifest.json'))
        
        # Get active profile name
        self.active_profile = self.config_manager.get_active_profile()
        
        # Apply profile-specific overrides if they exist
        profile_overrides = self.archival_config.get('profile_overrides', {})
        if self.active_profile in profile_overrides:
            overrides = profile_overrides[self.active_profile]
            self.logger.info(f"Applying profile overrides for '{self.active_profile}': {overrides}")
            for key, value in overrides.items():
                if hasattr(self, key):
                    setattr(self, key, value)
        
        # Archive tracking
        self.archive_manifest = self._load_manifest()
        self.archived_files: Set[str] = set(self.archive_manifest.keys())
        self._validate_manifest_archives()

        # Statistics
        self.stats = {
            'archives_created': 0,
            'files_archived': 0,
            'files_deleted': 0,
            'total_size_archived': 0,
            'last_archive_time': None,
            'errors': 0,
            'cameras_seen': [],
            'cameras_missing': []
        }
        
        # Threading
        self.archive_thread = None
        self.stop_event = threading.Event()
        self.is_running = False
        
        # Timestamp parsing pattern based on image_saver format
        self.timestamp_format = self.image_saver.timestamp_format
        self.filename_pattern = self._create_filename_pattern()
        
        self.logger.info(f"ImageArchiver initialized (enabled: {self.enabled})")
        self.logger.info(f"Source directory: {self.base_directory}")
        self.logger.info(f"Archive directory: {self.archive_directory}")
        self.logger.info(f"Active profile: {self.active_profile}")
        self.logger.info(f"Archive interval: {self.archive_interval}s ({self.archive_interval/60:.1f} minutes)")
        self.logger.info(f"Compression: {self.compression}")
        self.logger.info(f"Delete after archive: {self.delete_after_archive}")
    
    def _setup_logger(self) -> logging.Logger:
        """Setup logger for image archiver"""
        logger = logging.getLogger('ImageArchiver')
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
    
    def _load_archival_config(self) -> Dict:
        """Load archival configuration with defaults"""
        # First try to get from the merged config
        config = self.config_manager.get_config_section('archival')
        
        # If not found, try to get directly from raw config
        if not config:
            try:
                # Load the raw config file directly
                with open(self.config_manager.config_path, 'r') as f:
                    import yaml
                    raw_config = yaml.safe_load(f)
                    config = raw_config.get('archival', {})
            except Exception as e:
                self.logger.warning(f"Could not load archival config from file: {e}")
                config = {}
        
        # Merge with defaults
        defaults = {
            'enabled': False,
            'archive_interval': 3600,
            'group_by_hours': 1,
            'compression': 'gzip',
            'delete_after_archive': False,
            'min_age_minutes': 5,
            'archive_directory': './archives',
            'manifest_file': './archive_manifest.json',
            'max_archive_size_mb': 1000
        }
        
        # Update defaults with loaded config
        for key, default_value in defaults.items():
            if key not in config:
                config[key] = default_value
        
        # Log loaded configuration
        self.logger.info(f"Archival config loaded: enabled={config['enabled']}, interval={config['archive_interval']}s")
        self.logger.debug(f"Full archival config: {config}")
        
        return config
    
    def _create_filename_pattern(self) -> re.Pattern:
        """Create regex pattern to extract timestamp from filenames"""
        # Convert strftime format to regex
        # Example: %Y%m%dT%H%M%SZ -> (\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z
        pattern = self.timestamp_format
        pattern = pattern.replace('%Y', r'(\d{4})')
        pattern = pattern.replace('%m', r'(\d{2})')
        pattern = pattern.replace('%d', r'(\d{2})')
        pattern = pattern.replace('%H', r'(\d{2})')
        pattern = pattern.replace('%M', r'(\d{2})')
        pattern = pattern.replace('%S', r'(\d{2})')
        pattern = pattern.replace('%f', r'(\d{3,6})')  # microseconds
        
        return re.compile(pattern)
    
    def _load_manifest(self) -> Dict[str, Dict]:
        """Load archive manifest from file, with .bak fallback"""
        backup_file = self.manifest_file.with_suffix('.json.bak')

        for path in (self.manifest_file, backup_file):
            if path.exists():
                try:
                    with open(path, 'r') as f:
                        manifest = json.load(f)
                    if path == backup_file:
                        self.logger.warning(f"Manifest loaded from backup: {backup_file}")
                    return manifest
                except Exception as e:
                    self.logger.error(f"Error loading manifest from {path}: {e}")

        return {}

    def _validate_manifest_archives(self):
        """On startup, remove manifest entries whose archive is missing or corrupt.
        This ensures files in a partially-written archive get re-archived next cycle."""
        archives_to_files: Dict[str, List[str]] = {}
        for file_path, entry in self.archive_manifest.items():
            archive = entry.get('archive', '')
            archives_to_files.setdefault(archive, []).append(file_path)

        to_remove = []
        for archive_path_str, file_paths in archives_to_files.items():
            p = Path(archive_path_str)
            if not p.exists():
                self.logger.warning(f"Archive missing, removing {len(file_paths)} manifest entries: {archive_path_str}")
                to_remove.extend(file_paths)
                continue
            try:
                with tarfile.open(archive_path_str, 'r:*') as tar:
                    tar.getmembers()
            except Exception:
                self.logger.warning(
                    f"Corrupt archive, removing {len(file_paths)} manifest entries for re-archival: {archive_path_str}"
                )
                to_remove.extend(file_paths)
                p.unlink(missing_ok=True)

        if to_remove:
            for file_path in to_remove:
                self.archive_manifest.pop(file_path, None)
                self.archived_files.discard(file_path)
            self._save_manifest()
            self.logger.info(f"Startup validation: removed {len(to_remove)} stale manifest entries, will re-archive next cycle")

    def _save_manifest(self):
        """Save archive manifest atomically using write-then-rename"""
        tmp_file = self.manifest_file.with_suffix('.json.tmp')
        try:
            # Write to temp file first, fsync before rename so data survives power loss
            with open(tmp_file, 'w') as f:
                json.dump(self.archive_manifest, f, indent=2)
                f.flush()
                os.fsync(f.fileno())

            # Atomic replace — if this crashes, the original manifest is still intact
            os.replace(str(tmp_file), str(self.manifest_file))

        except Exception as e:
            self.logger.error(f"Error saving manifest: {e}")
            if tmp_file.exists():
                tmp_file.unlink()
    
    def start(self) -> bool:
        """Start the archival thread"""
        if not self.enabled:
            self.logger.info("Archival system disabled in configuration")
            return False
        
        if self.is_running:
            self.logger.warning("Archival system already running")
            return False
        
        try:
            # Create archive directory
            self.archive_directory.mkdir(parents=True, exist_ok=True)
            
            # Start archive thread
            self.stop_event.clear()
            self.is_running = True
            
            self.archive_thread = threading.Thread(
                target=self._archive_worker,
                name="ImageArchiver"
            )
            self.archive_thread.daemon = True
            self.archive_thread.start()
            
            self.logger.info(f"Archival system started (interval: {self.archive_interval}s)")
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start archival system: {e}")
            self.is_running = False
            return False
    
    def stop(self):
        """Stop the archival thread"""
        if not self.is_running:
            return
        
        self.logger.info("Stopping archival system...")
        self.is_running = False
        self.stop_event.set()
        
        if self.archive_thread and self.archive_thread.is_alive():
            self.archive_thread.join(timeout=5.0)
            if self.archive_thread.is_alive():
                self.logger.warning("Archive thread did not stop cleanly")
        
        # Save final manifest
        self._save_manifest()
        
        self.logger.info(f"Archival system stopped. Stats: {self.stats}")
    
    def _archive_worker(self):
        """Main archive worker thread"""
        self.logger.info("Archive worker started")
        
        while self.is_running and not self.stop_event.is_set():
            try:
                # Wait for interval or stop event
                if self.stop_event.wait(timeout=self.archive_interval):
                    break
                
                # Perform archival
                self._perform_archival()
                
            except Exception as e:
                self.logger.error(f"Archive worker error: {e}")
                self.stats['errors'] += 1
                
                # Wait a bit before retrying on error
                if self.stop_event.wait(timeout=60):
                    break
        
        self.logger.info("Archive worker stopped")
    
    def _perform_archival(self):
        """Perform one archival cycle"""
        start_time = time.time()
        self.logger.info("="*60)
        self.logger.info("Starting archival cycle...")
        
        try:
            # Create archive directory if it doesn't exist
            if not self.archive_directory.exists():
                self.logger.info(f"Creating archive directory: {self.archive_directory}")
                self.archive_directory.mkdir(parents=True, exist_ok=True)
            
            # Find images to archive
            images_to_archive = self._find_images_to_archive()
            
            if not images_to_archive:
                self.logger.info("No images ready for archival")
                return
            
            self.logger.info(f"Found {len(images_to_archive)} images to archive")
            
            # Group images by timestamp
            grouped_images = self._group_images_by_time(images_to_archive)
            
            self.logger.info(f"Grouped into {len(grouped_images)} time periods")
            
            # Create archives
            for time_key, image_files in grouped_images.items():
                self._create_archive(time_key, image_files)
            
            # Update statistics
            self.stats['last_archive_time'] = datetime.now().isoformat()
            
            elapsed = time.time() - start_time
            self.logger.info(f"Archival cycle completed in {elapsed:.1f}s")
            self.logger.info("="*60)
            
        except Exception as e:
            self.logger.error(f"Archival cycle error: {e}")
            self.stats['errors'] += 1
            import traceback
            self.logger.debug(traceback.format_exc())
    
    def _find_images_to_archive(self) -> List[Path]:
        """Find images that are ready to be archived"""
        images_to_archive = []
        min_age = timedelta(minutes=self.min_age_minutes)
        current_time = datetime.now()

        self.logger.debug(f"Searching for images in base directory: {self.base_directory}")

        cameras_seen = []

        # Scan all subdirectories of base_directory directly so we find every
        # camera regardless of when it joined and registered with image_saver
        camera_dirs = sorted(
            d for d in self.base_directory.iterdir() if d.is_dir()
        ) if self.base_directory.exists() else []

        for camera_dir in camera_dirs:
            cameras_seen.append(camera_dir.name)
            self.logger.debug(f"Checking camera directory: {camera_dir}")
            
            file_count = 0
            for image_file in camera_dir.glob('*'):
                if not image_file.is_file():
                    continue

                file_count += 1

                if str(image_file) in self.archived_files:
                    continue

                file_mtime = datetime.fromtimestamp(image_file.stat().st_mtime)
                if current_time - file_mtime < min_age:
                    continue

                images_to_archive.append(image_file)

            self.logger.debug(f"Found {file_count} total files in {camera_dir.name}")
        
        # Update camera presence stats
        self.stats['cameras_seen'] = cameras_seen
        self.stats['cameras_missing'] = []
        self.logger.info(f"Cameras seen: {cameras_seen} | Found {len(images_to_archive)} images ready for archival")
        return images_to_archive
    
    def _extract_timestamp(self, filename: str) -> Optional[datetime]:
        """Extract timestamp from filename"""
        match = self.filename_pattern.search(filename)
        if not match:
            return None
        
        try:
            # Parse based on the format
            if '%f' in self.timestamp_format:
                # Handle microseconds
                year, month, day, hour, minute, second = match.groups()[:6]
                microseconds = match.groups()[6] if len(match.groups()) > 6 else '0'
                
                return datetime(
                    int(year), int(month), int(day),
                    int(hour), int(minute), int(second),
                    int(microseconds.ljust(6, '0')[:6])  # Pad or trim to 6 digits
                )
            else:
                # No microseconds
                groups = match.groups()
                return datetime(*[int(g) for g in groups])
                
        except Exception as e:
            self.logger.debug(f"Failed to parse timestamp from {filename}: {e}")
            return None
    
    def _group_images_by_time(self, image_files: List[Path]) -> Dict[str, List[Path]]:
        """Group images by time period based on configuration"""
        grouped = defaultdict(list)
        
        for image_file in image_files:
            timestamp = self._extract_timestamp(image_file.name)
            if not timestamp:
                # Fall back to file modification time
                timestamp = datetime.fromtimestamp(image_file.stat().st_mtime)
            
            # Create time key based on grouping
            if self.group_by_hours == 24:
                # Daily archives
                time_key = timestamp.strftime('%Y%m%d')
            elif self.group_by_hours == 1:
                # Hourly archives
                time_key = timestamp.strftime('%Y%m%d_%H')
            else:
                # Custom hour grouping
                hour_block = (timestamp.hour // self.group_by_hours) * self.group_by_hours
                time_key = timestamp.strftime(f'%Y%m%d_{hour_block:02d}')
            
            grouped[time_key].append(image_file)
        
        return dict(grouped)
    
    def _create_archive(self, time_key: str, image_files: List[Path]):
        """Create a tar archive for the given images"""
        # Resolve compression extension and tarfile mode
        ext, mode = self.COMPRESSION_MAP.get(self.compression, ('', 'w'))

        # Create subdirectory structure in archives
        year_month = time_key[:6]  # YYYYMM
        archive_subdir = self.archive_directory / year_month[:4] / year_month[4:6]
        archive_subdir.mkdir(parents=True, exist_ok=True)

        sorted_files = sorted(
            image_files,
            key=lambda p: (
                self._extract_timestamp(p.name)
                or datetime.fromtimestamp(p.stat().st_mtime)
            )
        )
        remaining = list(sorted_files)
        part = 0
        total_files_archived = 0
        total_size = 0

        while remaining:
            # Build archive filename — part0 has no suffix, subsequent parts are _part2, _part3, etc.
            if part == 0:
                archive_name = f"images_{self.active_profile}_{time_key}.tar{ext}"
            else:
                archive_name = f"images_{self.active_profile}_{time_key}_part{part + 1}.tar{ext}"

            archive_path = archive_subdir / archive_name

            # If this exact name already exists, validate it before skipping
            if archive_path.exists():
                try:
                    with tarfile.open(archive_path, 'r:*') as tar:
                        existing_arcnames = {m.name for m in tar.getmembers()}
                    # Remove files already in this archive from remaining so they
                    # don't get re-written into the next part (edge case: crash after
                    # archive write but before manifest save).
                    remaining = [
                        f for f in remaining
                        if str(f.relative_to(self.base_directory)) not in existing_arcnames
                    ]
                    self.logger.info(
                        f"Archive already exists and is valid, skipping: {archive_path} "
                        f"({len(existing_arcnames)} members already covered)"
                    )
                    part += 1
                    continue
                except Exception:
                    self.logger.warning(f"Corrupt/partial archive found, removing and recreating: {archive_path}")
                    archive_path.unlink()

            self.logger.info(f"Creating archive: {archive_path} ({len(remaining)} files remaining)")

            try:
                archived_entries = []
                not_yet_archived = []
                size_limit_hit = False

                with tarfile.open(archive_path, mode) as tar:
                    for image_file in remaining:
                        # Check archive size limit
                        if archive_path.exists():
                            current_size_mb = archive_path.stat().st_size / (1024 * 1024)
                            if current_size_mb >= self.max_archive_size_mb:
                                self.logger.info(f"Archive size limit reached ({current_size_mb:.1f}MB), continuing in next part")
                                size_limit_hit = True
                                not_yet_archived.append(image_file)
                                continue

                        if size_limit_hit:
                            not_yet_archived.append(image_file)
                            continue

                        # Add file to archive
                        try:
                            arcname = image_file.relative_to(self.base_directory)
                            tar.add(image_file, arcname=str(arcname))

                            file_size = image_file.stat().st_size
                            total_size += file_size
                            total_files_archived += 1
                            archived_entries.append((image_file, str(arcname), file_size))

                        except Exception as e:
                            self.logger.error(f"Failed to archive {image_file}: {e}")
                            self.stats['errors'] += 1

                # Flush tar to disk before updating manifest — prevents manifest
                # claiming an archive is complete when power loss left it corrupt
                try:
                    with open(archive_path, 'rb') as f:
                        os.fsync(f.fileno())
                except OSError as e:
                    self.logger.warning(f"fsync failed for {archive_path}: {e}")

                # Tar closed — update manifest and optionally delete originals
                for image_file, arcname, file_size in archived_entries:
                    self.archive_manifest[str(image_file)] = {
                        'archive': str(archive_path),
                        'arcname': arcname,
                        'timestamp': time_key,
                        'size': file_size,
                        'archived_at': datetime.now().isoformat()
                    }
                    self.archived_files.add(str(image_file))

                if self.delete_after_archive:
                    for image_file, _, _ in archived_entries:
                        try:
                            image_file.unlink()
                            self.stats['files_deleted'] += 1
                        except Exception as e:
                            self.logger.error(f"Failed to delete archived original {image_file}: {e}")

                self.stats['archives_created'] += 1
                self.stats['files_archived'] += len(archived_entries)
                self.stats['total_size_archived'] += sum(s for _, _, s in archived_entries)

                self._save_manifest()

                self.logger.info(
                    f"Archive part {part + 1} created: {len(archived_entries)} files, "
                    f"{sum(s for _, _, s in archived_entries) / (1024*1024):.1f}MB"
                )

                # Continue with remaining files in next part
                remaining = not_yet_archived
                part += 1

            except Exception as e:
                self.logger.error(f"Failed to create archive {archive_path}: {e}")
                self.stats['errors'] += 1
                # Remove partial archive — no originals were deleted yet
                if archive_path.exists():
                    archive_path.unlink()
                break  # Don't retry remaining files on error
    
    def get_archive_statistics(self) -> Dict:
        """Get archival statistics"""
        return {
            'enabled': self.enabled,
            'is_running': self.is_running,
            'active_profile': self.active_profile,
            'archives_created': self.stats['archives_created'],
            'files_archived': self.stats['files_archived'],
            'files_deleted': self.stats['files_deleted'],
            'total_size_archived_mb': self.stats['total_size_archived'] / (1024 * 1024),
            'last_archive_time': self.stats['last_archive_time'],
            'errors': self.stats['errors'],
            'archive_interval_minutes': self.archive_interval / 60,
            'group_by_hours': self.group_by_hours,
            'compression': self.compression,
            'delete_after_archive': self.delete_after_archive,
            'cameras_seen': self.stats['cameras_seen'],
            'cameras_missing': self.stats['cameras_missing']
        }
    
    def force_archive_now(self) -> bool:
        """Force an immediate archival cycle"""
        if not self.is_running:
            self.logger.error("Archival system not running")
            return False
        
        try:
            self.logger.info("Forcing immediate archival...")
            self._perform_archival()
            return True
        except Exception as e:
            self.logger.error(f"Force archive failed: {e}")
            return False
    
    def list_archives(self) -> List[Dict]:
        """List all created archives"""
        archives = []
        
        for root, dirs, files in os.walk(self.archive_directory):
            for file in files:
                if file.endswith(('.tar', '.tar.gz', '.tar.gzip', '.tar.bz2', '.tar.xz')):
                    archive_path = Path(root) / file
                    archives.append({
                        'path': str(archive_path),
                        'size_mb': archive_path.stat().st_size / (1024 * 1024),
                        'created': datetime.fromtimestamp(archive_path.stat().st_mtime).isoformat()
                    })
        
        return sorted(archives, key=lambda x: x['created'], reverse=True)