"""
Cyclic voltammetry (CV) analysis.

Pure functions, no Qt imports.
"""
import numpy as np


def total_capacitance_from_cv(voltage_v: np.ndarray, current_a: np.ndarray,
                               scan_rate_v_per_s: float,
                               voltage_window_v: float | None = None) -> float:
    """TOTAL (non-normalized) capacitance in Farads from one full CV cycle:

        C = INTEGRAL[I dV] / (2 * scan_rate * dV)

    Same enclosed-loop integral as `capacitance_from_cv`, but without
    dividing by mass -- this is the shared basis for gravimetric (F/g),
    areal (F/cm2), and volumetric (F/cm3) capacitance alike: divide the
    returned value by mass (g), electrode area (cm2), or electrode
    volume (cm3) respectively to get whichever normalized quantity is
    wanted, rather than duplicating this integral three times.

    `voltage_v`/`current_a` should be one closed cycle (forward + reverse
    sweep), aligned arrays; current in amps. `voltage_window_v` defaults to
    max(v) - min(v) of the supplied cycle.
    """
    _check_scan_rate(scan_rate_v_per_s)
    voltage_v = np.asarray(voltage_v, dtype=float)
    enclosed_area, _n = loop_area_per_cycle(voltage_v, current_a)  # units: A*V

    dv = voltage_window_v if voltage_window_v is not None else (np.max(voltage_v) - np.min(voltage_v))
    if not np.isfinite(dv) or dv <= 0:
        raise ValueError("voltage_window_v must be positive")

    return enclosed_area / (2.0 * scan_rate_v_per_s * dv)


def _check_scan_rate(scan_rate_v_per_s):
    if not (np.isfinite(scan_rate_v_per_s) and scan_rate_v_per_s > 0):
        raise ValueError("scan_rate_v_per_s must be positive")


def loop_area_per_cycle(voltage_v: np.ndarray, current_a: np.ndarray) -> tuple[float, int]:
    """(|closed-loop integral of I dV| per cycle, number of cycles) of a CV trace.

    The trace is closed (last point joined to the first) if it is not already. Stacked
    cycles enclose the loop once per cycle, so the area is divided by the number of closed
    cycles: the total potential travelled / (2 x window), rounded, confirmed by
    `count_cycles` (sweep reversals over >= 20 % of the window, robust to noise). A trace
    that sweeps in one direction only is not a loop and is refused.
    """
    v = np.asarray(voltage_v, dtype=float)
    i = np.asarray(current_a, dtype=float)
    if len(v) != len(i):
        raise ValueError("voltage_v and current_a must be the same length")
    if len(v) < 3:
        raise ValueError("Need at least 3 points to integrate a cycle")
    if not (np.all(np.isfinite(v)) and np.all(np.isfinite(i))):
        raise ValueError("Voltage/current contain NaN or infinite values")
    window = float(np.max(v) - np.min(v))
    if window <= 0:
        raise ValueError("The potential does not change; this is not a CV cycle")
    sweeps = count_cycles(v)
    if sweeps < 1.0:
        raise ValueError("The selected rows sweep the potential in one direction only; "
                         "a CV capacitance needs a closed cycle (forward + reverse sweep)")
    n = 1
    if sweeps >= 1.75:
        travelled = float(np.sum(np.abs(np.diff(v))))
        n = max(1, int(round(travelled / (2.0 * window))))

    vc = v if np.isclose(v[0], v[-1]) else np.append(v, v[0])
    ic = i if len(vc) == len(i) else np.append(i, i[0])
    trapz_fn = getattr(np, "trapezoid", None) or np.trapz
    return float(np.abs(trapz_fn(ic, vc))) / n, n


