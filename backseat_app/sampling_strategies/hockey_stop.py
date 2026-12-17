import logging
import time

from backseat_app.sampling_strategies.signal_filter import DetectionWindow, priority_count

logger = logging.getLogger(__name__)

# Post-detection leg pattern, as an int id for the frontseat
PATTERN_IDS = {0: 'straight', 1: 'circle', 2: 'spiral', 3: 'stop'}


class HockeyStopStrategy:
    """
    Transect->hockey-stop strategy for sparse target species (e.g., siphonophores).

    States: TRANSECT (search), HOCKEY_STOP, LEG, STOP_HOLD.
    During TRANSECT, the frontseat mission holds its fixed TransectDepth. The
    backseat does not command the vertical motion: TRANSECT pitch is 0, and
    hockey_stop sends no _.GoDown (SENDS_GO_DOWN = False). The depth does not
    change the state. TRANSECT sends transit_speed on every tick, because the
    frontseat keeps the last speed it received. A sustained detection
    (windowed count >= detection_threshold inside the trailing
    detection_max_gap_sec window) starts the hockey stop.

    Patterns 'straight' / 'circle' / 'spiral': HOCKEY_STOP (reverse thrust +
    hockey_stop_rudder for hockey_stop_duration_sec), then a LEG at the
    detection depth until detections dry up or the leg hits max_leg_minutes.

    Pattern 'stop': HOCKEY_STOP (reverse thrust, rudder 0) for stop_brake_sec,
    then STOP_HOLD (speed 0, rudder 0, depth hold at the detection depth) for
    stop_hold_sec, then back to TRANSECT. Detections are ignored for
    rearm_holdoff_sec after the resume. In 'stop', each tick carries the
    commands of the state it reports.
    In all patterns, detections are ignored for arm_delay_sec after the first
    update() and after each return to TRANSECT, so the frontseat gets InLeg 0
    and the pre-set LegDepth before InLeg goes to 1. Detections shallower than
    min_depth - trigger_depth_margin_m are ignored too (surface, comms).
    In all patterns, TRANSECT sends leg_depth = the current depth clamped to
    the band, and the rudder the stop starts with (0 for 'stop', else
    hockey_stop_rudder), so the frontseat's LegDepth and LegRudder are correct
    before the leg starts. The LEG and STOP_HOLD pitch (depth hold) is for the
    sim kinematics only; the frontseat holds _.LegDepth itself.
    """

    # processing.py: do not publish _.GoDown (missions/tritoncam_hockey_stop.tl does not read it).
    SENDS_GO_DOWN = False

    FRONTSEAT_PARAMS = {
        'detection_threshold',           # counts inside the window to trigger a hockey-stop
        'detection_max_gap_sec',         # length of the trailing detection window
        'post_detection_pattern',        # 0=straight 1=circle 2=spiral 3=stop
        'leg_timeout_no_detection_sec',  # exit the leg after this long with no detection
        'spiral_growth_minutes',         # spiral rudder decay window
        'max_leg_minutes',               # hard cap on the leg (0/null = off)
        'min_depth_limit',               # absolute safety band, owned by the frontseat
        'max_depth_limit',
    }
    # Requested from the slate. The latch waits at most MISSION_CFG_OPTIONAL_GRACE_SEC
    # (processing.py) for them after the required knobs; a missing one keeps the YAML value.
    FRONTSEAT_OPTIONAL_PARAMS = {
        'leg_rudder_angle',              # turn magnitude of the leg
    }
    FRONTSEAT_ENUMS = {
        'post_detection_pattern': PATTERN_IDS,
    }

    def __init__(self, cfg):
        params = cfg.get('hockey_stop', {})
        self.min_depth   = params.get('min_depth_limit', 10.0)
        self.max_depth   = params.get('max_depth_limit', 60.0)
        self.pitch_angle = params.get('pitch_angle', 15.0)

        # Hockey stop
        self.hockey_stop_duration = params.get('hockey_stop_duration_sec', 15.0)
        self.hockey_speed         = params.get('hockey_stop_speed', -1.0)
        self.hockey_rudder        = params.get('hockey_stop_rudder', 30.0)

        # Post-stop leg
        self.leg_rudder   = params.get('leg_rudder_angle', 15.0)
        self.leg_speed    = params.get('leg_speed', 1.0)
        self.leg_timeout  = params.get('leg_timeout_no_detection_sec', 60.0)
        # Hard cap on the LEG for ALL patterns (0/null = run until no-detection exit).
        self.max_leg_seconds = (params.get('max_leg_minutes', 0.0) or 0.0) * 60.0

        # Transit speed, sent on every TRANSECT tick
        self.transit_speed = params.get('transit_speed', 1.0)

        # 'stop' pattern: brake, hold still, resume; then ignore detections a while
        self.stop_brake_sec    = params.get('stop_brake_sec', 10.0)
        self.stop_hold_sec     = params.get('stop_hold_sec', 10.0)
        self.rearm_holdoff_sec = params.get('rearm_holdoff_sec', 60.0)
        # All patterns: no trigger until TRANSECT has sent InLeg 0 + the
        # pre-set LegDepth (and, for 'stop', rudder 0) for this long, after the
        # first update() and after every return to TRANSECT.
        # 'stop_arm_delay_sec' is the old name of this key; still accepted.
        self.arm_delay_sec = params.get('arm_delay_sec', params.get('stop_arm_delay_sec', 5.0))
        # Detections shallower than min_depth minus this are ignored (surface, comms).
        self.trigger_depth_margin_m = params.get('trigger_depth_margin_m', 3.0)

        # Detection trigger: counts inside a trailing window
        self.detection_threshold   = params.get('detection_threshold', 1)
        self.detection_max_gap_sec = params.get('detection_max_gap_sec', 30.0)
        self.detections = DetectionWindow(self.detection_max_gap_sec)

        # Post-detection pattern: 'straight' | 'circle' | 'spiral' | 'stop'
        pattern = str(params.get('post_detection_pattern', 'circle')).lower()
        if pattern not in PATTERN_IDS.values():
            raise ValueError(
                f"hockey_stop.post_detection_pattern must be one of "
                f"'straight'/'circle'/'spiral'/'stop', got {pattern!r}"
            )
        self.post_detection_pattern = pattern
        # Spiral: rudder decays leg_rudder -> spiral_end_rudder over spiral_growth.
        self.spiral_end_rudder     = params.get('spiral_end_rudder', 5.0)
        self.spiral_growth_seconds = params.get('spiral_growth_minutes', 5.0) * 60.0

        self.target_priorities = cfg.get('target_priorities', [])

        # Internal state
        self.state               = 'TRANSECT'
        self.state_enter_time    = time.monotonic()
        self.target_leg_depth    = 0.0
        self.last_detection_time = 0.0
        # Detections before this time are fed to the window as 0 ('stop' only)
        self.holdoff_until       = 0.0
        self._first_update_done  = False
        # Trigger/exit reasons of the current update(); returned as cmds['event']
        # (dive CSV only, never published to the frontseat).
        self._events = []

    @property
    def detection_count(self):
        """Detections inside the trailing window (what the trigger compares)."""
        return self.detections.total

    def _enter_state(self, state, now):
        self.state = state
        self.state_enter_time = now

    def _leg_rudder_command(self, now):
        """Rudder for the current leg pattern."""
        if self.post_detection_pattern == 'straight':
            return 0.0
        if self.post_detection_pattern == 'circle':
            return self.leg_rudder
        # 'spiral': decay leg_rudder -> spiral_end_rudder over the growth window
        elapsed = now - self.state_enter_time
        progress = min(1.0, elapsed / max(self.spiral_growth_seconds, 1.0))
        return self.leg_rudder * (1.0 - progress) + self.spiral_end_rudder * progress

    def _resume_transect(self, now):
        """Back to TRANSECT (the frontseat holds TransectDepth)."""
        self._enter_state('TRANSECT', now)
        self.detections.reset()   # fresh window for the next search
        self._arm_after(now, self.arm_delay_sec)

    def _arm_after(self, now, delay):
        """Feed detections as 0 until now + delay (never shortens a hold-off)."""
        self.holdoff_until = max(self.holdoff_until, now + delay)

    def _clamp_depth(self, depth):
        """Clamp a depth to the [min_depth, max_depth] safety band."""
        return min(max(depth, self.min_depth), self.max_depth)

    def _preset_rudder(self):
        """Rudder the stop starts with, pre-set during TRANSECT so the
        frontseat's LegRudder is already correct on the first tick of Leg."""
        return 0.0 if self.post_detection_pattern == 'stop' else self.hockey_rudder

    def _depth_hold_pitch(self, current_depth):
        """Proportional pitch toward target_leg_depth."""
        depth_error = current_depth - self.target_leg_depth
        return max(-self.pitch_angle, min(self.pitch_angle, depth_error * 2.0))

    def update(self, current_depth, raw_signal_count):
        # Monotonic: the internal timers must not follow wall-clock jumps.
        now = time.monotonic()
        self._events = []

        if not self._first_update_done:
            self._first_update_done = True
            self._arm_after(now, self.arm_delay_sec)

        count = priority_count(raw_signal_count, self.target_priorities)

        # Detections inside the trailing window (expires old samples every call,
        # so the total falls again once the patch is behind us).
        # During the hold-off, and above the band, detections do not count toward the trigger.
        armed = now >= self.holdoff_until \
            and current_depth >= self.min_depth - self.trigger_depth_margin_m
        windowed = self.detections.update(now, count if armed else 0)
        if count > 0:
            self.last_detection_time = now

        # Trigger the hockey-stop when the window reaches threshold
        if self.state == 'TRANSECT' and windowed >= self.detection_threshold > 0:
            logger.info(f"Sustained detection ({windowed:.0f} counts in the last "
                        f"{self.detection_max_gap_sec:.0f}s >= {self.detection_threshold}). "
                        f"Hockey-stopping at {current_depth:.1f}m")
            self._events.append(f"trigger: {windowed:.0f} counts in {self.detection_max_gap_sec:.0f} s "
                                f">= {self.detection_threshold} at {current_depth:.1f} m")
            self._enter_state('HOCKEY_STOP', now)
            # Hold the detection depth, but never outside the frontseat's safety band.
            self.target_leg_depth = self._clamp_depth(current_depth)
            self.detections.reset()   # cluster consumed; the leg has its own exit test

        # 'stop' pattern: advance the timed phases first, so each tick carries
        # the commands of the state it reports.
        if self.post_detection_pattern == 'stop':
            if self.state == 'HOCKEY_STOP' \
                    and now - self.state_enter_time >= self.stop_brake_sec:
                logger.info(f"Hockey stop complete; holding still at "
                            f"{self.target_leg_depth:.1f}m for {self.stop_hold_sec:.0f}s")
                self._events.append(f"stop: brake done, hold at {self.target_leg_depth:.1f} m")
                self._enter_state('STOP_HOLD', now)
            if self.state == 'STOP_HOLD' \
                    and now - self.state_enter_time >= self.stop_hold_sec:
                self._resume_transect(now)
                self._arm_after(now, self.rearm_holdoff_sec)
                logger.info(f"Stop hold complete; resuming transect from "
                            f"{current_depth:.1f}m; detections ignored for "
                            f"{self.rearm_holdoff_sec:.0f}s")
                self._events.append("stop: hold done, resume transect")

        pitch = 0.0
        speed = None
        rudder = None

        if self.state == 'TRANSECT':
            # The frontseat holds TransectDepth; the backseat sends no vertical command.
            pitch = 0.0
            speed = self.transit_speed

        elif self.state == 'HOCKEY_STOP' and self.post_detection_pattern == 'stop':
            pitch = 0.0
            speed = self.hockey_speed
            rudder = 0.0

        elif self.state == 'HOCKEY_STOP':
            pitch = 0.0
            speed = self.hockey_speed
            rudder = self.hockey_rudder
            if now - self.state_enter_time >= self.hockey_stop_duration:
                logger.info(f"Hockey stop complete; starting "
                            f"'{self.post_detection_pattern}' pattern "
                            f"at {self.target_leg_depth:.1f}m")
                self._events.append(f"leg start: {self.post_detection_pattern} "
                                    f"at {self.target_leg_depth:.1f} m")
                self._enter_state('LEG', now)

        elif self.state == 'STOP_HOLD':
            pitch = self._depth_hold_pitch(current_depth)
            speed = 0.0
            rudder = 0.0

        elif self.state == 'LEG':
            # Hold the detection depth via proportional pitch correction
            pitch = self._depth_hold_pitch(current_depth)
            speed = self.leg_speed
            rudder = self._leg_rudder_command(now)

            # Exit: no detections for leg_timeout, OR the leg hit its hard cap
            quiet_since = max(self.last_detection_time, self.state_enter_time)
            timed_out = (now - quiet_since) >= self.leg_timeout
            capped = self.max_leg_seconds > 0 and (now - self.state_enter_time) >= self.max_leg_seconds
            if timed_out or capped:
                self._resume_transect(now)
                reason = "max leg duration" if capped and not timed_out else \
                         f"no detections for {self.leg_timeout:.0f}s"
                logger.info(f"Leg exit ({reason}); resuming transect "
                            f"from {current_depth:.1f}m")
                self._events.append(f"leg exit: {reason}")

        in_leg = 1 if self.state in ('LEG', 'HOCKEY_STOP', 'STOP_HOLD') else 0
        # TRANSECT: pre-set the depth and rudder the leg would start with if it
        # triggered now, so the frontseat's Leg starts on the right values.
        leg_depth = self.target_leg_depth if in_leg else self._clamp_depth(current_depth)
        rudder_command = rudder if in_leg else self._preset_rudder()
        cmds = {
            'pitch':            pitch,
            'speed':            speed,
            'rudder':           rudder,          # sim kinematics only
            'rudder_command':   rudder_command,  # -> _.RudderCommand on the slate
            'smoothed_signal':  float(count),   # raw by design: see class docstring
            'state':            self.state,
            'in_leg':           in_leg,
            'leg_depth':        leg_depth,
        }
        if self._events:
            cmds['event'] = '; '.join(self._events)
        return cmds
