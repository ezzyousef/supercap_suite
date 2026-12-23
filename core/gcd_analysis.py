"""
Galvanostatic charge/discharge (GCD) analysis.

Pure functions, no Qt imports, so this is unit-testable and reusable
headlessly. Equations and their sources are documented individually --
see docs/EQUATIONS.md in this project for the full literature list.

Two capacitance formulas are implemented, and the choice between them is
NOT arbitrary:

1. "Normal" (linear) formula -- valid ONLY when the discharge V(t) curve is
   (near-)linear, i.e. an ideal EDLC / near-ideal capacitive material:

       C_s = (I * dt) / (m * dV)

2. "Integral" formula -- required whenever the discharge curve is
   non-linear (pseudocapacitive / battery-type / asymmetric-hybrid
   materials with sloping or plateaued discharge):

       C_s = (2 * I * INTEGRAL[V dt]) / (m * dV**2)

   This is the form explicitly recommended in the literature "because the
   integral form ... accurately reflects the complex charge storage
   mechanisms ... thereby minimizing miscalculations" for non-linear
   discharge profiles (Mathis et al., as cited via the integral-capacitance
   review used in this project's source material).

Using the linear formula on a non-linear curve (or vice versa) silently
produces a wrong number, not an error -- that's exactly the mistake this
module is built to avoid, by testing the curve's linearity first
(`classify_discharge_linearity`) and picking the matching formula
automatically (`capacitance_gcd_auto`), while still exposing both formulas
directly so a user who disagrees with the automatic call can override it.
"""
from dataclasses import dataclass
import numpy as np


# ---------------------------------------------------------------------------
# Linearity classification -- decides normal vs integral form
# ---------------------------------------------------------------------------

@dataclass
class LinearityResult:
    r_squared: float
    is_linear: bool
    threshold: float


def classify_discharge_linearity(t: np.ndarray, v: np.ndarray, r2_threshold: float = 0.98) -> LinearityResult:
    """Classify a discharge segment as linear (EDLC-like) or non-linear
    (pseudocapacitive/battery-like) by fitting V = a*t + b and checking R^2.

    r2_threshold default of 0.98 is a practical cutoff, not a universal
    physical constant -- there is no single agreed threshold in the
    literature for "linear enough". Treat this as a tunable heuristic and
    always let the user see the R^2 value and the plotted curve, rather
    than trusting the boolean alone for borderline cases.
    """
    t = np.asarray(t, dtype=float)
    v = np.asarray(v, dtype=float)
    if len(t) < 3:
        raise ValueError("Need at least 3 points to assess linearity")

    # Linear least-squares fit
    coeffs = np.polyfit(t, v, 1)
    v_fit = np.polyval(coeffs, t)
    ss_res = np.sum((v - v_fit) ** 2)
    ss_tot = np.sum((v - np.mean(v)) ** 2)
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0

    return LinearityResult(r_squared=r2, is_linear=(r2 >= r2_threshold), threshold=r2_threshold)


# ---------------------------------------------------------------------------
# Charge/discharge segment auto-detection
# ---------------------------------------------------------------------------

@dataclass
class Segment:
    kind: str            # "charge" or "discharge"
    start: int            # row index, inclusive
    end: int              # row index, inclusive
    duration_s: float
    voltage_window_v: float

    @property
    def label(self) -> str:
        return (f"{self.kind.capitalize()} — rows {self.start}–{self.end}  "
                f"(Δt={self.duration_s:.4g} s, ΔV={self.voltage_window_v:.4g} V)")


NOISE_PROMINENCE_SIGMAS = 8.0
JUMP_LR_THRESHOLD = 25.0


def _refine_turn(t, v, b, lo, hi):
    """Turning-point index near b (between neighbouring boundaries lo and hi) from a
    two-piece straight-line fit with a free jump at the break: over the window covering
    half of each neighbouring segment, the break c (last point of the first piece) that
    minimises the total squared error of the two independent line fits. Allowing the jump
    keeps an IR step at current reversal from biasing the turn (two continuous lines would
    meet before the reversal). A continuous hinge (two lines meeting at the turn) is also
    fitted and preferred unless the jump is clearly significant. Returns b if the window is too short."""
    A = b - (b - lo) // 2
    B = b + (hi - b) // 2
    if (b - A) < 5 or (B - b) < 5:
        return b
    tt = t[A:B + 1] - t[b]
    vv = v[A:B + 1]
    scale = float(np.max(np.abs(tt))) or 1.0
    tt = tt / scale

    m = len(tt)
    z = np.zeros(1)
    c1, ct, cy, ctt, cty, cyy = (np.concatenate([z, np.cumsum(q)])
                                 for q in (np.ones(m), tt, vv, tt * tt, tt * vv, vv * vv))
    cand = np.arange(3, m - 3)           # break c: first piece 0..c, second c+1..m-1
    if cand.size == 0:
        return b

    def line_sse(i, j):                  # SSE of a line through points i..j-1 (arrays of i, j)
        n_ = c1[j] - c1[i]
        sx, sy = ct[j] - ct[i], cy[j] - cy[i]
        vx = (ctt[j] - ctt[i]) - sx * sx / n_
        vy = (cyy[j] - cyy[i]) - sy * sy / n_
        cxy = (cty[j] - cty[i]) - sx * sy / n_
        with np.errstate(invalid="ignore", divide="ignore"):
            return vy - np.where(vx > 0, cxy * cxy / vx, 0.0)

    sse_j = line_sse(np.zeros_like(cand), cand + 1) + line_sse(cand + 1, np.full_like(cand, m))
    k = int(np.argmin(sse_j))
    best_j, c_j = float(sse_j[k]), int(cand[k])

    # Continuous model (hinge, no jump): v = a + s1*min(t - t_c, 0) + s2*max(t - t_c, 0),
    # normal equations built from the same cumulative sums (left: points < c, right: >= c).
    tc = tt[cand]
    nL, nR = c1[cand], m - c1[cand]
    s1L, s1R = ct[cand], ct[m] - ct[cand]
    s2L, s2R = ctt[cand], ctt[m] - ctt[cand]
    syL, syR = cy[cand], cy[m] - cy[cand]
    sxyL, sxyR = cty[cand], cty[m] - cty[cand]
    dL = s1L - nL * tc                   # sum of (t - tc) on the left
    dR = s1R - nR * tc
    dLL = s2L - 2 * tc * s1L + nL * tc * tc
    dRR = s2R - 2 * tc * s1R + nR * tc * tc
    yL = sxyL - tc * syL
    yR = sxyR - tc * syR
    G = np.zeros((cand.size, 3, 3))
    G[:, 0, 0] = m
    G[:, 0, 1] = G[:, 1, 0] = dL
    G[:, 0, 2] = G[:, 2, 0] = dR
    G[:, 1, 1] = dLL
    G[:, 2, 2] = dRR
    rhs = np.stack([np.full(cand.size, cy[m]), yL, yR], axis=1)
    ok = np.abs(np.linalg.det(G)) > 1e-300
    if not ok.any():
        return A + c_j
    coef = np.linalg.solve(G[ok], rhs[ok][..., None])[..., 0]
    sse_h = cyy[m] - np.sum(coef * rhs[ok], axis=1)          # SSE = y'y - beta'X'y
    kh = int(np.argmin(sse_h))
    best_h, c_h = float(sse_h[kh]), int(cand[ok][kh])

    # Keep the jump only when the data clearly need it: likelihood-ratio statistic
    # m*ln(SSE_hinge/SSE_jump) > 25 (about a 5-sigma jump). A BIC-size penalty (ln m) picks
    # a spurious jump at ~2 % of jump-free turns, and the free-jump break is then several
    # samples off; a real IR step at reversal gives a statistic in the hundreds or more.
    floor = 1e-300
    lr = m * np.log(max(best_h, floor) / max(best_j, floor))
    return A + (c_j if lr > JUMP_LR_THRESHOLD else c_h)


