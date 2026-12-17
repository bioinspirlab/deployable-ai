import os
import sys

_triton_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
_lcm_types_dir = os.path.join(_triton_dir, 'lcm_types')
if _lcm_types_dir not in sys.path:
    sys.path.insert(0, _lcm_types_dir)

import logging
from time import time

from lrauv.LCM.Publisher import LcmPublisher
from mwt import detection_status_t

logger = logging.getLogger(__name__)  # child of the 'backseat_app' logger main.py configures (inherits its handlers)


def _disk_size(path):
    """Total size (bytes) of all files under path; 0 if it doesn't exist."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


class PlatformMonitorsMixin:
    """Detection-health + env-safety + log-rate monitors (frame-counts parity)."""

    def init_platform_monitors(self, lcm_instance):
        self._platform_pub = LcmPublisher(lcm_instance)

        # detection health
        self.detection_frame_total = 0
        self.detection_counts_total = {}
        self.last_detection_time = time()
        self.detection_stall_faulted = False

        # env / case safety
        self.caseHumidity = None
        self.casePress = None
        self.ptvr_env_time = time()
        self.ptvr_env_failure = False

        # log-rate
        self.ptvr_logging = True
        if self.cfg.get('log_rate_monitoring'):
            self.ptvr_log_path = self.cfg['ptvr_log_path']
            self.ptvr_log_size = _disk_size(self.ptvr_log_path)
            self.ptvr_log_time = time()

        logger.info("Platform monitors initialized "
                    f"(detection_health=on, env={bool(self.cfg.get('env_monitoring'))}, "
                    f"log_rate={bool(self.cfg.get('log_rate_monitoring'))}).")

    # ------------------------------------------------------------------
    # Detection health (DETECTION_STATUS channel)
    # ------------------------------------------------------------------
    def detection_status_handler(self, channel, data):
        try:
            msg = detection_status_t.decode(data)
        except ValueError:
            return
        self.detection_frame_total += msg.frame_count
        for item in msg.class_counts:
            self.detection_counts_total[item.class_name] = (
                self.detection_counts_total.get(item.class_name, 0) + item.count
            )
        if msg.frame_count > 0:
            self.last_detection_time = time()
            self.detection_stall_faulted = False

    def detection_health_check(self):
        if self.cfg.get('detection_source', 'triton') == 'virtual':
            return

        # IMPORTANT syslog every N frames
        n_frames_threshold = self.cfg.get('detection_syslog_every_n_frames', 7200)
        if self.detection_frame_total >= n_frames_threshold:
            counts_str = ', '.join(
                f"{name}: {count}" for name, count in self.detection_counts_total.items() if count > 0
            ) or "none"
            self.publish_syslog(
                priority='IMPORTANT',
                msg=f"{self.hostname}: Processed {self.detection_frame_total} frames. "
                    f"Detections: {counts_str}")
            self.detection_frame_total = 0
            self.detection_counts_total = {}

        # FAULT syslog if no frames received within stall timeout
        stall_timeout = self.cfg.get('detection_stall_timeout', 600.0)
        if (time() - self.last_detection_time) > stall_timeout and not self.detection_stall_faulted:
            self.publish_syslog(
                priority='FAULT',
                msg=f"{self.hostname}: No frames processed in {int(stall_timeout)}s. "
                    f"Possible camera/driver failure.")
            self.detection_stall_faulted = True

    # ------------------------------------------------------------------
    # Env / case safety (case sensors published on the slate by the camera)
    # ------------------------------------------------------------------
    def handle_case_env(self, channel, data):
        msg = self.decode(data)
        if not msg:
            return
        try:
            self.caseHumidity = self.get_variable("_.planktivore_caseHumidity", msg)
            self.casePress = self.get_variable("_.planktivore_casePress", msg)
        except Exception:
            pass

    def env_data_check(self):
        if not self.cfg.get('env_monitoring') or self.caseHumidity is None:
            return self.ptvr_env_failure
        if (time() - self.ptvr_env_time) > self.cfg.get('ptvr_env_timeout', 300.0):
            self.ptvr_env_time = time()
            try:
                if self.caseHumidity.data[0] > self.cfg.get('ptvr_max_humidity', 60.0):
                    self.ptvr_env_failure = True   # might be a leak!
                logger.info(f"ptvr env data: {self.caseHumidity.data[0]} percent")
                if self.ptvr_env_failure:
                    self.publish_syslog(
                        priority='FAULT',
                        msg=f"{self.hostname}: ptvr env out of bounds: {self.caseHumidity.data[0]} percent")
            except Exception:
                logger.error("env_data_check failed", exc_info=True)
        return self.ptvr_env_failure

    # ------------------------------------------------------------------
    # Sensor log-rate (FAULT if the log stops growing)
    # ------------------------------------------------------------------
    def log_rate_check(self):
        if not self.cfg.get('log_rate_monitoring'):
            return
        if (time() - self.ptvr_log_time) > self.cfg.get('ptvr_log_timeout', 300.0):
            new_size = _disk_size(self.ptvr_log_path)
            log_rate = (new_size - self.ptvr_log_size) / (time() - self.ptvr_log_time)
            if log_rate > int(self.cfg.get('ptvr_min_log_rate', 10)):
                self.ptvr_logging = True
            else:
                if self.ptvr_logging:
                    self.publish_syslog(
                        priority='FAULT',
                        msg=f"{self.hostname}: sensor log did not grow within timeout "
                            f"(possible logging failure).")
                self.ptvr_logging = False
            self.ptvr_log_size = new_size
            self.ptvr_log_time = time()
