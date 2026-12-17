import os
import sys

_triton_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_lcm_types_dir = os.path.join(_triton_dir, 'lcm_types')
if _lcm_types_dir not in sys.path: sys.path.insert(0, _lcm_types_dir)

import json
import time
import logging
from lrauv.LCM.HandlerBase import LcmHandlerBase
from lrauv.LCM.Publisher import LcmPublisher
from lrauv.LCM.SyslogPublisher import SyslogPublisher

from mwt import class_count_t, per_class_count_t, detection_list_t

from backseat_app import dive_log

from backseat_app.sampling_strategies.adaptive_yoyo import AdaptiveYoyoStrategy

logger = logging.getLogger(__name__)

# State abbreviations for compact acoustic transmission
STATE_ABBREV = {
    'YOYO_DESCENDING': 'YD',
    'YOYO_ASCENDING': 'YA',
    'TRANSECT': 'TR',
    'HOCKEY_STOP': 'HS',
    'STOP_HOLD': 'SH',
    'LEG': 'LG',
    'CIRCLE': 'CI',
    'SPIRAL': 'SP',
    'N/A': 'NA',
}

# --- Mission-driven config --------------------
# The strategy id is HARDCODED in each mission file (one mission = one strategy);
# this table only exists because all four strategies share one backseat app.
STRATEGY_IDS = {
    0: 'adaptive_yoyo',
    1: 'circle_hotspot',
    2: 'hockey_stop',
    3: 'expanding_donut',
}

# Target species selectable from the frontseat (_.bs_target_species), triton_v4 names.
# A value is one class name or a tuple of names (a group). The mission .tl files
# repeat this table in their BsTargetSpecies docstring; keep them in sync.
SPECIES_IDS = {
    1:     ('Bathochordaeus inner filter', 'Bathochordaeus outer filter'),  # Batho filters
    2:     'Praya dubia',
    4:     ('Praya dubia', 'Prayiid'),    # prayiids: the whole family. Bit 2 is Praya dubia alone.
    8:     'Nanomia',
    16:    'Physonectae',
    32:    'Calycophoran',
    64:    'krill',
    128:   'Medusae',
    256:   ('Cydippid', 'Lobate cteno', 'Cestid', 'Beroid'),   # ctenophores
    512:   'Oikopleura',
    1024:  'Salp',
    2048:  'Chaetognatha',
    4096:  'Pteropoda',
    8192:  'fish',
    16384: 'shrimp',
}

COMMON_FRONTSEAT_PARAMS = {'target_species'}

BS_PARAM_BOUNDS = {
    # depth band — published by the mission to both its envelope and the backseat
    'min_depth_limit':               (0.0, 1000.0),
    'max_depth_limit':               (0.0, 1000.0),
    # detection sensitivity (per-strategy name)
    'min_peak_threshold':            (0.0, 10000.0),  # adaptive_yoyo
    'peak_fraction':                 (0.0, 1.0),      # adaptive_yoyo 
    'signal_threshold':              (0.0, 10000.0),  # circle_hotspot / expanding_donut
    'detection_threshold':           (0.0, 10000.0),  # hockey_stop
    # hysteresis (circle / donut)
    'thresh_high_signal_counts':     (1.0, 100.0), 
    'thresh_low_signal_counts':      (1.0, 100.0),
    # signal smoothing (all)
    'median_window_samples':         (1.0, 1000.0),
    'ma_window_seconds':             (0.0, 600.0),
    # spiral shaping (donut / hockey)
    'rudder_start':                  (0.0, 90.0),
    'rudder_end':                    (0.0, 90.0),
    'spiral_growth_minutes':         (0.0, 600.0),
    # forced exit from the adaptive pattern back to transit (0 = off)
    'max_circle_minutes':            (0.0, 600.0),
    'max_spiral_minutes':            (0.0, 600.0),
    # hockey_stop leg control
    'detection_max_gap_sec':         (0.0, 600.0),
    'leg_timeout_no_detection_sec':  (0.0, 3600.0),
    'max_leg_minutes':               (0.0, 600.0),
    'leg_rudder_angle':              (0.0, 90.0),
    # hotspot depth = mean peak depth of this many profiles (circle / donut);
    # 0 = use thresh_high_signal_counts
    'num_profiles_avg_peak_depth':   (0.0, 20.0),
    # species selection bitmask (see SPECIES_IDS); 0 = keep the YAML list
    'target_species':                (0.0, 2 ** 16),
}


