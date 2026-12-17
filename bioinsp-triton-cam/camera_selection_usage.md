# Camera Selection System Usage Guide

## Overview
The camera selection system allows you to control which cameras are displayed and which save images, both through configuration files and runtime controls.

## Configuration Options

### In YAML Config File
```yaml
display:
  cameras: "all"  # Display configuration

image_saving:
  cameras: "all"  # Saving configuration
```

### Camera Selection Formats
- `"all"` - All available cameras (default)
- `"none"` - No cameras
- `0` - Single camera by index (0-based)
- `[0, 1, 2]` - Multiple cameras by index
- `"Cam1_05D94F"` - Single camera by display name
- `["Cam1_05D94F", "Cam2_060719"]` - Multiple cameras by name

## Command Line Arguments

### Basic Usage
```bash
# Display all cameras, save none
python optimized_multicam.py --display-cameras all --save-cameras none

# Display only camera 0, save cameras 0 and 1
python optimized_multicam.py --display-cameras 0 --save-cameras "0,1"

# Single camera mode (display and save camera 1)
python optimized_multicam.py --single-camera 1

# Use camera names
python optimized_multicam.py --display-cameras "Cam1_05D94F,Cam2_060719"
```

### Profile Integration
```bash
# Use high_speed profile with only camera 0
python optimized_multicam.py --profile high_speed --single-camera 0

# Custom camera selection with balanced profile
python optimized_multicam.py --profile balanced --display-cameras "0,2" --save-cameras all
```

## Runtime Controls (Keyboard)

### During Operation
- **C**: Cycle through display camera combinations (all → 0 → 1 → 2 → none → all)
- **V**: Cycle through save camera combinations
- **1-3**: Toggle individual camera display (press '1' to toggle camera 0)
- **I**: Toggle image saving on/off
- **P**: Print performance stats (shows camera selection info)

### Control Flow Examples
1. Start with all cameras displayed
2. Press '1' → Display only camera 0
3. Press '2' → Display cameras 0 and 1
4. Press 'C' → Cycle to next combination
5. Press 'V' → Change save camera selection

## Integration with Profiles

### Profile-Specific Camera Selection
```yaml
profiles:
  focused_work:
    display:
      cameras: 0  # Only display camera 0
    image_saving:
      cameras: [0, 1]  # Save cameras 0 and 1
      
  monitoring_mode:
    display:
      cameras: "all"  # Display all
    image_saving:
      cameras: "none"  # Save none
```

## Use Cases

### 1. Object Tracking Setup
```bash
# Focus on specific camera for CV work
python optimized_multicam.py --single-camera 1 --profile high_speed
```

### 2. Monitoring Setup
```bash
# Display all, save none (low resource usage)
python optimized_multicam.py --display-cameras all --save-cameras none
```

### 3. Selective Recording
```bash
# Display all cameras but only save from cameras 0 and 2
python optimized_multicam.py --display-cameras all --save-cameras "0,2" --enable-image-saving
```

### 4. Performance Testing
```bash
# Test single camera at maximum performance
python optimized_multicam.py --profile high_speed --single-camera 0 --no-display
```

## Performance Impact

### Display Performance
- **All cameras**: Full processing load
- **Single camera**: ~70% reduction in display processing
- **No display**: Maximum capture performance

### Saving Performance
- **All cameras**: Full I/O load
- **Selective cameras**: Proportional reduction in I/O
- **No saving**: Eliminates I/O overhead

### Memory Usage
- Display queues only created for selected cameras
- Save queues only process selected camera data
- Memory usage scales with number of selected cameras

## Status Information

### On-Screen Display
- Top right shows: `Display: 2/3` (2 out of 3 cameras displayed)
- Below that: `Save: 1/3` (1 out of 3 cameras saving)

### Console Output
```
Display enabled for cameras: ['Cam1_05D94F', 'Cam3_06071A']
Save cameras set to: ['Cam1_05D94F']
```

### Performance Stats ('P' key)
Shows per-camera statistics only for active cameras

## Advanced Examples

### Complex Configuration
```yaml
# Different profiles for different scenarios
profiles:
  cv_work:
    display:
      cameras: "Cam2_060719"  # Only center camera
    image_saving:
      cameras: "all"  # Save all for analysis
      
  presentation:
    display:
      cameras: [0, 2]  # Left and right cameras
    image_saving:
      cameras: "none"  # No saving during presentation
```

### Dynamic Runtime Changes
```python
# In your code, you can change camera selection programmatically
driver.set_display_cameras([0, 1])  # Display cameras 0 and 1
driver.set_save_cameras("none")      # Stop saving
```

This system provides maximum flexibility for different use cases while maintaining the high-performance architecture of your multi-camera driver.