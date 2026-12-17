"""
Test to verify the timing fix works
"""

import time
import threading
import queue
import numpy as np
from unittest.mock import Mock, MagicMock, patch
import sys
from pathlib import Path

# Setup mocking (same as before)
mock_gst = MagicMock()

class MockFlowReturn:
    OK = "GST_FLOW_OK"
    ERROR = "GST_FLOW_ERROR"

mock_gst.FlowReturn = MockFlowReturn

class MockBuffer:
    def __init__(self, data):
        self.data = data
        self.pts = 0
        self.dts = 0
        self.duration = 0
    
    @classmethod
    def new_wrapped(cls, data):
        return cls(data)

mock_gst.Buffer = MockBuffer

class MockAppSrc:
    def __init__(self, camera_id):
        self.camera_id = camera_id
        self.push_count = 0
        
    def emit(self, signal_name, buffer):
        if signal_name == "push-buffer":
            self.push_count += 1
            return "GST_FLOW_OK"
        return "GST_FLOW_OK"

mock_gi = MagicMock()
mock_gi.repository.Gst = mock_gst
sys.modules['gi'] = mock_gi
sys.modules['gi.repository'] = mock_gi.repository

sys.path.insert(0, str(Path(__file__).parent.parent))

from gstreamer_video_streamer import GStreamerVideoStreamer

def create_timing_fixed_start_method():
    """Create the timing-fixed start_video_streaming method"""
    
    def fixed_start_video_streaming(self) -> bool:
        """TIMING FIXED: Start video streaming with is_streaming set BEFORE threads"""
        try:
            if self.is_streaming:
                self.logger.warning("Video streaming already active")
                return True
            
            if not self.video_config.get('enabled', False):
                self.logger.info("Video streaming disabled in configuration")
                return True
            
            self.logger.info("Starting GStreamer video streaming...")
            
            # Get cameras to stream
            cameras_to_stream = self._get_cameras_to_stream()
            
            if not cameras_to_stream:
                self.logger.warning("No cameras configured for video streaming")
                return True
            
            # 🔑 CRITICAL FIX: Set streaming flag BEFORE creating pipelines/threads!
            print("🔧 TIMING FIX: Setting is_streaming=True BEFORE pipeline creation")
            self.is_streaming = True
            self.stop_event.clear()
            
            # Create and start pipelines for each camera
            successful_pipelines = 0
            for camera_index in cameras_to_stream:
                if camera_index < len(self.camera_manager.get_all_cameras()):
                    cam_info = self.camera_manager.get_all_cameras()[camera_index]
                    
                    print(f"🔧 Creating pipeline for {cam_info.display_name} with is_streaming={self.is_streaming}")
                    if self._create_camera_pipeline(cam_info, camera_index):
                        successful_pipelines += 1
                    else:
                        self.logger.error(f"Failed to create pipeline for {cam_info.display_name}")
            
            if successful_pipelines == 0:
                self.logger.error("No pipelines created successfully")
                self.is_streaming = False  # Reset on failure
                return False
            
            # Attach RTSP server if enabled
            if self.rtsp_server:
                self.rtsp_server.attach(None)
                self.logger.info("RTSP server attached")
            
            self.stats['start_time'] = time.time()
            
            self.logger.info(f"Video streaming started: {successful_pipelines} cameras")
            
            # Log RTSP URLs
            if self.video_config['rtsp_enabled']:
                self._log_rtsp_urls()
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start video streaming: {e}")
            import traceback
            self.logger.debug(f"Start traceback:\n{traceback.format_exc()}")
            self.is_streaming = False  # Reset on exception
            return False
    
    return fixed_start_video_streaming

def timing_test_frame_feeder(self, camera_id: str):
    """Frame feeder that reports the streaming state when it starts"""
    print(f"🔍 TIMING TEST: Thread started for {camera_id}")
    print(f"🔍 TIMING TEST: is_streaming = {getattr(self, 'is_streaming', 'NOT_SET')}")
    
    if not getattr(self, 'is_streaming', False):
        print(f"❌ TIMING TEST: is_streaming is False - thread will exit")
        return
    
    print(f"✅ TIMING TEST: is_streaming is True - thread will continue")
    
    # Get required objects
    appsrc = self.appsrcs.get(camera_id)
    frame_queue = self.frame_queues.get(camera_id)
    stats = self.camera_stats.get(camera_id, {})
    
    if not appsrc or not frame_queue:
        print(f"❌ TIMING TEST: Missing objects for {camera_id}")
        return
    
    print(f"✅ TIMING TEST: All objects found for {camera_id}")
    
    # Test the main loop for a few iterations
    frame_count = 0
    for i in range(10):  # Test 10 iterations
        if not getattr(self, 'is_streaming', False):
            print(f"❌ TIMING TEST: is_streaming became False during loop")
            break
            
        try:
            frame_data = frame_queue.get(timeout=0.5)
            print(f"✅ TIMING TEST: Got frame {i+1} for {camera_id}")
            
            # Process frame
            from gi.repository import Gst
            buffer = Gst.Buffer.new_wrapped(frame_data.tobytes())
            ret = appsrc.emit("push-buffer", buffer)
            
            if ret == "GST_FLOW_OK":
                frame_count += 1
                stats['frames_processed'] = stats.get('frames_processed', 0) + 1
                if hasattr(self, 'stats'):
                    self.stats['total_frames_processed'] += 1
                print(f"✅ TIMING TEST: Processed frame {frame_count} for {camera_id}")
            
        except queue.Empty:
            print(f"⏳ TIMING TEST: No frame available in iteration {i+1}")
            # CRITICAL: Continue instead of breaking!
            continue
        except Exception as e:
            print(f"❌ TIMING TEST: Error in iteration {i+1}: {e}")
            break
    
    print(f"✅ TIMING TEST: Thread completed successfully for {camera_id} - processed {frame_count} frames")

