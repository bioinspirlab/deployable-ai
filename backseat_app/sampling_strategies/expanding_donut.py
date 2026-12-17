import logging
from collections import deque

from backseat_app.sampling_strategies.signal_filter import (
    DetectionWindow,
    SignalSmoother,
    priority_count,
)

logger = logging.getLogger(__name__)


class ExpandingDonutStrategy:
    # update() takes the frontseat's own timestamp, so the clocks track vehicle time 
    ACCEPTS_NOW = True

    FRONTSEAT_PARAMS = {
        'signal_threshold',
        'thresh_high_signal_counts',
        'thresh_low_signal_counts',
        'median_window_samples',
        'ma_window_seconds',
        'rudder_start',              # spiral: tight first ring
        'rudder_end',                # spiral: widest ring
        'min_depth_limit',           # ABSOLUTE safety band, owned by the frontseat
        'max_depth_limit',           
    }
    # Requested from the slate. The latch waits at most MISSION_CFG_OPTIONAL_GRACE_SEC
    # (processing.py) for them after the required knobs; a missing one keeps the YAML value.
    FRONTSEAT_OPTIONAL_PARAMS = {
        'spiral_growth_minutes',       # rudder decay window
        'max_spiral_minutes',          # forced exit from the spiral (0 = signal-only)
        'num_profiles_avg_peak_depth', # profiles averaged for the hotspot depth
    }

    def __init__(self, cfg):
        params = cfg.get('expanding_donut', {})
        self.min_depth   = params.get('min_depth_limit', 10.0)   # full search band
        self.max_depth   = params.get('max_depth_limit', 60.0)
        self.pitch_angle = params.get('pitch_angle', 15.0)

        self.signal_threshold          = params.get('signal_threshold', 10.0)
        self.thresh_high_signal_counts = int(params.get('thresh_high_signal_counts', 1))
        self.thresh_low_signal_counts  = int(params.get('thresh_low_signal_counts', 1))
        self.valid_leg_deep_thresh     = params.get('valid_leg_deep_thresh', None)
        self.cruise_speed              = params.get('speed', 1.0)

        # Depth reversal that ends a profile
        self.turn_hysteresis_m = params.get('turn_hysteresis_m', 3.0)

        # Spiral: rudder decays start -> end over the growth window.
        # rudder_start = tight first ring; rudder_end = widest ring.
        self.rudder_start          = params.get('rudder_start', 15.0)
        self.rudder_end            = params.get('rudder_end', 3.0)
        self.spiral_growth_seconds = params.get('spiral_growth_minutes', 10.0) * 60.0
        # Turn radius ~ 1 / (rudder - rudder_zero_turn_deg); sets the even-ring schedule.
        self.rudder_zero_turn = params.get('rudder_zero_turn_deg', 0.0)

        # Spiral entry: 'profile' = consecutive high-signal profiles; 'detection' =
        # hockey_stop's trailing-window trigger, a hockey stop, then the spiral.
        trigger = str(params.get('trigger', 'profile')).lower()
        if trigger not in ('profile', 'detection'):
            raise ValueError(f"expanding_donut.trigger must be 'profile' or 'detection', "
                             f"got {trigger!r}")
        self.trigger = trigger
        self.detection_threshold = params.get('detection_threshold', 1)
        self.detection_max_gap_sec = params.get('detection_max_gap_sec', 30.0)
        self.detections = DetectionWindow(self.detection_max_gap_sec)
        self.hockey_stop_duration = params.get('hockey_stop_duration_sec', 15.0)
        self.hockey_speed = params.get('hockey_stop_speed', -1.0)
        self.hockey_rudder = params.get('hockey_stop_rudder', 15.0)
        # No re-trigger this long after a spiral ends, so the vehicle leaves the spot.
        self.rearm_holdoff = params.get('rearm_holdoff_sec', 120.0)
        # Forced exit after this long in the spiral (0/null = low-signal exit only).
        max_min = params.get('max_spiral_minutes', 0.0) or 0.0
        self.max_spiral_seconds = max_min * 60.0

        # Circle band narrowing (same knobs as circle_hotspot)
        self.half_thickness       = params.get('half_thickness', None)
        self.circle_shallow_limit = params.get('circle_shallow_limit', None)
        self.circle_deep_limit    = params.get('circle_deep_limit', None)
        n_avg = int(params.get('num_profiles_avg_peak_depth', 0) or 0)
        self.num_profiles_avg     = n_avg if n_avg > 0 else max(1, self.thresh_high_signal_counts)

        # Signal smoothing
        self.smoother = SignalSmoother(params)
        self.tick_dt  = self.smoother.tick_dt

        self.target_priorities = cfg.get('target_priorities', [])

        # State
        self.in_transit    = True
        self.is_descending = True
        self.target_pitch  = -self.pitch_angle

        # Per-profile peak tracking
        self.profile_peak_signal = 0.0
        self.profile_peak_depth  = 0.0
        self.profile_max_depth   = None

        # Rolling peak-depth history -> band centre when entering the spiral
        self.peak_depth_history = deque(maxlen=max(1, self.num_profiles_avg))

        # Snapshot of the narrowed band while spiraling
        self.circle_min_depth = None
        self.circle_max_depth = None

        self.counts_high_signal = 0
        self.counts_low_signal  = 0

        # Spiral clock (seconds).
        self.spiral_elapsed = 0.0
        self._last_now = None
        # Hockey stop left before the spiral starts, and the detection window's clock.
        self.stop_remaining = 0.0
        self.clock = 0.0
        self.holdoff_remaining = 0.0
        # Profile trigger: band set, the spiral starts once depth is inside it.
        self.pending_band = False

        # Turn detection: leg extreme, and where the leg started (overshoot guard).
        self.leg_extreme_depth = None
        self.leg_start_depth   = None
        # Trigger/flip/exit reasons of the current update(); returned as cmds['event']
        # (dive CSV only, never published to the frontseat).
        self._events = []

    def get_priority_count(self, counts_dict):
        return priority_count(counts_dict, self.target_priorities)

    def _process_signal(self, raw_signal):
        """Median filter (kills single-frame spikes) then moving average."""
        return self.smoother.update(raw_signal)

    def _active_band(self):
        """Band the vehicle is currently yo-yoing in: full in transit, snapshot in spiral."""
        if self.in_transit or self.circle_min_depth is None:
            return self.min_depth, self.max_depth
        return self.circle_min_depth, self.circle_max_depth

    def _spiral_rudder(self):
        """Rudder for the current spiral age: rudder_start -> rudder_end, then hold.

        Radius squared grows linearly in time (Archimedean spiral), so the rings are evenly spaced.
        """
        progress = min(1.0, self.spiral_elapsed / max(self.spiral_growth_seconds, 1e-6))
        zero = self.rudder_zero_turn
        if min(self.rudder_start, self.rudder_end) <= zero:
            # No finite radius at or below the zero-turn rudder: fall back to linear.
            return self.rudder_start * (1.0 - progress) + self.rudder_end * progress
        inv_start = (self.rudder_start - zero) ** -2
        inv_end = (self.rudder_end - zero) ** -2
        return zero + (inv_start + (inv_end - inv_start) * progress) ** -0.5

    def _tick_seconds(self, now):
        """Seconds since the previous update, from the frontseat clock if given."""
        if now is None:
            return self.tick_dt
        dt = self.tick_dt if self._last_now is None else (now - self._last_now)
        self._last_now = now
        if dt <= 0.0 or dt > 60.0:      # clock jump / replayed sample
            return self.tick_dt
        return dt

    def _profile_ended(self, current_depth, active_min, active_max):
        """True once the vehicle has turned around. Primary test is a real depth
        reversal so it holds when the frontseat turns early"""
        if self.leg_extreme_depth is None:
            self.leg_extreme_depth = current_depth
            self.leg_start_depth   = current_depth
            return False

        # A reversal wider than the band can never happen, so scale it down or a
        # thin sub-band strands the vehicle in the pattern (the frontseat turns
        # inside the edges, so the band-edge backstop never fires either)
        band = max(active_max - active_min, 0.0)
        hyst = min(self.turn_hysteresis_m, 0.4 * band) if band > 0.0 else self.turn_hysteresis_m
        hyst = max(hyst, 0.5)

        # The vehicle overshoots at every turn, so require the leg to have
        # progressed in the new direction before arming the reversal test, or the
        # overshoot itself reads as a reversal and profiles thrash.
        if self.is_descending:
            self.leg_extreme_depth = max(self.leg_extreme_depth, current_depth)
            progressed = self.leg_extreme_depth >= self.leg_start_depth + hyst
            return (progressed and current_depth <= self.leg_extreme_depth - hyst) \
                or current_depth >= active_max

        self.leg_extreme_depth = min(self.leg_extreme_depth, current_depth)
        progressed = self.leg_extreme_depth <= self.leg_start_depth - hyst
        return (progressed and current_depth >= self.leg_extreme_depth + hyst) \
            or current_depth <= active_min


    def update(self, current_depth, counts_dict, now=None):
        self._events = []
        raw_signal = self.get_priority_count(counts_dict)
        signal = self._process_signal(raw_signal)
        dt = self._tick_seconds(now)

        # Update per-profile peak
        if signal > self.profile_peak_signal:
            self.profile_peak_signal = signal
            self.profile_peak_depth  = current_depth

        # Track leg extent
        if self.profile_max_depth is None:
            self.profile_max_depth = current_depth
        else:
            self.profile_max_depth = max(self.profile_max_depth, current_depth)

        self.clock += dt

        # Advance the stop, then the spiral clock + forced max-duration exit
        if not self.in_transit and self.stop_remaining > 0.0:
            self.stop_remaining -= dt
            if self.stop_remaining <= 0.0:
                logger.info("hockey stop complete → SPIRAL")
                self._events.append("hockey stop done, spiral start")
        elif not self.in_transit:
            self.spiral_elapsed += dt
            if self.max_spiral_seconds > 0 and self.spiral_elapsed >= self.max_spiral_seconds:
                logger.info(f"spiral reached max duration "
                            f"({self.max_spiral_seconds:.0f}s) → back to IN_TRANSIT")
                self._events.append(f"spiral exit: max duration {self.max_spiral_seconds:.0f} s")
                self._exit_spiral()

        if self.trigger == 'detection' and self.in_transit:
            self.holdoff_remaining = max(0.0, self.holdoff_remaining - dt)
            # Only detections inside the search band count, and none during the hold-off.
            armed = self.holdoff_remaining <= 0.0 \
                and self.min_depth <= current_depth <= self.max_depth
            windowed = self.detections.update(self.clock, raw_signal if armed else 0)
            if armed and windowed >= self.detection_threshold > 0:
                self._enter_hockey_stop(current_depth, windowed)

        active_min, active_max = self._active_band()
        if self._profile_ended(current_depth, active_min, active_max):
            if not self.in_transit and self.stop_remaining > 0.0:
                self._reset_profile()   # a profile cut by the stop is not judged
            else:
                self._evaluate_profile()
            self.is_descending = not self.is_descending
            self.target_pitch  = -self.pitch_angle if self.is_descending else self.pitch_angle
            self.leg_extreme_depth = current_depth
            self.leg_start_depth   = current_depth

        if self.pending_band and self.circle_min_depth <= current_depth <= self.circle_max_depth:
            self._enter_spiral(current_depth)

        stopping = not self.in_transit and self.stop_remaining > 0.0
        pitch  = self.target_pitch
        speed  = self.hockey_speed if stopping else self.cruise_speed
        if self.in_transit:
            rudder = 0.0
        else:
            rudder = self.hockey_rudder if stopping else self._spiral_rudder()

        if self.in_transit:
            state = 'YOYO_DESCENDING' if self.is_descending else 'YOYO_ASCENDING'
        else:
            state = 'HOCKEY_STOP' if stopping else 'SPIRAL'

        circ_min = None if self.in_transit else self.circle_min_depth
        circ_max = None if self.in_transit else self.circle_max_depth

        out = {
            'pitch':               pitch,
            'speed':               speed,
            'rudder':              rudder,          # sim kinematics
            'rudder_command':      rudder,          # -> _.RudderCommand on the slate
            'circle_min_depth':    circ_min,
            'circle_max_depth':    circ_max,
            'smoothed_signal':     float(signal),
            'state':               state,
            'profile_peak_signal': self.profile_peak_signal,
            'profile_peak_depth':  self.profile_peak_depth,
            'counts_high_signal':  self.counts_high_signal,
            'counts_low_signal':   self.counts_low_signal,
            'in_transit':          self.in_transit,
        }
        if self._events:
            out['event'] = '; '.join(self._events)
        return out

    def _snapshot_circle_band(self):
        """Freeze the narrowed yoyo band around the averaged peak depth."""
        if self.half_thickness is None or not self.peak_depth_history:
            # No narrowing configured -> keep the full band.
            self.circle_min_depth = self.min_depth
            self.circle_max_depth = self.max_depth
            return

        center = sum(self.peak_depth_history) / len(self.peak_depth_history)
        # A centre above min_depth (e.g. a detection on the dive from the surface)
        # would otherwise clamp to an inverted band.
        center = min(max(center, self.min_depth), self.max_depth)
        cmin = center - self.half_thickness
        cmax = center + self.half_thickness
        if self.circle_shallow_limit is not None and cmin < self.circle_shallow_limit:
            cmin = self.circle_shallow_limit
        if self.circle_deep_limit is not None and cmax > self.circle_deep_limit:
            cmax = self.circle_deep_limit
        # Never exceed the frontseat's absolute safety band.
        cmin = max(cmin, self.min_depth)
        cmax = min(cmax, self.max_depth)
        self.circle_min_depth = cmin
        self.circle_max_depth = cmax
        logger.info(f"spiral band snapshot: center={center:.1f}m -> [{cmin:.1f}-{cmax:.1f}]m "
                    f"(clamped inside [{self.min_depth:.0f}-{self.max_depth:.0f}]m)")

    def _enter_hockey_stop(self, current_depth, windowed):
        """Detection trigger: hockey-stop, then spiral in a band centred on this depth."""
        logger.info(f"Sustained detection ({windowed:.0f} counts in the last "
                    f"{self.detection_max_gap_sec:.0f}s >= {self.detection_threshold}). "
                    f"Hockey-stopping at {current_depth:.1f}m")
        self._events.append(f"trigger: {windowed:.0f} counts in {self.detection_max_gap_sec:.0f} s "
                            f">= {self.detection_threshold} at {current_depth:.1f} m")
        self.in_transit     = False
        self.spiral_elapsed = 0.0
        self.stop_remaining = self.hockey_stop_duration
        self.detections.reset()
        self.peak_depth_history.clear()
        self.peak_depth_history.append(current_depth)
        self._snapshot_circle_band()
        # The low-signal exit judges only profiles flown inside the spiral band.
        self.counts_high_signal = 0
        self.counts_low_signal  = 0
        self._reset_profile()
        self.leg_extreme_depth  = None

    def _enter_spiral(self, current_depth):
        """Profile trigger: start the spiral once the vehicle is inside its band."""
        logger.info(f"reached spiral band [{self.circle_min_depth:.1f}-"
                    f"{self.circle_max_depth:.1f}]m at {current_depth:.1f}m → entering SPIRAL "
                    f"(expanding donut, rudder {self.rudder_start:.0f}°→{self.rudder_end:.0f}° "
                    f"over {self.spiral_growth_seconds / 60.0:.1f}min)")
        self._events.append(f"spiral start at {current_depth:.1f} m")
        self.in_transit     = False
        self.pending_band   = False
        self.spiral_elapsed = 0.0
        # The low-signal exit judges only profiles flown inside the spiral band.
        self._reset_profile()

    def _exit_spiral(self):
        """Back to transit; reset the spiral so the next trigger starts tight."""
        self.in_transit       = True
        self.circle_min_depth = None
        self.circle_max_depth = None
        self.spiral_elapsed   = 0.0
        self.stop_remaining   = 0.0
        self.holdoff_remaining = self.rearm_holdoff
        self.detections.reset()
        self.counts_high_signal = 0
        self.counts_low_signal  = 0
        self.peak_depth_history.clear()

    def _evaluate_profile(self):
        """Evaluate the leg that just ended and (maybe) flip transit/spiral."""
        if self.pending_band:
            # A whole leg without entering the band (e.g. turned early by the seafloor).
            logger.info("spiral band not reached within one leg; trigger dropped")
            self._events.append("trigger dropped: spiral band not reached within one leg")
            self.pending_band = False

        valid_leg = True
        if self.valid_leg_deep_thresh is not None and self.profile_max_depth is not None:
            valid_leg = self.profile_max_depth >= self.valid_leg_deep_thresh

        if valid_leg:
            if self.profile_peak_signal >= self.signal_threshold:
                self.counts_high_signal += 1
                self.counts_low_signal   = 0
                # record the layer depth for the spiral band centre
                self.peak_depth_history.append(self.profile_peak_depth)
                logger.info(f"high-signal profile: peak={self.profile_peak_signal:.1f} "
                            f"@ {self.profile_peak_depth:.1f}m  "
                            f"counts_high={self.counts_high_signal}")
            else:
                self.counts_low_signal  += 1
                self.counts_high_signal  = 0
                logger.info(f"low-signal profile: peak={self.profile_peak_signal:.1f}  "
                            f"counts_low={self.counts_low_signal}")

            if self.in_transit and self.trigger == 'profile' \
                    and self.counts_high_signal >= self.thresh_high_signal_counts:
                self._snapshot_circle_band()   # narrow the band around the peak
                self.pending_band = True
                logger.info(f"→ spiral band [{self.circle_min_depth:.1f}-"
                            f"{self.circle_max_depth:.1f}]m set; SPIRAL starts on reaching it")
                self._events.append(f"trigger: {self.counts_high_signal} high-signal profile(s), "
                                    f"spiral band {self.circle_min_depth:.1f}-"
                                    f"{self.circle_max_depth:.1f} m set")
            elif (not self.in_transit) and self.counts_low_signal >= self.thresh_low_signal_counts:
                logger.info(f"hotspot lost (counts_low={self.counts_low_signal}) "
                            f"→ returning to IN_TRANSIT")
                self._events.append(f"spiral exit: hotspot lost "
                                    f"({self.counts_low_signal} low-signal profile(s))")
                self._exit_spiral()

        self._reset_profile()

    def _reset_profile(self):
        """Clear the per-profile peak tracking for the next leg."""
        self.profile_peak_signal = 0.0
        self.profile_peak_depth  = 0.0
        self.profile_max_depth   = None
