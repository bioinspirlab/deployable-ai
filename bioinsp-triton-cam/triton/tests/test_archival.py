#!/usr/bin/env python3
"""
Test script to debug the image archiver configuration
"""

import yaml
import sys
from pathlib import Path

def test_archival_config(config_file="camera_config.yaml"):
    """Test if archival configuration is properly loaded"""
    
    print(f"Testing archival configuration from: {config_file}")
    print("-" * 60)
    
    # Load raw config
    try:
        with open(config_file, 'r') as f:
            config = yaml.safe_load(f)
        print("✓ Config file loaded successfully")
    except Exception as e:
        print(f"✗ Error loading config file: {e}")
        return
    
    # Check for archival section
    if 'archival' in config:
        print("✓ Archival section found in config")
        archival_config = config['archival']
        
        print("\nArchival configuration:")
        for key, value in archival_config.items():
            print(f"  {key}: {value}")
        
        # Check key settings
        if archival_config.get('enabled', False):
            print("\n✓ Archival is ENABLED")
        else:
            print("\n✗ Archival is DISABLED")
            
        # Check paths
        archive_dir = Path(archival_config.get('archive_directory', './archives'))
        print(f"\nArchive directory: {archive_dir}")
        print(f"  Exists: {archive_dir.exists()}")
        print(f"  Absolute path: {archive_dir.absolute()}")
        
        # Check source directory
        base_dir = Path("/mnt/nvmeData/TritonCam/debug_images2")
        print(f"\nSource directory: {base_dir}")
        print(f"  Exists: {base_dir.exists()}")
        
        if base_dir.exists():
            # List subdirectories
            subdirs = [d for d in base_dir.iterdir() if d.is_dir()]
            print(f"  Subdirectories: {[d.name for d in subdirs]}")
            
            # Count files
            for subdir in subdirs:
                file_count = len(list(subdir.glob('*')))
                print(f"    {subdir.name}: {file_count} files")
    else:
        print("✗ No archival section found in config")
        print("\nPlease add the archival section to your camera_config.yaml")
        
    # Check active profile
    active_profile = config.get('active_profile', 'unknown')
    print(f"\nActive profile: {active_profile}")
    
    # Check if profile has image saving enabled
    profiles = config.get('profiles', {})
    if active_profile in profiles:
        profile = profiles[active_profile]
        if 'image_saving' in profile:
            saving_enabled = profile['image_saving'].get('enabled', False)
            save_dir = profile['image_saving'].get('base_directory', 'not set')
            print(f"\nProfile '{active_profile}' image saving:")
            print(f"  Enabled: {saving_enabled}")
            print(f"  Directory: {save_dir}")

if __name__ == "__main__":
    config_file = sys.argv[1] if len(sys.argv) > 1 else "camera_config.yaml"
    test_archival_config(config_file)