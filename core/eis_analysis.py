"""
Electrochemical impedance spectroscopy (EIS) analysis.

Pure functions, no Qt imports.
"""
from dataclasses import dataclass
import numpy as np

try:
    from scipy.optimize import least_squares
    _HAVE_SCIPY = True
except ImportError:
    _HAVE_SCIPY = False


def capacitance_from_eis(z_imag_ohm: float, frequency_hz: float, mass_g: float | None = None) -> float:
    """Capacitance from the imaginary part of impedance at a given
    frequency:

        C = -1 / (2 * pi * f * Z'')

    Typically evaluated at the lowest measured frequency to approximate
    near-DC capacitive behavior. z_imag_ohm is expected negative for
    capacitive behavior (standard EIS sign convention: -Im(Z) positive is
    often plotted instead -- check which sign convention your data uses
    before calling this). Returns capacitance in Farads; if mass_g is
    given, returns specific capacitance in F/g instead.
    """
    if frequency_hz <= 0:
        raise ValueError("frequency_hz must be positive")
    if z_imag_ohm == 0:
        raise ValueError("z_imag_ohm cannot be zero (division by zero)")
    if z_imag_ohm > 0:
        raise ValueError(f"Z'' = {z_imag_ohm:g} ohm is positive at {frequency_hz:g} Hz: capacitive "
                         "impedance has a negative imaginary part. Either the Im(Z) column is "
                         "-Im(Z) and the sign setting is wrong, or the response is inductive here.")
    c = -1.0 / (2 * np.pi * frequency_hz * z_imag_ohm)
    if mass_g is not None:
        if mass_g <= 0:
            raise ValueError("mass_g must be positive")
        return c / mass_g
    return c


def equivalent_series_resistance_from_nyquist(z_re_ohm: np.ndarray, z_im_ohm: np.ndarray) -> float:
    """Estimate ESR (ohm) as the real-axis intercept of the Nyquist plot: the
    Z_re value at the point of minimum |Z_im|.

    CAUTION: for a spectrum that traces a full closed semicircle (no
    low-frequency capacitive tail), BOTH ends touch the real axis
    (Z_im ~ 0 at both the high-frequency AND low-frequency ends), and this
    simple global-minimum search can pick the wrong one. If you have the
    frequency array, use `high_frequency_intercept_from_nyquist` instead,
    which restricts the search to the high-frequency portion of the sweep
    where the ESR/high-frequency intercept is conventionally defined. This
    function is kept for cases where frequency isn't available and is a
    simple nearest-point estimate, not a fitted equivalent-circuit
    extraction.
    """
    z_re_ohm = np.asarray(z_re_ohm, dtype=float)
    z_im_ohm = np.asarray(z_im_ohm, dtype=float)
    if len(z_re_ohm) != len(z_im_ohm) or len(z_re_ohm) == 0:
        raise ValueError("z_re_ohm and z_im_ohm must be equal-length, non-empty arrays")
    idx = int(np.argmin(np.abs(z_im_ohm)))
    return float(z_re_ohm[idx])


def high_frequency_intercept_from_nyquist(frequency_hz: np.ndarray, z_re_ohm: np.ndarray,
                                           z_im_ohm: np.ndarray, top_fraction: float = 0.3) -> float:
    """Estimate the HIGH-FREQUENCY real-axis intercept (the conventional
    ESR / R_s value) by restricting the "minimum |Z_im|" search to the
    highest-frequency `top_fraction` of the data points, rather than
    searching the whole spectrum.

    This avoids the ambiguity in `equivalent_series_resistance_from_nyquist`
    for spectra that form a full closed semicircle (which also touches the
    real axis at the LOW-frequency end, at Rs+Rct) -- restricting to the
    high-frequency region ensures the high-frequency intercept (Rs) is the
    one found, matching the standard "ESR is measured at the
    highest-frequency real-axis crossing" convention.

    `top_fraction` = 0.3 means: search only the 30% of points with the
    highest frequency. If your data has very few points, this may include
    only 1-2 points; that's fine since the ESR is a single-point read.
    """
    f = np.asarray(frequency_hz, dtype=float)
    zr = np.asarray(z_re_ohm, dtype=float)
    zi = np.asarray(z_im_ohm, dtype=float)
    if not (len(f) == len(zr) == len(zi)) or len(f) == 0:
        raise ValueError("frequency_hz, z_re_ohm, and z_im_ohm must be equal-length, non-empty arrays")
    if not (0 < top_fraction <= 1):
        raise ValueError("top_fraction must be in (0, 1]")

    n_keep = max(1, int(np.ceil(len(f) * top_fraction)))
    order = np.argsort(-f)  # descending frequency
    hf_idx = order[:n_keep]
    local_idx = hf_idx[np.argmin(np.abs(zi[hf_idx]))]
    return float(zr[local_idx])


# ---------------------------------------------------------------------------
# Ionic conductivity
# ---------------------------------------------------------------------------

def ionic_conductivity_s_per_cm(bulk_resistance_ohm: float, thickness_cm: float,
                                 area_cm2: float) -> float:
    """Ionic conductivity (S/cm) of an electrolyte/gel from a two-electrode
    ion-blocking-cell EIS measurement:

        sigma = L / (R * A)

    where L is the electrolyte thickness/gap (cm), R is the bulk
    resistance (ohm, typically the high-frequency real-axis intercept of
    the Nyquist plot), and A is the electrode contact area (cm^2).

    Source: present verbatim (as eqn 4 / eqn 10 respectively) in two
    independent source PDFs in this project (RSC gel-electrolyte paper;
    Chemical Engineering Journal gel-electrolyte paper), both citing the
    same two-electrode ion-blocking-cell convention.
    """
    if bulk_resistance_ohm <= 0:
        raise ValueError("bulk_resistance_ohm must be positive")
    if thickness_cm <= 0 or area_cm2 <= 0:
        raise ValueError("thickness_cm and area_cm2 must be positive")
    return thickness_cm / (bulk_resistance_ohm * area_cm2)


def bulk_resistance_from_nyquist(z_re_ohm: np.ndarray, z_im_ohm: np.ndarray,
                                  frequency_hz: np.ndarray | None = None) -> float:
    """Estimate the bulk/high-frequency resistance (ohm) for an ionic-
    conductivity calculation as the real-axis intercept -- the Z_re value
    where the Nyquist curve crosses (or comes closest to) Z_im = 0.

    If `frequency_hz` is supplied, uses `high_frequency_intercept_from_nyquist`
    to correctly restrict the search to the high-frequency portion of the
    spectrum (recommended -- avoids ambiguity for closed-semicircle spectra
    that also touch the real axis at the low-frequency end). If frequency
    isn't available, falls back to the simple global-minimum search via
    `equivalent_series_resistance_from_nyquist`, which can be ambiguous in
    that case.
    """
    if frequency_hz is not None:
        return high_frequency_intercept_from_nyquist(frequency_hz, z_re_ohm, z_im_ohm)
    return equivalent_series_resistance_from_nyquist(z_re_ohm, z_im_ohm)


