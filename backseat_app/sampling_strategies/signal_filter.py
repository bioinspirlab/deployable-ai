import statistics
from collections import deque

# Selectable from the YAML via `smoothing_method`
SMOOTHING_METHODS = ('median_ma', 'ema', 'none')


def priority_count(counts, target_priorities):
    """Per-class count dict -> scalar. Only target species contribute; an
    empty target list means sum everything """
    if isinstance(counts, (int, float)):
        return float(counts)
    if not counts:
        return 0.0
    if not target_priorities:
        return float(sum(counts.values()))
    return float(sum(counts.get(t, 0) for t in target_priorities))


class SignalSmoother:
    """Median filter (kills single-frame detector spikes) then a moving average."""

    def __init__(self, params):
        method = str(params.get('smoothing_method', 'median_ma')).lower()
        if method not in SMOOTHING_METHODS:
            raise ValueError(
                "smoothing_method must be one of %s, got %r"
                % ('/'.join(SMOOTHING_METHODS), method))
        self.method = method

        median_size = max(1, int(params.get('median_window_samples', 5)))
        ma_seconds = float(params.get('ma_window_seconds', 8.0))
        rate = float(params.get('sampling_rate_hz', 1.0))
        self.sampling_rate_hz = rate
        self.tick_dt = 1.0 / max(rate, 1e-6)  # nominal tick period, s

        self.raw_buffer = deque(maxlen=median_size)
        self.ma_buffer = deque(maxlen=max(1, int(ma_seconds * rate)))
        self.ema_alpha = float(params.get('ema_alpha', 0.3))
        self._ema = None

    def update(self, raw_signal):
        """Feed one raw sample, return the smoothed signal."""
        raw = float(raw_signal)
        if self.method == 'none':
            return raw

        if self.method == 'ema':
            self._ema = raw if self._ema is None else (
                self.ema_alpha * raw + (1.0 - self.ema_alpha) * self._ema)
            return self._ema

        self.raw_buffer.append(raw)
        self.ma_buffer.append(statistics.median(self.raw_buffer))
        return sum(self.ma_buffer) / len(self.ma_buffer)

    def reset(self):
        """Drop all history (a strategy restarting its pattern)."""
        self.raw_buffer.clear()
        self.ma_buffer.clear()
        self._ema = None


class DetectionWindow:
    """Detections inside a trailing `window_sec`, for the sparse-species
    strategies: one frame is the event, so there is no level to smooth.

    The count must fall once the patch is behind the vehicle. An accumulator
    that resets only after a quiet gap climbs forever on a slow drip, so any
    threshold eventually fires however sparse the water is.
    """

    def __init__(self, window_sec):
        self.window_sec = float(window_sec)
        self._samples = deque()   # (timestamp, count), oldest first
        self._total = 0.0

    def update(self, now, count):
        """Add `count` detections at time `now`; return the windowed total.
        Expires on every call, so a tick with count 0 still ages the window.
        """
        if count:
            self._samples.append((now, float(count)))
            self._total += float(count)
        self._expire(now)
        return self._total

    def _expire(self, now):
        cutoff = now - self.window_sec
        while self._samples and self._samples[0][0] <= cutoff:
            self._total -= self._samples.popleft()[1]
        if not self._samples:
            self._total = 0.0   # running total drifts; empty window is exactly 0

    @property
    def total(self):
        return self._total

    def reset(self):
        self._samples.clear()
        self._total = 0.0
