#!/usr/bin/env python3
"""
Video File Validator and Repair Script

This script validates video files created by the camera driver and attempts
to repair any corrupt files. It can be run standalone or integrated into
the main driver.

Usage:
    python video_validator.py [recordings_directory]
    python video_validator.py --repair [recordings_directory]
    python video_validator.py --clean [recordings_directory]
"""

import sys
import subprocess
import json
from pathlib import Path
import argparse
import logging
from typing import List, Dict, Any, Optional


def setup_logging(verbose: bool = False):
    """Setup logging for the validator"""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%H:%M:%S'
    )
    return logging.getLogger('VideoValidator')


class VideoFileValidator:
    """Validate and repair video files created by the camera driver"""
    
    def __init__(self, recordings_dir: str = "./recordings", logger=None):
        self.recordings_dir = Path(recordings_dir)
        self.logger = logger or logging.getLogger('VideoValidator')
        
        # Check if ffmpeg/ffprobe are available
        self.ffprobe_available = self._check_tool_available('ffprobe')
        self.ffmpeg_available = self._check_tool_available('ffmpeg')
        
        if not self.ffprobe_available:
            self.logger.warning("ffprobe not available - limited validation capabilities")
        if not self.ffmpeg_available:
            self.logger.warning("ffmpeg not available - no repair capabilities")
    
    def _check_tool_available(self, tool: str) -> bool:
        """Check if a command-line tool is available"""
        try:
            result = subprocess.run([tool, '-version'], 
                                 capture_output=True, timeout=5)
            return result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False
    
    def find_video_files(self) -> List[Path]:
        """Find all video files in the recordings directory"""
        if not self.recordings_dir.exists():
            self.logger.error(f"Recordings directory does not exist: {self.recordings_dir}")
            return []
        
        video_extensions = ['*.mp4', '*.mkv', '*.avi', '*.mov']
        video_files = []
        
        for pattern in video_extensions:
            video_files.extend(self.recordings_dir.glob(pattern))
        
        self.logger.info(f"Found {len(video_files)} video files in {self.recordings_dir}")
        return sorted(video_files)
    
    def validate_file_basic(self, video_file: Path) -> Dict[str, Any]:
        """Basic file validation (size, existence, etc.)"""
        result = {
            'file': video_file.name,
            'path': str(video_file),
            'exists': video_file.exists(),
            'size_bytes': 0,
            'size_mb': 0.0,
            'is_empty': True,
            'readable': False,
            'basic_valid': False
        }
        
        try:
            if video_file.exists():
                stat = video_file.stat()
                result['size_bytes'] = stat.st_size
                result['size_mb'] = stat.st_size / (1024 * 1024)
                result['is_empty'] = stat.st_size == 0
                result['modified_time'] = stat.st_mtime
                
                # Check if file is readable
                try:
                    with open(video_file, 'rb') as f:
                        f.read(1024)  # Try to read first 1KB
                    result['readable'] = True
                except Exception:
                    result['readable'] = False
                
                result['basic_valid'] = (not result['is_empty'] and 
                                       result['readable'] and 
                                       result['size_bytes'] > 1024)
        
        except Exception as e:
            self.logger.error(f"Basic validation error for {video_file}: {e}")
            result['error'] = str(e)
        
        return result
    
    def validate_file_detailed(self, video_file: Path) -> Dict[str, Any]:
        """Detailed file validation using ffprobe"""
        result = {
            'detailed_valid': False,
            'duration': 0.0,
            'bitrate': 0,
            'video_streams': 0,
            'audio_streams': 0,
            'format': None,
            'codec': None,
            'width': 0,
            'height': 0,
            'fps': 0.0,
            'error_message': None
        }
        
        if not self.ffprobe_available:
            result['error_message'] = "ffprobe not available"
            return result
        
        try:
            # Run ffprobe to get detailed information
            cmd = [
                'ffprobe', '-v', 'quiet', '-print_format', 'json',
                '-show_format', '-show_streams', str(video_file)
            ]
            
            result_proc = subprocess.run(cmd, capture_output=True, 
                                       timeout=30, text=True)
            
            if result_proc.returncode != 0:
                result['error_message'] = f"ffprobe failed: {result_proc.stderr}"
                return result
            
            # Parse JSON output
            probe_data = json.loads(result_proc.stdout)
            
            # Extract format information
            if 'format' in probe_data:
                format_info = probe_data['format']
                result['duration'] = float(format_info.get('duration', 0))
                result['bitrate'] = int(format_info.get('bit_rate', 0))
                result['format'] = format_info.get('format_name', '')
            
            # Extract stream information
            if 'streams' in probe_data:
                for stream in probe_data['streams']:
                    if stream.get('codec_type') == 'video':
                        result['video_streams'] += 1
                        result['codec'] = stream.get('codec_name', '')
                        result['width'] = int(stream.get('width', 0))
                        result['height'] = int(stream.get('height', 0))
                        
                        # Calculate FPS
                        fps_str = stream.get('r_frame_rate', '0/1')
                        if '/' in fps_str:
                            num, den = fps_str.split('/')
                            if int(den) > 0:
                                result['fps'] = float(num) / float(den)
                    
                    elif stream.get('codec_type') == 'audio':
                        result['audio_streams'] += 1
            
            # Determine if file is valid
            result['detailed_valid'] = (
                result['duration'] > 0 and
                result['video_streams'] > 0 and
                result['width'] > 0 and
                result['height'] > 0
            )
            
        except subprocess.TimeoutExpired:
            result['error_message'] = "ffprobe timeout"
        except json.JSONDecodeError as e:
            result['error_message'] = f"JSON decode error: {e}"
        except Exception as e:
            result['error_message'] = f"Validation error: {e}"
        
        return result
    
    def validate_all_files(self) -> Dict[str, Any]:
        """Validate all video files and return summary"""
        video_files = self.find_video_files()
        
        if not video_files:
            return {
                'total_files': 0,
                'valid_files': 0,
                'corrupt_files': 0,
                'empty_files': 0,
                'files': []
            }
        
        results = []
        valid_count = 0
        corrupt_count = 0
        empty_count = 0
        
        self.logger.info(f"Validating {len(video_files)} video files...")
        
        for i, video_file in enumerate(video_files, 1):
            self.logger.info(f"[{i}/{len(video_files)}] Validating {video_file.name}")
            
            # Basic validation
            basic_result = self.validate_file_basic(video_file)
            
            # Detailed validation
            detailed_result = self.validate_file_detailed(video_file)
            
            # Combine results
            file_result = {**basic_result, **detailed_result}
            
            # Categorize file
            if file_result['is_empty']:
                empty_count += 1
                status = "EMPTY"
            elif file_result['basic_valid'] and file_result['detailed_valid']:
                valid_count += 1
                status = "VALID"
            else:
                corrupt_count += 1
                status = "CORRUPT"
            
            file_result['status'] = status
            results.append(file_result)
            
            # Log result
            if status == "VALID":
                self.logger.info(f"  ✅ {video_file.name}: {file_result['size_mb']:.1f}MB, "
                               f"{file_result['duration']:.1f}s, {file_result['width']}x{file_result['height']}")
            elif status == "EMPTY":
                self.logger.warning(f"  ❌ {video_file.name}: EMPTY FILE")
            else:
                error_msg = file_result.get('error_message', 'Unknown error')
                self.logger.error(f"  ❌ {video_file.name}: CORRUPT ({error_msg})")
        
        summary = {
            'total_files': len(video_files),
            'valid_files': valid_count,
            'corrupt_files': corrupt_count,
            'empty_files': empty_count,
            'files': results
        }
        
        # Log summary
        self.logger.info(f"\n📊 VALIDATION SUMMARY:")
        self.logger.info(f"  Total files: {summary['total_files']}")
        self.logger.info(f"  Valid files: {summary['valid_files']} ({valid_count/len(video_files)*100:.1f}%)")
        self.logger.info(f"  Corrupt files: {summary['corrupt_files']} ({corrupt_count/len(video_files)*100:.1f}%)")
        self.logger.info(f"  Empty files: {summary['empty_files']} ({empty_count/len(video_files)*100:.1f}%)")
        
        return summary
    
    def repair_file(self, video_file: Path) -> bool:
        """Attempt to repair a corrupt video file"""
        if not self.ffmpeg_available:
            self.logger.error("ffmpeg not available - cannot repair files")
            return False
        
        self.logger.info(f"🔧 Attempting to repair {video_file.name}")
        
        try:
            # Create backup
            backup_file = video_file.with_suffix('.mp4.backup')
            repaired_file = video_file.with_suffix('.mp4.repaired')
            
            # Backup original
            video_file.rename(backup_file)
            
            # Attempt repair with ffmpeg
            cmd = [
                'ffmpeg', '-y', '-i', str(backup_file),
                '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                '-fflags', '+genpts', '-movflags', '+faststart',
                str(repaired_file)
            ]
            
            result = subprocess.run(cmd, capture_output=True, timeout=120)
            
            if result.returncode == 0 and repaired_file.exists() and repaired_file.stat().st_size > 0:
                # Repair successful, replace original
                repaired_file.rename(video_file)
                backup_file.unlink()  # Remove backup
                self.logger.info(f"  ✅ Successfully repaired {video_file.name}")
                return True
            else:
                # Repair failed, restore backup
                backup_file.rename(video_file)
                if repaired_file.exists():
                    repaired_file.unlink()
                self.logger.error(f"  ❌ Failed to repair {video_file.name}")
                return False
                
        except subprocess.TimeoutExpired:
            self.logger.error(f"  ❌ Repair timeout for {video_file.name}")
            return False
        except Exception as e:
            self.logger.error(f"  ❌ Repair error for {video_file.name}: {e}")
            return False
    
    def repair_all_corrupt_files(self) -> Dict[str, int]:
        """Attempt to repair all corrupt files"""
        summary = self.validate_all_files()
        corrupt_files = [f for f in summary['files'] if f['status'] == 'CORRUPT']
        
        if not corrupt_files:
            self.logger.info("No corrupt files found to repair")
            return {'attempted': 0, 'repaired': 0, 'failed': 0}
        
        self.logger.info(f"🔧 Found {len(corrupt_files)} corrupt files to repair")
        
        repaired_count = 0
        failed_count = 0
        
        for file_info in corrupt_files:
            video_file = Path(file_info['path'])
            if self.repair_file(video_file):
                repaired_count += 1
            else:
                failed_count += 1
        
        result = {
            'attempted': len(corrupt_files),
            'repaired': repaired_count,
            'failed': failed_count
        }
        
        self.logger.info(f"🔧 Repair complete: {repaired_count}/{len(corrupt_files)} files repaired")
        return result
    
    def clean_empty_files(self) -> int:
        """Remove empty video files"""
        summary = self.validate_all_files()
        empty_files = [f for f in summary['files'] if f['status'] == 'EMPTY']
        
        if not empty_files:
            self.logger.info("No empty files found to clean")
            return 0
        
        self.logger.info(f"🧹 Found {len(empty_files)} empty files to remove")
        
        removed_count = 0
        for file_info in empty_files:
            try:
                video_file = Path(file_info['path'])
                video_file.unlink()
                self.logger.info(f"  🗑️ Removed empty file: {video_file.name}")
                removed_count += 1
            except Exception as e:
                self.logger.error(f"  ❌ Failed to remove {video_file.name}: {e}")
        
        self.logger.info(f"🧹 Cleanup complete: {removed_count} empty files removed")
        return removed_count
    
    def generate_report(self, output_file: Optional[str] = None) -> Dict[str, Any]:
        """Generate a detailed validation report"""
        summary = self.validate_all_files()
        
        # Add additional statistics
        if summary['files']:
            valid_files = [f for f in summary['files'] if f['status'] == 'VALID']
            
            if valid_files:
                total_size_mb = sum(f['size_mb'] for f in valid_files)
                total_duration = sum(f.get('duration', 0) for f in valid_files)
                avg_bitrate = sum(f.get('bitrate', 0) for f in valid_files) / len(valid_files)
                
                summary['statistics'] = {
                    'total_size_mb': total_size_mb,
                    'total_duration_sec': total_duration,
                    'avg_bitrate': avg_bitrate,
                    'avg_file_size_mb': total_size_mb / len(valid_files),
                    'avg_duration_sec': total_duration / len(valid_files)
                }
        
        # Save report if requested
        if output_file:
            try:
                import json
                with open(output_file, 'w') as f:
                    json.dump(summary, f, indent=2, default=str)
                self.logger.info(f"📄 Report saved to: {output_file}")
            except Exception as e:
                self.logger.error(f"Failed to save report: {e}")
        
        return summary