# ---------------------------------------------------------------------------
# Series inductance removal (cable/connector high-frequency artifact)
# ---------------------------------------------------------------------------
#
# A stray series inductance (test-lead/cable/connector geometry, not a
# property of the cell) adds Z_L = j*omega*L in series with everything
# else, which only ever affects the IMAGINARY part of the impedance --
# Re(Z) is untouched by a pure inductor. On a standard Nyquist plot
# (-Im(Z) vs. Re(Z)) this shows up as the trace dipping BELOW the real
# axis at the highest frequencies (an "inductive loop"), since Im(Z)
# becomes positive there instead of the usual negative/capacitive sign.
# This is a well-known, standard EIS artifact -- see e.g. Metrohm/Autolab
# Application Note AN-EIS-004 (already cited in circuit_library.py for
# this app's optional series-L toggle on every preset circuit) and
# BioLogic EC-Lab's own "modified inductor" element (this app's "La",
# also cross-checked against EC-Lab's manual). Subtracting a known/fitted
# L from the raw data is a standard preprocessing step to see the
# underlying (semicircle/diffusion) response without it.

def _count_leading_positive(values_high_to_low_freq: np.ndarray) -> int:
    """How many points, walking down from the highest frequency, are
    consecutively > 0 before the first non-positive one. Shared by
    fit_inductance_from_high_frequency and inductive_point_count so the
    UI's "N points used" diagnostic always matches what the fit itself
    actually used."""
    n = 0
    for val in values_high_to_low_freq:
        if val > 0:
            n += 1
        else:
            break
    return n


def inductive_point_count(frequency_hz: np.ndarray, z_im_ohm: np.ndarray) -> int:
    """How many points fit_inductance_from_high_frequency would use for
    THIS spectrum -- exposed separately so a caller (e.g. the EIS tab's
    auto-detect button) can report it to the user as a fit-confidence
    signal ("fit from only 3 points" is far less trustworthy than "fit
    from 15 points") without duplicating the point-selection logic."""
    f = np.asarray(frequency_hz, dtype=float)
    zi = np.asarray(z_im_ohm, dtype=float)
    if len(f) != len(zi) or len(f) == 0:
        return 0
    order = np.argsort(-f)
    return _count_leading_positive(zi[order])


def fit_inductance_from_high_frequency(frequency_hz: np.ndarray, z_im_ohm: np.ndarray,
                                        min_points: int = 3) -> float:
    """Estimate a series inductance (H) from the portion of the spectrum
    where Im(Z) is POSITIVE -- the genuinely inductive region. A capacitor
    or CPE (0 < n <= 1) can only ever contribute a NEGATIVE imaginary
    part, so a positive Im(Z) cannot be explained by anything else in a
    normal EDLC/pseudocapacitive circuit and is unambiguous evidence of
    inductance. Using a fixed high-frequency fraction instead was tried
    first and rejected: for a small inductance relative to the rest of
    the circuit's own frequency-dependent imaginary contribution, the
    top-N-percent window can still be dominated by the CPE's own
    curvature rather than the inductive signal, producing a badly wrong
    (even wrong-SIGN) fitted L -- confirmed by a synthetic test where
    "top 15% by frequency" recovered L off by more than 10x with the
    wrong sign.

    Only a CONTIGUOUS run of Im(Z) > 0 points starting from the HIGHEST
    frequency is used, not every Im(Z) > 0 point anywhere in the
    spectrum: a genuine inductive artifact is confined to the highest-
    frequency end of a real spectrum, so as soon as a point's Im(Z) drops
    back to <= 0 walking down in frequency, everything past that is
    outside the inductive region. An ISOLATED Im(Z) > 0 point elsewhere
    (e.g. a single noisy point near the low-frequency end, common on a
    real noisy spectrum) is measurement noise, not inductance -- letting
    it into the same zero-intercept regression as the real high-frequency
    points can visibly distort the fitted L (confirmed: a synthetic
    spectrum with 10 genuine high-frequency inductive points plus 4
    scattered low-frequency noise points elsewhere biased the old
    all-points fit measurably versus the true L, and applying that biased
    L then visibly deformed the LOW-frequency part of the corrected curve
    it should never have touched -- this is the "removing inductance
    destroys the curve" failure mode). Restricting to the contiguous
    high-frequency run removes that contamination entirely.

    Once restricted, Im(Z) ~= omega*L is fit as a zero-intercept
    least-squares slope of Im(Z) vs. omega.

    Raises ValueError if fewer than `min_points` CONSECUTIVE points from
    the highest frequency have Im(Z) > 0 -- i.e. this spectrum doesn't
    show a genuine inductive loop (or not enough of one to fit reliably),
    which is itself useful information: don't "remove" an inductance that
    was never actually there.
    """
    f = np.asarray(frequency_hz, dtype=float)
    zi = np.asarray(z_im_ohm, dtype=float)
    if len(f) != len(zi) or len(f) == 0:
        raise ValueError("frequency_hz and z_im_ohm must be equal-length, non-empty arrays")

    # Work in strictly descending-frequency order regardless of how the
    # caller's arrays were ordered, so "contiguous from the highest
    # frequency" is well-defined even if the input isn't pre-sorted.
    order = np.argsort(-f)
    f_sorted = f[order]
    zi_sorted = zi[order]
    n_contiguous = _count_leading_positive(zi_sorted)

    if n_contiguous < min_points:
        raise ValueError(
            f"No inductive loop found (need at least {min_points} CONSECUTIVE points from the "
            f"highest frequency with Im(Z) > 0, found {n_contiguous}) -- this spectrum doesn't "
            "show a high-frequency inductive artifact to remove, or it's too small/noisy to "
            "fit reliably."
        )
    omega = 2 * np.pi * f_sorted[:n_contiguous]
    zi_sel = zi_sorted[:n_contiguous]
    denom = float(np.sum(omega ** 2))
    if denom <= 0:
        raise ValueError("Cannot fit an inductance from a single (or zero-frequency) point")
    return float(np.sum(omega * zi_sel) / denom)


