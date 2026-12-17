# Unified Multi-Camera Driver - Usage Guide

A high-performance, modular VmbPy multi-camera system with external trigger support, LCM publishing, GStreamer video recording, and asynchronous image saving.

## Table of Contents

- [Quick Start](#quick-start)
- [Deployment Naming System](#deployment-naming-system)
- [Command Line Interface](#command-line-interface)
- [Configuration Profiles](#configuration-profiles)
- [External Trigger Setup](#external-trigger-setup)
- [Video Streaming & Recording](#video-streaming--recording)
- [LCM Publishing](#lcm-publishing)
- [Debugging and Logging](#debugging-and-logging)
- [Performance Tuning](#performance-tuning)
- [Utility Tools](#utility-tools)
- [Troubleshooting](#troubleshooting)
- [Advanced Usage](#advanced-usage)

## Quick Start

### Basic Operation
```bash
# Start with default configuration
python main.py

# Start with verbose logging for debugging
python main.py --verbose

# List available cameras
python main.py --list-cameras
```

### Common Use Cases
```bash
# Standard deployment with image saving, LCM publishing, and video recording
python main.py --profile debug --enable-image-saving --enable-lcm --enable-video-streaming

# External trigger mode with 3 cameras
python main.py --trigger-mode --trigger-source Line0 --profile external_trigger

# Headless mode with image saving only
python main.py --enable-image-saving --save-directory ./captures

# Debug mode with full logging
python main.py --verbose --log-file debug.log --profile debug
```

## Deployment Naming System

The deployment naming system provides a unified way to configure output paths for images, videos, and archives using a single prefix and base path.

### Configuration (camera_config.yaml)
```yaml
deployment:
  prefix: "Triton48"                        # Deployment/vehicle prefix
  base_path: "/mnt/nvmeData/TritonCam"     # Base path for all outputs
  image_subdir: "images"                    # Subdirectory for images
  video_subdir: "recordings"                # Subdirectory for videos
  archive_subdir: "archives"                # Subdirectory for archives
```

### Generated Paths
With the above configuration, the following paths are automatically generated:
- **Images:** `/mnt/nvmeData/TritonCam/Triton48_images/Triton48_Cam1_05D94F/`
- **Videos:** `/mnt/nvmeData/TritonCam/Triton48_recordings/Triton48_*.mp4`
- **Archives:** `/mnt/nvmeData/TritonCam/archives/`

### CLI Overrides
```bash
# Override deployment prefix from command line
python main.py --deployment-prefix MyDeployment

# Override base path
python main.py --base-path /custom/path

# Combined override
python main.py --deployment-prefix TestRun --base-path /tmp/test
```

This is useful for:
- Running test captures without modifying the config file
- Deploying on different vehicles/systems
- Separating data from different experiments

## Command Line Interface

### Configuration & Setup
| Option | Description | Example |
|--------|-------------|---------|
| `--config FILE` | Configuration file path | `--config my_config.yaml` |
| `--profile NAME` | Override active profile | `--profile high_speed` |
| `--list-cameras` | List available cameras and exit | `--list-cameras` |
| `--deployment-prefix PREFIX` | Override deployment prefix | `--deployment-prefix Triton48` |
| `--base-path PATH` | Override base output path | `--base-path /mnt/data` |

**Available Profiles:** `high_speed`, `balanced`, `max_quality`, `debug`, `external_trigger`, `custom`

### Logging and Debugging
| Option | Description | Example |
|--------|-------------|---------|
| `--verbose`, `-v` | Enable detailed debug logging | `--verbose` |
| `--log-level LEVEL` | Set base logging level | `--log-level DEBUG` |
| `--log-file FILE` | Log to file (always DEBUG level) | `--log-file driver.log` |
| `--quiet`, `-q` | Suppress console output except errors | `--quiet` |

**Log Levels:** `DEBUG`, `INFO`, `WARNING`, `ERROR`

### Image Saving
| Option | Description | Example |
|--------|-------------|---------|
| `--enable-image-saving` | Enable image saving on startup | `--enable-image-saving` |
| `--save-cameras SELECTION` | Cameras to save images from | `--save-cameras "all"` |
| `--save-directory DIR` | Base directory for saved images | `--save-directory ./my_images` |
| `--save-format FORMAT` | Image file format | `--save-format tiff` |

**Save Formats:** `png`, `tiff`, `jpg`, `jpeg`, `bmp`

### Video Streaming & Recording
| Option | Description | Example |
|--------|-------------|---------|
| `--enable-video-streaming` | Enable video recording on startup | `--enable-video-streaming` |
| `--video-format FORMAT` | Video encoding format | `--video-format h265` |
| `--video-bitrate BPS` | Video bitrate in bits per second | `--video-bitrate 100000000` |
| `--video-quality PRESET` | Video quality preset | `--video-quality high` |
| `--video-fps FPS` | Video frame rate | `--video-fps 30` |
| `--video-cameras SELECTION` | Cameras to record | `--video-cameras "all"` |
| `--enable-rtsp` | Enable RTSP streaming | `--enable-rtsp` |
| `--rtsp-port PORT` | RTSP server port | `--rtsp-port 8554` |

**Video Formats:** `h264`, `h265`, `vp8`, `vp9`
**Quality Presets:** `low`, `medium`, `high`, `ultra`

### LCM Publishing
| Option | Description | Example |
|--------|-------------|---------|
| `--enable-lcm` | Enable LCM publishing on startup | `--enable-lcm` |
| `--lcm-cameras SELECTION` | Cameras to publish over LCM | `--lcm-cameras "all"` |
| `--lcm-decimation N` | Publish every Nth frame | `--lcm-decimation 2` |
| `--lcm-raw` | Publish raw Bayer data | `--lcm-raw` |
| `--lcm-debayered` | Publish debayered RGB data | `--lcm-debayered` |

### Performance Tuning
| Option | Description | Example |
|--------|-------------|---------|
| `--high-speed` | Enable high-speed mode (reduced resolution) | `--high-speed` |
| `--display-workers N` | Number of display worker threads | `--display-workers 4` |
| `--save-workers N` | Number of save worker threads | `--save-workers 6` |
| `--max-display-queue N` | Maximum display queue size | `--max-display-queue 3` |
| `--max-save-queue N` | Maximum save queue size | `--max-save-queue 100` |

### Camera Selection
| Option | Description | Example |
|--------|-------------|---------|
| `--single-camera INDEX` | Use only one camera by index | `--single-camera 0` |
| `--camera-ids ID1,ID2,ID3` | Specific camera IDs to use | `--camera-ids "CAM001,CAM002"` |
| `--max-cameras N` | Maximum number of cameras | `--max-cameras 5` |

### External Trigger Control
| Option | Description | Example |
|--------|-------------|---------|
| `--trigger-mode` | Enable external trigger for all cameras | `--trigger-mode` |
| `--trigger-source SOURCE` | Trigger input source | `--trigger-source Line1` |
| `--exposure-mode MODE` | Exposure control mode | `--exposure-mode TriggerWidth` |
| `--trigger-activation EDGE` | Trigger activation edge | `--trigger-activation RisingEdge` |
| `--trigger-delay MICROSECONDS` | Trigger delay in µs | `--trigger-delay 50.0` |

**Trigger Sources:** `Line0`, `Line1`, `Line2`, `Line3`, `Software`
**Exposure Modes:** `TriggerWidth`, `Timed`
**Activation Edges:** `RisingEdge`, `FallingEdge`

### Capture Settings
| Option | Description | Example |
|--------|-------------|---------|
| `--resolution WIDTHxHEIGHT` | Camera resolution | `--resolution 2848x2848` |
| `--frame-rate FPS` | Frame rate (free-running mode) | `--frame-rate 30.0` |
| `--exposure-time MICROSECONDS` | Exposure time | `--exposure-time 15000` |
| `--gain DB` | Camera gain in dB | `--gain 6.0` |
| `--pixel-format FORMAT` | Pixel format | `--pixel-format auto_bayer` |

**Pixel Formats:** `auto_bayer`, `mono8`

### Archival
| Option | Description | Example |
|--------|-------------|---------|
| `--archive-now` | Force immediate archival | `--archive-now` |
| `--list-archives` | List available archives | `--list-archives` |
| `--disable-archival` | Disable automatic archival | `--disable-archival` |

## Configuration Profiles

### Available Profiles

#### `balanced` (Default)
- **Resolution:** 1424x1424
- **Frame Rate:** 30 FPS
- **Use Case:** General purpose, good balance of speed and quality
- **Threading:** 3 display workers, 4 save workers

#### `high_speed`
- **Resolution:** 1424x1424
- **Frame Rate:** 60 FPS
- **Use Case:** High-speed capture with reduced quality
- **Threading:** 4 display workers, 6 save workers

#### `max_quality`
- **Resolution:** 2848x2848
- **Frame Rate:** 15 FPS
- **Use Case:** Maximum resolution for detailed imaging
- **Threading:** 2 display workers, 3 save workers

#### `debug`
- **Resolution:** 712x712
- **Frame Rate:** 60 FPS
- **Use Case:** Testing and debugging with minimal overhead
- **Threading:** 2 display workers, 2 save workers

#### `external_trigger`
- **Resolution:** 1424x1424
- **Trigger Mode:** Enabled
- **Exposure Mode:** TriggerWidth
- **Use Case:** Synchronized multi-camera capture
- **Threading:** 3 display workers, 4 save workers

#### `custom`
- **Editable:** Modify values directly in config file
- **Use Case:** Custom configurations for specific requirements

### Switching Profiles
```bash
# Command line override
python main.py --profile high_speed

# Edit camera_config.yaml
active_profile: "high_speed"
```

## External Trigger Setup

### Hardware Requirements
- **Allied Vision CSI2 cameras** with trigger input capability
- **External trigger source** (function generator, microcontroller, etc.)
- **Proper wiring** to camera trigger inputs (typically Line0)

### Basic Trigger Configuration
```bash
# Enable trigger mode with default settings
python main.py --trigger-mode

# Custom trigger configuration
python main.py --trigger-mode \
    --trigger-source Line0 \
    --exposure-mode TriggerWidth \
    --trigger-activation RisingEdge
```

### Trigger Modes

#### TriggerWidth Mode (Recommended)
- **Exposure time** controlled by trigger pulse width
- **Best for:** Synchronized capture with precise timing
- **Setup:** Connect trigger signal to Line0

#### Timed Mode
- **Exposure time** set by software
- **Best for:** Fixed exposure with trigger start
- **Setup:** Connect trigger signal + set exposure time

### Multi-Camera Synchronization
```bash
# Synchronize 3 cameras with external trigger
python main.py --trigger-mode \
    --max-cameras 3 \
    --profile external_trigger \
    --verbose
```

## Video Streaming & Recording

### Basic Video Recording
```bash
# Enable video recording with default H.265 codec
python main.py --enable-video-streaming

# High bitrate recording
python main.py --enable-video-streaming --video-bitrate 100000000

# H.264 encoding
python main.py --enable-video-streaming --video-format h264
```

### Configuration (camera_config.yaml)
```yaml
video_streaming:
  enabled: true
  codec: "h265"
  hardware_preset: "fast"
  bitrate: 100000000  # 100 Mbps
  record_to_file: true
  segment_enabled: true
  segment_size_mb: 30000
  segment_duration_sec: 300
```

### RTSP Streaming
```bash
# Enable RTSP streaming
python main.py --enable-video-streaming --enable-rtsp --rtsp-port 8554
```

Access streams at: `rtsp://<device-ip>:8554/camera0`, `rtsp://<device-ip>:8554/camera1`, etc.

## LCM Publishing

### Basic LCM Publishing
```bash
# Enable LCM publishing
python main.py --enable-lcm

# With decimation (publish every 2nd frame)
python main.py --enable-lcm --lcm-decimation 2
```

### LCM Channel Naming
Channels are automatically named based on camera IDs:
- `MANTA_05D94F` (last 6 characters of camera ID)
- `MANTA_060719`
- `MANTA_06071A`

### Configuration (camera_config.yaml)
```yaml
lcm_publishing:
  enabled: true
  cameras: "all"
  publish_raw: false
  publish_debayered: true
  decimation: 1
  queue_size: 10
```

## Debugging and Logging

### Verbose Mode
```bash
# Enable detailed logging
python main.py --verbose

# Log to file with verbose output
python main.py --verbose --log-file debug.log
```

**Verbose logging includes:**
- Component initialization timing
- Thread information and function names
- Detailed error tracebacks
- Runtime performance statistics
- Configuration validation details

### Log File Analysis
```bash
# Generate comprehensive log file
python main.py --verbose --log-file "driver_$(date +%Y%m%d_%H%M%S).log"

# Analyze specific components
grep "CameraManager" driver.log
grep "PERFORMANCE" driver.log
grep "ERROR\|WARNING" driver.log
```

## Performance Tuning

### Threading Configuration
```bash
# High-performance setup
python main.py --display-workers 6 --save-workers 8

# Memory-constrained setup
python main.py --max-display-queue 1 --max-save-queue 10

# Balanced setup
python main.py --display-workers 3 --save-workers 4 --max-display-queue 2
```

### Queue Management
- **Display Queue:** Keep small (1-3) for low latency
- **Save Queue:** Larger (50-100) for burst capture handling
- **Queue Overflows:** Monitor with verbose logging

### Resolution vs. Performance
```bash
# Maximum performance (lower resolution)
python main.py --resolution 712x712 --high-speed

# Maximum quality (higher resolution)
python main.py --resolution 2848x2848 --profile max_quality

# Balanced performance
python main.py --resolution 1424x1424 --profile balanced
```

## Utility Tools

The `tools/` directory contains helpful utilities for debugging and validation:

### vmbpy_diagnose.py
Diagnostic script to identify VmbPy installation and camera connection issues.
```bash
python tools/vmbpy_diagnose.py
```
**Features:**
- Checks Python environment
- Verifies VmbPy installation
- Tests camera connectivity
- Reports system diagnostics

### lcm_image_viewer.py
Display images received over LCM channels in real-time.
```bash
python tools/lcm_image_viewer.py
```
**Features:**
- Subscribes to MANTA_* channels
- Displays images with OpenCV
- Shows frame statistics
- Useful for verifying LCM publisher output

### lcm_listener.py
Simple LCM message listener for debugging.
```bash
python tools/lcm_listener.py
```
**Features:**
- Listens to all MANTA_* channels
- Prints message size and channel info
- Useful for verifying LCM connectivity

### video_validator.py
Validate and repair video files created by the camera driver.
```bash
# Validate video files
python tools/video_validator.py /path/to/recordings

# Attempt to repair corrupt files
python tools/video_validator.py --repair /path/to/recordings

# Clean up empty/invalid files
python tools/video_validator.py --clean /path/to/recordings
```
**Features:**
- Validates video file integrity
- Attempts repair of corrupt files using ffmpeg
- Cleans up empty or invalid files
- Reports detailed statistics

### video_publisher.py
Republish camera streams to standardized LCM channels (MANTA_LEFT, MANTA_RIGHT, MANTA_CENTER).
```bash
python tools/video_publisher.py
```
**Features:**
- Remaps camera streams to semantic names
- Useful for integration with other systems
- Configurable channel mapping

## Troubleshooting

### Common Issues

#### No Cameras Found
```bash
# Check camera availability
python main.py --list-cameras

# Run diagnostics
python tools/vmbpy_diagnose.py

# Verify VmbPy installation
python -c "import vmbpy; print('VmbPy available')"

# Check system diagnostics
python main.py --verbose --log-level DEBUG
```

#### Performance Issues
```bash
# Identify bottlenecks
python main.py --verbose --profile debug

# Reduce queue sizes
python main.py --max-display-queue 1 --max-save-queue 10

# Check queue overflows
grep "overflow" debug.log
```

#### Trigger Problems
```bash
# Verify trigger configuration
python main.py --verbose --trigger-mode

# Monitor trigger events in log
grep "trigger\|TRIG" debug.log
```

#### Video Recording Issues
```bash
# Validate recorded videos
python tools/video_validator.py /path/to/recordings

# Check GStreamer pipeline
python main.py --verbose --enable-video-streaming 2>&1 | grep -i gstreamer
```

#### LCM Issues
```bash
# Check LCM connectivity
python tools/lcm_listener.py

# View LCM images
python tools/lcm_image_viewer.py

# Verify LCM publishing
python main.py --verbose --enable-lcm 2>&1 | grep -i lcm
```

### Error Recovery
```bash
# Safe mode (minimal configuration)
python main.py --profile debug --single-camera 0

# Reset configuration
mv camera_config.yaml camera_config.yaml.backup
python main.py  # Uses defaults

# Verbose error analysis
python main.py --verbose --log-file error_analysis.log
```

## Advanced Usage

### Custom Configuration Files
```bash
# Use custom config file
python main.py --config production_config.yaml

# Override specific settings
python main.py --config base_config.yaml --profile high_speed --trigger-mode
```

### Complete Deployment Example
```bash
# Full deployment with all features
python main.py \
    --profile balanced \
    --deployment-prefix Triton48 \
    --base-path /mnt/nvmeData/TritonCam \
    --enable-image-saving \
    --enable-lcm \
    --enable-video-streaming \
    --trigger-mode \
    --verbose \
    --log-file deployment.log
```

### Scientific Imaging
```bash
# High-resolution synchronized capture
python main.py --profile max_quality \
    --trigger-mode --trigger-source Line0 \
    --enable-image-saving --save-format tiff \
    --deployment-prefix Experiment001 \
    --verbose --log-file experiment.log
```

### Automated Monitoring
```bash
# Headless monitoring with all outputs
python main.py \
    --enable-image-saving \
    --enable-lcm \
    --enable-video-streaming \
    --log-level WARNING \
    --deployment-prefix Monitor
```

### Configuration Validation
```bash
# Validate configuration file
python -c "
from config_manager import ConfigurationManager
cm = ConfigurationManager('camera_config.yaml')
if cm.load_config():
    print('Configuration valid')
    print(f'Profile: {cm.get_active_profile()}')
    print(f'Deployment prefix: {cm.get_deployment_config()[\"prefix\"]}')
    print(f'Image directory: {cm.get_resolved_image_directory()}')
    print(f'Video directory: {cm.get_resolved_video_directory()}')
else:
    print('Configuration invalid')
"
```

---

## Support and Documentation

For additional support:
- Check log files generated with `--verbose --log-file debug.log`
- Use `--list-cameras` to verify camera availability
- Run `python tools/vmbpy_diagnose.py` for system diagnostics
- Review configuration files for syntax errors
- Test with `--profile debug` for minimal overhead

**Configuration Reference:** See `camera_config.yaml` for detailed configuration options and profile examples.