def decode_species_mask(mask, species_ids=None):
    """Bitmask -> list of class names, in SPECIES_IDS order.

    A group bit expands to all its names. A name occurs only once, so mask 6
    (Praya dubia + prayiids) gives the same list as mask 4.

    Returns None when the mask is 0/unset (meaning "keep the configured list")
    and logs any bits that do not map to a known species instead of failing: a
    typo in the mission must not silently blank out the target list.
    """
    ids = SPECIES_IDS if species_ids is None else species_ids
    try:
        bits = int(round(float(mask)))
    except (TypeError, ValueError):
        return None
    if bits <= 0:
        return None
    names = []
    for bit, value in sorted(ids.items()):
        if bits & bit:
            names += [n for n in ((value,) if isinstance(value, str) else value)
                      if n not in names]
    unknown = bits & ~sum(ids)
    if unknown:
        logger.warning("mission config: target_species mask %s has unknown bits %s; ignored",
                       bits, unknown)
    return names or None


def accumulate_counts(accum, new_counts):
    """Add per-class counts from one PER_CLASS_COUNT frame into `accum` in place.

    PER_CLASS_COUNT is per-frame and sparse (mostly 0/1). Accumulating every
    frame between strategy ticks turns it into an interval count (detections
    since the last tick) — the depth reporting rate is the accumulation window,
    matching the old save_counts.py behaviour without a separate parameter.
    """
    for name, c in new_counts.items():
        accum[name] = accum.get(name, 0) + c
    return accum


def take_and_clear(accum):
    """Return a snapshot of `accum` and clear it, so each detection is consumed
    by the strategy exactly once per tick."""
    snapshot = dict(accum)
    accum.clear()
    return snapshot


def state_syslog_due(last_state, state, now, last_syslog_time, interval_s):
    """Decide whether a strategy-state syslog is due.

    Returns 'transition' when the state changed (including the first cycle, when
    last_state is None), 'heartbeat' when the state is unchanged but interval_s
    has elapsed since the last state syslog, else None. interval_s None or <= 0
    disables the heartbeat (transitions still fire) — a negative interval must
    NOT flood the hot per-tick path.
    """
    if state != last_state:
        return 'transition'
    if interval_s is not None and interval_s > 0 and (now - last_syslog_time) >= interval_s:
        return 'heartbeat'
    return None