def detect_charge_discharge_segments(t_s: np.ndarray, v_v: np.ndarray,
                                      prominence_fraction: float = 0.02,
                                      min_segment_points: int = 5) -> list[Segment]:
    """Split ONE continuous (time, voltage) series that records both charge
    and discharge half-cycles back to back -- e.g. a file with no separate
    'cycle number' column -- into alternating charge/discharge segments,
    purely from the shape of V(t).

    Segment boundaries are the local peaks and troughs of V(t), found with
    `scipy.signal.find_peaks` using a *prominence* threshold (a fraction of
    the overall voltage range, default 2%) rather than a raw sign-of-slope
    check -- this makes the split robust to sample-to-sample measurement
    noise, which would otherwise trigger spurious boundaries on almost
    every point. `min_segment_points` additionally discards/merges any
    resulting sliver segments shorter than that many rows.

    This is a shape-based heuristic (not a literature-sourced formula) --
    always check the plotted segment before trusting it, the same as the
    manual row-range selection this feature complements rather than
    replaces.
    """
    t = np.asarray(t_s, dtype=float)
    v = np.asarray(v_v, dtype=float)
    n = len(v)
    if n < min_segment_points * 2:
        raise ValueError(f"Need at least {min_segment_points * 2} points to auto-detect segments")

    v_range = float(np.max(v) - np.min(v))
    if v_range <= 0:
        raise ValueError("Voltage does not vary over this series -- cannot detect charge/discharge segments")

    from scipy.signal import find_peaks
    # A noise maximum on a ramp can stand ~7 sigma above its neighbours in a few thousand
    # points; real turning points stand a whole voltage window high. So the threshold is the
    # larger of the fraction of the range and 8 x the measured point-to-point noise.
    prominence = max(v_range * prominence_fraction, NOISE_PROMINENCE_SIGMAS * voltage_noise_sigma(v), 1e-12)
    peak_idx, _ = find_peaks(v, prominence=prominence)
    trough_idx, _ = find_peaks(-v, prominence=prominence)

    boundaries = sorted(set([0, n - 1]) | set(int(i) for i in peak_idx) | set(int(i) for i in trough_idx))
    merged = [boundaries[0]]
    for b in boundaries[1:]:
        if b - merged[-1] >= min_segment_points:
            merged.append(b)
        else:
            merged[-1] = b  # too close to the previous boundary -- extend instead of a tiny sliver segment
    if merged[-1] != n - 1:
        merged[-1] = n - 1
    if len(merged) < 2:
        merged = [0, n - 1]
    sigma = voltage_noise_sigma(v)
    step = float(np.median(np.abs(np.diff(v))))
    if len(merged) > 2 and sigma > 0.25 * step:
        # Noisy trace: the highest/lowest noisy sample can lie many samples from the true
        # turning point, which skews half-cycle durations (coulombic efficiency is a time
        # ratio). Re-place each turn by a two-piece line fit with a free jump (_refine_turn).
        for k in range(1, len(merged) - 1):
            merged[k] = _refine_turn(t, v, merged[k], merged[k - 1], merged[k + 1])

    segments = []
    for i in range(len(merged) - 1):
        s, e = merged[i], merged[i + 1]
        kind = "discharge" if v[e] < v[s] else "charge"
        segments.append(Segment(
            kind=kind, start=s, end=e,
            duration_s=float(t[e] - t[s]),
            voltage_window_v=float(np.max(v[s:e + 1]) - np.min(v[s:e + 1])),
        ))
    return segments


# ---------------------------------------------------------------------------
# Capacitance formulas
# ---------------------------------------------------------------------------

def total_capacitance_gcd_normal(current_a: float, discharge_time_s: float,
                                  voltage_window_v: float) -> float:
    """TOTAL (non-normalized) capacitance in Farads, linear/normal form:

        C = (I * dt) / dV

    Same relation as `capacitance_gcd_normal` without dividing by mass --
    divide by mass (g), electrode area (cm2), or electrode volume (cm3)
    for gravimetric/areal/volumetric capacitance respectively.
    """
    if not (np.isfinite(voltage_window_v) and voltage_window_v > 0):
        raise ValueError("voltage_window_v must be positive")
    if not (np.isfinite(discharge_time_s) and discharge_time_s >= 0):
        raise ValueError("discharge_time_s must be non-negative")
    if not (np.isfinite(current_a) and current_a > 0):
        raise ValueError("current_a must be positive (a discharge at 0 A has no capacitance)")
    return (current_a * discharge_time_s) / voltage_window_v


