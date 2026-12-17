try:
    import importlib.resources as ilr
    ilr.files
except AttributeError:
    import importlib_resources as ilr

import os
import logging
import lcm
import signal
import subprocess
import time

from lrauv.LCM.Listener import LcmListener
from lrauv.supervisor.Supervisor import Supervisor
from lrauv.supervisor import Logger

from backseat_app import dive_log
from backseat_app.processing import BackseatProcessor
from backseat_app.platform.monitors import PlatformMonitorsMixin

logger = None

# Sensor pipeline stop: SIGTERM to its process group (camera, detector and lcm-logger each
# shut down cleanly on SIGTERM), then SIGKILL whatever is left after this many seconds.
PTVR_STOP_TIMEOUT_S = 30.0


def _raise_keyboard_interrupt(signum, frame):
    # SIGTERM (systemctl stop) / SIGHUP (screen quit) take the same clean exit as Ctrl-C.
    raise KeyboardInterrupt(signal.Signals(signum).name)


class BackseatApp(Supervisor, LcmListener, PlatformMonitorsMixin):

    def __init__(self, lcm_instance, app_cfg):
        Supervisor.__init__(self, lcm_instance, app_cfg)
        LcmListener.__init__(self, lcm_instance)
        global logger
        logger, _ = Logger.configure_logger(name=app_cfg['app_name'])

        # Request vehicle state variables from the frontseat (+ dive_log.extra_vars, if any)
        self.request_slate(dive_log.slate_request_names(self.cfg))

        # Mission-driven config: request only the strategy selector here and the processor requests 
        # that strategy's own knobs once it knows which strategy is active. 
        self.request_slate(['_.bs_strategy'])

        # Smoothing + adaptive strategy
        self.processor = BackseatProcessor(lcm_instance, self.cfg,
                                           request_slate_cb=self.request_slate)

        # Platform health/safety monitors (detection-stall FAULT, env, log-rate)
        self.init_platform_monitors(lcm_instance)

        # Detection producer: 'triton' = camera + YOLO (ptvr pipeline),
        # 'virtual' = in-process simulated sensor (no camera hardware touched).
        self.detection_source = self.cfg.get('detection_source', 'triton')

        # Camera serial control (Triton strobe/trigger board) is skipped in
        # virtual mode so the strobe doesn't flash with the camera off.
        self.tc = None
        if self.cfg.get('camera_serial_control') and self.detection_source != 'virtual':
            from backseat_app.platform.triton_control import TritonControl
            self.tc = TritonControl(serial_port=self.cfg.get('triton_serial_port', '/dev/ttyTHS0'))
            self.tc.set_framerate(self.cfg.get('triton_framerate', 2))
            self.tc.set_flash_duration(self.cfg.get('triton_flash_duration', 500))
            self.tc.boost_enable()
            self.tc.trig_enable()
            logger.info("TritonControl: framerate/flash set, boost+trigger enabled.")

        # subscribe LCM handlers
        self.set_timeout(timeout_sec=1.0)
        handlers = {
            # Frontseat command channel (shutdown/quit signals)
            self.cfg['lcm_bsd_command_channel']: self.lrauv_command_handler,
            # Frontseat state channels
            'Universal': self.processor.handle_slate_msg,
            '_':         self.processor.handle_slate_msg,
            # Detection counts -> adaptive strategy
            self.cfg.get('lcm_per_class_count_channel', 'PER_CLASS_COUNT'): self.processor.handle_counts_msg,
            # Per-detection list -> dive CSV det rows (none in virtual mode: ticks/events only)
            self.cfg.get('lcm_detection_list_channel', 'DETECTION_LIST'): self.processor.handle_detection_list,
            # Detection status -> health monitoring
            self.cfg.get('detection_status_channel', 'DETECTION_STATUS'): self.detection_status_handler,
        }
        if self.cfg.get('env_monitoring'):
            handlers[self.cfg['lcm_data_pub_channel']] = self.handle_case_env
        self.subscribe(handlers)

        # Launch the detection producer
        self.virtual_sensor = None
        self.ptvr = None
        if self.detection_source == 'virtual':
            from backseat_app.virtual_sensor.virtual_sensor_node import VirtualSensorNode
            self.virtual_sensor = VirtualSensorNode(lcm_instance, self.cfg)
            logger.info("detection_source='virtual': sensor (ptvr) pipeline not launched.")
        else:
            # Sensor (ptvr) pipeline (camera + detector)
            cmd = (self.cfg.get('ptvr_app_cmd') or '').strip().rstrip('&').strip()
            if cmd:
                logger.info(f"Launching sensor (ptvr) pipeline: {cmd}")
                # Own process group, so stop_ptvr() can signal the whole pipeline (and a
                # Ctrl-C in the screen session reaches only the backseat, which then stops it).
                self.ptvr = subprocess.Popen("exec " + cmd, shell=True, start_new_session=True)


        logger.info("BackseatApp initialized.")

    def stop_ptvr(self, timeout_s=PTVR_STOP_TIMEOUT_S):
        """SIGTERM the sensor pipeline's process group and wait for it to exit."""
        if self.ptvr is None:
            return
        pgid = self.ptvr.pid   # session leader: its pid is the group id
        logger.info("Stopping sensor (ptvr) pipeline (process group %d).", pgid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self.ptvr.poll()   # reap run_sensors.sh so the group can empty
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                logger.info("Sensor pipeline stopped.")
                return
            time.sleep(0.2)
        logger.error("Sensor pipeline still running after %.0f s; killing it.", timeout_s)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.ptvr.wait()

    def spin(self):
        """
        Main loop. Handle subscriber callbacks + health checks until shutdown.
        """
        try:
            while self.run:
                try:
                    self.listen()
                    self.detection_health_check()   # IMPORTANT/FAULT on detector frames/stall
                    self.env_data_check()           # FAULT on case env (no-op unless env_monitoring)
                    self.log_rate_check()           # FAULT on log stall (no-op unless log_rate_monitoring)
                    if self.tc:
                        self.tc.readline()
                    self.strobe_heartbeat(heart_rate_sec=5.0)
                    self.request_data.request()
                except KeyboardInterrupt as e:
                    logger.error("KeyboardInterrupt%s: aborting.", " ({})".format(e) if str(e) else "")
                    break
        finally:
            # Finish the clean-up even if more signals arrive (e.g. Ctrl-C pressed twice).
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN)
            # disable camera strobe/trigger on the way out
            if self.tc:
                self.tc.trig_disable()
                self.tc.boost_disable()
                logger.info("TritonControl: trigger + boost disabled.")
            # After the hardware: waits at most 2 s for the CSV writer thread.
            self.processor.close_dive_log()
            self.stop_ptvr()
        # power down
        self.unsubscribe()
        self.shutdown()
        logger.info("Terminating.")
        exit(1)


