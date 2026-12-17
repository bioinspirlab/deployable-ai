#!/usr/bin/env python

import os
import sys

_triton_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
_lcm_types_dir = os.path.join(_triton_dir, 'lcm_types')
if _lcm_types_dir not in sys.path:
    sys.path.insert(0, _lcm_types_dir)

import time
import logging

import lcm

from lrauv.LCM.HandlerBase import LcmHandlerBase
from mwt import per_class_count_t, class_count_t

from backseat_app.virtual_sensor.animal_distributions import EncounterSampler, get_virtual_counts

logger = logging.getLogger('VirtualSensor')


class VirtualSensorNode(LcmHandlerBase):
    """Publishes simulated per-class detection counts derived from depth."""

    def __init__(self, lcm_instance, cfg):
        super().__init__()
        self.lc = lcm_instance
        self.cfg = cfg

        self.output_channel = cfg.get('lcm_per_class_count_channel', 'PER_CLASS_COUNT')
        self.target_species = cfg.get('target_priorities', ['krill'])
        self.sample_rate_hz = cfg.get('virtual_sensor_rate_hz', cfg.get('publish_rate_hz', 1.0))

        self.current_depth = 0.0
        self.last_publish_time = time.time()  # avoid a huge dt on the first tick

        # Detection model, selectable via cfg['virtual_sensor']['model']:  'encounter' or 'smooth'              
        vs_cfg = (cfg.get('virtual_sensor') or {}) if hasattr(cfg, 'get') else {}
        self.model = str(vs_cfg.get('model', 'encounter')).lower()
        if self.model == 'smooth':
            self.sampler = None
        else:
            self.model = 'encounter'
            self.sampler = EncounterSampler(self.target_species, cfg)

        # frontseat slate channels carry depth
        self.lc.subscribe('Universal', self.handle_slate_msg)
        self.lc.subscribe('_', self.handle_slate_msg)
        logger.info(
            "VirtualSensorNode online (model=%s). Publishing %s on '%s' at %.1f Hz.",
            self.model, self.target_species, self.output_channel, self.sample_rate_hz,
        )

    # extract depth from the frontseat slate messages and publish simulated counts
    def handle_slate_msg(self, channel, data):
        msg = self.decode(data)
        if not msg:
            return

        for name in self.get_item_names(msg):
            if name == 'depth':
                self.current_depth = self.get_variable(name, msg).data[0]

        self._maybe_publish()

    def _sync_target_species(self):
        """Follow a mission-driven species change (_.bs_target_species)
        """
        current = self.cfg.get('target_priorities', ['krill'])
        if current == self.target_species:
            return
        logger.info("target species changed: %s -> %s", self.target_species, current)
        self.target_species = current
        if self.sampler is not None:
            self.sampler = EncounterSampler(self.target_species, self.cfg)

    # rate-limited publish of simulated counts at the configured rate
    def _maybe_publish(self):
        self._sync_target_species()
        now = time.time()
        dt = now - self.last_publish_time
        if dt < (1.0 / self.sample_rate_hz):
            return
        dt = min(dt, 5.0 / self.sample_rate_hz)
        self.last_publish_time = now

        # encounter: advance the bursty process by real elapsed time
        # smooth: sample the depth-frequency layer directly
        if self.sampler is not None:
            counts = self.sampler.sample(self.current_depth, dt)
        else:
            counts = get_virtual_counts(self.current_depth, self.target_species)

        msg = per_class_count_t()
        msg.timestamp = int(now * 1e6)
        msg.inference_hz = float(self.sample_rate_hz)
        msg.class_counts = []
        for class_name, count in counts.items():
            cc = class_count_t()
            cc.class_name = class_name
            cc.count = int(count)
            msg.class_counts.append(cc)
        msg.num_classes = len(msg.class_counts)

        self.lc.publish(self.output_channel, msg.encode())
        logger.debug("Depth %.1fm -> %s", self.current_depth, counts)


def main():
    import argparse
    try:
        import importlib.resources as ilr
        ilr.files
    except AttributeError:
        import importlib_resources as ilr
    from lrauv.config.AppConfig import read_config

    default_cfg = ilr.files('backseat_app.config').joinpath('app_cfg.yaml')

    parser = argparse.ArgumentParser(description='Runs the virtual detection sensor (simulation).')
    parser.add_argument("-c", "--config", default=default_cfg,
                        type=str, help="set path to app config file")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(message)s')
    cfg = read_config(args.config)

    lc = lcm.LCM(cfg['lcm_url'])
    node = VirtualSensorNode(lc, cfg)
    try:
        while True:
            lc.handle_timeout(1000)
    except KeyboardInterrupt:
        logger.info("Shutting down virtual sensor node.")


if __name__ == "__main__":
    main()
