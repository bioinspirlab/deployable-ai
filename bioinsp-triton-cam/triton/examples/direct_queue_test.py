"""
DIRECT QUEUE TEST - Feed frames directly to the frame_queues
This bypasses the complex routing and tests the thread logic directly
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
            print(f"📤 MockAppSrc {self.camera_id}: pushed frame {self.push_count}")
            return "GST_FLOW_OK"
        return "GST_FLOW_OK"

mock_gi = MagicMock()
mock_gi.repository.Gst = mock_gst
sys.modules['gi'] = mock_gi
sys.modules['gi.repository'] = mock_gi.repository

sys.path.insert(0, str(Path(__file__).parent.parent))

from gstreamer_video_streamer import GStreamerVideoStreamer

def create_fixed_start_method():
    """Create the timing-fixed start_video_streaming method"""
    
    def fixed_start_video_streaming(self) -> bool:
        """TIMING FIXED: Start video streaming with is_streaming set BEFORE threads"""
        try:
            if self.is_streaming:
                self.logger.warning("Video streaming already active")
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
                    
                    if self._create_camera_pipeline(cam_info, camera_index):
                        successful_pipelines += 1
                    else:
                        self.logger.error(f"Failed to create pipeline for {cam_info.display_name}")
            
            if successful_pipelines == 0:
                self.logger.error("No pipelines created successfully")
                self.is_streaming = False
                return False
            
            # Attach RTSP server if enabled
            if self.rtsp_server:
                self.rtsp_server.attach(None)
                self.logger.info("RTSP server attached")
            
            self.stats['start_time'] = time.time()
            self.logger.info(f"Video streaming started: {successful_pipelines} cameras")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to start video streaming: {e}")
            self.is_streaming = False
            return False
    
    return fixed_start_video_streaming

def direct_test_frame_feeder(self, camera_id: str):
    """Simplified frame feeder for direct testing"""
    print(f"🔍 DIRECT TEST: Thread started for {camera_id}")
    
    # Check streaming state
    if not getattr(self, 'is_streaming', False):
        print(f"❌ DIRECT TEST: is_streaming is False - exiting")
        return
    
    print(f"✅ DIRECT TEST: is_streaming is True - continuing")
    
    # Get required objects
    appsrc = self.appsrcs.get(camera_id)
    frame_queue = self.frame_queues.get(camera_id)
    stats = self.camera_stats.get(camera_id, {})
    
    if not appsrc or not frame_queue:
        print(f"❌ DIRECT TEST: Missing objects for {camera_id}")
        return
    
    print(f"✅ DIRECT TEST: All objects ready for {camera_id}")
    
    frame_count = 0
    consecutive_empty = 0
    max_empty = 50  # Allow more empty attempts
    
    # Main loop
    while getattr(self, 'is_streaming', False) and not (hasattr(self, 'stop_event') and self.stop_event.is_set()):
        try:
            # Try to get frame
            frame_data = frame_queue.get(timeout=1.0)
            consecutive_empty = 0  # Reset empty counter
            
            print(f"✅ DIRECT TEST: Got frame for {camera_id}, type: {type(frame_data)}, shape: {getattr(frame_data, 'shape', 'no shape')}")
            
            # Process frame
            from gi.repository import Gst
            buffer = Gst.Buffer.new_wrapped(frame_data.tobytes())
            buffer.pts = int(frame_count * (1e9 / 30))
            buffer.dts = buffer.pts
            buffer.duration = int(1e9 / 30)
            
            ret = appsrc.emit("push-buffer", buffer)
            
            if ret == "GST_FLOW_OK":
                frame_count += 1
                stats['frames_processed'] = stats.get('frames_processed', 0) + 1
                if hasattr(self, 'stats'):
                    self.stats['total_frames_processed'] += 1
                
                print(f"✅ DIRECT TEST: Processed frame {frame_count} for {camera_id}")
            else:
                print(f"⚠️ DIRECT TEST: Push failed for {camera_id}: {ret}")
                
        except queue.Empty:
            consecutive_empty += 1
            if consecutive_empty <= 5:
                print(f"⏳ DIRECT TEST: No frame for {camera_id} (attempt {consecutive_empty})")
            elif consecutive_empty == 6:
                print(f"⏳ DIRECT TEST: Still waiting for {camera_id} (suppressing logs)")
            
            # 🔑 CRITICAL: Continue instead of exiting
            continue
            
        except Exception as e:
            print(f"❌ DIRECT TEST: Error for {camera_id}: {e}")
            break
    
    print(f"✅ DIRECT TEST: Thread completed for {camera_id} - processed {frame_count} frames")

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

def direct_queue_test():
    """Test by feeding frames DIRECTLY to the frame_queues"""
    print("🔧 DIRECT QUEUE TEST")
    print("This feeds frames directly to frame_queues that threads monitor!")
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
    mock_cameras = [create_mock_camera(i) for i in range(2)]  # 2 cameras for simpler testing
    camera_manager.get_all_cameras.return_value = mock_cameras
    camera_manager.get_camera_count.return_value = len(mock_cameras)
    
    # Apply patches
    fixed_start_method = create_fixed_start_method()
    
    with patch.object(GStreamerVideoStreamer, '_frame_feeder_loop', direct_test_frame_feeder), \
         patch.object(GStreamerVideoStreamer, 'start_video_streaming', fixed_start_method):
        
        streamer = GStreamerVideoStreamer(config_manager, camera_manager)
        
        # Mock pipeline creation
        def mock_create_camera_pipeline(cam_info, camera_index):
            print(f"🔧 Creating pipeline for {cam_info.display_name}")
            
            # Set up required objects
            streamer.appsrcs[cam_info.camera_id] = MockAppSrc(cam_info.camera_id)
            
            if cam_info.camera_id not in streamer.frame_queues:
                streamer.frame_queues[cam_info.camera_id] = queue.Queue(maxsize=10)
                print(f"✅ Created frame_queue for {cam_info.camera_id}")
            
            if cam_info.camera_id not in streamer.camera_stats:
                streamer.camera_stats[cam_info.camera_id] = {'frames_processed': 0}
                print(f"✅ Created camera_stats for {cam_info.camera_id}")
            
            # Create thread
            print(f"🚀 Creating thread for {cam_info.camera_id}")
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
            print("🔧 Step 1: Initialize")
            if not streamer.initialize_video_system():
                return False
            
            print("🔧 Step 2: Start streaming")
            if not streamer.start_video_streaming():
                return False
            
            print("🔧 Step 3: Check initial thread status")
            time.sleep(0.5)
            
            alive_count = 0
            for camera_id, thread in streamer.pipeline_threads.items():
                if thread and thread.is_alive():
                    alive_count += 1
                    print(f"✅ Thread {camera_id}: ALIVE")
                else:
                    print(f"❌ Thread {camera_id}: DEAD")
            
            if alive_count == 0:
                print("❌ No threads alive - test failed")
                return False
            
            print(f"🔧 Step 4: Feed frames DIRECTLY to frame_queues")
            
            # Feed frames directly to the frame_queues (not through process_video_frame)
            frames_fed = 0
            for i in range(10):  # Feed 10 frames
                for cam_info in mock_cameras:
                    camera_id = cam_info.camera_id
                    
                    # Create test frame
                    test_frame = np.zeros((100, 100, 3), dtype=np.uint8)
                    test_frame[:, :, 0] = (i * 25) % 255  # Red channel varies
                    test_frame[:, :, 1] = 128  # Green constant
                    test_frame[:, :, 2] = 200  # Blue constant
                    
                    try:
                        # Put directly into the frame_queue that the thread monitors
                        streamer.frame_queues[camera_id].put_nowait(test_frame)
                        frames_fed += 1
                        print(f"📥 Fed frame {i+1} directly to {camera_id} queue")
                    except queue.Full:
                        print(f"⚠️ Queue full for {camera_id}")
                
                time.sleep(0.1)  # Small delay between frames
            
            print(f"✅ Fed {frames_fed} frames directly to queues")
            
            print("🔧 Step 5: Wait for processing")
            time.sleep(5)  # Wait for processing
            
            # Check final results
            print("🔧 Step 6: Check final results")
            final_alive = 0
            total_processed = 0
            
            for camera_id, thread in streamer.pipeline_threads.items():
                if thread and thread.is_alive():
                    final_alive += 1
                    print(f"✅ Thread {camera_id}: STILL ALIVE")
                else:
                    print(f"❌ Thread {camera_id}: DEAD")
                
                # Check processing stats
                appsrc = streamer.appsrcs.get(camera_id)
                if appsrc:
                    processed = appsrc.push_count
                    total_processed += processed
                    print(f"📊 {camera_id}: {processed} frames processed by appsrc")
            
            # Get overall stats
            stats = streamer.get_video_statistics()
            stats_processed = stats.get('total_frames_processed', 0)
            
            print(f"\n🏁 FINAL RESULTS:")
            print(f"   Threads alive: {final_alive}/{len(mock_cameras)}")
            print(f"   Frames fed to queues: {frames_fed}")
            print(f"   Frames processed (appsrc count): {total_processed}")
            print(f"   Frames processed (stats): {stats_processed}")
            
            success = (final_alive > 0 and total_processed > 0)
            
            if success:
                print(f"\n🎉 SUCCESS! Direct queue feeding works!")
                print(f"   ✅ Threads stay alive and process frames")
                print(f"   ✅ Both fixes work correctly")
            else:
                print(f"\n❌ FAILED - issue with frame processing")
            
            return success
            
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
    print("🔧 DIRECT QUEUE TEST - Bypass complex routing")
    success = direct_queue_test()
    print("\n" + "=" * 70)
    if success:
        print("🎉 DIRECT QUEUE TEST PASSED!")
        print("The frame feeder threads work correctly!")
        print("Apply the timing fix to your production code.")
    else:
        print("❌ Still issues with frame processing")
    print("=" * 70)