def main():
    import argparse
    from lrauv.config.AppConfig import read_config

    default_cfg = ilr.files('backseat_app.config').joinpath('app_cfg.yaml')

    parser = argparse.ArgumentParser(description='Runs the LRAUV Triton backseat app.')
    parser.add_argument("-c", "--config", default=default_cfg,
                        type=str, help="set path to app config file")
    parser.add_argument("-s", "--strategy", default=None,
                        choices=['adaptive_yoyo', 'circle_hotspot', 'hockey_stop',
                                 'expanding_donut'],
                        help="override active_strategy from the config file")
    parser.add_argument("--source", default=None,
                        choices=['triton', 'virtual'],
                        help="override detection_source from the config file "
                             "('virtual' runs the simulated sensor in-process; "
                             "'triton' launches the camera/detector pipeline)")
    parser.add_argument("--vsensor-model", default=None,
                        choices=['encounter', 'smooth'],
                        help="virtual sensor detection model (only used when "
                             "detection_source='virtual'): 'encounter' = patchy/bursty "
                             "(default), 'smooth' = fuzzy copy of the depth layer")
    parser.add_argument("--no-ptvr", action="store_true",
                        help="do not launch the sensor (ptvr) pipeline; use when the camera/"
                             "detector are started separately (e.g. testing against the deployed "
                             "run_triton_cam.sh). Prevents a duplicate camera launch.")

    args = parser.parse_args()
    cfg = read_config(args.config)
    cfg['_config_path'] = os.path.abspath(str(args.config))   # dive CSV header
    if args.strategy is not None:
        cfg['active_strategy'] = args.strategy
    if args.source is not None:
        cfg['detection_source'] = args.source
    if args.vsensor_model is not None:
        cfg.setdefault('virtual_sensor', {})['model'] = args.vsensor_model
    if args.no_ptvr:
        cfg['ptvr_app_cmd'] = ''  # backseat won't launch the sensor pipeline

    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    signal.signal(signal.SIGHUP, _raise_keyboard_interrupt)

    lc = lcm.LCM(cfg['lcm_url'])
    backseat_app = BackseatApp(lc, cfg)
    backseat_app.spin()


if __name__ == "__main__":
    main()
