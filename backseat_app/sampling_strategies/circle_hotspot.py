import logging
from collections import deque

from backseat_app.sampling_strategies.signal_filter import SignalSmoother, priority_count

logger = logging.getLogger(__name__)


class CircleHotspotStrategy:
    # update() takes the frontseat's own timestamp, so the clocks track vehicle time 
    ACCEPTS_NOW = True

    FRONTSEAT_PARAMS = {
        'signal_threshold',          # per-profile peak to mark a profile "high signal"
        'thresh_high_signal_counts', # consecutive high profiles -> enter circle
        'thresh_low_signal_counts',  # consecutive low profiles  -> back to transit
        'median_window_samples',
        'ma_window_seconds',
        'min_depth_limit',           # absolute safety band, owned by the frontseat
        'max_depth_limit',           
    }
    # Requested from the slate. The latch waits at most MISSION_CFG_OPTIONAL_GRACE_SEC
    # (processing.py) for them after the required knobs; a missing one keeps the YAML value.
    FRONTSEAT_OPTIONAL_PARAMS = {
        'max_circle_minutes',          # forced exit from the circle (0 = signal-only)
        'num_profiles_avg_peak_depth', # profiles averaged for the hotspot depth
    }

    def __init__(self, cfg):
        params = cfg.get('circle_hotspot', {})
        self.min_depth   = params.get('min_depth_limit', 10.0)   # full search band
        self.max_depth   = params.get('max_depth_limit', 60.0)
        self.pitch_angle = params.get('pitch_angle', 15.0)

        self.rudder_yoyo_circle        = params.get('rudder_yoyo_circle', 5.0)
        self.signal_threshold          = params.get('signal_threshold', 10.0)
        self.thresh_high_signal_counts = int(params.get('thresh_high_signal_counts', 1))
        self.thresh_low_signal_counts  = int(params.get('thresh_low_signal_counts', 1))
        self.valid_leg_deep_thresh     = params.get('valid_leg_deep_thresh', None)
        self.cruise_speed              = params.get('speed', 1.0)

        # Depth reversal that ends a profile
        self.turn_hysteresis_m = params.get('turn_hysteresis_m', 3.0)

        # Forced exit after this long in the circle (0/null = low-signal exit only).
        max_min = params.get('max_circle_minutes', 0.0) or 0.0
        self.max_circle_seconds = max_min * 60.0

        # Circle band narrowing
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

        # Rolling peak-depth history -> band centre when entering circle
        self.peak_depth_history = deque(maxlen=max(1, self.num_profiles_avg))

        # Snapshot of the narrowed band while circling
        self.circle_min_depth = None
        self.circle_max_depth = None

        self.counts_high_signal = 0
        self.counts_low_signal  = 0

        # Circle clock (seconds).
        self.circle_elapsed = 0.0
        self._last_now = None

        # Turn detection: leg extreme, and where the leg started 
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
        """Band the vehicle is currently yo-yoing in: full in transit, snapshot in circle."""
        if self.in_transit or self.circle_min_depth is None:
            return self.min_depth, self.max_depth
        return self.circle_min_depth, self.circle_max_depth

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

        # Advance the circle clock + forced max-duration exit
        if not self.in_transit:
            self.circle_elapsed += dt
            if self.max_circle_seconds > 0 and self.circle_elapsed >= self.max_circle_seconds:
                logger.info(f"circle reached max duration "
                            f"({self.max_circle_seconds:.0f}s) → back to IN_TRANSIT")
                self._events.append(f"circle exit: max duration {self.max_circle_seconds:.0f} s")
                self._exit_circle()

        active_min, active_max = self._active_band()
        if self._profile_ended(current_depth, active_min, active_max):
            self._evaluate_profile()
            self.is_descending = not self.is_descending
            self.target_pitch  = -self.pitch_angle if self.is_descending else self.pitch_angle
            self.leg_extreme_depth = current_depth
            self.leg_start_depth   = current_depth

        pitch  = self.target_pitch
        rudder = 0.0 if self.in_transit else self.rudder_yoyo_circle
        speed  = self.cruise_speed

        if self.in_transit:
            state = 'YOYO_DESCENDING' if self.is_descending else 'YOYO_ASCENDING'
        else:
            state = 'CIRCLE'

        circ_min = None if self.in_transit else self.circle_min_depth
        circ_max = None if self.in_transit else self.circle_max_depth

        cmds = {
            'pitch':               pitch,
            'speed':               speed,
            'rudder':              rudder,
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
            cmds['event'] = '; '.join(self._events)
        return cmds

    def _snapshot_circle_band(self):
        """Freeze the narrowed yoyo band around the averaged peak depth (sci2 CircleYoYo*)."""
        if self.half_thickness is None or not self.peak_depth_history:
            # No narrowing configured -> keep the full band.
            self.circle_min_depth = self.min_depth
            self.circle_max_depth = self.max_depth
            return

        center = sum(self.peak_depth_history) / len(self.peak_depth_history)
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
        logger.info(f"circle band snapshot: center={center:.1f}m -> [{cmin:.1f}-{cmax:.1f}]m "
                    f"(clamped inside [{self.min_depth:.0f}-{self.max_depth:.0f}]m)")

    def _exit_circle(self):
        """Back to transit; reset the circle so the next trigger starts fresh."""
        self.in_transit       = True
        self.circle_min_depth = None   # back to the full search band
        self.circle_max_depth = None
        self.circle_elapsed   = 0.0
        self.counts_high_signal = 0
        self.counts_low_signal  = 0
        self.peak_depth_history.clear()

    def _evaluate_profile(self):
        """Evaluate the leg that just ended and (maybe) flip InTransit/InYoyoCircle."""
        valid_leg = True
        if self.valid_leg_deep_thresh is not None and self.profile_max_depth is not None:
            valid_leg = self.profile_max_depth >= self.valid_leg_deep_thresh

        if valid_leg:
            if self.profile_peak_signal >= self.signal_threshold:
                self.counts_high_signal += 1
                self.counts_low_signal   = 0
                #record the layer depth for the circle band centre
                self.peak_depth_history.append(self.profile_peak_depth)
                logger.info(f"high-signal profile: peak={self.profile_peak_signal:.1f} "
                            f"@ {self.profile_peak_depth:.1f}m  "
                            f"counts_high={self.counts_high_signal}")
            else:
                self.counts_low_signal  += 1
                self.counts_high_signal  = 0
                logger.info(f"low-signal profile: peak={self.profile_peak_signal:.1f}  "
                            f"counts_low={self.counts_low_signal}")

            if self.in_transit and self.counts_high_signal >= self.thresh_high_signal_counts:
                self.in_transit     = False
                self.circle_elapsed = 0.0
                self._snapshot_circle_band()   # narrow the band around the peak
                logger.info(f"→ entering IN_YOYO_CIRCLE  (counts_high={self.counts_high_signal})")
                self._events.append(f"trigger: {self.counts_high_signal} high-signal profile(s), "
                                    f"circle band {self.circle_min_depth:.1f}-"
                                    f"{self.circle_max_depth:.1f} m")
            elif (not self.in_transit) and self.counts_low_signal >= self.thresh_low_signal_counts:
                logger.info(f"hotspot lost (counts_low={self.counts_low_signal}) "
                            f"→ returning to IN_TRANSIT")
                self._events.append(f"circle exit: hotspot lost "
                                    f"({self.counts_low_signal} low-signal profile(s))")
                self._exit_circle()

        # Reset for the next leg
        self.profile_peak_signal = 0.0
        self.profile_peak_depth  = 0.0
        self.profile_max_depth   = None