class BackseatProcessor(LcmHandlerBase):
    # Per-dive CSV (backseat_app/dive_log.py). Class defaults keep a processor
    # built without __init__ (tests) working; _init_dive_log sets them.
    _dive = None
    _dive_last_state = None
    _extra_var_cols = {}     # LRAUV slate name -> CSV column (dive_log.extra_vars)
    _extra_values = {}       # CSV column -> latest slate value
    _extra_units = {}        # CSV column -> unit string of that value (None = no .unit)
    _extra_units_logged = {}   # CSV column -> unit in the last 'unit' event row
    _extra_units_warned = frozenset()   # (column, unit) pairs with a warning sent
    _mission_targets = None   # classes from _.bs_target_species, repeated to the detector
    _mission_cfg_waiting = False   # valid bs_strategy seen, not latched yet

    def __init__(self, lcm_instance, cfg, request_slate_cb=None):
        super().__init__()
        self.cfg = cfg
        self.publisher = LcmPublisher(lcm_instance)
        self._lc = lcm_instance
        # request the active strategy's knobs once bs_strategy is read.
        self._request_slate_cb = request_slate_cb
        self._knobs_requested = False

        # Channel to publish guidance to the frontseat
        self.command_channel = self.cfg['lcm_data_pub_channel']
        self.target_classes_channel = self.cfg.get('lcm_target_classes_channel', 'TARGET_CLASSES')

        # Vehicle state from frontseat (updated via handle_slate_msg)
        self.current_depth = 0.0
        self.lat = 0.0
        self.lon = 0.0
        self._last_depth_msg_time = None

        # Per-class detection counts ACCUMULATED across PER_CLASS_COUNT frames
        # (which are per-frame and sparse). handle_vehicle_state drains this each
        # tick, so the strategy sees detections-since-last-tick — the depth rate is
        # the accumulation window (matches save_counts.py; no extra parameter).
        self._accum_counts = {}

        self.last_publish_time = 0.0
        self.publish_rate_hz = self.cfg.get('publish_rate_hz', 1.0)

        tick_hz = self.cfg.get('strategy_tick_hz', self.publish_rate_hz) or 0.0
        self.strategy_tick_min_interval = (1.0 / tick_hz) if tick_hz > 0 else 0.0
        self._last_strategy_tick_time = 0.0

        # Telemetry file setup
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        self.telemetry_dir = self.cfg.get('telemetry_dir', os.path.join(project_root, 'transmission_data'))
        os.makedirs(self.telemetry_dir, exist_ok=True)
        self.telemetry_file = os.path.join(self.telemetry_dir, "acoustic_detections.txt")

        if not os.path.exists(self.telemetry_file):
            with open(self.telemetry_file, 'w') as f:
                f.write("# timestamp,lat,lon,depth,species_counts,state,yoyo_min,yoyo_max\n")

        # Instantiate the active strategy
        self.strategy_name = self.cfg.get('active_strategy', 'adaptive_yoyo')
        self.strategy = self._build_strategy(self.strategy_name)
        self._mission_cfg_latched = False
        self._pending_mission_cfg = {}      # bs_* accumulated across slate messages
        self._mission_cfg_first_seen = None
        self._mission_cfg_required_at = None   # time the REQUIRED set became complete

        logger.info(f"BackseatProcessor initialized. Strategy: {self.strategy_name}")

        # Strategy state -> syslog (IMPORTANT, relayed to shore). Every state
        # transition is sent; a heartbeat is sent at most every
        # state_syslog_interval_s so shore knows the vehicle is progressing even
        # when nothing changes. 0/null disables the heartbeat (transitions still
        # fire). The AUV surfaces ~hourly, so keep the interval coarse.
        self.syslog = SyslogPublisher(lcm_instance)
        self.state_syslog_interval_s = self.cfg.get('state_syslog_interval_s', 600.0) or 0.0
        self._last_state = None
        self._last_state_syslog_time = 0.0
        # Target detections summed since the last state syslog. One tick's count
        # is almost always 0 for sparse targets, even when detections caused the flip.
        self._targets_since_syslog = 0

        # Per-dive CSV: one file per backseat start. Absent dive_log block = off.
        self._init_dive_log()

    # ------------------------------------------------------------------
    # Strategy construction + mission-driven config
    # ------------------------------------------------------------------
    @staticmethod
    def _strategy_class(name):
        """Resolve a strategy name to its class."""
        if name == 'hockey_stop':
            from backseat_app.sampling_strategies.hockey_stop import HockeyStopStrategy
            return HockeyStopStrategy
        elif name == 'circle_hotspot':
            from backseat_app.sampling_strategies.circle_hotspot import CircleHotspotStrategy
            return CircleHotspotStrategy
        elif name == 'expanding_donut':
            from backseat_app.sampling_strategies.expanding_donut import ExpandingDonutStrategy
            return ExpandingDonutStrategy
        return AdaptiveYoyoStrategy

    def _build_strategy(self, name):
        """Instantiate a strategy by name from the current cfg."""
        return self._strategy_class(name)(self.cfg)

    MISSION_CFG_SETTLE_SEC = 10.0
    # After the REQUIRED knobs, wait this long for OPTIONAL ones. The frontseat
    # sends all _.bs_* in one burst every PublishPeriod (2 s), optional ones last.
    MISSION_CFG_OPTIONAL_GRACE_SEC = 3.0

    def apply_mission_config(self, values):
        """accumulate mission-driven config across slate messages and latch once.
        handle_slate_msg also calls this with {} on every slate message while
        waiting, so the grace and settle timeouts expire without new bs_* values."""
        if self._mission_cfg_latched:
            return
        # bs_strategy is the config generation. A bad id never replaces the last valid one.
        if 'bs_strategy' in values:
            values = dict(values)
            new_name = self._resolve_strategy_id(values['bs_strategy'])
            old_id = self._pending_mission_cfg.get('bs_strategy')
            if new_name is None:
                values.pop('bs_strategy')
            elif old_id is not None and new_name != self._resolve_strategy_id(old_id):
                # New strategy: drop the old knobs, its grace timer and its knob request.
                # _mission_cfg_first_seen stays, so the settle cap spans the change.
                logger.info("mission config: strategy id %s -> %s; collecting again",
                            old_id, values['bs_strategy'])
                self._pending_mission_cfg = {}
                self._mission_cfg_required_at = None
                self._knobs_requested = False
        # accumulate everything we've seen so far
        self._pending_mission_cfg.update(values)
        pending = self._pending_mission_cfg
        if 'bs_strategy' not in pending:
            return

        name = self._resolve_strategy_id(pending['bs_strategy'])

        now = time.time()
        if self._mission_cfg_first_seen is None:
            self._mission_cfg_first_seen = now
        self._mission_cfg_waiting = True

        cls = self._strategy_class(name)
        # REQUIRED knobs gate the latch; OPTIONAL ones get MISSION_CFG_OPTIONAL_GRACE_SEC more
        required = getattr(cls, 'FRONTSEAT_PARAMS', set())
        optional = set(getattr(cls, 'FRONTSEAT_OPTIONAL_PARAMS', set())) | COMMON_FRONTSEAT_PARAMS
        allowed = set(required) | optional
        aliases = getattr(cls, 'FRONTSEAT_ALIASES', {})
        enums = getattr(cls, 'FRONTSEAT_ENUMS', {})

        if not self._knobs_requested and self._request_slate_cb is not None:
            names = ['_.bs_' + k for k in sorted(allowed)]
            self._request_slate_cb(names)
            self._knobs_requested = True
            logger.info("mission config: requested %d knobs for strategy '%s' "
                        "(%d required, %d optional)",
                        len(allowed), name, len(required), len(optional))

        # Wait until every REQUIRED knob has arrived, then up to the grace for OPTIONAL ones
        expected = {'bs_' + k for k in required}
        have_all = expected.issubset(pending)
        timed_out = (now - self._mission_cfg_first_seen) >= self.MISSION_CFG_SETTLE_SEC
        if have_all:
            if self._mission_cfg_required_at is None:
                self._mission_cfg_required_at = now
            missing_opt = {'bs_' + k for k in optional} - set(pending)
            grace_over = (now - self._mission_cfg_required_at) >= self.MISSION_CFG_OPTIONAL_GRACE_SEC
            if missing_opt and not (grace_over or timed_out):
                return  # keep collecting
            if missing_opt:
                logger.info("mission config: optional knobs missing after %.1fs; defaults used: %s",
                            now - self._mission_cfg_required_at, ','.join(sorted(missing_opt)))
        elif not timed_out:
            return  # keep collecting
        else:
            logger.warning("mission config: settle timeout after %.1fs; missing %s",
                           self.MISSION_CFG_SETTLE_SEC,
                           ','.join(sorted(expected - set(pending))) or 'nothing')

        block = self.cfg.setdefault(name, {})
        for vname, raw in pending.items():
            if vname == 'bs_strategy' or not vname.startswith('bs_'):
                continue
            key = vname[len('bs_'):]
            if key not in allowed:
                logger.warning("mission config: %s not settable for strategy '%s'; ignored",
                               vname, name)
                continue
            # Not strategy-specific -> lands on the top-level cfg.
            if key in COMMON_FRONTSEAT_PARAMS:
                self._apply_common_param(key, raw)
                continue
            # enum knob: int id -> name string (validated against the strategy's map).
            if key in enums:
                try:
                    eid = int(round(float(raw)))
                except (TypeError, ValueError):
                    continue
                ename = enums[key].get(eid)
                if ename is None:
                    logger.warning("mission config: %s unknown enum id %s; ignored", vname, raw)
                    continue
                block[key] = ename
                logger.info("mission config: %s.%s <- %s (id %s)", name, key, ename, eid)
                continue
            val = self._validate_param(key, raw)
            if val is None:
                continue
            # one knob may expand into several cfg keys 
            for target in aliases.get(key, (key,)):
                block[target] = val
            logger.info("mission config: %s.%s <- %s", name, key, val)

        # Commit: build the strategy once from the merged cfg
        self.strategy_name = name
        self.cfg['active_strategy'] = name
        self.strategy = self._build_strategy(name)
        self._mission_cfg_latched = True
        self._mission_cfg_waiting = False
        logger.info("mission config LATCHED: strategy=%s", name)
        # The all-knobs, optional-grace and settle-timeout paths all land here.
        self._dive_call(self._dive_header, int(round(float(pending['bs_strategy']))))

    def _apply_common_param(self, key, raw):
        """Apply a knob that is shared by every strategy (top-level cfg)."""
        if key == 'target_species':
            names = decode_species_mask(raw)
            if names is None:
                return  # 0/unparseable -> keep the YAML target_priorities
            self.cfg['target_priorities'] = names
            self._mission_targets = names
            logger.info("mission config: target_priorities <- %s (mask %s)",
                        ', '.join(names), raw)
            # Shore sees the decoded names. A v3 mask number now gives other targets.
            self.syslog.publish_syslog(priority='IMPORTANT', msg="mission targets: %s (mask %s)"
                                       % (', '.join(names), int(round(float(raw)))))

    def _publish_mission_targets(self):
        """Send the mission's target classes to the detector for _.planktivore_LM_AvgRois."""
        msg = per_class_count_t()
        msg.timestamp = int(time.time() * 1e6)
        msg.class_counts = []
        for name in self._mission_targets:
            cc = class_count_t()
            cc.class_name = name
            cc.count = 1
            msg.class_counts.append(cc)
        msg.num_classes = len(msg.class_counts)
        self._lc.publish(self.target_classes_channel, msg.encode())

    def _resolve_strategy_id(self, raw_id):
        """Numeric strategy id -> name, or None if unknown/unparseable."""
        try:
            sid = int(round(float(raw_id)))
        except (TypeError, ValueError):
            return None
        name = STRATEGY_IDS.get(sid)
        if name is None:
            logger.warning("mission config: unknown strategy id %s; keeping '%s'",
                           raw_id, self.strategy_name)
        return name

    def _validate_param(self, key, raw):
        """Range-check a numeric knob against BS_PARAM_BOUNDS"""
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        bounds = BS_PARAM_BOUNDS.get(key)
        if bounds is None:
            return val  # enum / strategy-validated
        lo, hi = bounds
        if not (lo <= val <= hi):
            logger.warning("mission config: %s=%s outside [%s, %s]; ignored", key, val, lo, hi)
            return None
        return val

    def _maybe_syslog_state(self, state, depth, cmds):
        """Emit an IMPORTANT state syslog on a transition or at the heartbeat cadence."""
        now = time.time()
        due = state_syslog_due(self._last_state, state, now,
                               self._last_state_syslog_time,
                               self.state_syslog_interval_s)
        if not due:
            return
        # Smoothed signal + tracked peak (pre-reset on a flip tick) when the strategy
        # reports them, and the target detections summed since the last syslog.
        fields = [f"depth {depth:.1f}m"]
        if cmds.get('smoothed_signal') is not None:
            fields.append(f"smoothed {cmds['smoothed_signal']:.3f}")
        if cmds.get('peak') is not None:
            fields.append(f"peak {cmds['peak']:.3f}")
        fields.append(f"{self._targets_since_syslog:.0f} targets since last msg")
        detail = ", ".join(fields)
        if due == 'transition':
            msg = (f"{self.strategy_name}: {self._last_state or 'INIT'} -> {state} "
                   f"({detail})")
        else:  # heartbeat
            msg = f"{self.strategy_name}: state {state} ({detail})"
        self.syslog.publish_syslog(priority='IMPORTANT', msg=msg)
        self._last_state = state
        self._last_state_syslog_time = now
        self._targets_since_syslog = 0

    # ------------------------------------------------------------------
    # Frontseat state handler (subscribed to Universal / _ channels)
    # ------------------------------------------------------------------
    def handle_slate_msg(self, channel, data):
        """
        Decode an LCM slate message from the frontseat and extract vehicle state variables (depth, latitude, longitude).
        """
        msg = self.decode(data)
        if not msg:
            return

        variable_names = self.get_item_names(msg)
        saw_depth = False
        mission_cfg = {}

        for name in variable_names:
            if name == 'depth':
                self.current_depth = self.get_variable(name, msg).data[0]
                saw_depth = True
            elif name == 'latitude':
                self.lat = self.get_variable(name, msg).data[0]
            elif name == 'longitude':
                self.lon = self.get_variable(name, msg).data[0]
            elif name in self._extra_var_cols:
                # dive_log.extra_vars (e.g. rudder/elevator angle): CSV only.
                # Keep the unit too: _dive_tick converts by it.
                item = self.get_variable(name, msg)
                if item and len(item.data):
                    col = self._extra_var_cols[name]
                    self._extra_values[col] = item.data[0]
                    unit = getattr(item, 'unit', None)
                    self._extra_units[col] = unit if isinstance(unit, str) else None
            else:
                # Mission-driven config knobs arrive under the bare name (bs_*)
                bare = name[2:] if name.startswith('_.') else name
                if bare.startswith('bs_'):
                    item = self.get_variable(name, msg)
                    if item and len(item.data):
                        mission_cfg[bare] = item.data[0]

        # Apply mission config. While waiting, every slate message re-checks the
        # grace and settle timeouts (no new bs_* value is needed to latch).
        if mission_cfg or self._mission_cfg_waiting:
            self.apply_mission_config(mission_cfg)

        # The detection accumulator is destructive, so only drain it on real
        # depth ticks. Also dedupe duplicate deliveries of the same slate sample
        # (e.g. mirrored Universal/_ subscriptions) using the slate timestamp.
        if not saw_depth:
            return
        msg_time = self.get_timestamp_sec(msg)
        if self._last_depth_msg_time == msg_time:
            return
        self._last_depth_msg_time = msg_time

        # Rate-limit strategy ticks
        if self.strategy_tick_min_interval > 0.0:
            now = time.time()
            if now - self._last_strategy_tick_time < self.strategy_tick_min_interval:
                return
            self._last_strategy_tick_time = now

        # Process with the new depth, carrying the frontseat's own timestamp so
        # time-based strategy logic doesn't depend on the backseat's tick rate.
        self.handle_vehicle_state(self.current_depth, now=msg_time)

    # ------------------------------------------------------------------
    # Detection counts handler (subscribed to PER_CLASS_COUNT)
    # ------------------------------------------------------------------
    def handle_counts_msg(self, channel, data):
        """
        Decode a per_class_count_t message and cache the latest per-class counts.
        """
        try:
            msg = per_class_count_t.decode(data)
        except ValueError:
            return
        accumulate_counts(self._accum_counts,
                          {cc.class_name: cc.count for cc in msg.class_counts})

    # ------------------------------------------------------------------
    # Per-detection list handler (subscribed to DETECTION_LIST) -> dive CSV
    # ------------------------------------------------------------------
    def handle_detection_list(self, channel, data):
        """One dive-CSV 'det' row per target-class detection in a detection_list_t.
        The virtual sensor publishes no DETECTION_LIST, so in virtual mode the
        CSV has tick and event rows only."""
        if self._dive is None:
            return
        self._dive_call(self._dive_dets, data)

    # ------------------------------------------------------------------
    # Core processing loop
    # ------------------------------------------------------------------
    def handle_vehicle_state(self, current_depth, now=None):
        """
        Triggered when a new depth reading arrives. Runs the sensor → strategy → publish pipeline.
        """
        # 1. Detection counts accumulated since the last tick. PER_CLASS_COUNT is
        #    per-frame and sparse (mostly 0); draining the accumulator here makes
        #    the depth reporting interval the window, so the strategy sees a real
        #    interval count (matches save_counts.py) instead of a lone frame's 0.
        target_species = self.cfg.get('target_priorities', [])
        counts = take_and_clear(self._accum_counts)
        if target_species:
            raw_data = {sp: counts.get(sp, 0) for sp in target_species}
        else:
            raw_data = dict(counts)

        # Normalize to dict
        if isinstance(raw_data, (int, float)):
            total_count = raw_data
            raw_data_dict = {self.cfg.get('target_priorities', ['krill'])[0]: raw_data}
        else:
            total_count = sum(raw_data.values()) if raw_data else 0
            raw_data_dict = raw_data if raw_data else {}

        # Compact species count string (e.g., 'krill:42-sipho:1')
        counts_str = "-".join([f"{k}:{v}" for k, v in raw_data_dict.items()]) if raw_data_dict else "none:0"

        # 2. Run the strategy
        if getattr(self.strategy, 'ACCEPTS_NOW', False):
            cmds = self.strategy.update(current_depth, raw_data, now=now)
        else:
            cmds = self.strategy.update(current_depth, raw_data)

        speed_command = cmds.get('speed')
        state = cmds.get('state', 'N/A')
        # None: the strategy sends no _.GoDown (hockey_stop; its mission does not read it).
        if getattr(self.strategy, 'SENDS_GO_DOWN', True):
            go_down = 1 if cmds.get('pitch', 0.0) < 0 else 0
        else:
            go_down = None
        strat_cfg = self.cfg.get(self.strategy_name, {})
        # Depth-band ownership: the frontseat owns the absolute search/safety band.
        # A strategy only hands a narrowed sub-band while it's circling/spiraling
        # In transit those are None and the frontseat holds its own envelope.
        circ_min = cmds.get('circle_min_depth')
        circ_max = cmds.get('circle_max_depth')
        # Active band for the log/telemetry line only.
        band_min = circ_min if circ_min is not None else strat_cfg.get('min_depth_limit', 10.0)
        band_max = circ_max if circ_max is not None else strat_cfg.get('max_depth_limit', 60.0)

        logger.info(
            f"Depth: {current_depth:05.1f}m | Count: {total_count:03.0f} | "
            f"State: {state} | YoYo: [{band_min:.0f}-{band_max:.0f}]m"
        )

        # Relay state transitions (+ a coarse heartbeat) to shore via syslog.
        self._targets_since_syslog += total_count
        self._maybe_syslog_state(state, current_depth, cmds)

        # rate-limit publishing
        published = False
        wall_now = time.time()
        if wall_now - self.last_publish_time >= (1.0 / self.publish_rate_hz):
            self.last_publish_time = wall_now
            published = True

            # 3. Log to acoustic telemetry file
            state_abbrev = STATE_ABBREV.get(state, state[:2])
            with open(self.telemetry_file, 'a') as f:
                f.write(
                    f"{int(wall_now)},"
                    f"{self.lat:.6f},{self.lon:.6f},"
                    f"{current_depth:.1f},"
                    f"{counts_str},{state_abbrev},"
                    f"{band_min:.1f},{band_max:.1f}\n"
                )

            # 4. Publish commands to frontseat via LCM
            self.publisher.clear_msg()
            self.publisher.timestamp(int(wall_now * 1000))
            if go_down is not None:
                self.publisher.add_variable('_.GoDown', int(go_down), 'count')
            # Narrowed circle/spiral sub-band
            if circ_min is not None and circ_max is not None:
                self.publisher.add_variable('_.CircleMinDepth', float(circ_min), 'meter')
                self.publisher.add_variable('_.CircleMaxDepth', float(circ_max), 'meter')
            if speed_command is not None:
                self.publisher.add_variable('_.speed_command', speed_command, 'meter_per_second')
            if cmds.get('rudder_command') is not None:
                self.publisher.add_variable('_.RudderCommand', cmds['rudder_command'], 'degree')
            if cmds.get('in_transit') is not None:
                self.publisher.add_variable('_.InYoyoCircle', 0 if cmds['in_transit'] else 1, 'count')
            if cmds.get('in_leg') is not None:
                in_leg = int(cmds['in_leg'])
                self.publisher.add_variable('_.InLeg', in_leg, 'count')
                # Also sent while in_leg is 0: the strategy pre-sets the leg depth
                # so the frontseat's Leg does not start on a stale _.LegDepth.
                if cmds.get('leg_depth') is not None:
                    self.publisher.add_variable('_.LegDepth',
                                                float(cmds['leg_depth']), 'meter')

            self.publisher.publish(self.command_channel)
            # Repeated: the detector may still be loading its model when the latch happens.
            if self._mission_targets and self._lc is not None:
                self._publish_mission_targets()

        # Dive CSV tick row (+ trigger / state-change events), after the publish
        # decision so 'published' is exact. Queues text only; never raises.
        # `counts` (all classes) is the same snapshot the strategy's raw_data came from;
        # raw_data is a copy, so the strategy cannot change it.
        self._dive_call(self._dive_tick, current_depth, now, state, total_count, cmds,
                        go_down, speed_command, circ_min, circ_max, band_min, band_max,
                        published, counts)

        return cmds

    # ------------------------------------------------------------------
    # Per-dive CSV (backseat_app/dive_log.py). Every call goes through
    # _dive_call: the CSV must never break or delay the strategy/publish path.
    # ------------------------------------------------------------------
    def _init_dive_log(self):
        block = dive_log.enabled_block(self.cfg)
        if block is None:
            return
        try:
            self._extra_var_cols = dive_log.extra_var_columns(self.cfg)
            self._extra_values = {}
            self._extra_units = {}
            self._extra_units_logged = {}
            self._extra_units_warned = set()
            self._git_sha = dive_log.git_sha()
            directory, link = dive_log.resolve_paths(block)
            self._dive = dive_log.DiveCsvLog(directory, link=link)
        except Exception:
            logger.exception("dive log: setup failed; running without it")
            self._dive = None

    def _dive_call(self, fn, *args):
        """Run a dive-log step and swallow any error. Count only: no logging on
        this (LCM) thread; the dive log's writer thread reports the count."""
        d = self._dive
        if d is None:
            return
        try:
            fn(*args)
        except Exception as e:
            try:
                d.note_error(e)
            except Exception:
                pass

    def _dive_meta(self, strategy_id):
        det = self.cfg.get('detection') or {}
        return {
            'strategy': self.strategy_name,
            'strategy_id': '' if strategy_id is None else strategy_id,
            'latched': 'false' if strategy_id is None else 'true',
            # same list handle_vehicle_state filters on (after any target_species mask)
            'targets': '|'.join(self.cfg.get('target_priorities') or []),
            'conf_threshold': det.get('conf', ''),
            'model': det.get('weights', ''),
            'deployment': (self.cfg.get('deployment') or {}).get('prefix', ''),
            'git_sha': getattr(self, '_git_sha', 'unknown'),
            'config': self.cfg.get('_config_path', ''),
            'strategy_cfg': json.dumps(self.cfg.get(self.strategy_name, {}), sort_keys=True,
                                       separators=(',', ':'), default=str),
        }

    def _dive_vehicle(self, depth=None, state=None):
        return {'depth': self.current_depth if depth is None else depth,
                'lat': self.lat, 'lon': self.lon,
                'state': self._dive_last_state if state is None else state}

    def _dive_row(self, row_type, **fields):
        d = self._dive
        if d.header_overdue():   # no latch NO_LATCH_HEADER_S after start
            self._dive_header(None)
        d.row(row_type, **fields)

    def _dive_header(self, strategy_id):
        """Header (once) + mission event. strategy_id None = not latched.
        Held det rows are filtered here with the target list in force now
        (after any _.bs_target_species mask), like the tick filter."""
        d = self._dive
        if not d.header_written:
            d.write_header(self._dive_meta(strategy_id),
                           classes=self.cfg.get('target_priorities') or [])
        if strategy_id is None:
            text = 'mission: %s (not latched)' % self.strategy_name
        else:
            text = 'mission: %s (id %s)' % (self.strategy_name, strategy_id)
        # Effective filter now: a late latch (after the 60 s header) may change it.
        text += '; targets: %s; conf %s' % (
            '|'.join(self.cfg.get('target_priorities') or []) or 'all',
            (self.cfg.get('detection') or {}).get('conf', ''))
        self._dive_row('event', event=text, **self._dive_vehicle())

    def _dive_tick(self, depth, fs_t, state, total_count, cmds, go_down, speed,
                   circ_min, circ_max, band_min, band_max, published, counts=None):
        # Command columns = the values computed this tick (blank = the publish step
        # would not send that variable); published = 1 when they were sent.
        in_leg = cmds.get('in_leg')
        sub_band = circ_min is not None and circ_max is not None
        # in_leg 0: _.RudderCommand is only the pre-set for the next leg (the
        # vehicle goes straight), so it goes to rudder_preset, not rudder_cmd.
        rudder = cmds.get('rudder_command')
        preset = in_leg is not None and int(in_leg) == 0
        fields = {
            'fs_t': fs_t, 'target_count': total_count,
            # all classes since the previous tick (target_count: targets only)
            'counts': dive_log.format_counts(counts or {}),
            'smoothed_signal': cmds.get('smoothed_signal'), 'published': int(published),
            'go_down': None if go_down is None else int(go_down), 'speed_cmd': speed,
            'rudder_cmd': None if preset else rudder,
            'rudder_preset': rudder if preset else None,
            'in_leg': None if in_leg is None else int(in_leg),
            'leg_depth': None if in_leg is None else cmds.get('leg_depth'),
            'circle_min': circ_min if sub_band else None,
            'circle_max': circ_max if sub_band else None,
            'band_min': band_min, 'band_max': band_max,
        }
        for col in self._extra_var_cols.values():
            fields[col] = dive_log.extra_var_value(col, self._extra_values.get(col),
                                                   self._extra_units.get(col))
        vehicle = self._dive_vehicle(depth, state)
        prev, self._dive_last_state = self._dive_last_state, state
        fields.update(vehicle)
        self._dive_extra_units(vehicle)
        self._dive_row('tick', **fields)
        if cmds.get('event'):       # trigger / flip / exit reason from the strategy
            self._dive_row('event', event=cmds['event'], **vehicle)
        if prev is not None and prev != state:
            self._dive_row('event', event='%s -> %s' % (prev, state), **vehicle)

    def _dive_extra_units(self, vehicle):
        """Write a 'unit' event row before the tick when the unit of an extra_vars
        column is first seen or changes. For an unknown unit, send one warning per
        (column, unit) pair; the dive log's writer thread logs it. If the queue is
        full, the pair stays unmarked and the next tick tries again."""
        for name, col in sorted(self._extra_var_cols.items(), key=lambda nc: nc[1]):
            if col not in self._extra_values:
                continue                    # no value yet: nothing to describe
            unit = self._extra_units.get(col)
            if col not in self._extra_units_logged or self._extra_units_logged[col] != unit:
                self._extra_units_logged[col] = unit
                self._dive_row('event', event=dive_log.unit_event(col, unit), **vehicle)
            if dive_log.unit_kind(unit) is None and (col, unit) not in self._extra_units_warned:
                if self._dive.warn('%s unit %r is not rad or deg; %s gets the raw value'
                                   % (name, unit, col)):
                    self._extra_units_warned.add((col, unit))

    def _dive_dets(self, data):
        try:
            msg = detection_list_t.decode(data)
        except ValueError:
            return
        # Same effective target list as the tick filter in handle_vehicle_state.
        # Before the header (mission latch) rows are held unfiltered: the latch
        # may change the targets, and _dive_header filters them then.
        if self._dive.header_overdue():
            self._dive_header(None)
        targets = self.cfg.get('target_priorities') if self._dive.header_written else None
        vehicle = self._dive_vehicle()
        for i in range(msg.n):
            name = msg.class_name[i]
            if targets and name not in targets:
                continue
            self._dive_row('det', conf=msg.conf[i], frame_utime=msg.utime, det_seq=msg.seq,
                           x0=msg.x0[i], y0=msg.y0[i], x1=msg.x1[i], y1=msg.y1[i],
                           **dict(vehicle, **{'class': name}))

    def close_dive_log(self):
        """Write a pending header and close the dive CSV. Idempotent."""
        d = self._dive
        if d is None or d.closed:
            return
        if not d.header_written:
            self._dive_call(self._dive_header, None)
        self._dive_call(d.close)