def remove_inductance(frequency_hz: np.ndarray, z_re_ohm: np.ndarray, z_im_ohm: np.ndarray,
                       inductance_h: float) -> tuple[np.ndarray, np.ndarray]:
    """Subtract a series inductance's contribution from measured impedance
    data: Z_corrected = Z_measured - j*omega*L. Re(Z) is returned
    unchanged (a pure inductor has no real part); only Im(Z) is corrected.
    `inductance_h` may be negative (subtracting a negative L adds
    impedance back) -- this function does not assume its sign.
    """
    f = np.asarray(frequency_hz, dtype=float)
    zre = np.asarray(z_re_ohm, dtype=float)
    zim = np.asarray(z_im_ohm, dtype=float)
    if not (len(f) == len(zre) == len(zim)):
        raise ValueError("frequency_hz, z_re_ohm, and z_im_ohm must be equal-length arrays")
    omega = 2 * np.pi * f
    zim_corrected = zim - omega * inductance_h
    return zre.copy(), zim_corrected


def crop_inductive_loop_points(frequency_hz: np.ndarray, z_re_ohm: np.ndarray,
                                z_im_ohm: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Simpler alternative to remove_inductance()/fit_inductance_from_high_
    frequency(): instead of estimating a series inductance L and
    subtracting j*omega*L from every point (which depends on how
    precisely L can be fit -- an imprecise fit was found to visibly
    distort the corrected curve, see remove_inductance's history), this
    just DELETES the contiguous run of points with Im(Z) > 0 starting
    from the highest frequency -- i.e. the actual inductive loop itself
    -- and returns the remaining (freq, z_re, z_im) arrays, shorter than
    the input by however many points were removed. No inductance value
    is estimated or subtracted anywhere, so there's nothing to get
    slightly wrong: every remaining point is untouched raw data.

    This is a legitimate, commonly-used practical approach when the
    inductive loop is a minor cable/connector artifact not worth
    modeling explicitly (as opposed to the "L-" circuit variants in
    circuit_library.py, which fit L as part of a full CNLS circuit fit
    -- appropriate when the inductance itself needs to be reported as a
    result, not just discarded).

    Returns the input arrays UNCHANGED (as copies) if there's no
    contiguous positive run at the highest frequency at all -- i.e. this
    is a safe no-op on a spectrum with no inductive loop, never raises.
    """
    f = np.asarray(frequency_hz, dtype=float)
    zre = np.asarray(z_re_ohm, dtype=float)
    zim = np.asarray(z_im_ohm, dtype=float)
    if not (len(f) == len(zre) == len(zim)):
        raise ValueError("frequency_hz, z_re_ohm, and z_im_ohm must be equal-length arrays")
    if len(f) == 0:
        return f.copy(), zre.copy(), zim.copy()

    order = np.argsort(-f)
    f_sorted, zre_sorted, zim_sorted = f[order], zre[order], zim[order]
    n_drop = _count_leading_positive(zim_sorted)
    return f_sorted[n_drop:].copy(), zre_sorted[n_drop:].copy(), zim_sorted[n_drop:].copy()


# ---------------------------------------------------------------------------
# Kramers-Kronig validity test
# ---------------------------------------------------------------------------
#
# Checks whether a measured EIS spectrum is even PHYSICALLY fittable by any
# causal, linear, time-invariant circuit at all, before spending time
# fitting one specific topology. Source: B.A. Boukamp, "A Linear
# Kronig-Kramers Transform Test for Immittance Data," J. Electrochem. Soc.
# 142(6), 1885-1894 (1995) -- the standard "linear KK test" / measurement-
# model approach also used in NOVA, ZView/RelaxIS, and the open-source
# `pyimpspec`/`impedance.py` packages. The Voigt-chain measurement model
# Z(omega) = R_inf + sum_k[ R_k / (1 + j*omega*tau_k) ] is a GENERIC,
# maximally-flexible causal/linear/stable circuit: with the time constants
# tau_k fixed on a log grid (not fitted), it is LINEAR in R_inf and every
# R_k, so it's solved by one ordinary least-squares call -- no nonlinear
# optimizer, no initial guess, and no assumption about the data's actual
# physical circuit topology. Because this model can already reproduce any
# KK-compliant spectrum arbitrarily well given enough elements, large
# residuals mean the DATA itself is not KK-compliant (drift/non-stationarity
# during the scan, nonlinearity, or instrument artifacts) rather than a
# poor choice of equivalent circuit -- worth checking before trusting any
# specific circuit fit's parameters.
#
# This implements Boukamp's original fixed-M linear KK test, not the later
# automatic mu-criterion element-count selection of Schönleber, Klotz &
# Ivers-Tiffée, "A Method for Improving the Robustness of linear
# Kramers-Kronig Validity Tests," Electrochimica Acta 131, 20-27 (2014) --
# that method chooses M adaptively to avoid both under- and over-fitting;
# here M defaults to a fixed fraction of the number of data points, which
# is simpler but can occasionally under- or over-fit at the extremes (very
# few points, or a very noisy spectrum). Always inspect the returned
# residual-percent arrays for a systematic (non-random) trend vs.
# frequency, not just the single mean/max number, before concluding the
# data has failed.

@dataclass
class KramersKronigResult:
    passed: bool
    mean_residual_percent: float
    max_residual_percent: float
    frequency_hz: np.ndarray           # ascending, matches the *_percent and model_z_* arrays below
    residual_re_percent: np.ndarray
    residual_im_percent: np.ndarray
    model_z_re_ohm: np.ndarray
    model_z_im_ohm: np.ndarray
    num_elements: int
    series_capacitance_f: float = float("nan")   # lin-KK series C (NaN if not included)
    series_inductance_h: float = float("nan")    # lin-KK series L (NaN if not included)
    residual_autocorrelation: float = float("nan")  # lag-1, smaller of real/imag; ~0 for noise
    systematic_trend: bool = False               # residuals follow a smooth trend with frequency


def kramers_kronig_test(frequency_hz: np.ndarray, z_re_ohm: np.ndarray, z_im_ohm: np.ndarray,
                         num_elements: int | None = None,
                         threshold_percent: float = 5.0,
                         add_capacitance: bool = True,
                         add_inductance: bool = True) -> "KramersKronigResult":
    """Linear Kramers-Kronig validity test (Boukamp 1995 measurement-model
    approach) -- see the module comment above for the method and its
    caveats. Fits a Voigt chain with `num_elements` RC elements, time
    constants log-spaced across the measured frequency range, via ordinary
    least squares (linear in R_inf and every R_k), then reports the
    fit residual at every point as a percentage of |Z| at that point.

    `threshold_percent` (default 5%) is a practical interpretation
    threshold, NOT a value from Boukamp's paper -- commonly-cited
    informal guidance in the KK-testing literature treats <1% residuals
    as excellent, ~1-5% as typical/acceptable for a real (not ultra-clean)
    cell, and consistently >5% (especially if the residuals show a
    systematic trend with frequency rather than looking like noise) as a
    sign the measurement itself should be re-checked before trusting any
    circuit fit against it.

    `add_capacitance` / `add_inductance` put a series capacitor and inductor in front
    of the Voigt chain (the lin-KK formulation of Schönleber et al., 2014). Without the
    capacitor, a supercapacitor's low-frequency capacitive line -- which grows without
    limit as f -> 0 -- cannot be represented by any finite set of RC elements, and a
    perfectly valid spectrum fails the test. Without the inductor, cable/cell inductance
    at high frequency does the same. Both terms are linear, so the fit stays a single
    least-squares solve. The regression is weighted by 1/|Z| (Boukamp's modulus
    weighting) so that small-|Z| high-frequency points count as much as large ones.

    Raises ValueError if the three arrays aren't equal-length or there are
    fewer than 5 points (too few to say anything meaningful).
    """
    f = np.asarray(frequency_hz, dtype=float)
    zre = np.asarray(z_re_ohm, dtype=float)
    zim = np.asarray(z_im_ohm, dtype=float)
    if not (len(f) == len(zre) == len(zim)):
        raise ValueError("frequency_hz, z_re_ohm, and z_im_ohm must be equal-length arrays")
    if len(f) < 5:
        raise ValueError("Kramers-Kronig test needs at least 5 frequency points")

    order = np.argsort(f)
    f_sorted = f[order]
    zre_sorted = zre[order]
    zim_sorted = zim[order]
    omega = 2.0 * np.pi * f_sorted

    def solve(m):
        tau = np.logspace(np.log10(1.0 / omega[-1]), np.log10(1.0 / omega[0]), m)
        w_tau = omega[:, None] * tau[None, :]        # (N, M)
        denom = 1.0 + w_tau ** 2
        a_re = 1.0 / denom                            # real-part contribution of each Voigt element
        a_im = -w_tau / denom                         # imaginary-part contribution of each Voigt element
        n = len(f_sorted)
        extra = int(add_capacitance) + int(add_inductance)
        design = np.zeros((2 * n, 1 + m + extra))
        design[:n, 0] = 1.0                           # R_inf only contributes to the real part
        design[:n, 1:1 + m] = a_re
        design[n:, 1:1 + m] = a_im
        col = 1 + m
        if add_capacitance:
            design[n:, col] = -1.0 / omega            # Im of 1/(jωC) = -(1/C)/ω, linear in 1/C
            col += 1
        if add_inductance:
            design[n:, col] = omega                   # Im of jωL = ωL
        coeffs, *_ = np.linalg.lstsq(design * weights[:, None], target * weights, rcond=None)
        return design, coeffs

    target = np.concatenate([zre_sorted, zim_sorted])
    z_mag = np.sqrt(zre_sorted ** 2 + zim_sorted ** 2)
    z_mag = np.where(z_mag == 0, np.finfo(float).eps, z_mag)
    weights = np.concatenate([1.0 / z_mag, 1.0 / z_mag])

    if num_elements is None:
        num_elements = max(3, len(f) - 2)
    design, coeffs = solve(num_elements)
    model = design @ coeffs
    n = len(f_sorted)
    model_re = model[:n]
    model_im = model[n:]
    series_c = float("nan")
    series_l = float("nan")
    col = 1 + num_elements
    if add_capacitance:
        series_c = float(1.0 / coeffs[col]) if coeffs[col] > 0 else float("inf")
        col += 1
    if add_inductance:
        series_l = float(coeffs[col])
    resid_re_pct = (zre_sorted - model_re) / z_mag * 100.0
    resid_im_pct = (zim_sorted - model_im) / z_mag * 100.0
    all_resid = np.concatenate([resid_re_pct, resid_im_pct])

    # Random measurement noise leaves residuals that jump about from one frequency to
    # the next (lag-1 autocorrelation near 0). Drift during the sweep leaves a smooth
    # trend (autocorrelation near 1) that can stay under the pass threshold, so flag
    # it separately. 0.5 separated drifting from valid synthetic spectra cleanly
    # (0.66-0.91 vs. -0.15-0.11); it is a heuristic, not a literature value.
    def lag1(x):
        x = x - np.mean(x)
        den = float(np.sum(x * x))
        return float(np.sum(x[1:] * x[:-1]) / den) if den > 0 else 0.0
    r1 = min(lag1(resid_re_pct), lag1(resid_im_pct))
    trend = bool(r1 > 0.5 and np.max(np.abs(all_resid)) > 0.5)

    return KramersKronigResult(
        passed=bool(np.max(np.abs(all_resid)) <= threshold_percent),
        mean_residual_percent=float(np.mean(np.abs(all_resid))),
        max_residual_percent=float(np.max(np.abs(all_resid))),
        frequency_hz=f_sorted,
        residual_re_percent=resid_re_pct,
        residual_im_percent=resid_im_pct,
        model_z_re_ohm=model_re,
        model_z_im_ohm=model_im,
        num_elements=num_elements,
        series_capacitance_f=series_c,
        series_inductance_h=series_l,
        residual_autocorrelation=r1,
        systematic_trend=trend,
    )


# ---------------------------------------------------------------------------
# Equivalent circuit fitting (complex nonlinear least squares)
# ---------------------------------------------------------------------------
#
# The element formulas and the ~100-circuit preset library (Randles
# variants, blocking electrodes, two/three time-constant circuits, finite
# Warburg Wo/Ws, the de Levie transmission-line/porous-electrode model,
# and Gerischer elements) live in core/circuit_library.py, which documents
# where each formula convention was verified from. This module just wires
# that generic tree-based circuit engine into the CNLS (complex nonlinear
# least-squares) fitting routine and the EquivalentCircuitFitResult shape
# the rest of the app already expects.

from . import circuit_library as _cl

CIRCUIT_MODELS = _cl.all_circuit_names()
CIRCUIT_DISPLAY_NAMES = {name: spec.display for name, spec in _cl.CIRCUITS.items()}
CIRCUIT_CATEGORIES = {name: spec.category for name, spec in _cl.CIRCUITS.items()}


@dataclass
class EquivalentCircuitFitResult:
    model: str
    params: dict            # fitted parameter values, keyed by name
    param_errors: dict      # 1-sigma standard errors from the covariance estimate (or NaN if unavailable)
    chi_squared: float
    reduced_chi_squared: float
    z_fit_re: np.ndarray
    z_fit_im: np.ndarray
    warnings: list = None   # human-readable per-parameter warnings, e.g. a parameter pinned at its search bound
    weighting: str = "modulus"
    rel_rms_percent: float = float("nan")   # RMS of residual / |Z_data|, in % -- unit-free fit quality
    aicc: float = float("nan")              # corrected Akaike criterion: lower = better, penalises parameters
    bic: float = float("nan")
    n_params: int = 0

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []

    @property
    def display_name(self) -> str:
        return CIRCUIT_DISPLAY_NAMES.get(self.model, self.model)


GLOBAL_STARTS = 24          # Latin-hypercube starts of the multistart global stage
GLOBAL_SHORT_NFEV = 60      # evaluations per global start before ranking
GLOBAL_POLISH = 6           # best global starts polished to convergence
GLOBAL_STARTS_SEED = 20261223
HOP_STARTS = 8              # basin-hopping perturbations per round
HOP_DECADES = 1.0           # basin-hopping perturbation range (decades)
HOP_ROUNDS = 3              # rounds while the best fit keeps improving
HOP_CENTRES = 3             # distinct minima to hop around


def fit_equivalent_circuit(frequency_hz: np.ndarray, z_re_ohm: np.ndarray, z_im_ohm: np.ndarray,
                            model: str = "randles1_Q_none",
                            max_nfev: int | None = None,
                            multistart: bool = True,
                            weighting: str = "modulus",
                            global_search: bool = True) -> EquivalentCircuitFitResult:
    """Fit a Nyquist spectrum to one circuit from the core.circuit_library
    preset library via complex nonlinear least squares (scipy.optimize.
    least_squares on the STACKED real+imaginary residuals simultaneously --
    not two independent real/imaginary fits).

    `model`: any name in CIRCUIT_MODELS (~110 circuits; see
    core/circuit_library.py for the full library and its categories). Use
    `auto_fit_equivalent_circuit` to try many of them and keep the best fit
    instead of picking one by hand.

    z_im_ohm should be the signed imaginary part of impedance as measured
    (commonly negative for capacitive systems) -- this function does not
    flip signs for you; check your data's convention first.

    `multistart` (default True): a global search -- 24 Latin-hypercube starts over the
    whole parameter window, the best 6 polished, then basin hopping around the 3 best
    distinct minima (seeded, so a fit is reproducible) -- plus the older rescaled seeds.
    Single-start fits (`multistart=False`) landed in local minima for CPE + finite-Warburg
    Randles circuits, two-stage transmission lines and two-branch supercapacitor circuits.
    `global_search=False` keeps only the older, cheaper multistart (auto-fit's shortlist).

    Older multistart part: also tries the heuristic guess with its
    Y0/B/C-kind parameters (CPE admittance, Warburg length, capacitance --
    the parameters most prone to landing an order of magnitude off, since
    several of them can independently produce "capacitive-like" behavior
    toward low frequency and are easily confused for each other from a
    single cold start) scaled by a few different multipliers, and keeps
    whichever converges to the lowest residual. A full multistart fit takes a few
    seconds, so auto-fit's ~110-circuit screening pass uses `multistart=False` and
    instead approximates multi-start by trying many circuit TOPOLOGIES.

    `weighting`: "modulus" (default) divides each residual by |Z| of the data point, so
    every frequency counts by its RELATIVE error. "unit" is plain unweighted least
    squares, where the large-|Z| low-frequency points dominate and the high-frequency
    semicircle barely affects the fit. With modulus weighting, chi-squared is
    dimensionless (about the squared relative error), so it can be compared between
    spectra measured in mΩ and in kΩ.

    Requires scipy. Initial parameter guesses are constructed heuristically
    from the data (see circuit_library.initial_guess_and_bounds) -- for
    difficult/noisy spectra a single run can still converge to a local
    minimum; `multistart=True` mitigates but does not eliminate this.
    """
    if not _HAVE_SCIPY:
        raise ImportError("scipy is required for equivalent circuit fitting "
                           "(pip install scipy)")
    f = np.asarray(frequency_hz, dtype=float)
    zr = np.asarray(z_re_ohm, dtype=float)
    zi = np.asarray(z_im_ohm, dtype=float)
    if not (len(f) == len(zr) == len(zi)):
        raise ValueError("frequency_hz, z_re_ohm, and z_im_ohm must be the same length")
    if len(f) < 4:
        raise ValueError("Need at least 4 frequency points for a stable circuit fit")
    if np.any(f <= 0):
        raise ValueError("frequency_hz must be strictly positive")
    if not (np.all(np.isfinite(zr)) and np.all(np.isfinite(zi))):
        raise ValueError("Impedance data contain NaN or infinite values")

    try:
        spec = _cl.get_circuit(model)
    except KeyError:
        raise ValueError(f"Unknown circuit '{model}'. Choose from core.circuit_library.CIRCUIT_MODELS.")

    omega = 2 * np.pi * f
    param_names = spec.param_order
    param_kinds = spec.param_kinds
    # Sign check for circuits without an inductor: their Im(Z) is negative at every frequency,
    # so data that are mostly positive were almost certainly given as -Im(Z).
    if "L" not in param_kinds.values() and np.mean(zi > 0) > 0.8:
        raise ValueError(
            "More than 80 % of the points have a positive imaginary part, which a circuit with "
            "no inductor cannot produce. The column is most likely -Im(Z): set the Im(Z) sign "
            "option to 'negate' (or pass the signed Im(Z)) and fit again.")
    x0, bounds_lo, bounds_hi = _cl.initial_guess_and_bounds(spec, f, zr)
    if len(f) * 2 < len(param_names):
        raise ValueError(
            f"Circuit '{spec.display}' has {len(param_names)} free parameters -- need at "
            f"least {(len(param_names) + 1) // 2} frequency points, got {len(f)}."
        )

    if weighting == "modulus":
        w = 1.0 / np.maximum(np.hypot(zr, zi), 1e-300)
    elif weighting == "unit":
        w = np.ones_like(zr)
    else:
        raise ValueError("weighting must be 'modulus' or 'unit'")

    def residuals(x):
        params = dict(zip(param_names, x))
        z_model = _cl.evaluate_circuit(spec.tree, omega, params)
        return np.concatenate([(z_model.real - zr) * w, (z_model.imag - zi) * w])

    candidate_x0s = [x0]
    if multistart:
        rescale_kinds = ("Y0", "B", "C")
        for factor in (0.1, 10.0, 0.01, 100.0):
            candidate = [
                float(np.clip(v * factor, lo, hi)) if param_kinds[name] in rescale_kinds else v
                for name, v, lo, hi in zip(param_names, x0, bounds_lo, bounds_hi)
            ]
            candidate_x0s.append(candidate)

    def unweighted(x):
        params = dict(zip(param_names, x))
        z_model = _cl.evaluate_circuit(spec.tree, omega, params)
        return np.concatenate([(z_model.real - zr), (z_model.imag - zi)])

    # Parameters span many decades (capacitances ~1e-8 F next to resistances ~1e4 Ω), so
    # the optimizer works in units of each parameter's starting value; with the default
    # unit scaling the same spectrum in kΩ instead of Ω converged to a visibly worse fit.
    def x_scale_for(x):
        return np.maximum(np.abs(np.asarray(x, dtype=float)), 1e-12)

    best_result = None
    polished = []
    if multistart and global_search:
        # Global stage: log-uniform starts over +-2 decades for every scale parameter except
        # Rs (the high-frequency intercept seeds it reliably) and uniform CPE/Havriliak
        # exponents. Rescaling only Y0/B/C of one heuristic seed misses basins in which a
        # resistance or an exponent starts on the wrong side (e.g. Rct collapsing to ~0 with a
        # finite-Warburg CPE circuit). Each start gets a short fit; the best few are polished.
        rng = np.random.default_rng(GLOBAL_STARTS_SEED)
        lo_a, hi_a = np.asarray(bounds_lo, float), np.asarray(bounds_hi, float)
        x0_a = np.asarray(x0, float)
        n_s = GLOBAL_STARTS
        inside_lo, inside_hi = lo_a.copy(), hi_a.copy()     # strictly inside the finite bounds
        fin_lo, fin_hi = np.isfinite(lo_a), np.isfinite(hi_a)
        inside_lo[fin_lo] += 1e-9 * np.abs(lo_a[fin_lo])
        inside_hi[fin_hi] -= 1e-9 * np.abs(hi_a[fin_hi])
        u = (rng.permuted(np.tile(np.arange(n_s), (len(x0_a), 1)), axis=1).T
             + rng.random((n_s, len(x0_a)))) / n_s          # Latin hypercube in [0, 1)
        scored = []
        for row in u:
            cand = x0_a.copy()
            for j, name in enumerate(param_names):
                kind = param_kinds[name]
                if name == "Rs":
                    continue
                if kind in ("n", "gamma"):
                    cand[j] = lo_a[j] + (hi_a[j] - lo_a[j]) * (0.35 + 0.65 * row[j])
                elif np.isfinite(lo_a[j]) and np.isfinite(hi_a[j]) and lo_a[j] < 0:
                    cand[j] = lo_a[j] + (hi_a[j] - lo_a[j]) * row[j]
                elif x0_a[j] > 0:
                    decades = 3.0 if kind == "R" else 2.0
                    cand[j] = x0_a[j] * 10.0 ** (decades * (2.0 * row[j] - 1.0))
            cand = np.clip(cand, inside_lo, inside_hi)
            try:
                r = least_squares(residuals, cand, bounds=(bounds_lo, bounds_hi),
                                  max_nfev=GLOBAL_SHORT_NFEV, x_scale=x_scale_for(cand))
            except (ValueError, FloatingPointError):
                continue
            if np.all(np.isfinite(r.fun)):
                scored.append((float(np.sum(r.fun ** 2)), list(r.x)))
        scored.sort(key=lambda item: item[0])
        candidate_x0s.extend(x for _, x in scored[:GLOBAL_POLISH])

    for candidate in candidate_x0s:
        starts = [candidate]
        if weighting != "unit":
            # The weighted cost surface has more local minima far from the heuristic
            # guess; an unweighted pre-fit lands near the right basin first. Both starts
            # are polished on the weighted cost and the better one is kept.
            pre = least_squares(unweighted, candidate, bounds=(bounds_lo, bounds_hi),
                                max_nfev=max_nfev, x_scale=x_scale_for(candidate))
            starts.append(list(pre.x))
        for start in starts:
            r = least_squares(residuals, start, bounds=(bounds_lo, bounds_hi), max_nfev=max_nfev,
                              x_scale=x_scale_for(start))
            polished.append(r)
            if best_result is None or float(np.sum(r.fun ** 2)) < float(np.sum(best_result.fun ** 2)):
                best_result = r
    if multistart and global_search:
        # Hop around the few best DISTINCT minima, not only the best: the lowest minimum found
        # so far is sometimes the wrong basin (one RQ stage standing in for the Warburg) while
        # the right one lies next to the runner-up.
        distinct = []
        for r in sorted(polished, key=lambda q: float(np.sum(q.fun ** 2))):
            c = float(np.sum(r.fun ** 2))
            if all(abs(c - float(np.sum(d.fun ** 2))) > 1e-3 * max(c, 1e-300) for d in distinct):
                distinct.append(r)
            if len(distinct) == HOP_CENTRES:
                break
    else:
        distinct = []
    best_cost = float(np.sum(best_result.fun ** 2))
    for seed_result in distinct:
        # Basin hopping around this minimum: perturb every free parameter except Rs by up to
        # +-HOP_DECADES (exponents by +-0.15), short fits, polish the best two; repeat while it
        # improves. Escapes nearby minima in which two similar stages share the work wrongly.
        local_best, local_cost = seed_result, float(np.sum(seed_result.fun ** 2))
        for _round in range(HOP_ROUNDS):
            centre = np.asarray(local_best.x, float)
            hops = []
            for _ in range(HOP_STARTS):
                cand = centre.copy()
                for j, name in enumerate(param_names):
                    kind = param_kinds[name]
                    if name == "Rs":
                        continue
                    if kind in ("n", "gamma"):
                        cand[j] = centre[j] + rng.uniform(-0.15, 0.15)
                    elif centre[j] > 0:
                        cand[j] = centre[j] * 10.0 ** rng.uniform(-HOP_DECADES, HOP_DECADES)
                cand = np.clip(cand, inside_lo, inside_hi)
                try:
                    r = least_squares(residuals, cand, bounds=(bounds_lo, bounds_hi),
                                      max_nfev=GLOBAL_SHORT_NFEV, x_scale=x_scale_for(cand))
                except (ValueError, FloatingPointError):
                    continue
                if np.all(np.isfinite(r.fun)):
                    hops.append((float(np.sum(r.fun ** 2)), r.x))
            hops.sort(key=lambda item: item[0])
            improved = False
            for _, xh in hops[:2]:
                r = least_squares(residuals, xh, bounds=(bounds_lo, bounds_hi), max_nfev=max_nfev,
                                  x_scale=x_scale_for(xh))
                cost = float(np.sum(r.fun ** 2))
                if cost < local_cost * (1.0 - 1e-6):
                    local_best, local_cost, improved = r, cost, True
            if not improved:
                break
        if local_cost < best_cost:
            best_result, best_cost = local_best, local_cost
    result = best_result
    # Interchangeable stages come back in either order; fix their labels (fastest first).
    perm = _cl.stage_permutation(spec, result.x)
    if perm != list(range(len(perm))):
        result.x = result.x[perm]
        result.jac = result.jac[:, perm]
        if getattr(result, "active_mask", None) is not None:
            result.active_mask = result.active_mask[perm]

    params = dict(zip(param_names, result.x))

    # Approximate parameter standard errors from the Jacobian (linearized
    # covariance estimate) -- reported as NaN if the Jacobian is singular
    # or under-determined, rather than a misleadingly precise-looking number.
    try:
        jac = result.jac
        residual_variance = float(np.sum(result.fun ** 2)) / max(len(result.fun) - len(x0), 1)
        cov = np.linalg.inv(jac.T @ jac) * residual_variance
        diag = np.diag(cov)
        # A negative diagonal means an ill-conditioned/near-singular
        # covariance (common for an overfit or poorly-identified circuit)
        # -- report NaN for that parameter's error rather than let sqrt
        # warn on a negative input; NaN is the correct "unavailable" value
        # either way, this just keeps the warning from firing on the
        # expected case.
        errors = np.where(diag >= 0, np.sqrt(np.clip(diag, 0, None)), np.nan)
        param_errors = dict(zip(param_names, errors))
    except (np.linalg.LinAlgError, ValueError):
        param_errors = {name: float("nan") for name in param_names}

    chi_sq = float(np.sum(result.fun ** 2))
    dof = max(len(result.fun) - len(x0), 1)
    reduced_chi_sq = chi_sq / dof
    n_obs, k = len(result.fun), len(x0)
    rss = max(chi_sq, 1e-300)
    aic = n_obs * np.log(rss / n_obs) + 2 * k
    aicc = aic + (2 * k * (k + 1) / (n_obs - k - 1) if n_obs - k - 1 > 0 else np.inf)
    bic = n_obs * np.log(rss / n_obs) + k * np.log(n_obs)
    z_fit_tmp = _cl.evaluate_circuit(spec.tree, omega, dict(zip(param_names, result.x)))
    rel = np.abs(z_fit_tmp - (zr + 1j * zi)) / np.maximum(np.hypot(zr, zi), 1e-300)
    rel_rms = float(100.0 * np.sqrt(np.mean(rel ** 2)))

    z_fit = _cl.evaluate_circuit(spec.tree, omega, params)

    # Bound-pinning diagnostic: scipy's least_squares reports which bounds
    # are actually ACTIVE at the solution (result.active_mask: -1 = pinned
    # at lower bound, 1 = pinned at upper bound, 0 = free). A parameter
    # pinned at its lower bound almost always means the optimizer is
    # trying to SUPPRESS an element the model can't actually use to
    # explain the data -- most commonly a Warburg element fit against
    # data whose low-frequency shape it cannot represent (see the "which
    # Warburg element for a supercapacitor" note in circuit_library.py) --
    # not a successful measurement of a genuinely tiny quantity. Surfacing
    # this explicitly means a "vanished" Warburg is reported as a modeling
    # mismatch instead of silently showing a small/strange fitted number.
    warnings_list = []
    active_mask = getattr(result, "active_mask", np.zeros(len(param_names)))
    for name, val, active in zip(param_names, result.x, active_mask):
        if active < 0:
            warnings_list.append(
                f"'{name}' is pinned at its lower search bound ({val:.4g}) -- this usually "
                f"means the model doesn't actually need this element to explain the data "
                f"(common for a Warburg element fit against data whose shape it can't "
                f"represent), not that you've precisely measured a tiny value."
            )
        elif active > 0:
            # A CPE exponent 'n' pinned at its upper bound (1.0) is a
            # DIFFERENT situation than any other parameter hitting a
            # search-bound ceiling: n=1 is not an arbitrary numerical
            # limit, it is the exact, physically well-defined point at
            # which a CPE IS a plain capacitor (Z = 1/(Y0*(jw)^n) with
            # n=1 reduces exactly to Z = 1/(jw*Y0), i.e. an ideal
            # capacitor -- see circuit_library.py's own CPE-reduces-to-C
            # self-consistency test). This is the fit correctly reporting
            # "this element behaves ideally here," not the optimizer
            # struggling against an artificial wall -- phrased separately
            # so it reads as a finding, not a caution, especially since a
            # circuit with a plain-C sibling for this exact element may
            # not always exist among the circuits actually tried.
            if param_kinds.get(name) == "n" and val >= 0.999:
                warnings_list.append(
                    f"'{name}' = {val:.4g} -- this branch's CPE has settled at n=1, i.e. it "
                    f"behaves as an IDEAL capacitor here (a CPE with n=1 is mathematically "
                    f"identical to a plain capacitor). This is a legitimate fit result, not an "
                    f"optimizer failure -- if a plain-capacitor variant of this circuit is "
                    f"available in the library, it will fit equally well with one fewer "
                    f"parameter and no such note."
                )
            else:
                warnings_list.append(
                    f"'{name}' is pinned at its upper search bound ({val:.4g}) -- the optimizer "
                    f"hit an artificial ceiling rather than a true optimum; treat this value with "
                    f"caution."
                )

    # Resistance-overestimation diagnostic: this catches a DIFFERENT, more
    # dangerous failure mode than bound-pinning above -- one where the
    # optimizer converges to a genuine (non-boundary) local optimum that's
    # still wildly unphysical. Reproduced directly: fitting a circuit with
    # NO Warburg/diffusion element to data that has a real low-frequency
    # diffusion tail which hasn't fully resolved within the measured
    # frequency range returned Rct = 4447 Ohm for a true value of 50 Ohm
    # (89x) -- with NO bound-pinning warning, since 4447 was nowhere near
    # any search-bound ceiling. Physically: without a Warburg term, the
    # only way an Rct||CPE branch can mimic a still-rising (not yet
    # saturated) low-frequency curve is to push Rct far beyond the
    # semicircle's actual diameter, moving the RC knee below the measured
    # range entirely. A resistance parameter that's wildly larger than the
    # data's own real-axis span is the concrete, checkable signature of
    # this -- a genuinely large, well-resolved Rct instead lands close to
    # (not many multiples of) the measured span (verified: ratio ~1.0 for
    # a correct large-Rct fit vs. ~32x for the reproduced failure above).
    # Rleak is excluded: it is DESIGNED to be much larger than the span
    # (see the Rleak-specific initial-guess heuristic in
    # circuit_library.initial_guess_and_bounds), so this ratio doesn't
    # apply to it.
    r_span = float(np.max(zr) - np.min(zr)) if len(zr) else 0.0
    if r_span > 0:
        OVERESTIMATE_FACTOR = 20.0
        for name, val in params.items():
            if param_kinds.get(name) == "R" and name != "Rleak" and val > OVERESTIMATE_FACTOR * r_span:
                warnings_list.append(
                    f"'{name}' = {val:.4g} Ω is over {OVERESTIMATE_FACTOR:.0f}x the "
                    f"measured real-axis span ({r_span:.4g} Ω) -- this is the signature of "
                    f"a circuit missing an element it needs (most often a Warburg/diffusion "
                    f"element) to explain a low-frequency feature that hasn't fully resolved "
                    f"within your measured frequency range, not a genuine measurement. Try a "
                    f"circuit with a Warburg element (e.g. the Supercapacitor category) or "
                    f"extend the measurement to lower frequency."
                )

    # Systematic-misfit diagnostic: with relative residuals a correct model sits near
    # the measurement noise (typically well under 2 %). A wrong topology -- most often
    # one missing a diffusion element -- leaves residuals of 10 % or more, and its
    # resistances are then not physical values even when no bound is hit.
    MISFIT_PERCENT = 5.0
    if rel_rms > MISFIT_PERCENT:
        warnings_list.append(
            f"The fit misses the data by {rel_rms:.1f} % of |Z| on average (RMS) -- this circuit "
            f"does not describe the spectrum, so its fitted values (resistances especially) "
            f"are not reliable. Try a circuit with a Warburg/diffusion element or compare "
            f"against auto-fit."
        )

    return EquivalentCircuitFitResult(
        model=model, params=params, param_errors=param_errors,
        chi_squared=chi_sq, reduced_chi_squared=reduced_chi_sq,
        z_fit_re=z_fit.real, z_fit_im=z_fit.imag, warnings=warnings_list,
        weighting=weighting, rel_rms_percent=rel_rms, aicc=float(aicc), bic=float(bic),
        n_params=k,
    )


def auto_fit_equivalent_circuit(
    frequency_hz: np.ndarray, z_re_ohm: np.ndarray, z_im_ohm: np.ndarray,
    models: list[str] | None = None,
    progress_callback=None,
) -> tuple[EquivalentCircuitFitResult, list[tuple[str, EquivalentCircuitFitResult | None, str | None]]]:
    """Try every circuit topology in `models` (default: ALL ~100 circuits
    in core.circuit_library) against the same spectrum and return the best
    fit by reduced chi-squared, along with the full attempt log so the
    choice is never hidden -- each entry is
    (model_name, result_or_None, error_or_None).

    This is a practical stand-in for true multi-start global optimization:
    instead of retrying one topology from many random starting points, it
    tries many DIFFERENT plausible circuit topologies (which is usually the
    more relevant ambiguity for real electrode/electrolyte systems) and
    reports which one the data best supports. Candidates are ranked by AICc (the
    small-sample corrected Akaike information criterion), which rewards fit quality and
    penalises extra parameters, so a more complex circuit has to earn its place. It is still a single
    heuristic-initial-guess nonlinear least squares run per topology, so a
    "best" result here is best among the models tried, not a guarantee of
    the true global optimum -- always check the overlay plot, not just the
    ranked chi-squared table.

    Models with more free parameters will often fit numerically better even
    when not physically more correct (over-fitting) -- the results list
    reports the parameter count for each model alongside reduced chi-squared
    so this trade-off is visible, not just the winner.

    Each of the ~100 screening fits is run with a bounded `max_nfev` (fast
    but slightly less converged); once the best candidate is identified,
    it is re-fit once more with no iteration cap so the FINAL reported
    result/overlay is fully converged, not just "best of a quick pass."
    `progress_callback(done, total, model_name)`, if given, is called after
    each screening fit -- lets a caller show progress on a ~100-circuit
    sweep instead of the UI appearing to hang.
    """
    candidates = models or CIRCUIT_MODELS
    attempts: list[tuple[str, EquivalentCircuitFitResult | None, str | None]] = []
    screening_max_nfev = 60
    for i, m in enumerate(candidates):
        try:
            r = fit_equivalent_circuit(frequency_hz, z_re_ohm, z_im_ohm, model=m,
                                        max_nfev=screening_max_nfev, multistart=False)
            attempts.append((m, r, None))
        except (ValueError, ImportError, RuntimeError) as e:
            attempts.append((m, None, str(e)))
        if progress_callback is not None:
            progress_callback(i + 1, len(candidates), m)

    successful = [(m, r) for m, r, err in attempts if r is not None]
    if not successful:
        errs = "; ".join(f"{m}: {err}" for m, r, err in attempts if err)
        raise ValueError(f"No circuit model could be fit to this data. Attempts failed: {errs}")

    # The screening chi-squared above is a FAST fit (max_nfev=60, no
    # multistart) and can be noisy specifically for near-degenerate
    # models -- e.g. two circuits differing only by a redundant CPE-vs-
    # plain-element choice are mathematically capable of fitting EQUALLY
    # well (a CPE with n=1 is identical to a plain capacitor), but the
    # fast screening pass doesn't reliably find that for the more
    # constrained variant. Re-fit a short list of the best-screening
    # candidates with full multistart (capped, so this stays cheap even
    # when screening ~100 circuits) before comparing, rather than
    # trusting the raw screening numbers for the tie-break below --
    # otherwise a genuinely-tied simpler/unpinned model can look
    # artificially worse than a redundant, pinned one purely because its
    # fast screening fit got unlucky. This reproduces and fixes a real
    # report where a QQ-only two-stage circuit kept winning auto-detect
    # over its CQ sibling (added specifically to avoid the QQ variant's
    # pinned-bound warning) even after CQ was registered.
    # Rank by AICc, not chi-squared: chi-squared can only fall as parameters are added,
    # so ranking by it systematically picks the most complex circuit in the library.
    successful.sort(key=lambda mr: mr[1].aicc)
    shortlist = successful[:min(8, len(successful))]
    refit = {}
    for m, r in shortlist:
        try:
            refit[m] = fit_equivalent_circuit(frequency_hz, z_re_ohm, z_im_ohm, model=m, multistart=True,
                                              global_search=False)
        except (ValueError, RuntimeError):
            refit[m] = r  # keep the screening result if the refit itself fails

    # Models within 2 AICc units of the best are statistically indistinguishable
    # (Burnham & Anderson's rule of thumb); among those prefer one with no parameter
    # pinned at a bound, then the fewest parameters, then the lowest AICc.
    best_aicc = min(r.aicc for r in refit.values())
    competitive = [r for r in refit.values() if r.aicc <= best_aicc + 2.0]
    unpinned = [r for r in competitive if not any("pinned at" in w for w in r.warnings)]
    best_screen = min(unpinned or competitive, key=lambda r: (r.n_params, r.aicc))
    attempts = [(m, refit.get(m, r), err) for m, r, err in attempts]
    # Final polish: one more independent multistart re-fit of the winner
    # -- cheap (one circuit), and multistart's randomized restarts mean
    # this occasionally finds an even better optimum than the shortlist pass.
    best = fit_equivalent_circuit(frequency_hz, z_re_ohm, z_im_ohm, model=best_screen.model,
                                   multistart=True)
    attempts = [(m, best, err) if m == best_screen.model and r is not None else (m, r, err)
                for m, r, err in attempts]
    return best, attempts

