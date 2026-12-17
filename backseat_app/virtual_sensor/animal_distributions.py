import math
import random

# =====================================================================
# MBARI Effort-Normalized Relative Frequency data
# Source: http://dsg.mbari.org/dsg/datause
# Depth bins are 50 m wide, centered at the depth listed.
# =====================================================================

# Siphonophorae — broadly distributed, moderate density
_SIPHO_DEPTH_FREQ = [
    (25.0, 0.019373512303), (75.0, 0.037935601051), (125.0, 0.038772530562),
    (175.0, 0.066881218969), (225.0, 0.077093082326), (275.0, 0.079602917567),
    (325.0, 0.094626900842), (375.0, 0.078884001726), (425.0, 0.065833771141),
    (475.0, 0.060933059634), (525.0, 0.047218033337), (575.0, 0.030986125961),
    (625.0, 0.020715663316), (675.0, 0.020153182027), (725.0, 0.022736066205),
    (775.0, 0.014543133944), (825.0, 0.014279363737), (875.0, 0.005589679359),
    (925.0, 0.01131942907),  (975.0, 0.005034625898), (1025.0, 0.004645481933),
    (1075.0, 0.008471717285), (1125.0, 0.00870706448), (1175.0, 0.006184360375),
    (1225.0, 0.005012235076), (1275.0, 0.003804004677), (1325.0, 0.004884878836),
    (1375.0, 0.004509691715), (1425.0, 0.005053006624), (1475.0, 0.003992203316),
    (1525.0, 0.002786669867), (1575.0, 0.002389312419), (1625.0, 0.003250894662),
    (1675.0, 0.002061998613), (1725.0, 0.002999655519), (1775.0, 0.002829340099),
    (1825.0, 0.001012323033), (1875.0, 0.002570935577), (1925.0, 0.003070444571),
    (1975.0, 0.004822264926), (2025.0, 0.002816890225), (2075.0, 0.002750594583),
    (2125.0, 0.002038740932), (2175.0, 0.00172482812),  (2225.0, 0.001337349915),
    (2275.0, 0.001353083092), (2325.0, 0.002192558749), (2375.0, 0.001945246257),
    (2425.0, 0.002252947119), (2475.0, 0.002903781124), (2525.0, 0.005209153176),
    (2575.0, 0.004486033086), (2625.0, 0.004245830304), (2675.0, 0.003219191588),
    (2725.0, 0.002093480894), (2775.0, 0.003657157345), (2825.0, 0.00356849082),
    (2875.0, 0.000714690715), (2925.0, 0.003379987054), (2975.0, 0.003105671359),
    (3025.0, 0.002126819663), (3075.0, 0.001731733729), (3125.0, 0.002481563392),
    (3175.0, 0.001938446215), (3225.0, 0.001712005136), (3275.0, 0.001371821029),
    (3325.0, 0.001427953253), (3375.0, 0.002639231406), (3425.0, 0.002613506336),
    (3475.0, 0.002369878905), (3525.0, 0.002881736266), (3575.0, 0.003533630302),
    (3625.0, 0.000293880019), (3675.0, 0.000685580318), (3725.0, 0.004475146024),
    (3775.0, 0.002660454443), (3825.0, 0.002323259997), (3875.0, 0.003179073989),
    (3925.0, 0.005573106473), (3975.0, 0.003415084071),
]