# =====================================================================
# INDEPENDENT TESTER
# =====================================================================
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format='%(message)s')

    mock_cfg = {
        'lcm_bsd_command_channel': 'test_commands',
        'use_real_sensor': False,
        'yolo_weights': 'path/to/your/weights.pt',
        'active_strategy': 'adaptive_yoyo',
        'target_priorities': ['krill'],
        'publish_rate_hz': 1.0,
        'hockey_stop': {
            'min_depth_limit': 10.0, 'max_depth_limit': 60.0, 'pitch_angle': 15.0,
            'hockey_stop_duration_sec': 3.0, 'hockey_stop_speed': -1.0,
            'hockey_stop_rudder': 30.0, 'max_leg_minutes': 0.1,
            'leg_rudder_angle': 15.0, 'leg_speed': 1.0
        },
        'adaptive_yoyo': {
            'peak_fraction': 0.5, 'min_depth_limit': 10.0,
            'max_depth_limit': 60.0, 'pitch_angle': 15.0,
            'median_window_samples': 5, 'ma_window_seconds': 8.0,
            'sampling_rate_hz': 1.0
        }
    }

    import lcm
    fake_lcm = lcm.LCM("udpm://239.255.76.66:7667?ttl=1")

    processor = BackseatProcessor(fake_lcm, mock_cfg)

    print("Mock Processor Online. Simulating Dive...")
    print("-" * 65)

    current_depth = 10.0
    for tick in range(1, 41):
        cmds = processor.handle_vehicle_state(current_depth)

        # Use pitch internally for depth simulation only
        pitch = cmds.get('pitch', 0.0)
        if pitch < 0:
            current_depth += 2.0
        elif pitch > 0:
            current_depth -= 2.0

        time.sleep(0.05)