def create_mock_camera(index):
    """Create a mock camera info object"""
    from unittest.mock import Mock
    cam_info = Mock()
    cam_info.camera_id = f"mock_cam_{index}"
    cam_info.display_name = f"MockCamera_{index}"
    cam_info.settings = Mock()
    cam_info.settings.width = 1920
    cam_info.settings.height = 1080
    cam_info.settings.frame_rate = 30.0
    return cam_info

def test_timing_fix():
    """Test that the timing fix resolves the issue"""
    print("🔧 TESTING TIMING FIX")
    print("This verifies that is_streaming=True before thread creation!")
    print("=" * 70)
    
    config_manager = Mock()
    config_manager.get_system_config.return_value = {'log_level': 'INFO'}
    config_manager.config = {
        'video_streaming': {
            'enabled': True,
            'codec': 'h264',
            'cameras': 'all'
        }
    }
    
    camera_manager = Mock()
    mock_cameras = [create_mock_camera(0)]
    camera_manager.get_all_cameras.return_value = mock_cameras
    camera_manager.get_camera_count.return_value = 1
    
    # Apply BOTH patches: timing fix AND frame feeder
    fixed_start_method = create_timing_fixed_start_method()
    
    with patch.object(GStreamerVideoStreamer, '_frame_feeder_loop', timing_test_frame_feeder), \
         patch.object(GStreamerVideoStreamer, 'start_video_streaming', fixed_start_method):
        
        streamer = GStreamerVideoStreamer(config_manager, camera_manager)
        
        # Mock pipeline creation that creates threads
        def mock_create_camera_pipeline(cam_info, camera_index):
            print(f"🔧 Pipeline creation for {cam_info.display_name}")
            print(f"🔧 is_streaming at pipeline creation: {streamer.is_streaming}")
            
            # Set up required objects
            streamer.appsrcs[cam_info.camera_id] = MockAppSrc(cam_info.camera_id)
            
            if cam_info.camera_id not in streamer.frame_queues:
                streamer.frame_queues[cam_info.camera_id] = queue.Queue(maxsize=5)
            
            if cam_info.camera_id not in streamer.camera_stats:
                streamer.camera_stats[cam_info.camera_id] = {'frames_processed': 0}
            
            # Create and start thread
            print(f"🚀 Creating thread with is_streaming={streamer.is_streaming}")
            feeder_thread = threading.Thread(
                target=streamer._frame_feeder_loop,
                args=(cam_info.camera_id,),
                daemon=True,
                name=f"Feeder_{cam_info.display_name}"
            )
            feeder_thread.start()
            streamer.pipeline_threads[cam_info.camera_id] = feeder_thread
            
            time.sleep(0.1)  # Let thread start
            return True
        
        streamer._create_camera_pipeline = mock_create_camera_pipeline
        
        try:
            print("🔧 Step 1: Initialize video system")
            if not streamer.initialize_video_system():
                print("❌ Failed to initialize")
                return False
            
            print("🔧 Step 2: Start video streaming (with timing fix)")
            if not streamer.start_video_streaming():
                print("❌ Failed to start streaming")
                return False
            
            print("🔧 Step 3: Check thread status")
            time.sleep(0.5)
            
            alive_count = 0
            for camera_id, thread in streamer.pipeline_threads.items():
                if thread and thread.is_alive():
                    alive_count += 1
                    print(f"✅ Thread {camera_id}: ALIVE")
                else:
                    print(f"❌ Thread {camera_id}: DEAD")
            
            if alive_count > 0:
                print("🔧 Step 4: Add test frames")
                cam_info = mock_cameras[0]
                for i in range(5):
                    test_frame = np.zeros((100, 100, 3), dtype=np.uint8)
                    test_frame[:, :, 0] = i * 50
                    
                    try:
                        streamer.frame_queues[cam_info.camera_id].put_nowait(test_frame)
                        print(f"✅ Added test frame {i+1}")
                    except queue.Full:
                        print(f"⚠️ Queue full for frame {i+1}")
                
                print("🔧 Step 5: Wait for processing")
                time.sleep(3)
                
                # Final check
                final_alive = sum(1 for thread in streamer.pipeline_threads.values() 
                                if thread and thread.is_alive())
                
                stats = streamer.get_video_statistics()
                processed = stats.get('total_frames_processed', 0)
                
                print(f"🏁 FINAL RESULTS:")
                print(f"   Threads alive: {final_alive}")
                print(f"   Frames processed: {processed}")
                
                return final_alive > 0 and processed > 0
            
            return False
            
        except Exception as e:
            print(f"❌ Error: {e}")
            import traceback
            traceback.print_exc()
            return False
        finally:
            print("🧹 Cleanup")
            streamer.stop_video_streaming()
            streamer.cleanup_video_system()

if __name__ == "__main__":
    print("🔧 TESTING THE TIMING FIX")
    success = test_timing_fix()
    print("\n" + "=" * 70)
    if success:
        print("🎉 TIMING FIX WORKS! The race condition is resolved!")
        print("\n🔑 Apply this fix to your code:")
        print("1. In start_video_streaming(), move 'self.is_streaming = True'")
        print("2. Set it BEFORE calling _create_camera_pipeline()")
        print("3. This ensures threads see is_streaming=True when they start")
    else:
        print("❌ Timing fix didn't work - there may be other issues")
    print("=" * 70)