# Euphausia — strongly peaked at 175 m, very sparse below 600 m
_EUPHAUSIA_DEPTH_FREQ = [
    (25.0, 0.015531504749),  (75.0, 0.056018434609),  (125.0, 0.069348952551),
    (175.0, 0.467774593541), (225.0, 0.255628168209), (275.0, 0.098044508718),
    (325.0, 0.025509364864), (375.0, 0.004139073732), (425.0, 0.002759073233),
    (475.0, 0.000750252865), (525.0, 0.0),            (575.0, 0.000788134624),
    (625.0, 0.0),            (675.0, 0.0),            (725.0, 0.0),
    (775.0, 0.0),            (825.0, 0.0),            (875.0, 0.0),
    (925.0, 0.0),            (975.0, 0.0),            (1025.0, 0.0),
    (1075.0, 0.0),           (1125.0, 0.0),           (1175.0, 0.0),
    (1225.0, 0.0),           (1275.0, 0.0),           (1325.0, 0.0),
    (1375.0, 0.0),           (1425.0, 0.0),           (1475.0, 0.0),
    (1525.0, 0.0),           (1575.0, 0.0),           (1625.0, 0.003707938304),
    (1675.0, 0.0),           (1725.0, 0.0),           (1775.0, 0.0),
    (1825.0, 0.0),           (1875.0, 0.0),           (1925.0, 0.0),
    (1975.0, 0.0),           (2025.0, 0.0),           (2075.0, 0.0),
    (2125.0, 0.0),           (2175.0, 0.0),           (2225.0, 0.0),
    (2275.0, 0.0),           (2325.0, 0.0),           (2375.0, 0.0),
    (2425.0, 0.0),           (2475.0, 0.0),           (2525.0, 0.0),
    (2575.0, 0.0),           (2625.0, 0.0),           (2675.0, 0.0),
    (2725.0, 0.0),           (2775.0, 0.0),           (2825.0, 0.0),
    (2875.0, 0.0),           (2925.0, 0.0),           (2975.0, 0.0),
    (3025.0, 0.0),           (3075.0, 0.0),           (3125.0, 0.0),
    (3175.0, 0.0),           (3225.0, 0.0),           (3275.0, 0.0),
    (3325.0, 0.0),           (3375.0, 0.0),           (3425.0, 0.0),
    (3475.0, 0.0),           (3525.0, 0.0),           (3575.0, 0.0),
    (3625.0, 0.0),           (3675.0, 0.0),           (3725.0, 0.0),
    (3775.0, 0.0),           (3825.0, 0.0),           (3875.0, 0.0),
    (3925.0, 0.0),           (3975.0, 0.0),
]

# Scale factors: the peak MBARI frequency × scale ≈ peak expected count.
# Siphonophorae peak freq ~0.095 → scale 60 → peak ~6 counts/sample
# Euphausia peak freq ~0.468 → scale 150 → peak ~70 counts/sample
_SIPHO_MAX_DENSITY = 60
_EUPHAUSIA_MAX_DENSITY = 150


def _interp_frequency(depth, table):
    """
    Linearly interpolate the MBARI depth–frequency table at an arbitrary depth.
    """
    if depth <= table[0][0]:
        return table[0][1]
    if depth >= table[-1][0]:
        return table[-1][1]

    # Find bracketing bins
    for i in range(len(table) - 1):
        d0, f0 = table[i]
        d1, f1 = table[i + 1]
        if d0 <= depth <= d1:
            t = (depth - d0) / (d1 - d0)
            return f0 + t * (f1 - f0)

    return 0.0


def _sample_count(depth, table, max_density):
    """
    Convert an interpolated MBARI frequency into a stochastic integer count (using Poisson distribution for realistic noise).
    """
    freq = _interp_frequency(depth, table)
    expected = freq * max_density
    if expected <= 0:
        return 0

    # Poisson sampling via Knuth's algorithm (fine for λ < ~200)
    L = math.exp(-expected)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= random.random()
        if p < L:
            return k - 1


# --- Public species functions ----------------------------------------

def get_sipho_count(current_depth):
    return _sample_count(current_depth, _SIPHO_DEPTH_FREQ, _SIPHO_MAX_DENSITY)


def get_krill_count(current_depth):
    return _sample_count(current_depth, _EUPHAUSIA_DEPTH_FREQ, _EUPHAUSIA_MAX_DENSITY)

# --- Unified dispatch function ---
_SPECIES_DISPATCH = {
    'krill': get_krill_count,
    'siphonophore': get_sipho_count,
}