def capacitance_gcd_normal(current_a: float, discharge_time_s: float,
                            voltage_window_v: float, mass_g: float) -> float:
    """Specific (gravimetric) capacitance (F/g), linear/normal form.

        C_s = (I * dt) / (m * dV)

    Use only when the discharge curve is (near-)linear -- see
    classify_discharge_linearity. Caller is responsible for:
      - current already in amps (not mA)
      - discharge_time_s / voltage_window_v measured after excluding the
        initial IR drop, if that convention is being followed (see
        `estimate_ir_drop`)
      - mass_g on the intended basis (single electrode vs total active mass
        of both electrodes) -- see `convert_cell_to_electrode_capacitance`

    Thin mass-normalizing wrapper around `total_capacitance_gcd_normal` --
    see that function for areal/volumetric normalization instead of mass.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    c_total = total_capacitance_gcd_normal(current_a, discharge_time_s, voltage_window_v)
    return c_total / mass_g


def areal_capacitance_gcd_normal(current_a: float, discharge_time_s: float,
                                  voltage_window_v: float, area_cm2: float) -> float:
    """Areal capacitance (F/cm2), linear/normal form -- see
    `capacitance_gcd_normal` for the formula/usage caveats and
    `total_capacitance_gcd_normal` for the shared basis."""
    if area_cm2 <= 0:
        raise ValueError("area_cm2 must be positive")
    c_total = total_capacitance_gcd_normal(current_a, discharge_time_s, voltage_window_v)
    return c_total / area_cm2


def volumetric_capacitance_gcd_normal(current_a: float, discharge_time_s: float,
                                       voltage_window_v: float, volume_cm3: float) -> float:
    """Volumetric capacitance (F/cm3), linear/normal form -- see
    `capacitance_gcd_normal` for the formula/usage caveats and
    `total_capacitance_gcd_normal` for the shared basis."""
    if volume_cm3 <= 0:
        raise ValueError("volume_cm3 must be positive")
    c_total = total_capacitance_gcd_normal(current_a, discharge_time_s, voltage_window_v)
    return c_total / volume_cm3


def end_voltages(t_s: np.ndarray, v_v: np.ndarray, fraction: float = 0.2,
                 min_points: int = 5, max_points: int = 200) -> tuple[float, float]:
    """Start and end voltage of a discharge segment, each from a least-squares polynomial fit
    to the first/last points (20 % of the segment, 5-200 points; cubic from 16 points,
    quadratic below) evaluated at the end time. The wider cubic window halves the noise of
    the end estimate compared with a 5 % quadratic, at no cost in bias on smooth curves.

    The raw end points (or max(v) - min(v)) carry the full voltage noise and, through the
    max/min, a bias of about +3 sigma at each end; the local fit removes the bias and most of
    the noise, and is exact for noise-free data up to second order in the curvature.
    Segments shorter than 3 * min_points use the raw end points.
    """
    t = np.asarray(t_s, dtype=float)
    v = np.asarray(v_v, dtype=float)
    n = len(v)
    if n < 3 * min_points:
        return float(v[0]), float(v[-1])
    m = int(min(max(min_points, round(fraction * n)), max_points))
    sigma = voltage_noise_sigma(v)

    def at_end(tt, vv, t0, raw):
        u = tt - t0
        span = np.max(np.abs(u))
        if not np.isfinite(span) or span <= 0:
            return raw
        deg = 3 if len(vv) >= 16 else 2
        coef = np.polyfit(u / span, vv, deg)
        fit = float(np.polyval(coef, 0.0))
        # Keep the fit only where it follows the data at the end: a curve that bends sharply
        # there (a battery-like sqrt drop) is not polynomial over the fit window, and there the
        # raw point is the unbiased choice. The check uses the median of the three end points
        # against the fit at the middle one, so that one outlying point (an undetected IR
        # step, a spike) cannot replace the fit by itself.
        idx = np.argsort(np.abs(u))[:3]
        mid = idx[np.argsort(np.abs(u[idx]))[1]]
        follow = abs(float(np.polyval(coef, u[mid] / span)) - float(np.median(vv[idx])))
        return fit if follow <= 3.0 * sigma else raw

    return (at_end(t[:m], v[:m], t[0], float(v[0])),
            at_end(t[-m:], v[-m:], t[-1], float(v[-1])))


def voltage_noise_sigma(v_v: np.ndarray) -> float:
    """Robust standard deviation of point-to-point voltage noise: MAD of the second
    differences / sqrt(6) (second differences remove the smooth discharge curve)."""
    d2 = np.diff(np.asarray(v_v, dtype=float), 2)
    d2 = d2[np.isfinite(d2)]
    if d2.size < 3:
        return 0.0
    return float(1.4826 * np.median(np.abs(d2 - np.median(d2))) / np.sqrt(6.0))


def total_capacitance_gcd_integral(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                                    voltage_window_v: float | None = None) -> float:
    """TOTAL (non-normalized) capacitance in Farads, integral form for
    non-linear discharge:

        C = (2 * I * INTEGRAL[V dt]) / dV**2

    Same relation as `capacitance_gcd_integral` without dividing by mass
    -- divide by mass (g), electrode area (cm2), or electrode volume
    (cm3) for gravimetric/areal/volumetric capacitance respectively.
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    if len(t_s) != len(v_v):
        raise ValueError("t_s and v_v must be the same length")
    if len(t_s) < 2:
        raise ValueError("Need at least 2 points to integrate")
    if current_a < 0:
        raise ValueError("current_a must be non-negative")
    if not (np.all(np.isfinite(t_s)) and np.all(np.isfinite(v_v))):
        raise ValueError("t_s and v_v must not contain NaN or infinite values")

    v_start, v_end = end_voltages(t_s, v_v)
    dv = voltage_window_v if voltage_window_v is not None else (v_start - v_end)
    if dv <= 0:
        raise ValueError("voltage_window_v must be positive")

    trapz_fn = getattr(np, "trapezoid", None) or np.trapz
    # Integrate V above the end-of-discharge voltage, not absolute V: for a linear
    # discharge this reduces exactly to I*dt/dV, whereas absolute V adds a spurious
    # 2*I*V_min*dt/dV**2 whenever the window does not end at 0 V (or goes negative,
    # as a three-electrode window vs. a reference often does). The end voltage is a
    # local fit, not min(v): with voltage noise min(v) sits ~3 sigma below the true end
    # and biases C high by ~6 sigma/dV.
    integral_v_dt = trapz_fn(v_v - v_end, t_s)  # units: V*s

    return (2.0 * current_a * integral_v_dt) / (dv ** 2)


