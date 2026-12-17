#!/usr/bin/env python3
"""
Minimal RTSP Test Server - Verify Basic RTSP Functionality
"""

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstRtspServer', '1.0')
from gi.repository import Gst, GstRtspServer, GLib
import threading
import time
import signal
import sys

def create_test_rtsp_server():
    """Create minimal RTSP server with guaranteed working test pattern"""
    
    print("🧪 Creating minimal RTSP test server...")
    
    # Initialize GStreamer
    Gst.init(None)
    
    # Create RTSP server
    server = GstRtspServer.RTSPServer()
    server.set_service("8555")  # Use different port
    
    # Create media factory with SIMPLE working pattern
    factory = GstRtspServer.RTSPMediaFactory()
    
    # GUARANTEED working pipeline
    launch_string = (
        "( videotestsrc pattern=0 is-live=true "
        "! video/x-raw,width=640,height=480,framerate=30/1 "
        "! x264enc tune=zerolatency bitrate=2000 speed-preset=ultrafast "
        "! h264parse "
        "! rtph264pay name=pay0 pt=96 config-interval=1 )"
    )
    
    print(f"📡 Pipeline: {launch_string}")
    
    factory.set_launch(launch_string)
    factory.set_shared(True)
    factory.set_eos_shutdown(True)
    
    # Mount the factory
    mount_points = server.get_mount_points()
    mount_points.add_factory("/test", factory)
    
    # Start server
    server_id = server.attach(None)
    
    if server_id == 0:
        print("❌ Failed to attach RTSP server")
        return None, None
    
    print("✅ Minimal RTSP server created successfully")
    print("📺 Test URL: rtsp://localhost:8555/test")
    print("🧪 Test command: ffplay rtsp://localhost:8555/test")
    
    return server, factory

def main():
    """Main test function"""
    print("🔬 MINIMAL RTSP SERVER TEST")
    print("=" * 50)
    
    # Create server
    server, factory = create_test_rtsp_server()
    if not server:
        print("❌ Server creation failed")
        return 1
    
    # Setup signal handler
    def signal_handler(signum, frame):
        print("\n🛑 Stopping test server...")
        main_loop.quit()
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    # Create and run main loop
    main_loop = GLib.MainLoop()
    
    print("\n🎬 Server running on rtsp://localhost:8555/test")
    print("💡 Open another terminal and run:")
    print("   ffplay rtsp://localhost:8555/test")
    print("\n⚠️  Press Ctrl+C to stop")
    print("=" * 50)
    
    try:
        main_loop.run()
    except KeyboardInterrupt:
        pass
    
    print("✅ Test server stopped")
    return 0

if __name__ == "__main__":
    sys.exit(main())