def get_virtual_counts(current_depth, target_species_list):
    counts = {}
    for species in target_species_list:
        func = _SPECIES_DISPATCH.get(species)
        if func:
            counts[species] = func(current_depth)
        else:
            counts[species] = 0
    return counts


# =====================================================================
# Two-stage encounter model for sparse and clustered detections, reproduced by splitting the signal:
#
#   1. Encounters are determined by poisson process, depth-dependent rate lambda(depth) in encounters/second
#   2. Each encounter emits a burst of detections while the target is in view
# =====================================================================

def _poisson(lam):
    """Poisson sampling via Knuth's algorithm"""
    if lam <= 0:
        return 0
    L = math.exp(-lam)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= random.random()
        if p < L:
            return k - 1


def _classify_table(species_name):
    """Pick a depth-frequency table from a species/class name"""
    n = species_name.lower()
    if 'krill' in n or 'euphaus' in n:
        return _EUPHAUSIA_DEPTH_FREQ
    return _SIPHO_DEPTH_FREQ


def _make_rate_fn(table, lam_peak, lam_floor):
    """Normalized depth-frequency table -> encounters/second at a given depth.

    Peak abundance -> lam_peak; zero abundance -> lam_floor. Linear interp
    between bins (reusing _interp_frequency), scaled by the table's own peak.
    """
    peak_freq = max(f for _, f in table) or 1.0

    def rate_fn(depth):
        rel = _interp_frequency(depth, table) / peak_freq
        return lam_floor + (lam_peak - lam_floor) * rel

    return rate_fn


class EncounterModel:
    """Stateful two-stage sampler for a single species"""

    def __init__(self, rate_fn, burst_intensity_mean=7.0, burst_intensity_sd=2.0,
                 burst_duration_mean=4.0):
        self.rate_fn = rate_fn
        self.mu_I = burst_intensity_mean
        self.sd_I = burst_intensity_sd
        self.mean_D = burst_duration_mean
        self._active = []  # list of [remaining_seconds, intensity]

    def step(self, depth, dt):
        # 1. new encounters this tick
        lam = max(self.rate_fn(depth), 0.0)
        for _ in range(_poisson(lam * dt)):
            intensity = max(random.gauss(self.mu_I, self.sd_I), 0.0)
            duration = random.expovariate(1.0 / self.mean_D) if self.mean_D > 0 else 0.0
            self._active.append([duration, intensity])

        # 2. emit counts from active bursts, then age + expire them
        total_intensity = sum(i for _, i in self._active)
        count = _poisson(total_intensity * dt)
        for b in self._active:
            b[0] -= dt
        self._active = [b for b in self._active if b[0] > 0]
        return int(count)


class EncounterSampler:
    """One EncounterModel per target species; sample() returns {species: count}.

    Params come from cfg['virtual_sensor']:
        lam_peak_s        seconds/encounter at the abundance peak   (default 30)
        lam_floor_s       seconds/encounter in sparse water         (default 600)
        burst_intensity_mean / _sd    counts/second while in view   (default 7 / 2)
        burst_duration_mean_s         seconds a target stays in view (default 4)
    """

    def __init__(self, target_species, cfg=None):
        vs = (cfg or {}).get('virtual_sensor', {}) if hasattr(cfg, 'get') else {}
        lam_peak = 1.0 / vs.get('lam_peak_s', 30.0)
        lam_floor = 1.0 / vs.get('lam_floor_s', 600.0)
        mu_I = vs.get('burst_intensity_mean', 7.0)
        sd_I = vs.get('burst_intensity_sd', 2.0)
        mean_D = vs.get('burst_duration_mean_s', 4.0)

        self.models = {}
        for sp in target_species:
            rate_fn = _make_rate_fn(_classify_table(sp), lam_peak, lam_floor)
            self.models[sp] = EncounterModel(rate_fn, mu_I, sd_I, mean_D)

    def sample(self, current_depth, dt):
        return {sp: m.step(current_depth, dt) for sp, m in self.models.items()}