def main():
    """Main entry point for the validator script"""
    parser = argparse.ArgumentParser(
        description='Validate and repair video files from camera driver',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python video_validator.py                    # Validate files in ./recordings
  python video_validator.py /path/to/videos   # Validate files in custom directory
  python video_validator.py --repair          # Repair corrupt files
  python video_validator.py --clean           # Remove empty files
  python video_validator.py --report report.json  # Generate detailed report
        """
    )
    
    parser.add_argument('directory', nargs='?', default='./recordings',
                       help='Directory containing video files (default: ./recordings)')
    parser.add_argument('--repair', action='store_true',
                       help='Attempt to repair corrupt video files')
    parser.add_argument('--clean', action='store_true',
                       help='Remove empty video files')
    parser.add_argument('--report', metavar='FILE',
                       help='Generate detailed JSON report')
    parser.add_argument('--verbose', '-v', action='store_true',
                       help='Enable verbose output')
    
    args = parser.parse_args()
    
    # Setup logging
    logger = setup_logging(args.verbose)
    
    # Create validator
    validator = VideoFileValidator(args.directory, logger)
    
    logger.info(f"🎥 Video File Validator")
    logger.info(f"📁 Directory: {validator.recordings_dir}")
    logger.info(f"🔧 ffprobe available: {validator.ffprobe_available}")
    logger.info(f"🔧 ffmpeg available: {validator.ffmpeg_available}")
    
    try:
        if args.clean:
            # Clean empty files
            removed = validator.clean_empty_files()
            logger.info(f"Removed {removed} empty files")
        
        elif args.repair:
            # Repair corrupt files
            repair_result = validator.repair_all_corrupt_files()
            logger.info(f"Repair results: {repair_result}")
        
        else:
            # Just validate
            summary = validator.validate_all_files()
            
            if args.report:
                validator.generate_report(args.report)
            
            # Exit with error code if corrupt files found
            if summary['corrupt_files'] > 0:
                logger.error(f"Found {summary['corrupt_files']} corrupt files")
                sys.exit(1)
            elif summary['empty_files'] > 0:
                logger.warning(f"Found {summary['empty_files']} empty files")
                sys.exit(2)
            else:
                logger.info("All files are valid! 🎉")
                sys.exit(0)
    
    except KeyboardInterrupt:
        logger.info("Validation interrupted by user")
        sys.exit(130)
    except Exception as e:
        logger.error(f"Validation failed: {e}")
        sys.exit(1)


if __name__ == '__main__':
    main()