def capacitance_from_cv(voltage_v: np.ndarray, current_a: np.ndarray,
                         scan_rate_v_per_s: float, mass_g: float,
                         voltage_window_v: float | None = None) -> float:
    """Specific (gravimetric) capacitance (F/g) from one full CV cycle.

        C_s = INTEGRAL[I dV] / (2 * m * scan_rate * dV)

    Thin mass-normalizing wrapper around `total_capacitance_from_cv` --
    see that function for the shared integral and for areal/volumetric
    normalization instead of mass.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    c_total = total_capacitance_from_cv(voltage_v, current_a, scan_rate_v_per_s, voltage_window_v)
    return c_total / mass_g


def areal_capacitance_from_cv(voltage_v: np.ndarray, current_a: np.ndarray,
                               scan_rate_v_per_s: float, area_cm2: float,
                               voltage_window_v: float | None = None) -> float:
    """Areal capacitance (F/cm2) from one full CV cycle -- same integral as
    `capacitance_from_cv`, normalized by electrode geometric area instead
    of mass. See `total_capacitance_from_cv`."""
    if area_cm2 <= 0:
        raise ValueError("area_cm2 must be positive")
    c_total = total_capacitance_from_cv(voltage_v, current_a, scan_rate_v_per_s, voltage_window_v)
    return c_total / area_cm2


def volumetric_capacitance_from_cv(voltage_v: np.ndarray, current_a: np.ndarray,
                                    scan_rate_v_per_s: float, volume_cm3: float,
                                    voltage_window_v: float | None = None) -> float:
    """Volumetric capacitance (F/cm3) from one full CV cycle -- same
    integral as `capacitance_from_cv`, normalized by electrode volume
    instead of mass. See `total_capacitance_from_cv`."""
    if volume_cm3 <= 0:
        raise ValueError("volume_cm3 must be positive")
    c_total = total_capacitance_from_cv(voltage_v, current_a, scan_rate_v_per_s, voltage_window_v)
    return c_total / volume_cm3


def specific_capacity_from_cv(voltage_v: np.ndarray, current_a: np.ndarray,
                               scan_rate_v_per_s: float, mass_g: float) -> float:
    """Specific capacity (C/g, coulombs per gram) from a CV cycle -- used for
    battery-type materials where reporting capacity (not capacitance) is the
    convention:

        Q_s = INTEGRAL[I dV] / (2 * m * scan_rate)

    (Same integral as capacitance_from_cv but without dividing by dV.)
    """
    if not (np.isfinite(mass_g) and mass_g > 0):
        raise ValueError("mass_g and scan_rate_v_per_s must be positive")
    _check_scan_rate(scan_rate_v_per_s)
    enclosed_area, _n = loop_area_per_cycle(voltage_v, current_a)

    return enclosed_area / (2.0 * mass_g * scan_rate_v_per_s)


def b_value_from_log_log(scan_rates_v_per_s: np.ndarray, peak_currents_a: np.ndarray) -> float:
    """Power-law exponent b from i(v) = a * v**b (Dunn's method), fit as the
    slope of log(peak current) vs log(scan rate).

    b ~ 1   -> capacitive (EDLC-like) behavior
    b ~ 0.5 -> diffusion-controlled (battery-like) behavior
    """
    scan_rates_v_per_s = np.asarray(scan_rates_v_per_s, dtype=float)
    peak_currents_a = np.asarray(peak_currents_a, dtype=float)
    if len(scan_rates_v_per_s) < 2:
        raise ValueError("Need at least 2 scan rates to fit a slope")
    if len(scan_rates_v_per_s) != len(peak_currents_a):
        raise ValueError("scan rates and peak currents must be the same length")
    if not (np.all(np.isfinite(scan_rates_v_per_s)) and np.all(scan_rates_v_per_s > 0)):
        raise ValueError("Scan rates must be positive finite numbers")
    if not (np.all(np.isfinite(peak_currents_a)) and np.all(peak_currents_a != 0)):
        raise ValueError("Peak currents must be finite and non-zero")
    if np.unique(scan_rates_v_per_s).size < 2:
        raise ValueError("Need at least 2 different scan rates to fit a slope")
    log_v = np.log(scan_rates_v_per_s)
    log_i = np.log(np.abs(peak_currents_a))
    slope, _intercept = np.polyfit(log_v, log_i, 1)
    return float(slope)


def total_capacitance_from_cv_direct(current_a: float, scan_rate_v_per_s: float) -> float:
    """TOTAL (non-normalized) capacitance in Farads, DIRECT form for a
    near-ideal RECTANGULAR CV curve:

        C = I / scan_rate

    Same relation as `capacitance_from_cv_direct` without dividing by
    mass -- divide by mass (g), electrode area (cm2), or electrode
    volume (cm3) for gravimetric/areal/volumetric capacitance.
    """
    if scan_rate_v_per_s <= 0:
        raise ValueError("scan_rate_v_per_s must be positive")
    if current_a < 0:
        raise ValueError("current_a must be non-negative")
    return current_a / scan_rate_v_per_s


def capacitance_from_cv_direct(current_a: float, mass_g: float, scan_rate_v_per_s: float) -> float:
    """Specific (gravimetric) capacitance (F/g), DIRECT form for a
    near-ideal RECTANGULAR CV curve (EDLC behavior, current roughly
    constant across the sweep):

        C_s = I / (m * scan_rate)

    Derived from the basic capacitor relation I = C * (dV/dt) = C * scan_rate
    for a linear voltage ramp -- i.e. for an ideal capacitor the CV current is
    constant and directly proportional to scan rate. This is the appropriate
    formula ONLY when the CV curve is close to a rectangle (current roughly
    flat vs. potential, no humps/peaks); for non-rectangular / pseudocapacitive
    curves with redox features, use `capacitance_from_cv` (the integral form)
    instead -- using this direct form on a non-rectangular curve will
    silently under- or over-estimate capacitance depending on which current
    value you pick as "I".

    `current_a` should be a representative (e.g. average magnitude) current
    from the flat/rectangular portion of the curve. Thin mass-normalizing
    wrapper around `total_capacitance_from_cv_direct` -- see that function
    for areal/volumetric normalization instead of mass.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    c_total = total_capacitance_from_cv_direct(current_a, scan_rate_v_per_s)
    return c_total / mass_g


def areal_capacitance_from_cv_direct(current_a: float, area_cm2: float, scan_rate_v_per_s: float) -> float:
    """Areal capacitance (F/cm2), DIRECT/rectangular form -- see
    `capacitance_from_cv_direct` for the formula and its rectangularity
    caveat, and `total_capacitance_from_cv_direct` for the shared basis."""
    if area_cm2 <= 0:
        raise ValueError("area_cm2 must be positive")
    c_total = total_capacitance_from_cv_direct(current_a, scan_rate_v_per_s)
    return c_total / area_cm2


def volumetric_capacitance_from_cv_direct(current_a: float, volume_cm3: float, scan_rate_v_per_s: float) -> float:
    """Volumetric capacitance (F/cm3), DIRECT/rectangular form -- see
    `capacitance_from_cv_direct` for the formula and its rectangularity
    caveat, and `total_capacitance_from_cv_direct` for the shared basis."""
    if volume_cm3 <= 0:
        raise ValueError("volume_cm3 must be positive")
    c_total = total_capacitance_from_cv_direct(current_a, scan_rate_v_per_s)
    return c_total / volume_cm3


def assess_cv_rectangularity(voltage_v: np.ndarray, current_a: np.ndarray) -> float:
    """Heuristic rectangularity score (0-1) for one CV cycle, used to decide
    between the direct/rectangular formula and the integral formula: the
    ratio of the current's standard deviation to its mean absolute value
    over the cycle, inverted and clipped to [0, 1] (1 = perfectly flat
    current => ideal rectangle; lower values indicate humps/peaks/slope
    consistent with pseudocapacitive or battery-type behavior).

    This is a practical heuristic, not a value taken from a specific paper
    -- there is no single agreed numeric "rectangularity" threshold in the
    literature; always inspect the plotted CV curve for redox humps rather
    than trusting this score alone.
    """
    current_a = np.asarray(current_a, dtype=float)
    if len(current_a) < 3:
        raise ValueError("Need at least 3 points")
    mean_abs = np.mean(np.abs(current_a))
    if mean_abs == 0:
        return 0.0
    # Variation of |I|, not of signed I: an ideal rectangle carries +I on one sweep and
    # -I on the other, whose signed spread equals its mean and scored only 0.5.
    cv_coefficient = np.std(np.abs(current_a)) / mean_abs  # coefficient of variation
    score = 1.0 / (1.0 + cv_coefficient)
    return float(np.clip(score, 0.0, 1.0))


def capacitance_vs_scan_rate(cycles: list[dict], mass_g: float) -> list[dict]:
    """Compute specific capacitance for each of several CV cycles recorded
    at different scan rates -- a "rate capability" / Trasatti-input series.

    `cycles`: list of {"scan_rate_v_per_s": float, "voltage_v": array, "current_a": array},
    each one full closed CV cycle. Returns one dict per cycle with the scan
    rate and resulting specific capacitance, ready to feed into
    `core.trasatti_method.trasatti_analysis` or for plotting C vs. scan rate.
    """
    if mass_g <= 0:
        raise ValueError("mass_g must be positive")
    results = []
    for cyc in cycles:
        v = np.asarray(cyc["voltage_v"], dtype=float)
        i = np.asarray(cyc["current_a"], dtype=float)
        rate = cyc["scan_rate_v_per_s"]
        c = capacitance_from_cv(v, i, rate, mass_g)
        results.append({
            "scan_rate_v_per_s": rate,
            "capacitance_f_per_g": c,
            "voltage_window_v": float(np.max(v) - np.min(v)),
        })
    return results


def peak_to_peak_separation(voltage_v: np.ndarray, current_a: np.ndarray) -> dict:
    """Anodic/cathodic peak potentials and their separation (dEp) from one
    CV cycle -- a standard redox-reversibility indicator for a
    battery-type/pseudocapacitive material with a resolvable redox couple:

        dEp = Epa - Epc

    where Epa is the potential at the anodic (oxidation, positive-current)
    peak and Epc is the potential at the cathodic (reduction, negative-
    current) peak. For a fully reversible one-electron redox couple at
    room temperature, standard electrochemistry theory (the Randles-Sevcik/
    Nicholson treatment) gives dEp ~ 59 mV independent of scan rate;
    increasing dEp with scan rate, or dEp well above ~59-70 mV, indicates
    quasi-reversible or irreversible electron-transfer kinetics -- this
    function reports the numbers only, the reversibility judgment is left
    to the user's own analysis (interpretation is convention/material-
    system dependent, not something this function should silently decide).

    Peaks are found as the simple global max (anodic) / min (cathodic)
    current points in the supplied cycle -- for a CV curve with multiple
    redox couples this reports only the single largest anodic/cathodic
    pair, not every couple present.
    """
    v = np.asarray(voltage_v, dtype=float)
    i = np.asarray(current_a, dtype=float)
    if len(v) != len(i):
        raise ValueError("voltage_v and current_a must be the same length")
    if len(v) < 3:
        raise ValueError("Need at least 3 points to locate peaks")

    anodic_idx = int(np.argmax(i))
    cathodic_idx = int(np.argmin(i))
    e_pa = float(v[anodic_idx])
    e_pc = float(v[cathodic_idx])
    i_pa = float(i[anodic_idx])
    i_pc = float(i[cathodic_idx])

    return {
        "e_pa_v": e_pa,
        "e_pc_v": e_pc,
        "i_pa_a": i_pa,
        "i_pc_a": i_pc,
        "delta_ep_v": e_pa - e_pc,
        "e_half_v": (e_pa + e_pc) / 2.0,
    }


def randles_sevcik_diffusion_coefficient(
    scan_rates_v_per_s: np.ndarray, peak_currents_a: np.ndarray,
    n_electrons: float, electrode_area_cm2: float, concentration_mol_per_cm3: float,
    temperature_k: float = 298.15,
) -> dict:
    """Diffusion coefficient D (cm^2/s) from the Randles-Sevcik equation,
    fit as the slope of peak current vs. sqrt(scan rate) across 3+ scan
    rates (redox-active/battery-type materials with a diffusion-limited
    peak current -- NOT applicable to an ideal EDLC, which has no faradaic
    peak).

        I_p = 0.4463 * n * F * A * C * sqrt(n * F * v * D / (R * T))     (Bard & Faulkner eqn 6.2.19)

    Source: standard Randles-Sevcik equation, textbook electrochemistry
    (Bard & Faulkner-style formalism), verified against an independent
    source before implementing -- the 0.4463 peak-current coefficient and
    the sqrt(v) dependence are the well-established forms. This
    temperature-EXPLICIT version is used directly (rather than the common
    room-temperature-only simplification I_p = 2.69e5 * n^1.5 * A * D^0.5
    * C * sqrt(v), which bakes T=298.15 K into its 2.69e5 constant) so
    `temperature_k` is honored rather than silently assumed. Valid only
    for a REVERSIBLE electron transfer -- for a quasi-reversible/
    irreversible system this equation does not strictly apply (use the
    Nicholson treatment instead, not implemented here).

    Returns {slope_a_per_sqrt_vs, diffusion_coefficient_cm2_per_s,
    r_squared}. `n_electrons`, `electrode_area_cm2`, and
    `concentration_mol_per_cm3` must all be supplied by the user -- none
    of these are things this app can infer from a CV curve alone.
    """
    rates = np.asarray(scan_rates_v_per_s, dtype=float)
    peaks = np.asarray(peak_currents_a, dtype=float)
    if len(rates) < 3:
        raise ValueError("Need at least 3 scan rates for a meaningful linear fit")
    if len(rates) != len(peaks):
        raise ValueError("scan_rates_v_per_s and peak_currents_a must be the same length")
    if n_electrons <= 0 or electrode_area_cm2 <= 0 or concentration_mol_per_cm3 <= 0:
        raise ValueError("n_electrons, electrode_area_cm2, and concentration_mol_per_cm3 must be positive")
    if temperature_k <= 0:
        raise ValueError("temperature_k must be positive")

    sqrt_v = np.sqrt(rates)
    slope, intercept = np.polyfit(sqrt_v, peaks, 1)
    fit = slope * sqrt_v + intercept
    ss_res = np.sum((peaks - fit) ** 2)
    ss_tot = np.sum((peaks - np.mean(peaks)) ** 2)
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0

    # Bard & Faulkner eqn 6.2.19: I_p = 0.4463 * n * F * A * C * sqrt(n*F*v*D/(R*T))
    #   => slope = 0.4463 * n * F * A * C * sqrt(n*F*D/(R*T))
    #   => D = (slope / (0.4463 * n * F * A * C))**2 * (R*T) / (n*F)
    F = 96485.33212  # C/mol
    R = 8.314462618  # J/(mol*K)
    k = 0.4463 * n_electrons * F * electrode_area_cm2 * concentration_mol_per_cm3
    if k == 0:
        raise ValueError("n_electrons, electrode_area_cm2, or concentration_mol_per_cm3 gave a zero coefficient")
    diffusion_coeff = (abs(slope) / k) ** 2 * (R * temperature_k) / (n_electrons * F)

    return {
        "slope_a_per_sqrt_vs": float(slope),
        "diffusion_coefficient_cm2_per_s": float(diffusion_coeff),
        "r_squared": float(r2),
    }


def count_cycles(voltage_v: np.ndarray, min_fraction: float = 0.2) -> float:
    """Approximate number of full CV cycles in a voltage trace.

    Counts sweep-direction reversals whose sweep covers at least `min_fraction` of the
    full window (so noise and small wiggles do not count), and returns sweeps / 2.
    A single closed cycle gives 1.0; two stacked cycles give about 2.
    """
    v = np.asarray(voltage_v, dtype=float)
    v = v[np.isfinite(v)]
    if v.size < 3:
        return 0.0
    window = float(np.max(v) - np.min(v))
    if window <= 0:
        return 0.0
    sweeps = 0
    anchor = v[0]
    direction = 0
    extreme = v[0]
    for x in v[1:]:
        if direction >= 0 and x > extreme:
            extreme = x
            direction = 1
        elif direction <= 0 and x < extreme:
            extreme = x
            direction = -1
        elif abs(x - extreme) >= min_fraction * window:
            if abs(extreme - anchor) >= min_fraction * window:
                sweeps += 1
            anchor, direction, extreme = extreme, -direction, x
    if abs(extreme - anchor) >= min_fraction * window:
        sweeps += 1
    return sweeps / 2.0