def capacitance_gcd_integral(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                              mass_g: float, voltage_window_v: float | None = None) -> float:
    """Specific (gravimetric) capacitance (F/g), integral form for
    non-linear discharge.

        C_s = (2 * I * INTEGRAL[V dt]) / (m * dV**2)

    `t_s`, `v_v` must be the discharge segment only (fully charged point to
    fully discharged point), time-ordered. `voltage_window_v` defaults to
    max(v) - min(v) of the supplied segment if not given explicitly (e.g. to
    exclude an IR drop deliberately). Thin mass-normalizing wrapper around
    `total_capacitance_gcd_integral` -- see that function for
    areal/volumetric normalization instead of mass.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    c_total = total_capacitance_gcd_integral(t_s, v_v, current_a, voltage_window_v)
    return c_total / mass_g


def areal_capacitance_gcd_integral(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                                    area_cm2: float, voltage_window_v: float | None = None) -> float:
    """Areal capacitance (F/cm2), integral form -- see
    `capacitance_gcd_integral` for the formula/usage and
    `total_capacitance_gcd_integral` for the shared basis."""
    if area_cm2 <= 0:
        raise ValueError("area_cm2 must be positive")
    c_total = total_capacitance_gcd_integral(t_s, v_v, current_a, voltage_window_v)
    return c_total / area_cm2


def volumetric_capacitance_gcd_integral(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                                         volume_cm3: float, voltage_window_v: float | None = None) -> float:
    """Volumetric capacitance (F/cm3), integral form -- see
    `capacitance_gcd_integral` for the formula/usage and
    `total_capacitance_gcd_integral` for the shared basis."""
    if volume_cm3 <= 0:
        raise ValueError("volume_cm3 must be positive")
    c_total = total_capacitance_gcd_integral(t_s, v_v, current_a, voltage_window_v)
    return c_total / volume_cm3


def ir_drop_end_index(t_s: np.ndarray, v_v: np.ndarray, factor: float = 5.0,
                      max_fraction: float = 0.1, max_time_fraction: float = 0.01,
                      jump_factor: float = 3.0) -> int:
    """Index of the first point after the IR step at the start of a discharge.

    The step is the run of leading points whose |dV/dt| exceeds `factor` times the
    typical slope of the rest of the discharge (median over its middle half), limited to
    the first `max_fraction` of the points and, after the first interval, to the first
    `max_time_fraction` of the discharge time: an ohmic step is (nearly) instantaneous, so
    a steep but gradual start (pseudocapacitive discharge) is capacitive charge, not IR.
    Repeated timestamps (instruments log the step at the time of the last charge point)
    count as part of the step. Each step interval must also be a jump: steeper than
    `jump_factor` times the intervals right after it (see `_is_jump`). Returns 0 when there is
    no such step.
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    n = len(v_v)
    if n < 8:
        return 0
    dt = np.diff(t_s)
    dv = np.abs(np.diff(v_v))
    same_time = dt <= 0
    dt[same_time] = np.nan
    slope = dv / dt
    # Instruments often log the IR step at the same timestamp as the last charge point, and
    # some repeat a timestamp with no change: both belong to the step, not to the discharge.
    slope[same_time] = np.inf
    mid = slope[n // 4: 3 * n // 4]
    mid = mid[np.isfinite(mid)]
    typical = np.median(mid) if mid.size else np.nan
    if not np.isfinite(typical) or typical <= 0:
        return 0
    k = 0
    limit = max(1, int(max_fraction * n))
    t_limit = t_s[0] + max_time_fraction * (t_s[-1] - t_s[0])
    while (k < limit and not np.isnan(slope[k]) and slope[k] > factor * typical
           and (k == 0 or t_s[k] <= t_limit) and _is_jump(slope, k, jump_factor)):
        k += 1
    if k == 0 and _first_point_is_step(t_s, v_v, typical):
        k = 1
    return k


STEP_NOISE_SIGMAS = 4.0
STEP_MIN_SAMPLE_FRACTION = 0.25


def _first_point_is_step(t_s, v_v, typical_slope):
    """True if the first point lies off the curve through the points after it by more than
    the noise allows: a one-sample IR step too small for the slope-ratio test (a step of
    0.1-1 % of the window is only a fraction of one sample's voltage change, and with noise
    the per-interval slopes scatter too much for a ratio test).

    The curve is a quadratic fitted to the next points and extrapolated to t[0]. The first
    point is a step when it lies on the far side of that curve (above it for a falling
    trace) by more than STEP_NOISE_SIGMAS times the noise of the difference, and by more
    than STEP_MIN_SAMPLE_FRACTION of one typical sample's change (the floor for noise-free
    data, where a smooth but steep start still extrapolates to within a small part of a
    sample)."""
    n = len(v_v)
    m = int(min(max(8, n // 50), 40))
    if n < m + 4 or not (t_s[1] > t_s[0]):
        return False
    tt, vv = t_s[1:m + 1], v_v[1:m + 1]
    if np.any(np.diff(tt) <= 0):
        return False
    span = tt[-1] - t_s[0]
    u = (tt - t_s[0]) / span
    coef = np.polyfit(u, vv, 2)
    pred = float(np.polyval(coef, 0.0))
    trend = float(np.sign(vv[0] - vv[-1]))          # +1 for a falling (discharge) trace
    excess = trend * (float(v_v[0]) - pred)
    if not np.isfinite(excess) or excess <= 0:
        return False
    # standard deviation of (v0 - extrapolated value): the point's own noise plus the
    # extrapolation's (leverage at u = 0 of a quadratic fitted on u in (0, 1]).
    x = np.vander(u, 3)
    x0 = np.array([0.0, 0.0, 1.0])
    try:
        lev = float(x0 @ np.linalg.solve(x.T @ x, x0))
    except np.linalg.LinAlgError:
        return False
    sigma = voltage_noise_sigma(v_v)
    sample = typical_slope * float(np.median(np.diff(tt)))
    return excess > max(STEP_NOISE_SIGMAS * sigma * np.sqrt(1.0 + lev),
                        STEP_MIN_SAMPLE_FRACTION * sample)


def _is_jump(slope, k, jump_factor):
    """True if interval k is a discontinuity: its |dV/dt| is more than `jump_factor` times the
    median of the next three intervals. A steep but continuous start (low differential
    capacitance near the top of a pseudocapacitive discharge) changes slope smoothly from one
    sample to the next and is not an IR step."""
    after = slope[k + 1:k + 4]
    after = after[np.isfinite(after)]
    if after.size == 0:
        return True
    return bool(slope[k] > jump_factor * np.median(after))


def _discharge_window(t_s, v_v, exclude_ir_drop: bool):
    """(t, v, ir_drop_v) for the part of the discharge used for capacitance."""
    if len(t_s) != len(v_v):
        raise ValueError("t_s and v_v must be the same length")
    if len(t_s) < 2:
        raise ValueError("Need at least 2 points in the discharge segment")
    if not (np.all(np.isfinite(t_s)) and np.all(np.isfinite(v_v))):
        raise ValueError("Discharge segment contains NaN or infinite time/voltage values; "
                         "remove or interpolate them first")
    k = ir_drop_end_index(t_s, v_v) if exclude_ir_drop else 0
    ir = float(v_v[0] - v_v[k]) if k > 0 else 0.0
    return t_s[k:], v_v[k:], ir


def _linear_fit_capacitance(t_s, v_v, current_a):
    """(C_total, dV) for a linear discharge: C = I*dt/dV with dV from `end_voltages`
    (max(v) - min(v) is inflated by ~3 sigma at each end with voltage noise, so C was biased
    low). When the least-squares slope agrees with that chord within its noise, C = I/|slope|
    is returned instead: identical for a linear trace, and much less noisy."""
    if not (np.isfinite(current_a) and current_a > 0):
        raise ValueError("current_a must be positive (a discharge at 0 A has no capacitance)")
    t = np.asarray(t_s, dtype=float)
    v = np.asarray(v_v, dtype=float)
    if len(t) < 2 or float(t[-1] - t[0]) <= 0:
        raise ValueError("Need at least 2 time-ordered points")
    dt = float(t[-1] - t[0])
    v_start, v_end = end_voltages(t, v)
    dv_chord = float(v_start - v_end)
    if not np.isfinite(dv_chord) or dv_chord <= 0:
        raise ValueError("Discharge voltage does not fall; capacitance is undefined")
    c_chord = current_a * dt / dv_chord
    slope = float(np.polyfit(t - t[0], v, 1)[0])
    if slope < 0 and np.isfinite(slope):
        c_slope = current_a / abs(slope)
        # The chord (I*dt/dV) is the defined quantity; the slope estimate is used only when it
        # agrees with the chord within the chord's own noise, i.e. when the difference is noise
        # and not curvature, because there it is far more precise.
        chord_rel_sd = 0.6 * np.sqrt(2.0) * voltage_noise_sigma(v) / dv_chord
        if abs(c_slope / c_chord - 1.0) <= 3.0 * chord_rel_sd:
            return c_slope, abs(slope) * dt
    return c_chord, dv_chord


def capacitance_gcd_auto(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                          mass_g: float, r2_threshold: float = 0.98,
                          exclude_ir_drop: bool = True):
    """Pick normal vs integral formula automatically based on discharge
    curve linearity, and return both the value and which method was used
    plus the R^2 that drove the decision, so the choice is always visible
    to the caller rather than hidden.

    The IR step at the start of the discharge is excluded from ΔV and Δt by default
    (the usual practice: the ohmic drop is not capacitive charge).

    Returns a dict: {capacitance_f_per_g, method, r_squared, voltage_window_v,
    discharge_time_s, ir_drop_excluded_v}
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    t_s, v_v, ir = _discharge_window(t_s, v_v, exclude_ir_drop)
    lin = classify_discharge_linearity(t_s, v_v, r2_threshold=r2_threshold)
    dt = float(t_s[-1] - t_s[0])

    if lin.is_linear:
        c_total, dv = _linear_fit_capacitance(t_s, v_v, current_a)
        c = c_total / mass_g
        method = "normal (linear discharge)"
    else:
        v_start, v_end = end_voltages(t_s, v_v)
        dv = float(v_start - v_end)
        c = capacitance_gcd_integral(t_s, v_v, current_a, mass_g, voltage_window_v=dv)
        method = "integral (non-linear discharge)"

    return {
        "capacitance_f_per_g": c,
        "method": method,
        "r_squared": lin.r_squared,
        "voltage_window_v": dv,
        "discharge_time_s": dt,
        "ir_drop_excluded_v": ir,
    }


def total_capacitance_gcd_auto(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                                r2_threshold: float = 0.98, exclude_ir_drop: bool = True):
    """TOTAL (non-normalized, Farads) counterpart of `capacitance_gcd_auto`
    -- same automatic normal-vs-integral method selection, without
    requiring a mass. Divide `capacitance_f` by mass (g), electrode area
    (cm2), or electrode volume (cm3) for gravimetric/areal/volumetric
    capacitance.

    Returns a dict: {capacitance_f, method, r_squared, voltage_window_v,
    discharge_time_s, ir_drop_excluded_v}
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    t_s, v_v, ir = _discharge_window(t_s, v_v, exclude_ir_drop)
    lin = classify_discharge_linearity(t_s, v_v, r2_threshold=r2_threshold)
    dt = float(t_s[-1] - t_s[0])

    if lin.is_linear:
        c, dv = _linear_fit_capacitance(t_s, v_v, current_a)
        method = "normal (linear discharge)"
    else:
        v_start, v_end = end_voltages(t_s, v_v)
        dv = float(v_start - v_end)
        c = total_capacitance_gcd_integral(t_s, v_v, current_a, voltage_window_v=dv)
        method = "integral (non-linear discharge)"

    return {
        "capacitance_f": c,
        "method": method,
        "r_squared": lin.r_squared,
        "voltage_window_v": dv,
        "discharge_time_s": dt,
        "ir_drop_excluded_v": ir,
    }


# ---------------------------------------------------------------------------
# ESR / IR drop
# ---------------------------------------------------------------------------

def estimate_ir_drop(t_s: np.ndarray, v_v: np.ndarray) -> float:
    """Estimate the IR drop (V) at the charge->discharge transition as the
    vertical voltage step at the start of the discharge segment, using the
    first two points of the supplied discharge-segment arrays.

    This is a simple two-point estimate. For noisy data, prefer fitting a
    line to the initial ~1-5% of the discharge and extrapolating to t=0
    (the "steady-state resistance" approach) instead -- that is NOT what
    this function does; it is a deliberately simple first estimate and
    should be reviewed against the plotted curve, not trusted blindly.
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    if len(v_v) < 2:
        raise ValueError("Need at least 2 points")
    # When the step spans several samples (fast logging), take all of it.
    k = max(1, ir_drop_end_index(t_s, v_v))
    return float(abs(v_v[0] - v_v[k]))


def esr_from_ir_drop(ir_drop_v: float, current_a: float, current_reverses: bool = True) -> float:
    """ESR (ohm) from the IR step.

    The step equals the change in current times the resistance. When the discharge
    starts straight after charging, the current jumps from +I to -I, a change of 2I, so
    ESR = IR-drop / (2I) (`current_reverses=True`). When the discharge starts from rest
    (open circuit or a hold with no current) the change is I and ESR = IR-drop / I.
    State which applies in any report: the two differ by a factor of 2. The default is the
    usual charge -> discharge case (Stoller & Ruoff 2010), as in the GCD tab.
    """
    if not (np.isfinite(current_a) and current_a > 0):
        raise ValueError("current_a must be positive")
    if not (np.isfinite(ir_drop_v) and ir_drop_v >= 0):
        raise ValueError(f"IR drop must be a non-negative voltage step; got {ir_drop_v:g} V "
                         "(no step found, or the segment is not a discharge)")
    return ir_drop_v / (2.0 * current_a if current_reverses else current_a)


# ---------------------------------------------------------------------------
# Energy & power density
# ---------------------------------------------------------------------------

def energy_density_wh(capacitance_f_per_unit: float, voltage_window_v: float) -> float:
    """Energy density in Wh per whatever basis `capacitance_f_per_unit` is
    normalized by -- Wh/g if C is F/g, Wh/cm2 if C is F/cm2, Wh/cm3 if C
    is F/cm3:

        E = (C * dV**2) / 7200

    Derived from E(J/basis) = 0.5 * C * dV**2, converted J -> Wh (divide
    by 3600). Use `energy_density_wh_per_kg` instead for the traditional
    gravimetric Wh/kg convention, which additionally converts g -> kg (a
    factor that does NOT apply to an areal/volumetric basis -- reusing
    the /7.2 (not /7200) gravimetric formula for F/cm2 or F/cm3 would
    silently overstate the result 1000x).
    """
    if capacitance_f_per_unit < 0 or voltage_window_v < 0:
        raise ValueError("Inputs must be non-negative")
    return (capacitance_f_per_unit * voltage_window_v ** 2) / 7200.0


def energy_density_wh_per_kg(capacitance_f_per_g: float, voltage_window_v: float) -> float:
    """Specific energy (Wh/kg).

        E = (C_s * dV**2) / 7.2

    Derived from E(J/g) = 0.5 * C_s * dV**2, converted J/g -> Wh/kg
    (divide by 3600 for Wh, multiply by 1000 for /kg => divide by 7.2 net).
    Equivalent to `energy_density_wh(capacitance_f_per_g, voltage_window_v) * 1000`.
    """
    if capacitance_f_per_g < 0 or voltage_window_v < 0:
        raise ValueError("Inputs must be non-negative")
    return (capacitance_f_per_g * voltage_window_v ** 2) / 7.2


def power_density_w_per_kg(energy_density_wh_per_kg_: float, discharge_time_s: float) -> float:
    """Specific power (W/kg).

        P = E * 3600 / dt
    """
    if discharge_time_s <= 0:
        raise ValueError("discharge_time_s must be positive")
    return energy_density_wh_per_kg_ * 3600.0 / discharge_time_s


# ---------------------------------------------------------------------------
# Two-electrode <-> single-electrode conversions
# ---------------------------------------------------------------------------

def symmetric_cell_to_electrode_capacitance(c_spec_cell: float) -> float:
    """For a SYMMETRIC two-electrode cell with equal-mass, equal-capacitance
    electrodes:

        C_spec,electrode = 4 * C_spec,cell

    This factor-of-4 is a documented consequence of (a) two capacitors in
    series roughly halving total capacitance, and (b) specific capacitance
    being normalized by total mass (both electrodes) for the cell vs single
    electrode mass for C_elec. It is NOT universal -- it assumes equal mass
    and equal capacitance on both electrodes. For asymmetric/hybrid cells
    use `asymmetric_cell_to_electrode_capacitance` instead.
    """
    if c_spec_cell < 0:
        raise ValueError("c_spec_cell must be non-negative")
    return 4.0 * c_spec_cell


def three_electrode_to_two_electrode_estimate(c_spec_three_electrode: float) -> float:
    """Rough estimate of symmetric two-electrode cell capacitance from a
    three-electrode (single-electrode) capacitance measurement:

        C_spec,cell(2-electrode) = C_spec,electrode(3-electrode) / 4

    This is the inverse of the factor-of-4 relationship above and carries
    the same equal-mass/equal-capacitance assumption. It is a common
    literature approximation for predicting device-level performance from
    single-electrode (three-electrode) testing, not a substitute for an
    actual two-electrode measurement.
    """
    if c_spec_three_electrode < 0:
        raise ValueError("c_spec_three_electrode must be non-negative")
    return c_spec_three_electrode / 4.0


def asymmetric_electrode_mass_balance(c_spec_pos: float, delta_v_pos: float,
                                       c_spec_neg: float, delta_v_neg: float) -> float:
    """Mass ratio m+ / m- for balancing an asymmetric (hybrid) two-electrode
    cell so both electrodes utilize their full capacitance over their own
    working potential window:

        m+ / m- = (C_spec,neg * dV_neg) / (C_spec,pos * dV_pos)

    Both C_spec values (F/g) should come from three-electrode CV or GCD
    testing of each electrode material individually over its own
    optimal/stable potential window.
    """
    if c_spec_pos <= 0 or delta_v_pos <= 0:
        raise ValueError("c_spec_pos and delta_v_pos must be positive")
    return (c_spec_neg * delta_v_neg) / (c_spec_pos * delta_v_pos)


def cell_capacitance_series(c_pos_f: float, c_neg_f: float) -> float:
    """Absolute cell capacitance (F) of two electrodes in series (general
    asymmetric or symmetric two-electrode device):

        1/C_cell = 1/C_pos + 1/C_neg
    """
    if c_pos_f <= 0 or c_neg_f <= 0:
        raise ValueError("c_pos_f and c_neg_f must be positive")
    return 1.0 / (1.0 / c_pos_f + 1.0 / c_neg_f)


# ---------------------------------------------------------------------------
# Rate capability: capacitance / energy / power across current densities
# ---------------------------------------------------------------------------

def rate_capability_series(segments: list[dict], mass_g: float, r2_threshold: float = 0.98) -> list[dict]:
    """Run capacitance_gcd_auto + energy/power density across a series of
    GCD discharge segments recorded at different currents (a "rate
    capability" study), returning one summary dict per segment plus the
    current density (A/g) for plotting capacitance/energy/power vs. rate.

    `segments`: list of {"current_a": float, "t_s": array, "v_v": array}.
    Segments should already be individual discharge-only cuts (fully
    charged -> fully discharged), time-ordered, one per current tested.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    results = []
    for seg in segments:
        current_a = seg["current_a"]
        t_s = np.asarray(seg["t_s"], dtype=float)
        v_v = np.asarray(seg["v_v"], dtype=float)
        t_s = t_s - t_s[0]
        r = capacitance_gcd_auto(t_s, v_v, current_a, mass_g, r2_threshold=r2_threshold)
        e = energy_density_wh_per_kg(r["capacitance_f_per_g"], r["voltage_window_v"])
        p = power_density_w_per_kg(e, r["discharge_time_s"])
        results.append({
            "current_a": current_a,
            "current_density_a_per_g": current_a / mass_g,
            "capacitance_f_per_g": r["capacitance_f_per_g"],
            "method": r["method"],
            "r_squared": r["r_squared"],
            "voltage_window_v": r["voltage_window_v"],
            "discharge_time_s": r["discharge_time_s"],
            "energy_density_wh_per_kg": e,
            "power_density_w_per_kg": p,
        })
    return results


def capacitance_retention_percent(capacitance_f_per_g_series: np.ndarray) -> np.ndarray:
    """Capacitance retention (%) relative to the FIRST value in a series
    (e.g. vs. increasing current density, or vs. cycle number):

        retention(%) = 100 * C_i / C_1

    Standard normalization used throughout the rate-capability and
    cycling-stability literature; simply expresses each value as a
    percentage of the first.
    """
    c = np.asarray(capacitance_f_per_g_series, dtype=float)
    if len(c) == 0:
        raise ValueError("capacitance_f_per_g_series must be non-empty")
    if c[0] == 0:
        raise ValueError("First capacitance value is zero -- cannot normalize retention")
    return 100.0 * c / c[0]


# ---------------------------------------------------------------------------
# Cycling stability (long-term capacitance retention & coulombic efficiency)
# ---------------------------------------------------------------------------

@dataclass
class CycleResult:
    cycle_number: int
    charge_start: int
    charge_end: int
    discharge_start: int
    discharge_end: int
    charge_time_s: float
    discharge_time_s: float
    capacitance_f_per_g: float
    method: str
    coulombic_efficiency_percent: float
    retention_percent: float


def segments_from_cycle_column(t_s: np.ndarray, v_v: np.ndarray,
                                cycle_numbers: np.ndarray) -> list[Segment]:
    """Split a GCD trace into charge/discharge segments using an ACTUAL
    'cycle number' column (e.g. from an EC-Lab export) instead of the
    peak/trough shape heuristic in `detect_charge_discharge_segments` --
    preferred whenever such a column is available, since it removes any
    ambiguity about where one cycle ends and the next begins (the shape
    heuristic can mis-segment noisy or asymmetric charge/discharge
    profiles; an explicit cycle-number column is authoritative).

    Within each cycle-number group, the charge vs. discharge split is
    still found from the shape of V(t) (`detect_charge_discharge_segments`
    run LOCALLY within that group's row range) -- a cycle-number column
    typically marks whole charge+discharge cycles, not the half-cycle
    charge/discharge boundary itself, so this step is still needed, just
    made far more robust by only ever searching within one already-known-
    correct cycle's rows instead of the whole trace at once.
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    cycle_numbers = np.asarray(cycle_numbers)
    if not (len(t_s) == len(v_v) == len(cycle_numbers)):
        raise ValueError("t_s, v_v, and cycle_numbers must be the same length")

    unique_cycles = np.unique(cycle_numbers)
    if len(unique_cycles) < 1:
        raise ValueError("No cycle numbers found")

    all_segments: list[Segment] = []
    for cyc_val in unique_cycles:
        idx = np.where(cycle_numbers == cyc_val)[0]
        if len(idx) < 6:
            continue  # too few points in this cycle group to split meaningfully
        start, end = int(idx[0]), int(idx[-1])
        local_t = t_s[start:end + 1]
        local_v = v_v[start:end + 1]
        try:
            local_segments = detect_charge_discharge_segments(
                local_t, local_v, min_segment_points=max(3, len(idx) // 6)
            )
        except ValueError:
            continue
        for seg in local_segments:
            all_segments.append(Segment(
                kind=seg.kind, start=seg.start + start, end=seg.end + start,
                duration_s=seg.duration_s, voltage_window_v=seg.voltage_window_v,
            ))
    return all_segments


def analyze_cycling_stability(t_s: np.ndarray, v_v: np.ndarray, current_a: float,
                               mass_g: float, r2_threshold: float = 0.98,
                               cycle_numbers: np.ndarray | None = None,
                               current_series_a: np.ndarray | None = None,
                               baseline_cycles: int = 1) -> list[CycleResult]:
    """Auto-segment ONE long, continuous multi-cycle GCD trace (a file with
    no separate cycle-number column, just alternating charge/discharge
    half-cycles back to back) into individual cycles, via the same shape-
    based segment detector used elsewhere in this app
    (`detect_charge_discharge_segments`), and compute per cycle:

    - Specific capacitance (auto normal/integral form, same as the main
      GCD tab) from each discharge segment.
    - Capacitance retention (%) relative to the FIRST successfully-
      analyzed cycle in the series (`capacitance_retention_percent`).
    - Coulombic efficiency (%):

          CE (%) = 100 * discharge_time / charge_time

      This time-ratio form is only valid when the charge and discharge
      CURRENT MAGNITUDES are equal (the standard constant-current cycling
      protocol this app assumes throughout -- a single `current_a` is
      used for both legs). If your protocol uses different charge and
      discharge currents, this simplified form is not applicable; the
      literature-standard full form is CE = 100 * Q_discharge / Q_charge
      (charge extracted / charge injected, from integrating current over
      each leg), which needs a current column for both legs individually
      -- not implemented here since this app currently works from a
      single manually-entered current value.

    Only charge-then-discharge pairs are counted as a "cycle" (a leading
    discharge with no preceding charge, or a trailing charge with no
    following discharge, is dropped rather than guessed at).

    If `current_series_a` (the measured current, A, same length as t_s) is given, CE is
    computed in its general form, CE = 100 * Q_discharge / Q_charge with each Q the
    integral of |I| over its leg, so unequal charge and discharge currents are handled.

    `baseline_cycles`: retention is relative to the mean capacitance of the first this
    many analysable cycles. The first cycle is often unrepresentative (wetting and
    activation), so averaging a few, or starting later, gives a fairer baseline.

    If `cycle_numbers` is supplied (an array the same length as t_s/v_v,
    e.g. an EC-Lab "cycle number" column), segmentation uses
    `segments_from_cycle_column` (authoritative cycle boundaries) instead
    of the peak/trough shape heuristic -- preferred whenever available.
    """
    t_s = np.asarray(t_s, dtype=float)
    v_v = np.asarray(v_v, dtype=float)
    if cycle_numbers is not None:
        segments = segments_from_cycle_column(t_s, v_v, cycle_numbers)
    else:
        segments = detect_charge_discharge_segments(t_s, v_v)

    raw_cycles = []  # (charge_seg, discharge_seg)
    i = 0
    while i < len(segments) - 1:
        a, b = segments[i], segments[i + 1]
        if a.kind == "charge" and b.kind == "discharge":
            raw_cycles.append((a, b))
            i += 2
        else:
            i += 1

    if not raw_cycles:
        raise ValueError(
            "Could not find any charge-then-discharge cycle pairs in this trace. "
            "Cycling-stability analysis needs a continuous multi-cycle trace with "
            "alternating charge/discharge segments -- check the time/voltage "
            "column selection, or that this file actually contains multiple cycles."
        )

    results: list[CycleResult] = []
    caps = []
    for charge_seg, discharge_seg in raw_cycles:
        dis_t = t_s[discharge_seg.start:discharge_seg.end + 1]
        dis_v = v_v[discharge_seg.start:discharge_seg.end + 1]
        dis_t = dis_t - dis_t[0]
        try:
            auto = capacitance_gcd_auto(dis_t, dis_v, current_a, mass_g, r2_threshold=r2_threshold)
            cap = auto["capacitance_f_per_g"]
            method = auto["method"]
        except ValueError:
            cap, method = float("nan"), "could not be analyzed"
        caps.append(cap)

        if current_series_a is not None:
            trapz_fn = getattr(np, "trapezoid", None) or np.trapz
            i_abs = np.abs(np.asarray(current_series_a, dtype=float))
            q_c = float(trapz_fn(i_abs[charge_seg.start:charge_seg.end + 1],
                                 t_s[charge_seg.start:charge_seg.end + 1]))
            q_d = float(trapz_fn(i_abs[discharge_seg.start:discharge_seg.end + 1],
                                 t_s[discharge_seg.start:discharge_seg.end + 1]))
            ce = 100.0 * q_d / q_c if q_c > 0 else float("nan")
        else:
            ce = (100.0 * discharge_seg.duration_s / charge_seg.duration_s
                  if charge_seg.duration_s > 0 else float("nan"))

        results.append(CycleResult(
            cycle_number=len(results) + 1,
            charge_start=charge_seg.start, charge_end=charge_seg.end,
            discharge_start=discharge_seg.start, discharge_end=discharge_seg.end,
            charge_time_s=charge_seg.duration_s, discharge_time_s=discharge_seg.duration_s,
            capacitance_f_per_g=cap, method=method,
            coulombic_efficiency_percent=ce, retention_percent=float("nan"),
        ))

    caps_arr = np.array(caps, dtype=float)
    valid = ~np.isnan(caps_arr)
    if np.any(valid):
        first_valid = float(np.mean(caps_arr[valid][:max(1, int(baseline_cycles))]))
        retention = np.where(valid, 100.0 * caps_arr / first_valid, np.nan)
        for r, ret in zip(results, retention):
            r.retention_percent = float(ret)

    return results
