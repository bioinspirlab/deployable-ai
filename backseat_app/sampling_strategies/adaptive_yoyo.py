import logging
from collections import deque

from backseat_app.sampling_strategies.signal_filter import SignalSmoother, priority_count

logger = logging.getLogger(__name__)

class AdaptiveYoyoStrategy:
    FRONTSEAT_PARAMS = {
        'min_peak_threshold',
        'peak_fraction',          
        'median_window_samples',
        'ma_window_seconds',
        'min_depth_limit',       
        'max_depth_limit',
    }
    FRONTSEAT_ALIASES = {
        'peak_fraction': ('peak_fraction', 'peak_fraction_descent', 'peak_fraction_ascent'),
    }

    def __init__(self, cfg):
        # Load parameters from the YAML config
        ay = cfg['adaptive_yoyo']
        self.peak_fraction = ay['peak_fraction']
        self.peak_fraction_descent = ay.get('peak_fraction_descent', self.peak_fraction)
        self.peak_fraction_ascent = ay.get('peak_fraction_ascent', self.peak_fraction)
        self.min_peak_threshold = ay.get('min_peak_threshold', 5.0)
        self.min_depth = ay['min_depth_limit']
        self.max_depth = ay['max_depth_limit']
        self.pitch_angle = ay['pitch_angle']

        # Signal conditioning (shared module -> identical across strategies).
        self.smoother = SignalSmoother(ay)
        self.sampling_rate = self.smoother.sampling_rate_hz

        self.target_priorities = cfg.get('target_priorities', [])

        # State tracking
        self.is_descending = True
        self.current_peak = 0.0
        self.current_pitch_command = -self.pitch_angle

        # Turn from depth (frontseat EdgeDetectVsDepth): after a flip, detection is off until
        # depth moves monotonically for consecutive_depths samples and depth_change_thresh_m.
        self.consecutive_depths = ay.get('consecutive_depths', 4)
        self.depth_change_thresh = ay.get('depth_change_thresh_m', 2.0)
        self._depths = deque(maxlen=self.consecutive_depths + 1)
        self._diving = True       # measured from depth; is_descending is the command
        self._extreme = None      # deepest depth while diving, shallowest while climbing
        self._armed = True
        # Trigger/flip/exit reasons of the current update(); returned as cmds['event']
        # (dive CSV only, never published to the frontseat).
        self._events = []

    def _process_signal(self, raw_signal_count):
        """Applies the configured smoothing (median + moving average by default)."""
        return self.smoother.update(raw_signal_count)

    def update(self, current_depth, raw_signal_count):
        """
        Runs the Adaptive Yo-Yo state machine based on the cleaned signal.
        """
        raw_signal_count = priority_count(raw_signal_count, self.target_priorities)
        self._events = []

        # 1. Clean the incoming data
        smoothed_signal = self._process_signal(raw_signal_count)

        # 2. Re-arm on a confirmed turn; the peak restarts from this sample
        if self._turn_confirmed(current_depth):
            self._armed = True
            self.current_peak = smoothed_signal
        if self._armed and smoothed_signal > self.current_peak:
            self.current_peak = smoothed_signal

        # Peak reported to shore. On a depth-limit flip it is the leg's peak, not the flip's cause.
        peak = self.current_peak

        # 3. Check triggers against the measured attitude: flip when the signal drops off-peak
        # (and the peak is above the noise floor) or at the depth limit ahead
        frac = self.peak_fraction_descent if self._diving else self.peak_fraction_ascent
        peak_is_significant = self.current_peak >= self.min_peak_threshold
        hit_signal_edge = peak_is_significant and (smoothed_signal < self.current_peak * frac)
        hit_limit = (current_depth >= self.max_depth if self._diving
                     else current_depth <= self.min_depth)

        # 4. Flip once, then wait for the turn
        if self._armed and (hit_signal_edge or hit_limit):
            direction = 'ascent' if self._diving else 'descent'
            logger.info(f"Flipping to {direction.upper()}. Depth: {current_depth:.1f}m, Peak: {self.current_peak:.1f}, Smoothed: {smoothed_signal:.1f}")
            self._events.append(self._flip_event(
                direction, hit_signal_edge,
                'max depth limit' if self._diving else 'min depth limit', frac, smoothed_signal))
            self.is_descending = not self._diving
            self.current_pitch_command = -self.pitch_angle if self.is_descending else self.pitch_angle
            self._armed = False

        cmds = {
            'pitch': self.current_pitch_command,
            'smoothed_signal': smoothed_signal,
            'peak': peak,
            'state': 'YOYO_DESCENDING' if self.is_descending else 'YOYO_ASCENDING',
        }
        if self._events:
            cmds['event'] = '; '.join(self._events)
        return cmds

    def _flip_event(self, direction, signal_edge, limit, frac, smoothed):
        """Flip cause for the dive CSV."""
        if signal_edge:
            return (f"flip to {direction}: signal edge (smoothed {smoothed:.2f} < "
                    f"{frac:g} x peak {self.current_peak:.2f})")
        return f"flip to {direction}: {limit}"

    def _turn_confirmed(self, depth):
        """Track the measured attitude from depth; return True on the sample a turn is confirmed."""
        self._depths.append(depth)
        if self._extreme is None or (depth > self._extreme if self._diving else depth < self._extreme):
            self._extreme = depth
            return False
        d = list(self._depths)
        if len(d) < self._depths.maxlen:
            return False
        # Monotonic over the last consecutive_depths steps, and far enough past the extreme
        if self._diving:
            turned = (self._extreme - depth >= self.depth_change_thresh
                      and d == sorted(d, reverse=True))
        else:
            turned = (depth - self._extreme >= self.depth_change_thresh
                      and d == sorted(d))
        if turned:
            self._diving = not self._diving
            self._extreme = depth
        return turned
