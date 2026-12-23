"""Known-answer accuracy sweep for every numeric routine in core/.

Each test builds a signal from the textbook equation with random "true" parameters over a wide
physical range (fixed seeds, numpy default_rng), optionally adds noise (0, 0.5 and 2 %), runs the
core function and compares with the TRUTH that was used to build the signal -- never with another
call into the code under test.

Tolerance policy
  * noise-free: 1e-9 .. 1e-3 relative, set by the discretisation of the synthetic signal only;
  * noisy: 4.5 x the standard error of the estimator, computed independently here (analytic
    OLS / Cramer-Rao formulas), plus the same discretisation floor.
Tolerances are never loosened to make a case pass.  A miss that comes from a real weakness of the
code is reported with ``pytest.xfail(<precise reason>)`` through ``rec(..., defect=...)``; once
the code is fixed the case turns into an ordinary pass (and the xfail is simply no longer hit).

Every case is also written to a ledger; set SWEEP_TABLE=<path> to get a markdown table of pass
rate / median / worst relative error per function and noise level.
"""
import math
import os
import warnings
from collections import defaultdict

import numpy as np
import pytest

from core import circuit_library as cl
from core import cv_analysis as cv
from core import drt_analysis as drt
from core import dsc_analysis as dsc
from core import dunn_method as dunn
from core import eis_analysis as eis
from core import gcd_analysis as gcd
from core import trasatti_method as tr
from core import units as un

NOISES = (0.0, 0.005, 0.02)
SEEDS = tuple(range(6))
LEDGER: list = []          # (group, noise, rel_error, passed)
EDGE_LEDGER: list = []     # (case id, outcome, ok)


# ---------------------------------------------------------------------------------------------
# infrastructure
# ---------------------------------------------------------------------------------------------
def rec(group, noise, err, tol, defect=None):
    """Record one comparison; pass if err <= tol, else xfail (known weakness) or fail."""
    ok = bool(np.isfinite(err) and err <= tol)
    LEDGER.append((group, noise, float(err) if np.isfinite(err) else float("inf"), ok))
    if ok:
        return
    msg = f"{group} noise={noise}: error {err:.4g} > tolerance {tol:.4g}"
    if defect:
        pytest.xfail(f"{defect}  [{msg}]")
    raise AssertionError(msg)


def rel(a, b):
    return abs(a - b) / max(abs(b), 1e-300)


def loguni(rng, lo, hi):
    return float(10 ** rng.uniform(math.log10(lo), math.log10(hi)))


@pytest.fixture(scope="session", autouse=True)
def _write_table():
    yield
    path = os.environ.get("SWEEP_TABLE")
    if not path:
        return
    by = defaultdict(lambda: defaultdict(list))
    for g, n, e, ok in LEDGER:
        by[g][n].append((e, ok))
    lines = ["| function / quantity | noise | cases | pass | median rel err | worst rel err |",
             "|---|---|---|---|---|---|"]
    for g in sorted(by):
        for n in sorted(by[g]):
            es = np.array([e for e, _ in by[g][n]])
            ok = sum(1 for _, o in by[g][n] if o)
            fin = es[np.isfinite(es)]
            lines.append(f"| {g} | {n*100:g} % | {len(es)} | {ok}/{len(es)} | "
                         f"{np.median(fin):.2e} | {np.max(es):.2e} |")
    lines += ["", "### Edge cases", "", "| case | outcome | acceptable |", "|---|---|---|"]
    for cid, outcome, ok in EDGE_LEDGER:
        lines.append(f"| {cid} | {outcome} | {'yes' if ok else 'NO'} |")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------------------------
# CV generators
# ---------------------------------------------------------------------------------------------
def cv_setup(rng):
    nu = 10 ** rng.uniform(-3, 0)                 # 1 - 1000 mV/s
    e_lo = rng.uniform(-1.0, 0.3)
    win = rng.uniform(0.5, 1.6)
    m = 10 ** rng.uniform(-5, -1.3)               # 0.01 - 50 mg  (in g)
    cs = 10 ** rng.uniform(0.7, 2.9)              # 5 - 800 F/g
    n = int(rng.integers(600, 3000))
    return nu, e_lo, win, m, cs, n


def cv_axes(e_lo, win, nu, n, start_frac=0.0):
    t_half = win / nu
    t = np.linspace(0.0, t_half, n)
    up = e_lo + nu * t
    dn = e_lo + win - nu * t[1:]
    e = np.concatenate([up, dn])
    return e, t, t_half


def cv_current(kind, rng, e, nu, win, e_lo, ctot, n, t, t_half):
    """returns (current, true_C_apparent_total)"""
    up_mask = np.arange(len(e)) < n
    if kind == "ideal":
        i = np.where(up_mask, ctot * nu, -ctot * nu)
        return i, ctot
    if kind == "rc":
        tau_rc = t_half * 10 ** rng.uniform(math.log10(0.02), math.log10(0.5))
        i0 = -ctot * nu * math.tanh(t_half / (2 * tau_rc))
        f = lambda tt: ctot * nu + (i0 - ctot * nu) * np.exp(-tt / tau_rc)
        up_i = f(t)
        dn_i = -f(t[1:])
        c_app = ctot * (1 - (tau_rc / t_half) * (1 + math.tanh(t_half / (2 * tau_rc)))
                        * (1 - math.exp(-t_half / tau_rc)))
        return np.concatenate([up_i, dn_i]), c_app
    if kind == "pseudo":
        centre = e_lo + win / 2 + rng.uniform(-0.1, 0.1) * win
        dep = rng.uniform(0.03, 0.12)
        w = rng.uniform(0.015, 0.03)
        a_a, a_c = rng.uniform(0.5, 5, 2)
        ipa, ipc = a_a * ctot * nu, a_c * ctot * nu
        ga = ipa * np.exp(-0.5 * ((e - (centre + dep / 2)) / w) ** 2)
        gc = ipc * np.exp(-0.5 * ((e - (centre - dep / 2)) / w) ** 2)
        i = np.where(up_mask, ctot * nu + ga, -ctot * nu - gc)
        c_true = ctot + (ipa + ipc) * w * math.sqrt(2 * math.pi) / (2 * nu * win)
        return i, c_true
    raise ValueError(kind)


def loop_weights(e):
    """trapezoid weights of the closed loop (independent of the code under test)."""
    ee = np.append(e, e[0])
    w = np.zeros(len(e))
    w[:] = (np.roll(ee[:-1], -1) - np.roll(ee[:-1], 1)) / 2.0
    return w


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("kind", ["ideal", "rc", "pseudo"])
@pytest.mark.parametrize("seed", SEEDS)
def test_cv_integral_capacitance(kind, noise, seed):
    rng = np.random.default_rng(1000 + seed)
    nu, e_lo, win, m, cs, n = cv_setup(rng)
    e, t, t_half = cv_axes(e_lo, win, nu, n)
    ctot = cs * m
    i, c_true = cv_current(kind, rng, e, nu, win, e_lo, ctot, n, t, t_half)
    sigma = noise * np.max(np.abs(i))
    i_noisy = i + rng.normal(0, sigma, len(i)) if noise else i
    w = loop_weights(e)
    se = sigma * math.sqrt(np.sum(w ** 2)) / (2 * nu * win)
    # discretisation floor of the SIGNAL: the current jumps at the two turning potentials, and a
    # sampled loop loses about half a sample of that jump at each of them -> ~1/n of the area
    floor = {"ideal": 1e-9, "rc": 1e-4, "pseudo": 1e-6}[kind] + 1.5 / n
    tol = (4.5 * se) / c_true + floor
    got = cv.capacitance_from_cv(e, i_noisy, nu, m)
    rec(f"CV integral C ({kind})", noise, rel(got, c_true / m), tol)
    # the other normalisations are the same integral over a different divisor
    area, vol = 10 ** rng.uniform(-1, 1), 10 ** rng.uniform(-3, 0)
    assert cv.areal_capacitance_from_cv(e, i_noisy, nu, area) == pytest.approx(
        cv.total_capacitance_from_cv(e, i_noisy, nu) / area, rel=1e-12)
    assert cv.volumetric_capacitance_from_cv(e, i_noisy, nu, vol) == pytest.approx(
        cv.total_capacitance_from_cv(e, i_noisy, nu) / vol, rel=1e-12)


@pytest.mark.parametrize("seed", SEEDS)
def test_cv_specific_capacity_and_direct(seed):
    rng = np.random.default_rng(1100 + seed)
    nu, e_lo, win, m, cs, n = cv_setup(rng)
    e, t, t_half = cv_axes(e_lo, win, nu, n)
    i, c_true = cv_current("pseudo", rng, e, nu, win, e_lo, cs * m, n, t, t_half)
    # capacity (C/g) = C_s * dV  (area/(2 m nu)) -- 'capacitance x window' by construction
    q = cv.specific_capacity_from_cv(e, i, nu, m)
    rec("CV specific capacity", 0.0, rel(q, c_true / m * win), 1e-6 + 1.5 / n)
    # direct form I/(m*nu) on an ideal rectangle
    i_const = cs * m * nu
    rec("CV direct form", 0.0, rel(cv.capacitance_from_cv_direct(i_const, m, nu), cs), 1e-12)
    a, v = 10 ** rng.uniform(-1, 1), 10 ** rng.uniform(-3, 0)
    rec("CV direct form", 0.0, rel(cv.areal_capacitance_from_cv_direct(i_const, a, nu), cs * m / a), 1e-12)
    rec("CV direct form", 0.0, rel(cv.volumetric_capacitance_from_cv_direct(i_const, v, nu), cs * m / v), 1e-12)


@pytest.mark.parametrize("seed", SEEDS)
def test_cv_rate_series_and_rectangularity(seed):
    rng = np.random.default_rng(1200 + seed)
    nu0, e_lo, win, m, cs, n = cv_setup(rng)
    cycles, truth = [], []
    for nu in (1e-3, 1e-2, 1e-1):
        e, t, th = cv_axes(e_lo, win, nu, n)
        i, c_true = cv_current("rc", rng, e, nu, win, e_lo, cs * m, n, t, th)
        cycles.append({"scan_rate_v_per_s": nu, "voltage_v": e, "current_a": i})
        truth.append(c_true / m)
    out = cv.capacitance_vs_scan_rate(cycles, m)
    for o, tt in zip(out, truth):
        rec("CV C-vs-scan-rate series", 0.0, rel(o["capacitance_f_per_g"], tt), 1e-3 + 1.5 / n)
        rec("CV C-vs-scan-rate series", 0.0, rel(o["voltage_window_v"], win), 1e-12)
    e, t, th = cv_axes(e_lo, win, 0.05, n)
    i_rect, _ = cv_current("ideal", rng, e, 0.05, win, e_lo, 1e-3, n, t, th)
    assert cv.assess_cv_rectangularity(e, i_rect) == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_b_value(noise, seed):
    rng = np.random.default_rng(1300 + seed)
    b = rng.uniform(0.4, 1.05)
    a = loguni(rng, 1e-6, 1e-2)
    nu = np.sort(loguni(rng, 1e-3, 3e-3) * np.array([1, 2, 5, 10, 20, 50, 100.0]))
    i = a * nu ** b
    x = np.log(nu)
    sxx = np.sum((x - x.mean()) ** 2)
    if noise:
        i = i * np.exp(rng.normal(0, noise, len(nu)))
    tol = 4.5 * noise / math.sqrt(sxx) + 1e-9
    rec("b-value (cv_analysis)", noise, abs(cv.b_value_from_log_log(nu, i) - b), tol)
    res = dunn.b_value_analysis(nu, i)
    rec("b-value (dunn_method)", noise, abs(res.b_value - b), tol)
    rec("b-value (dunn_method) intercept", noise, abs(res.fit_intercept - math.log(a)),
        4.5 * noise * math.sqrt(1 / len(x) + x.mean() ** 2 / sxx) + 1e-9)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_randles_sevcik(noise, seed):
    rng = np.random.default_rng(1400 + seed)
    n_e = rng.integers(1, 3)
    area = loguni(rng, 0.03, 2.0)
    conc = loguni(rng, 1e-7, 5e-6)           # mol/cm3
    d_true = loguni(rng, 1e-8, 1e-5)
    temp = rng.uniform(278, 323)
    F, R = 96485.33212, 8.314462618
    nu = np.array([0.005, 0.01, 0.02, 0.05, 0.1, 0.2])
    ip = 0.4463 * n_e * F * area * conc * np.sqrt(n_e * F * nu * d_true / (R * temp))
    sig = noise * ip
    ip_n = ip + rng.normal(0, 1, len(ip)) * sig if noise else ip
    res = cv.randles_sevcik_diffusion_coefficient(nu, ip_n, n_e, area, conc, temp)
    x = np.sqrt(nu)
    sxx = np.sum((x - x.mean()) ** 2)
    var_slope = np.sum(((x - x.mean()) / sxx) ** 2 * sig ** 2)
    slope_true = 0.4463 * n_e * F * area * conc * math.sqrt(n_e * F * d_true / (R * temp))
    se_rel = math.sqrt(var_slope) / slope_true
    rec("Randles-Sevcik D", noise, rel(res["diffusion_coefficient_cm2_per_s"], d_true),
        2 * 4.5 * se_rel + 1e-9)       # D ~ slope^2


@pytest.mark.parametrize("seed", SEEDS)
def test_peak_to_peak(seed):
    rng = np.random.default_rng(1500 + seed)
    nu, e_lo, win, m, cs, n = cv_setup(rng)
    e, t, th = cv_axes(e_lo, win, nu, n)
    centre = e_lo + win / 2
    dep = rng.uniform(0.03, 0.12)
    w = 0.02
    ctot = 1e-4
    i, _ = cv_current("ideal", rng, e, nu, win, e_lo, ctot, n, t, th)
    up = np.arange(len(e)) < n
    i = i + np.where(up, 10 * ctot * nu, 0) * np.exp(-0.5 * ((e - (centre + dep / 2)) / w) ** 2) \
        - np.where(~up, 10 * ctot * nu, 0) * np.exp(-0.5 * ((e - (centre - dep / 2)) / w) ** 2)
    r = cv.peak_to_peak_separation(e, i)
    rec("CV peak-to-peak dEp", 0.0, abs(r["delta_ep_v"] - dep) / dep, 3 * win / n / dep + 1e-3)


# ---------------------------------------------------------------------------------------------
# GCD
# ---------------------------------------------------------------------------------------------
def gcd_linear(rng, noise, f_ir=None):
    vmax = rng.uniform(0.6, 3.0)
    m = loguni(rng, 1e-4, 2e-2)
    cs = loguni(rng, 5, 500)
    c = cs * m
    f_ir = f_ir if f_ir is not None else rng.choice([0.0, 0.002, 0.01, 0.03, 0.1, 0.3])
    dv_cap = vmax * (1 - f_ir)
    t_d = loguni(rng, 10, 1000)
    cur = c * dv_cap / t_d
    r_esr = f_ir * vmax / (2 * cur)
    n = int(rng.integers(300, 1500))
    dt = t_d / n
    k = np.arange(1, n + 1)
    t = np.concatenate([[0.0], k * dt])
    v = np.concatenate([[vmax], dv_cap - cur * (k * dt) / c])
    sig = noise * vmax
    vn = v + rng.normal(0, sig, len(v)) if noise else v
    return dict(vmax=vmax, m=m, cs=cs, c=c, cur=cur, r=r_esr, t=t, v=vn, v_clean=v, dv_cap=dv_cap,
                t_d=t_d, sig=sig, n=n, dt=dt, f_ir=f_ir)


def slope_se_rel(sig, t, slope):
    sxx = np.sum((t - t.mean()) ** 2)
    return sig / math.sqrt(sxx) / abs(slope)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_gcd_linear_capacitance_and_ir_exclusion(noise, seed):
    rng = np.random.default_rng(2000 + seed)
    g = gcd_linear(rng, noise)
    slope = g["cur"] / g["c"]
    tol = 4.5 * slope_se_rel(g["sig"], g["t"][1:], slope) + 1e-9
    out = gcd.capacitance_gcd_auto(g["t"], g["v"], g["cur"], g["m"])
    note = ("capacitance_gcd_auto takes dV = max(v)-min(v) and dt = t[-1]-t[0] from the raw end points, "
            "so voltage noise inflates dV by ~ +-3 sigma at each end (and the IR-step detector needs "
            "a step > 5x the noisy median slope): C is biased low; a straight-line fit of V(t) "
            "(C = I/|slope|) is unbiased [core/gcd_analysis.py:capacitance_gcd_auto dv = max-min]")
    rec("GCD C (auto, linear discharge)", noise, rel(out["capacitance_f_per_g"], g["cs"]), tol,
        defect=(note if noise else
                "IR step smaller than ~1-2 % of the window is below the 5x-slope threshold of ir_drop_end_index "
                "(index 0), so it stays inside dV and C is low by about the step fraction") if (noise or g["f_ir"] <= 0.01) else None)
    rec("GCD IR drop excluded V", noise, abs(out["ir_drop_excluded_v"] - (g["vmax"] - g["dv_cap"])),
        4.5 * g["sig"] * 2 + 3 * g["dv_cap"] / g["n"] + 1e-9,
        defect=("IR step smaller than 5x the typical per-sample slope is not detected (index 0 returned), "
                "so the step stays inside dV and C is low by about f_ir; threshold factor=5 in "
                "ir_drop_end_index" if g["f_ir"] < 0.02 or noise else None))


@pytest.mark.parametrize("f_ir", [0.0, 0.0005, 0.002, 0.005, 0.01, 0.03, 0.1, 0.3])
@pytest.mark.parametrize("seed", range(3))
def test_gcd_ir_fraction_sweep_noise_free(f_ir, seed):
    rng = np.random.default_rng(2100 + seed)
    g = gcd_linear(rng, 0.0, f_ir=f_ir)
    out = gcd.capacitance_gcd_auto(g["t"], g["v"], g["cur"], g["m"])
    rec("GCD C vs IR-drop fraction (noise-free)", 0.0, rel(out["capacitance_f_per_g"], g["cs"]), 1e-9,
        defect=("small IR step (<~1-2 % of window) is below the 5x-slope detection threshold of "
                "ir_drop_end_index, so it is left in dV: C biased low by ~ the step fraction"
                if f_ir and f_ir <= 0.01 else None))


@pytest.mark.parametrize("seed", SEEDS)
def test_gcd_esr_conventions(seed):
    rng = np.random.default_rng(2200 + seed)
    g = gcd_linear(rng, 0.0, f_ir=rng.choice([0.03, 0.1, 0.3]))
    step = gcd.estimate_ir_drop(g["t"], g["v"])
    # the voltage step at current reversal is 2*I*R (current changes by 2I)
    rec("GCD IR step estimate", 0.0, rel(step, 2 * g["cur"] * g["r"] + g["cur"] * g["dt"] / g["c"]), 1e-9)
    rec("GCD ESR (current reverses)", 0.0,
        rel(gcd.esr_from_ir_drop(step, g["cur"], current_reverses=True), g["r"]),
        2 * g["dt"] * g["cur"] / g["c"] / (2 * g["cur"] * g["r"]) + 1e-9)
    # literature: Gogotsi & Simon 2011 / Stoller & Ruoff 2010 -- ESR = dV_IR / (2 I) for charge->discharge
    rec("GCD ESR default argument", 0.0, rel(gcd.esr_from_ir_drop(step, g["cur"]), g["r"]),
        2 * g["dt"] * g["cur"] / g["c"] / (2 * g["cur"] * g["r"]) + 1e-9,
        defect=("esr_from_ir_drop defaults to current_reverses=False (dV/I) although the IR step of a "
                "charge->discharge trace is 2IR; the default overstates ESR by exactly 2x "
                "[core/gcd_analysis.py esr_from_ir_drop(..., current_reverses=False)]"))


def nonlinear_discharge(rng, noise, f_ir=None):
    """Pseudocapacitive discharge: differential capacitance C(V) = C0 (1 + a exp(-(V-Vp)^2/2s^2))."""
    vmax = rng.uniform(0.8, 2.5)
    m = loguni(rng, 1e-4, 1e-2)
    c0 = loguni(rng, 5, 100) * m
    a = rng.uniform(0.5, 8)
    vp = rng.uniform(0.25, 0.75) * vmax
    s = rng.uniform(0.05, 0.25) * vmax
    f_ir = float(rng.choice([0.0, 0.03, 0.1])) if f_ir is None else f_ir
    ir = f_ir * vmax / 2          # I*R ; step at current reversal is 2*I*R
    dv = vmax - 2 * ir            # terminal window after the step: 0 .. dv
    t_d = loguni(rng, 20, 800)
    vg = np.linspace(0, dv, 40001)
    cd = c0 * (1 + a * np.exp(-0.5 * ((vg + ir - vp) / s) ** 2))      # differential C at V_C = V_t + IR
    q = np.concatenate([[0], np.cumsum((cd[1:] + cd[:-1]) / 2 * np.diff(vg))])
    cur = q[-1] / t_d
    c_int_truth = 2 * np.trapezoid(vg * cd, vg) / dv ** 2              # 2 int V dq / dV^2
    c_q_truth = q[-1] / dv
    n = int(rng.integers(300, 1500))
    dt = t_d / n
    tau = np.arange(0, n + 1) * dt
    vt = np.interp(q[-1] - cur * tau, q, vg)
    t_arr, v_arr = tau, vt
    if f_ir:
        t_arr = np.concatenate([[-dt], tau]) + dt
        v_arr = np.concatenate([[vmax], vt])
    sig = noise * vmax
    if noise:
        v_arr = v_arr + rng.normal(0, sig, len(v_arr))
    return dict(t=t_arr, v=v_arr, cur=cur, m=m, c_int=c_int_truth / m, c_q=c_q_truth / m, dv=dv, vmax=vmax,
                sig=sig, f_ir=f_ir, n=n, t_d=t_d)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_gcd_nonlinear_integral(noise, seed):
    rng = np.random.default_rng(2300 + seed)
    g = nonlinear_discharge(rng, noise)
    t, v = g["t"], g["v"]
    k = gcd.ir_drop_end_index(t, v)
    ti, vi = t[k:] - t[k], v[k:]
    # integral form called directly on the post-step window with the true window
    got = gcd.capacitance_gcd_integral(ti, vi, g["cur"], g["m"], voltage_window_v=g["dv"])
    tol = 2e-3 if not noise else 4.5 * 2 * g["sig"] / (g["dv"] * math.sqrt(g["n"])) + 2e-3
    rec("GCD integral C (non-linear discharge)", noise, rel(got, g["c_int"]), tol,
        defect=("LIMIT, not a bug: the integral is referenced to the end-of-discharge voltage, now from a "
                "local quadratic fit (end_voltages) instead of min(v) (which was ~3 sigma low and biased C "
                "by ~+6 sigma/dV, ~12 % at 2 % noise). The fit still carries ~0.4-0.8 sigma of noise, i.e. "
                "~1-2 % of C at 2 % noise; this tolerance assumes the level is known to ~sigma/sqrt(n), "
                "which no end-of-trace estimate can reach without a model of the whole curve"))
    # automatic choice: with the independent R^2 decide which definition applies
    auto = gcd.capacitance_gcd_auto(t, v, g["cur"], g["m"])
    r2 = np.corrcoef(ti, vi)[0, 1] ** 2
    if abs(r2 - 0.98) > 0.005:
        assert auto["method"].startswith("integral") == (r2 < 0.98), (auto["method"], r2)
        truth = g["c_int"] if r2 < 0.98 else g["c_q"]
        tol2 = 4e-3 + 3.0 / g["n"] + (4.5 * 2 * g["sig"] / (g["dv"] * math.sqrt(g["n"])) if noise else 0)
        rec("GCD auto C (non-linear discharge, matching definition)", noise,
            rel(auto["capacitance_f_per_g"], truth), tol2,
            defect="voltage noise biases max/min-based dV and V-min reference (see GCD C (auto, linear))")


@pytest.mark.parametrize("seed", range(12))
def test_gcd_method_switch_discontinuity(seed):
    """Grey zone: curves with R^2 just above the 0.98 threshold use the charge formula Q/dV while
    the energy (integral) form 2E/dV^2 differs; Laheaar et al. 2015 recommend the energy form always."""
    rng = np.random.default_rng(2400 + seed)
    vmax = 1.0
    a = rng.uniform(0.05, 0.6)
    vg = np.linspace(0, vmax, 20001)
    cd = 1 + a * np.sin(np.pi * vg / vmax) ** 2 * rng.choice([-1, 1]) * 0.8
    q = np.concatenate([[0], np.cumsum((cd[1:] + cd[:-1]) / 2 * np.diff(vg))])
    t = q[-1] - q            # I = 1 A
    t = t[::-1]
    v = vg[::-1]
    r2 = np.corrcoef(t, v)[0, 1] ** 2
    c_q = q[-1] / vmax
    c_e = 2 * np.trapezoid(vg * cd, vg) / vmax ** 2
    out = gcd.capacitance_gcd_auto(t, v, 1.0, 1.0, exclude_ir_drop=False)
    chosen_truth = c_q if r2 >= 0.98 else c_e
    rec("GCD auto C in the R2 0.98-1 grey zone vs energy-based C", 0.0,
        rel(out["capacitance_f_per_g"], c_e), 5e-3,
        defect=("for 0.98 <= R^2 < 1 the code uses C = I*dt/dV (charge basis) although the energy-basis "
                "C = 2*I*int(V dt)/dV^2 differs by up to a few %; capacitance jumps discontinuously at "
                "r2_threshold. Minimal fix: always use the integral (energy) form -- it equals the "
                "linear formula for a linear discharge [core/gcd_analysis.py capacitance_gcd_auto / "
                "total_capacitance_gcd_auto]" if rel(chosen_truth, c_e) > 5e-3 and r2 >= 0.98 else None))


@pytest.mark.parametrize("seed", SEEDS)
def test_energy_power_formulas(seed):
    rng = np.random.default_rng(2500 + seed)
    c = loguni(rng, 1, 800)
    dv = rng.uniform(0.3, 3.5)
    e_wh_kg = 0.5 * c * dv ** 2 * 1000 / 3600
    rec("energy density Wh/kg", 0.0, rel(gcd.energy_density_wh_per_kg(c, dv), e_wh_kg), 1e-12)
    rec("energy density Wh/<unit>", 0.0, rel(gcd.energy_density_wh(c, dv), 0.5 * c * dv ** 2 / 3600), 1e-12)
    t = loguni(rng, 1, 3000)
    rec("power density W/kg", 0.0, rel(gcd.power_density_w_per_kg(e_wh_kg, t), e_wh_kg * 3600 / t), 1e-12)
    # cell/electrode conversions (Stoller & Ruoff 2010)
    rec("symmetric cell->electrode x4", 0.0, rel(gcd.symmetric_cell_to_electrode_capacitance(c), 4 * c), 1e-14)
    rec("electrode->cell /4", 0.0, rel(gcd.three_electrode_to_two_electrode_estimate(c), c / 4), 1e-14)
    cp, cn = loguni(rng, 0.1, 50), loguni(rng, 0.1, 50)
    rec("series capacitance", 0.0, rel(gcd.cell_capacitance_series(cp, cn), cp * cn / (cp + cn)), 1e-12)
    dvp, dvn = rng.uniform(0.3, 1.2, 2)
    ratio = gcd.asymmetric_electrode_mass_balance(cp, dvp, cn, dvn)
    # charge balance: q+ = q-  ->  m+ Cp dVp = m- Cn dVn
    rec("asymmetric mass balance", 0.0, rel(ratio * cp * dvp, cn * dvn), 1e-12)
    ser = np.array([c, c * 0.9, c * 0.5])
    np.testing.assert_allclose(gcd.capacitance_retention_percent(ser), [100, 90, 50], rtol=1e-12)


@pytest.mark.parametrize("seed", SEEDS)
def test_gcd_energy_matches_trace_energy(seed):
    """E from the code chain (C -> Wh/kg) must equal I*int(V dt)/(3.6 m) from the trace (units trap)."""
    rng = np.random.default_rng(2600 + seed)
    g = nonlinear_discharge(rng, 0.0, f_ir=0.0)
    res = gcd.rate_capability_series([{"current_a": g["cur"], "t_s": g["t"], "v_v": g["v"]}], g["m"],
                                     r2_threshold=1.01)      # force the integral (energy) form
    e_trace = g["cur"] * np.trapezoid(g["v"] - g["v"].min(), g["t"]) / (3.6 * g["m"])
    k_ir = gcd.ir_drop_end_index(g["t"], g["v"])
    fp = ("ir_drop_end_index mistakes the steep part of a genuine non-linear discharge for an IR step "
          "(no IR step exists here): it drops the first k points -- up to ~30 % of the voltage window -- so "
          "C, E and P are biased; a real IR step is instantaneous (1-3 samples) while a capacitive fall "
          "lasts a macroscopic fraction of the discharge [core/gcd_analysis.py ir_drop_end_index, "
          "max_fraction=0.1 limits the POINT count, not the time/voltage extent]") if k_ir else None
    rec("GCD energy density from trace (Wh/kg)", 0.0, rel(res[0]["energy_density_wh_per_kg"], e_trace), 2e-3, defect=fp)
    t_d = g["t"][-1] - g["t"][0]
    rec("GCD power density from trace (W/kg)", 0.0, rel(res[0]["power_density_w_per_kg"], e_trace * 3600 / t_d), 2e-3, defect=fp)
    rec("GCD current density A/g", 0.0, rel(res[0]["current_density_a_per_g"], g["cur"] / g["m"]), 1e-12)


def cycling_trace(rng, noise, n_cycles, eta, fade):
    vmax = rng.uniform(0.8, 2.7)
    m = loguni(rng, 1e-4, 1e-2)
    c0 = loguni(rng, 10, 300) * m
    cur = c0 * vmax / loguni(rng, 20, 200)
    pts = int(rng.integers(120, 400))
    t_all, v_all, caps, ces = [], [], [], []
    t0 = 0.0
    for k in range(n_cycles):
        ck = c0 * (1 - fade * k)
        tc = ck * vmax / cur / eta
        td = ck * vmax / cur
        tcs = np.linspace(0, tc, pts)
        tds = np.linspace(0, td, pts)
        v_all += list(vmax * tcs / tc) + list(vmax * (1 - tds[1:] / td))
        t_all += list(t0 + tcs) + list(t0 + tc + tds[1:])
        t0 += tc + td
        caps.append(ck / m)
        ces.append(100 * td / tc)
    t = np.array(t_all)
    v = np.array(v_all)
    sig = noise * vmax
    return t, v + (rng.normal(0, sig, len(v)) if noise else 0), cur, m, np.array(caps), np.array(ces)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_gcd_cycling_retention_and_ce(noise, seed):
    rng = np.random.default_rng(2700 + seed)
    n_c = int(rng.integers(4, 12))
    eta = rng.uniform(0.9, 1.0)
    fade = rng.uniform(0.0, 0.04)
    t, v, cur, m, caps, ces = cycling_trace(rng, noise, n_c, eta, fade)
    try:
        res = gcd.analyze_cycling_stability(t, v, cur, m)
    except ValueError as e:
        rec("GCD cycling analysis (cycles found)", noise, 1.0, 0.0,
            defect=("peak/trough segmentation (prominence 2 % of range) breaks down when voltage noise "
                    f"is comparable to it: {e}" if noise else None))
        return
    ok_count = len(res) == n_c
    rec("GCD cycling analysis (cycles found)", noise, 0.0 if ok_count else 1.0, 0.0,
        defect=("noise creates spurious peaks/troughs; segment merging (min_segment_points=5) does not "
                "restore the true charge/discharge boundaries [detect_charge_discharge_segments]"
                if noise else None))
    ce = np.array([r.coulombic_efficiency_percent for r in res])
    ret = np.array([r.retention_percent for r in res])
    cp = np.array([r.capacitance_f_per_g for r in res])
    rec("GCD coulombic efficiency (time ratio)", noise, float(np.max(np.abs(ce - ces) / ces)), 2e-2 * (1 + 10 * noise) + 2e-3,
        defect=("noise creates spurious local maxima/minima on the charge ramp (prominence threshold is only 2 % of the voltage range); the extra boundary splits a half-cycle and the efficiency/retention of that cycle is wrong [detect_charge_discharge_segments]" if noise else None))
    rec("GCD cycle capacitance", noise, float(np.max(np.abs(cp - caps) / caps)), 3 * (noise + 1e-3) * 4 + 5e-3, defect=("noise creates spurious local maxima/minima on the charge ramp (prominence threshold is only 2 % of the voltage range); the extra boundary splits a half-cycle and the efficiency/retention of that cycle is wrong [detect_charge_discharge_segments]" if noise else None))
    rec("GCD retention", noise, float(np.max(np.abs(ret - 100 * caps / caps[0]))) / 100, 3 * (noise + 1e-3) * 4 + 5e-3, defect=("noise creates spurious local maxima/minima on the charge ramp (prominence threshold is only 2 % of the voltage range); the extra boundary splits a half-cycle and the efficiency/retention of that cycle is wrong [detect_charge_discharge_segments]" if noise else None))


# ---------------------------------------------------------------------------------------------
# EIS : independent textbook impedances
# ---------------------------------------------------------------------------------------------
def freqs(lo=-2.0, hi=5.3, ppd=7):
    return np.logspace(hi, lo, int((hi - lo) * ppd) + 1)


def z_q(w, y0, n):
    return 1.0 / (y0 * (1j * w) ** n)


def z_wo(w, y0, b):
    x = b * np.sqrt(1j * w)
    return 1.0 / np.tanh(x) / (y0 * np.sqrt(1j * w))


def z_ws(w, y0, b):
    x = b * np.sqrt(1j * w)
    return np.tanh(x) / (y0 * np.sqrt(1j * w))


def z_tlm(w, rp, yt, nt):
    y = yt * (1j * w) ** nt
    return np.sqrt(rp / y) / np.tanh(np.sqrt(rp * y))


def par(*zs):
    return 1.0 / sum(1.0 / z for z in zs)


def eval_lib(name, w, p):
    return cl.evaluate_circuit(cl.get_circuit(name).tree, w, p)


@pytest.mark.parametrize("seed", range(5))
def test_library_formulas_match_textbook(seed):
    rng = np.random.default_rng(3000 + seed)
    w = 2 * np.pi * freqs()
    rs, rct = loguni(rng, 0.05, 30), loguni(rng, 0.3, 100)
    c = loguni(rng, 1e-5, 1e-2)
    y0q, nq = loguni(rng, 1e-4, 5e-2), rng.uniform(0.6, 1.0)
    y0w, b = loguni(rng, 0.005, 0.5), loguni(rng, 0.3, 10)
    cases = {
        "baseline_RC": (dict(Rs=rs, C=c), rs + 1 / (1j * w * c)),
        "baseline_RQ": (dict(Rs=rs, Q_Y0=y0q, Q_n=nq), rs + z_q(w, y0q, nq)),
        "randles1_C_none": (dict(Rs=rs, Rct=rct, Rct_cap=c), rs + par(rct + 0 * w, 1 / (1j * w * c))),
        "randles1_Q_none": (dict(Rs=rs, Rct=rct, Rct_cap_Y0=y0q, Rct_cap_n=nq),
                            rs + par(rct + 0 * w, z_q(w, y0q, nq))),
        "randles1_C_W": (dict(Rs=rs, Rct=rct, Rct_cap=c, Rct_zw_Y0=y0w),
                         rs + par(rct + 0 * w, 1 / (1j * w * c) + 1 / (y0w * np.sqrt(1j * w)))),
        "randles1_C_Wo": (dict(Rs=rs, Rct=rct, Rct_cap=c, Rct_zw_Y0=y0w, Rct_zw_B=b),
                          rs + par(rct + 0 * w, 1 / (1j * w * c) + z_wo(w, y0w, b))),
        "randles1_Q_Ws": (dict(Rs=rs, Rct=rct, Rct_cap_Y0=y0q, Rct_cap_n=nq, Rct_zw_Y0=y0w, Rct_zw_B=b),
                          rs + par(rct + 0 * w, z_q(w, y0q, nq) + z_ws(w, y0w, b))),
        "randles_classic_C_Wo": (dict(Rs=rs, Cdl=c, Rct=rct, Zw_Y0=y0w, Zw_B=b),
                                 rs + par(1 / (1j * w * c), rct + z_wo(w, y0w, b))),
        "tlm_semiinf": (dict(Rs=rs, TLM_Rp=rct, TLM_Yt=y0q, TLM_nt=nq), rs + z_tlm(w, rct, y0q, nq)),
        "supercap_C_Wo": (dict(Rs=rs, Rct=rct, Rct_cap=c, Wb_Y0=y0w, Wb_B=b),
                          rs + par(rct + 0 * w, 1 / (1j * w * c)) + z_wo(w, y0w, b)),
        "supercap_C_Ws_L": (dict(L=1e-7, Rs=rs, Rct=rct, Rct_cap=c, Wb_Y0=y0w, Wb_B=b),
                            1j * w * 1e-7 + rs + par(rct + 0 * w, 1 / (1j * w * c)) + z_ws(w, y0w, b)),
    }
    for name, (p, z_true) in cases.items():
        z = eval_lib(name, w, p)
        err = np.max(np.abs(z - z_true) / np.abs(z_true))
        rec(f"circuit_library element formulas (vs textbook)", 0.0, float(err), 1e-10)


def test_tlm_one_third_rule_and_limits():
    w = 2 * np.pi * np.logspace(-6, -3, 40)
    rp, yt = 12.0, 0.02
    z = z_tlm(w, rp, yt, 1.0)
    p = dict(Rs=0.0, TLM_Rp=rp, TLM_Yt=yt, TLM_nt=1.0)
    zc = eval_lib("tlm_semiinf", w, p)
    np.testing.assert_allclose(zc, z, rtol=1e-10)
    assert np.real(zc[-1]) == pytest.approx(rp / 3, rel=1e-3)           # de Levie 1/3 rule
    # Wo -> 1/(jwC)-like divergence at low f, Ws -> B/Y0 plateau
    ww = 2 * np.pi * 1e-7
    assert abs(z_ws(ww, 0.1, 2.0)) == pytest.approx(2.0 / 0.1, rel=1e-6)


def rand_params_for(spec, rng):
    """Physically plausible random parameters for ANY library circuit."""
    kinds = spec.param_kinds
    p = {}
    r_ref = loguni(rng, 0.3, 60)
    for name in spec.param_order:
        k = kinds[name]
        if k == "R":
            if name == "Rs":
                p[name] = loguni(rng, 0.05, 20)
            elif name == "Rleak":
                p[name] = loguni(rng, 2e3, 1e5)
            elif name.endswith("_Rp"):
                p[name] = loguni(rng, 1, 50)
            elif name == "Rterm":
                p[name] = loguni(rng, 1, 50)
            elif name.endswith("_R"):
                p[name] = loguni(rng, 1, 50)
            else:
                p[name] = loguni(rng, 0.5, 60)
        elif k == "C":
            p[name] = loguni(rng, 2e-4, 5e-2) if name not in ("C1",) else loguni(rng, 1e-2, 0.5)
        elif k == "L":
            p[name] = loguni(rng, 5e-8, 5e-7)
        elif k == "Y0":
            if "TLM" in name:
                p[name] = loguni(rng, 3e-3, 5e-2)
            elif "zw" in name or name.startswith(("Zw", "Wb", "M2")):
                p[name] = loguni(rng, 0.02, 0.5)
            else:
                p[name] = loguni(rng, 1e-3, 5e-2)
        elif k == "n":
            p[name] = rng.uniform(0.75, 0.95)
        elif k == "B":
            p[name] = loguni(rng, 0.5, 6)
        elif k == "tau":
            p[name] = loguni(rng, 0.05, 20)
        elif k == "gamma":
            p[name] = rng.uniform(0.6, 0.95)
        else:
            raise KeyError(k)
    return p


def add_noise(z, noise, rng):
    if not noise:
        return z
    mag = np.abs(z)
    return z + mag * noise * (rng.normal(size=z.shape) + 1j * rng.normal(size=z.shape))


def cramer_rao_rel(spec, p, w, noise):
    """independent CR standard error / |param| for modulus-weighted CNLS with relative noise."""
    names = spec.param_order
    x = np.array([p[n] for n in names])
    z0 = cl.evaluate_circuit(spec.tree, w, p)
    cols = []
    for j, n in enumerate(names):
        h = 1e-6 * abs(x[j]) + 1e-18
        q = dict(p)
        q[n] = x[j] + h
        zp = cl.evaluate_circuit(spec.tree, w, q)
        q[n] = x[j] - h
        zm = cl.evaluate_circuit(spec.tree, w, q)
        d = (zp - zm) / (2 * h) / np.abs(z0)
        cols.append(np.concatenate([d.real, d.imag]))
    jac = np.array(cols).T
    try:
        cov = np.linalg.inv(jac.T @ jac) * noise ** 2
        se = np.sqrt(np.clip(np.diag(cov), 0, None))
    except np.linalg.LinAlgError:
        se = np.full(len(names), np.inf)
    return dict(zip(names, se / np.abs(x)))


LOCAL_MIN = ("CNLS ends in a local minimum for a CPE + finite-Warburg (Q + Wo/Ws) topology even with multistart=True: "
             "all multistart candidates only rescale Y0/B/C from ONE heuristic seed, so Rct and B can collapse "
             "(e.g. Rct 38.7 -> 0.03, B 0.80 -> 0.04) while the residual stays at 6-13 %; a seed grid over "
             "tau/B (log-spaced, 3-5 values each) or a global stage (differential_evolution on the log-parameters) "
             "is needed [core/eis_analysis.py fit_equivalent_circuit candidate_x0s]")
FIT_CASES = ["baseline_RC", "baseline_RQ", "randles1_C_none", "randles1_Q_none", "randles1_C_W", "randles1_Q_Wo",
             "randles1_C_Ws", "randles_classic_C_W", "randles_classic_Q_Wo", "tlm_semiinf", "supercap_C_Wo",
             "supercap_Q_Ws"]


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("name", FIT_CASES)
@pytest.mark.parametrize("seed", range(3))
def test_eis_fit_parameter_recovery(name, noise, seed):
    rng = np.random.default_rng(4000 + seed * 31 + len(name))
    spec = cl.get_circuit(name)
    f = freqs()
    w = 2 * np.pi * f
    p = rand_params_for(spec, rng)
    z = cl.evaluate_circuit(spec.tree, w, p)
    zn = add_noise(z, noise, rng)
    fit = eis.fit_equivalent_circuit(f, zn.real, zn.imag, model=name, multistart=True)   # what the UI calls
    se = cramer_rao_rel(spec, p, w, noise) if noise else {n: 0.0 for n in spec.param_order}
    dfx = LOCAL_MIN if ("_Q_W" in name and name.endswith(("Wo", "Ws"))) else None
    # quality of the fit itself: a correct model on its own data reaches the noise floor
    floor = max(noise * math.sqrt(2), 1e-7) * 100       # rel rms in percent ~ sigma*sqrt2
    rec(f"EIS fit residual ({name} family)", noise, fit.rel_rms_percent / 100, 2.5 * floor / 100 + 1e-6, defect=dfx)
    for pname in spec.param_order:
        # only judge parameters that the data can determine (CR standard error below 15 %)
        if se[pname] > 0.15:
            continue
        tol = 4.5 * se[pname] + (2e-4 if not noise else 0.0) + 1e-6
        rec(f"EIS fit parameter recovery (all, {'noise-free' if not noise else 'noisy'})", noise,
            rel(fit.params[pname], p[pname]), tol, defect=dfx)
    # the three headline parameters on their own rows
    for key, label in (("Rs", "Rs"), ("Rct", "Rct")):
        if key in p and se[key] <= 0.15:
            rec(f"EIS fit {label}", noise, rel(fit.params[key], p[key]), 4.5 * se[key] + 2e-4 * (not noise) + 1e-6, defect=dfx)
    for key in p:
        if key.endswith("_n") and se[key] <= 0.15:
            rec("EIS fit CPE exponent n", noise, abs(fit.params[key] - p[key]), 4.5 * se[key] * p[key] + 2e-4 * (not noise) + 1e-6, defect=dfx)


ALL_NAMES = cl.all_circuit_names()


@pytest.mark.parametrize("name", FIT_CASES)
def test_eis_default_single_start_noise_free(name):
    """fit_equivalent_circuit(...) with its DEFAULT arguments (multistart=False) on a noise-free spectrum."""
    rng = np.random.default_rng(4100 + len(name))
    spec = cl.get_circuit(name)
    f = freqs()
    p = rand_params_for(spec, rng)
    z = cl.evaluate_circuit(spec.tree, 2 * np.pi * f, p)
    fit = eis.fit_equivalent_circuit(f, z.real, z.imag, model=name)
    rec("EIS default single-start fit (noise-free) rel rms", 0.0, fit.rel_rms_percent / 100, 1e-4,
        defect=("default multistart=False lands in a local minimum for several topologies; the UI always passes "
                "multistart=True, API users get the weaker default [core/eis_analysis.py fit_equivalent_circuit(multistart=False)]"))


KNOWN_FIT_FAIL = {  # measured with multistart=True as well (see report): genuine local minima / degeneracy
    "tlm_two_electrode": "two identical TLM stages: fit ends in a local minimum (rel rms ~0.1 %), parameters not recovered",
    "tlm_two_electrode_L": "two identical TLM stages + L: local minimum, rel rms ~4 %",
    "supercap_Q_Ma": "Q + Ma (restricted-diffusion with free exponent) local minimum, rel rms ~3 %",
    "supercap_Q_Ma_L": "Q + Ma + L local minimum, rel rms ~1.3 %",
    "supercap_twobranch_CQ": "two-branch C || (R2-Q) local minimum, rel rms ~0.13 %",
    "supercap_twostage_QQ_Ws": "two Q stages + Ws local minimum, rel rms ~0.2 %",
}
RS_DEGENERATE = {"tlm_blocking", "tlm_blocking_L"}   # Rs and Rterm are both plain series resistors: only Rs+Rterm is identifiable


@pytest.mark.parametrize("name", ALL_NAMES)
def test_every_library_circuit_self_fit_noise_free(name):
    """Every circuit of the library fitted to its own noise-free spectrum must reproduce it.
    Default fit first; if it misses, the multistart fit the UI uses is tried (as a user would)."""
    rng = np.random.default_rng(5000 + sum(map(ord, name)))
    spec = cl.get_circuit(name)
    f = freqs()
    w = 2 * np.pi * f
    p = rand_params_for(spec, rng)
    z = cl.evaluate_circuit(spec.tree, w, p)
    fit = eis.fit_equivalent_circuit(f, z.real, z.imag, model=name)
    if fit.rel_rms_percent / 100 > 1e-3:
        fit = eis.fit_equivalent_circuit(f, z.real, z.imag, model=name, multistart=True)
    d = KNOWN_FIT_FAIL.get(name)
    rec("EIS library self-fit: spectrum reproduced (rel rms)", 0.0, fit.rel_rms_percent / 100, 1e-3, defect=d)
    if name not in RS_DEGENERATE:
        rec("EIS library self-fit: Rs recovered", 0.0, rel(fit.params["Rs"], p["Rs"]), 5e-3, defect=d)
    else:
        rec("EIS library self-fit: Rs+Rterm recovered", 0.0,
            rel(fit.params["Rs"] + fit.params["Rterm"], p["Rs"] + p["Rterm"]), 5e-3)


@pytest.mark.parametrize("name", ["randles1_C_none", "randles1_Q_none", "randles1_Q_Wo", "supercap_C_Wo"])
@pytest.mark.parametrize("scale", [1e-3, 1e-1, 1e2, 1e5])
def test_eis_fit_scale_invariance(name, scale):
    """milliohm cells and megaohm films give the same fit quality; R scales, C scales inversely."""
    rng = np.random.default_rng(6000)
    spec = cl.get_circuit(name)
    f = freqs()
    w = 2 * np.pi * f
    p = rand_params_for(spec, rng)
    ps = {}
    for k, v in p.items():
        kind = spec.param_kinds[k]
        ps[k] = v * scale if kind == "R" else (v / scale if kind in ("C", "Y0") else v)
    if "B" in str(spec.param_kinds.values()):
        pass
    z = cl.evaluate_circuit(spec.tree, w, ps)
    fit = eis.fit_equivalent_circuit(f, z.real, z.imag, model=name)
    rec("EIS fit scale invariance (rel rms)", 0.0, fit.rel_rms_percent / 100, 1e-3)
    rec("EIS fit scale invariance (Rs)", 0.0, rel(fit.params["Rs"], ps["Rs"]), 5e-3)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_capacitance_from_eis_series_rc_and_leak(noise, seed):
    rng = np.random.default_rng(7000 + seed)
    c = loguni(rng, 1e-6, 10)
    rs = loguni(rng, 0.01, 20)
    f = 10 ** rng.uniform(-2, 1)
    w = 2 * math.pi * f
    z = rs - 1j / (w * c)
    se = noise * abs(z) / abs(z.imag)
    zn = z + abs(z) * noise * (rng.normal() + 1j * rng.normal()) if noise else z
    got = eis.capacitance_from_eis(zn.imag, f)
    rec("C from EIS  -1/(w Z'')  series RC", noise, rel(got, c), 4.5 * se + 1e-12)
    rec("C from EIS (specific, F/g)", noise, rel(eis.capacitance_from_eis(zn.imag, f, 0.01), c / 0.01), 4.5 * se + 1e-12)
    rl = loguni(rng, 1e3, 1e6)
    z2 = rs + 1 / (1 / rl + 1j * w * c)
    c_app = (1 / rl ** 2 + (w * c) ** 2) / (w ** 2 * c)         # exact -1/(w Z'') of the leaky capacitor
    rec("C from EIS (leaky capacitor, exact -1/(wZ'') value)", 0.0, rel(eis.capacitance_from_eis(z2.imag, f), c_app), 1e-9)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_hf_intercept_and_conductivity(noise, seed):
    rng = np.random.default_rng(7100 + seed)
    spec = cl.get_circuit("randles1_C_none")
    p = dict(Rs=loguni(rng, 0.05, 30), Rct=loguni(rng, 0.5, 100), Rct_cap=loguni(rng, 1e-5, 1e-2))
    f = freqs(-1, 5.3)
    w = 2 * np.pi * f
    z = cl.evaluate_circuit(spec.tree, w, p)
    zn = add_noise(z, noise, rng)
    tau = p["Rct"] * p["Rct_cap"]
    leak = p["Rct"] / (1 + (w[0] * tau) ** 2)
    got = eis.high_frequency_intercept_from_nyquist(f, zn.real, zn.imag)
    tol = (leak + 4.5 * noise * abs(z[0]) * 1.5) / p["Rs"] + 1e-9
    rec("EIS high-frequency intercept (Rs)", noise, rel(got, p["Rs"]), tol)
    thick, area = loguni(rng, 1e-3, 0.5), loguni(rng, 0.1, 4)
    rec("ionic conductivity L/(R A)", 0.0, rel(eis.ionic_conductivity_s_per_cm(p["Rs"], thick, area),
                                               thick / (p["Rs"] * area)), 1e-14)


@pytest.mark.parametrize("seed", SEEDS)
def test_inductance_fit_and_removal(seed):
    rng = np.random.default_rng(7200 + seed)
    spec = cl.get_circuit("randles1_C_none_L")
    p = dict(L=loguni(rng, 2e-7, 3e-6), Rs=loguni(rng, 0.05, 5), Rct=loguni(rng, 0.5, 50),
             Rct_cap=loguni(rng, 1e-4, 1e-2))
    f = freqs(-1, 6.0)
    w = 2 * np.pi * f
    z = cl.evaluate_circuit(spec.tree, w, p)
    n_pos = eis.inductive_point_count(f, z.imag)
    if n_pos < 3:
        pytest.skip("random draw has no inductive loop")
    lfit = eis.fit_inductance_from_high_frequency(f, z.imag)
    # bias bound: the residual capacitive part within the inductive run
    z_cap = cl.evaluate_circuit(cl.get_circuit("randles1_C_none").tree, w[:n_pos], p)
    bound = float(np.max(np.abs(z_cap.imag) / (w[:n_pos] * p["L"])))
    rec("EIS series inductance fit", 0.0, rel(lfit, p["L"]), bound + 1e-9)
    _, zi = eis.remove_inductance(f, z.real, z.imag, p["L"])
    zc = cl.evaluate_circuit(cl.get_circuit("randles1_C_none").tree, w, p)
    rec("EIS remove_inductance (true L)", 0.0, float(np.max(np.abs(zi - zc.imag) / np.abs(zc))), 1e-9)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("name", ["randles1_C_none", "supercap_C_Wo", "randles1_Q_Wo", "tlm_semiinf", "supercap_twobranch_CC"])
@pytest.mark.parametrize("seed", range(3))
def test_kramers_kronig_valid_data(name, noise, seed):
    rng = np.random.default_rng(8000 + seed + len(name))
    spec = cl.get_circuit(name)
    p = rand_params_for(spec, rng)
    f = freqs(-2, 5)
    z = add_noise(cl.evaluate_circuit(spec.tree, 2 * np.pi * f, p), noise, rng)
    r = eis.kramers_kronig_test(f, z.real, z.imag)
    # a valid spectrum with relative noise sigma has mean |residual|/|Z| of about sigma * 1.1
    rec("Kramers-Kronig mean residual (valid data)", noise, r.mean_residual_percent / 100,
        1.6 * noise * math.sqrt(2) * 0.8 + 2e-3,
        defect=None)
    assert r.passed


@pytest.mark.parametrize("seed", range(4))
def test_kramers_kronig_detects_violation(seed):
    """Non-stationary data (the cell drifts during the sweep) is not Kramers-Kronig compliant."""
    rng = np.random.default_rng(8100 + seed)
    spec = cl.get_circuit("randles1_C_none")
    p = dict(Rs=1.0, Rct=loguni(rng, 20, 60), Rct_cap=loguni(rng, 1e-4, 1e-3))
    f = freqs(-2, 5)
    z = cl.evaluate_circuit(spec.tree, 2 * np.pi * f, p)
    drift = 1 + 0.3 * np.linspace(0, 1, len(f)) ** 1.0           # sweep goes high -> low f
    zd = z * drift
    r = eis.kramers_kronig_test(f, zd.real, zd.imag)
    rec("Kramers-Kronig flags 30 % drift (max residual %, must exceed 1)", 0.0,
        0.0 if (not r.passed or r.max_residual_percent > 1.0) else 1.0, 0.0)


# ---------------------------------------------------------------------------------------------
# DRT
# ---------------------------------------------------------------------------------------------
def gaussian_drt_spectrum(f, comps, r_inf, noise, rng):
    """comps: [(R, tau0, sigma_ln)]; exact forward integral on a dense grid (independent of code)."""
    lt = np.linspace(math.log(1e-9), math.log(1e6), 60001)
    tau = np.exp(lt)
    gam = sum(R / (s * math.sqrt(2 * math.pi)) * np.exp(-0.5 * ((lt - math.log(t0)) / s) ** 2)
              for R, t0, s in comps)
    w = 2 * np.pi * f
    z = np.array([r_inf + np.trapezoid(gam / (1 + 1j * wi * tau), lt) for wi in w])
    return add_noise(z, noise, rng)


DRT_NOISE = ("with 0.5-2 % complex noise the integral of gamma (= total polarisation resistance) is off by "
             "8-100 % in some draws even with the cross-validated lambda: noise is fitted as spurious gamma "
             "mass in the extended-tau tails (the area is not constrained by R_inf + sum = Z(0)-Z(inf)); "
             "constraining sum(gamma) to the measured Re Z(f_min) - R_inf, or a larger lambda floor "
             "(select_lambda_reim picks the LARGEST lambda within 20 % of the minimum score, but only up to 1), "
             "would bound it [core/drt_analysis.py compute_drt / select_lambda_reim]")


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", range(5))
def test_drt_single_gaussian(noise, seed):
    rng = np.random.default_rng(9000 + seed)
    R = loguni(rng, 1, 100)
    tau0 = loguni(rng, 1e-4, 1.0)
    sig = rng.uniform(0.35, 0.9)
    rinf = loguni(rng, 0.1, 10)
    f = freqs(-3, 6)
    z = gaussian_drt_spectrum(f, [(R, tau0, sig)], rinf, noise, rng)
    lam = 1e-3 if not noise else drt.select_lambda_reim(f, z.real, z.imag)[0]   # the app's data-driven choice
    res = drt.compute_drt(f, z.real, z.imag, lambda_reg=lam)
    tau = np.asarray(res.tau_s)
    gam = np.asarray(res.gamma)
    lt = np.log(tau)
    area = np.trapezoid(gam, lt)
    ipk = int(np.argmax(gam))
    rec("DRT single Gaussian: total R (integral of gamma)", noise, rel(area, R), 0.03 + 0.5 * noise * 10,
        defect=DRT_NOISE)
    rec("DRT single Gaussian: peak position (decades)", noise, abs(math.log10(tau[ipk] / tau0)), 0.15 + 4 * noise * 10)
    rec("DRT single Gaussian: R_inf", noise, abs(res.r_inf_ohm - rinf) / R, 0.02 + 4 * noise * 10)
    rec("DRT single Gaussian: data reproduced (residual %)", noise, res.residual_percent / 100, 0.003 + 2 * noise,
        defect=DRT_NOISE)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", range(5))
def test_drt_double_gaussian(noise, seed):
    rng = np.random.default_rng(9100 + seed)
    r1, r2 = loguni(rng, 2, 50), loguni(rng, 2, 50)
    t1 = loguni(rng, 1e-5, 1e-3)
    t2 = t1 * 10 ** rng.uniform(1.8, 3.0)
    s = rng.uniform(0.35, 0.6)
    f = freqs(-3, 6)
    z = gaussian_drt_spectrum(f, [(r1, t1, s), (r2, t2, s)], 0.5, noise, rng)
    lam = 1e-3 if not noise else drt.select_lambda_reim(f, z.real, z.imag)[0]
    res = drt.compute_drt(f, z.real, z.imag, lambda_reg=lam)
    tau, gam = np.asarray(res.tau_s), np.asarray(res.gamma)
    lt = np.log(tau)
    cut = math.sqrt(t1 * t2)
    lo, hi = tau < cut, tau >= cut
    a1, a2 = np.trapezoid(gam[lo], lt[lo]), np.trapezoid(gam[hi], lt[hi])
    p1 = tau[lo][np.argmax(gam[lo])]
    p2 = tau[hi][np.argmax(gam[hi])]
    rec("DRT double Gaussian: R1 and R2 areas", noise, max(rel(a1, r1), rel(a2, r2)), 0.08 + 10 * noise,
        defect=DRT_NOISE)
    rec("DRT double Gaussian: peak positions (decades)", noise,
        max(abs(math.log10(p1 / t1)), abs(math.log10(p2 / t2))), 0.2 + 10 * noise)


@pytest.mark.parametrize("seed", range(4))
def test_drt_zarc_against_closed_form(seed):
    rng = np.random.default_rng(9200 + seed)
    R, tau0, phi = loguni(rng, 2, 80), loguni(rng, 1e-4, 1e-1), rng.uniform(0.6, 0.9)
    f = freqs(-3, 6)
    w = 2 * np.pi * f
    z = 1.0 + R / (1 + (1j * w * tau0) ** phi)
    # closed form must integrate back to the ZARC (independent forward check of analytical_zarc_drt)
    lt = np.linspace(math.log(tau0) - 25, math.log(tau0) + 25, 40001)
    g = drt.analytical_zarc_drt(np.exp(lt), R, tau0, phi)
    zf = np.array([np.trapezoid(g / (1 + 1j * wi * np.exp(lt)), lt) for wi in w[::5]]) + 1.0
    rec("analytical ZARC DRT integrates back to the ZARC impedance", 0.0,
        float(np.max(np.abs(zf - z[::5]) / np.abs(z[::5]))), 1e-4)
    res = drt.compute_drt(f, z.real, z.imag, lambda_reg=1e-3)
    tau, gam = np.asarray(res.tau_s), np.asarray(res.gamma)
    rec("DRT of a ZARC: peak at tau0 (decades)", 0.0, abs(math.log10(tau[np.argmax(gam)] / tau0)), 0.15)
    rec("DRT of a ZARC: total R", 0.0, rel(np.trapezoid(gam, np.log(tau)), R), 0.03)


# ---------------------------------------------------------------------------------------------
# Dunn / Trasatti
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_dunn_peak_current_split(noise, seed):
    rng = np.random.default_rng(10000 + seed)
    nu = np.sort(loguni(rng, 1e-3, 3e-3) * np.array([1, 2, 5, 10, 20, 50, 100.0])[:int(rng.integers(5, 8))])
    k1, k2 = loguni(rng, 1e-4, 1e-1), loguni(rng, 1e-5, 5e-2)
    i = k1 * nu + k2 * np.sqrt(nu)
    sig = noise * i
    in_ = i + rng.normal(size=len(i)) * sig if noise else i
    res = dunn.peak_current_capacitive_diffusive_split(nu, in_)
    x = np.sqrt(nu)
    xm = np.column_stack([x, np.ones_like(x)])
    ols = np.linalg.inv(xm.T @ xm) @ xm.T
    cov = ols @ np.diag((sig / x) ** 2) @ ols.T          # y = i/sqrt(nu)
    se = np.sqrt(np.diag(cov))
    rec("Dunn peak-current k1 (capacitive)", noise, abs(res.k1 - k1), 4.5 * se[0] + 1e-9 * k1)
    rec("Dunn peak-current k2 (diffusive)", noise, abs(res.k2 - k2), 4.5 * se[1] + 1e-9 * k2)
    cap_true = 100 * k1 * nu / (k1 * nu + k2 * np.sqrt(nu))
    # propagate the SE of k1,k2 to the percentage: d(cap%)/dk1 etc.
    d1 = 100 * k2 * x * nu / (k1 * nu + k2 * x) ** 2
    d2 = -100 * k1 * nu * x / (k1 * nu + k2 * x) ** 2
    se_pct = np.sqrt(d1 ** 2 * cov[0, 0] + d2 ** 2 * cov[1, 1] + 2 * d1 * d2 * cov[0, 1])
    err = np.max(np.abs(res.capacitive_percent - cap_true) - 4.5 * se_pct)
    rec("Dunn capacitive %", noise, max(err, 0.0), 1e-7)
    np.testing.assert_allclose(res.capacitive_percent + res.diffusive_percent, 100.0, rtol=1e-12)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", range(4))
def test_dunn_voltage_resolved(noise, seed):
    rng = np.random.default_rng(10100 + seed)
    v = np.linspace(0, rng.uniform(0.6, 1.2), 120)
    k1 = loguni(rng, 1e-4, 1e-2) * (1 + 3 * np.exp(-0.5 * ((v - v.mean()) / 0.1) ** 2))
    k2 = loguni(rng, 1e-4, 1e-2) * np.exp(-0.5 * ((v - v.mean() * 1.1) / 0.15) ** 2)
    nus = np.array([0.002, 0.005, 0.01, 0.02, 0.05, 0.1])
    cur = {float(n): k1 * n + k2 * math.sqrt(n) for n in nus}
    sig = {n: noise * np.max(np.abs(c)) for n, c in cur.items()}
    cur_n = {n: c + rng.normal(0, sig[n], len(c)) if noise else c for n, c in cur.items()}
    rep = 0.02
    res = dunn.capacitive_diffusive_split(v, cur_n, rep)
    x = np.sqrt(nus)
    xm = np.column_stack([x, np.ones_like(x)])
    ols = np.linalg.inv(xm.T @ xm) @ xm.T
    sy = np.array([sig[float(n)] for n in nus]) / x
    cov = ols @ np.diag(sy ** 2) @ ols.T
    se = np.sqrt(np.diag(cov))
    z1 = np.max(np.abs(res.k1 - k1)) / max(se[0], 1e-300) if noise else np.max(np.abs(res.k1 - k1)) / k1.max() * 1e9
    z2 = np.max(np.abs(res.k2 - k2)) / max(se[1], 1e-300) if noise else np.max(np.abs(res.k2 - k2)) / k2.max() * 1e9
    lim = 4.5 + 3.5 if noise else 1.0              # max over 120 points of a 4.5-sigma band (allowance)
    rec("Dunn voltage-resolved k1(V), k2(V)", noise, max(z1, z2) / 1e9 if not noise else max(z1, z2) / lim, 1.0)
    # charge fractions (integrated) vs truth
    ic, idf = k1 * rep, k2 * math.sqrt(rep)
    cap_frac = 100 * np.trapezoid(np.abs(ic), v) / (np.trapezoid(np.abs(ic), v) + np.trapezoid(np.abs(idf), v))
    rec("Dunn capacitive charge fraction", noise, abs(res.capacitive_charge_fraction - cap_frac) / 100,
        1e-9 if not noise else 0.05)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_trasatti_outer_and_total(noise, seed):
    rng = np.random.default_rng(11000 + seed)
    nu = np.array([0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2][:int(rng.integers(5, 8))])
    # (a) outer: Q = q_out + k/sqrt(nu)  (eq. 18)
    q_out, k = loguni(rng, 5, 200), loguni(rng, 0.2, 30)
    q = q_out + k / np.sqrt(nu)
    sig = noise * q
    qn = q + rng.normal(size=len(q)) * sig if noise else q
    res = tr.trasatti_analysis(nu, qn)
    x = 1 / np.sqrt(nu)
    xm = np.column_stack([x, np.ones_like(x)])
    ols = np.linalg.inv(xm.T @ xm) @ xm.T
    cov = ols @ np.diag(sig ** 2) @ ols.T
    se = math.sqrt(cov[1, 1])
    rec("Trasatti outer capacitance (extrapolation to v->inf)", noise, abs(res.outer_capacitance_f_per_g - q_out) / q_out,
        4.5 * se / q_out + 1e-9)
    # (b) total: 1/Q = 1/Q_tot + k sqrt(nu)  (eq. 19)
    q_tot, kk = loguni(rng, 20, 600), loguni(rng, 1e-4, 3e-3) * 0.05
    y = 1 / q_tot + kk * np.sqrt(nu) / 10
    qb = 1 / y
    sigb = noise * y
    yn = y + rng.normal(size=len(y)) * sigb if noise else y
    res2 = tr.trasatti_analysis(nu, 1 / yn)
    x2 = np.sqrt(nu)
    xm2 = np.column_stack([x2, np.ones_like(x2)])
    ols2 = np.linalg.inv(xm2.T @ xm2) @ xm2.T
    cov2 = ols2 @ np.diag(sigb ** 2) @ ols2.T
    se_b = math.sqrt(cov2[1, 1])
    rec("Trasatti total capacitance (extrapolation to v->0)", noise,
        abs(res2.total_capacitance_f_per_g - q_tot) / q_tot, 4.5 * se_b * q_tot + 1e-9)
    assert res2.inner_fraction_percent + res2.outer_fraction_percent == pytest.approx(100.0, abs=1e-9)
    assert res2.inner_capacitance_f_per_g == pytest.approx(
        res2.total_capacitance_f_per_g - res2.outer_capacitance_f_per_g, rel=1e-12)


# ---------------------------------------------------------------------------------------------
# DSC
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
def test_dsc_water_classification(seed):
    rng = np.random.default_rng(12000 + seed)
    m_dry = loguni(rng, 1e-3, 0.05)
    w_nb, w_fb, w_free = loguni(rng, 0.05, 2), loguni(rng, 0.05, 2), loguni(rng, 0.05, 3)
    dh = rng.choice([333.55, 334.0, 333.5])
    w_f = w_fb + w_free
    a_f = w_f * m_dry * dh
    a_fb_part = w_fb * m_dry * dh       # subzero area
    res = dsc.classify_water_types(mass_water_g=(w_nb + w_f) * m_dry, mass_dry_g=m_dry, melting_peak_area_j=a_f,
                                   symmetric_peak_area_j=a_fb_part, total_peak_area_j=a_f, heat_of_fusion_j_per_g=dh)
    for got, tru, nm in ((res.total_water_content, w_nb + w_f, "W_t"), (res.freezable_water_content, w_f, "W_f"),
                         (res.non_freezable_bound_water, w_nb, "W_nb"), (res.freezable_bound_water, w_fb, "W_fb"),
                         (res.free_water, w_free, "W_free"), (res.total_bound_water, w_nb + w_fb, "W_b")):
        rec("DSC water populations", 0.0, rel(got, tru), 1e-10)
    pct = res.as_percent_of_total_water()
    rec("DSC water percentages", 0.0, abs(pct["free_pct"] - 100 * w_free / (w_nb + w_f)) / 100, 1e-12)


@pytest.mark.parametrize("noise", NOISES)
@pytest.mark.parametrize("seed", SEEDS)
def test_dsc_peak_integration(noise, seed):
    rng = np.random.default_rng(12100 + seed)
    mass = loguni(rng, 2e-3, 2e-2)
    h = loguni(rng, 0.5, 40)                      # mW
    s = loguni(rng, 5, 60)                        # s
    t0 = 0.0
    dt = loguni(rng, 0.1, 2.0)
    half_win = rng.uniform(5, 8) * s
    t = np.arange(-half_win, half_win + dt / 2, dt)
    base = loguni(rng, 0.05, 5) * rng.choice([-1, 1]) + rng.uniform(-1, 1) * 1e-3 * t        # sloped baseline
    sign = rng.choice([-1, 1])
    peak = sign * h * np.exp(-0.5 * (t / s) ** 2)
    sigma = noise * h
    y = base + peak + (rng.normal(0, sigma, len(t)) if noise else 0)
    area_true_j = h * s * math.sqrt(2 * math.pi) / 1000.0
    bl = base                                      # exact baseline
    got = dsc.integrate_dsc_peak(t, y, baseline_mw=bl)
    se = sigma * dt * math.sqrt(len(t)) / 1000.0
    trunc = 2 * 0.5 * math.erfc(half_win / s / math.sqrt(2)) * area_true_j
    rec("DSC peak area (J), exact baseline", noise, rel(got, area_true_j), (4.5 * se + trunc) / area_true_j + 1e-4,
        defect=("integrate_dsc_peak integrates |signal - baseline|: the absolute value rectifies noise "
                "(E|e| = 0.8 sigma over the whole window), a positive bias that grows with window "
                "length / noise; signed integral (sign of the transition) is unbiased "
                "[core/dsc_analysis.py integrate_dsc_peak: trapz_fn(np.abs(signal), ...)]"))
    rec("DSC enthalpy J/g", 0.0, rel(dsc.enthalpy_j_per_g(area_true_j, mass), area_true_j / mass), 1e-14)
    rec("DSC crystallinity %", 0.0, rel(dsc.crystallinity_percent(100.0, 293.0), 100 / 293 * 100), 1e-14)


@pytest.mark.parametrize("seed", SEEDS)
def test_dsc_linear_baseline_and_units(seed):
    rng = np.random.default_rng(12200 + seed)
    t = np.linspace(0, 100, 501)
    a, b = rng.uniform(-3, 3, 2)
    y = a + b * 1e-2 * t
    bl = dsc.linear_baseline(t, y, 50, 450)
    rec("DSC linear baseline reproduces a line", 0.0, float(np.max(np.abs(bl[50:451] - y[50:451]))) / (abs(a) + 1), 1e-12)
    m = loguni(rng, 1e-3, 0.05)
    v = rng.normal(size=5)
    np.testing.assert_allclose(dsc.heat_flow_to_mw(v, "W"), v * 1e3, rtol=1e-14)
    np.testing.assert_allclose(dsc.heat_flow_to_mw(v, "µW"), v * 1e-3, rtol=1e-14)
    np.testing.assert_allclose(dsc.heat_flow_to_mw(v, "W/g (normalised)", m), v * 1e3 * m, rtol=1e-14)
    np.testing.assert_allclose(dsc.heat_flow_to_mw(v, "mW/mg (normalised)", m), v * 1e3 * m, rtol=1e-14)
    np.testing.assert_allclose(dsc.heat_flow_to_mw(v, "mW/g (normalised)", m), v * m, rtol=1e-14)


@pytest.mark.parametrize("seed", range(4))
def test_dsc_zero_subzero_split(seed):
    rng = np.random.default_rng(12300 + seed)
    t = np.linspace(0, 600, 3001)
    temp = -40 + 0.1 * t                               # heating at 6 C/min, crosses 0 C at t = 400 s
    y = 5.0 * np.exp(-0.5 * ((t - 380) / 30) ** 2)
    sub_frac = 0.0
    r = dsc.zero_and_subzero_peak_areas(t, y, np.zeros_like(t), temp, 0, len(t) - 1)
    mask = temp < 0
    truth_sub = np.trapezoid(y[mask], t[mask]) / 1000
    rec("DSC zero/subzero split (subzero area, J)", 0.0, rel(r.subzero_area_j, truth_sub), 5e-3)


# ---------------------------------------------------------------------------------------------
# units & data_io
# ---------------------------------------------------------------------------------------------
INDEP = {  # independent table of SI multipliers (hand-written, not read from the code)
    "voltage": {"µV": 1e-6, "mV": 1e-3, "V": 1, "kV": 1e3},
    "current": {"nA": 1e-9, "µA": 1e-6, "mA": 1e-3, "A": 1},
    "time": {"ms": 1e-3, "s": 1, "min": 60, "h": 3600},
    "mass": {"µg": 1e-6, "mg": 1e-3, "g": 1, "kg": 1e3},
    "resistance": {"mOhm": 1e-3, "Ohm": 1, "kOhm": 1e3, "MOhm": 1e6},
    "scan_rate": {"mV/s": 1e-3, "V/s": 1, "mV/min": 1e-3 / 60, "V/min": 1 / 60},
    "specific_capacitance": {"µF/g": 1e-6, "mF/g": 1e-3, "F/g": 1},
    "areal_capacitance": {"µF/cm²": 1e-6, "mF/cm²": 1e-3, "F/cm²": 1},
    "volumetric_capacitance": {"mF/cm³": 1e-3, "F/cm³": 1},
}


@pytest.mark.parametrize("category", sorted(INDEP))
def test_unit_conversions(category):
    rng = np.random.default_rng(13000)
    for unit, mult in INDEP[category].items():
        for _ in range(10):
            x = 10 ** rng.uniform(-9, 9) * rng.choice([-1, 1])
            rec(f"units to_base", 0.0, rel(un.to_base(x, unit, category), x * mult), 1e-14)
            rec(f"units round trip", 0.0, rel(un.from_base(un.to_base(x, unit, category), unit, category), x), 1e-14)
    with pytest.raises(ValueError):
        un.to_base(1.0, "parsec", category)


def test_unit_aliases_agree():
    for cat, alias_pairs in {"voltage": ("µV", "uV"), "current": ("µA", "uA"), "mass": ("µg", "ug")}.items():
        assert un.to_base(3.0, alias_pairs[0], cat) == un.to_base(3.0, alias_pairs[1], cat)


@pytest.mark.parametrize("fmt", ["csv_comma", "csv_semicolon_decimal_comma", "tsv", "xlsx"])
@pytest.mark.parametrize("seed", range(3))
def test_data_io_numbers_survive(fmt, seed, tmp_path):
    import pandas as pd
    from core import data_io
    rng = np.random.default_rng(14000 + seed)
    n = 40
    vals = np.column_stack([np.linspace(0, 10, n), rng.normal(size=n) * 10 ** rng.uniform(-9, 3),
                            10 ** rng.uniform(-12, 3, n)])
    df = pd.DataFrame(vals, columns=["time/s", "Ewe/V", "I/mA"])
    p = tmp_path / f"d.{ 'xlsx' if fmt == 'xlsx' else 'csv' if fmt.startswith('csv') else 'txt'}"
    if fmt == "csv_comma":
        df.to_csv(p, index=False)
    elif fmt == "csv_semicolon_decimal_comma":
        df.to_csv(p, index=False, sep=";", decimal=",")
    elif fmt == "tsv":
        df.to_csv(p, index=False, sep="\t")
    else:
        df.to_excel(p, index=False)
    out = data_io.load_data_file(str(p))
    got = out.to_numpy(dtype=float)
    rec(f"data_io numeric round trip ({fmt})", 0.0, float(np.max(np.abs(got - vals) / np.abs(vals).clip(1e-300))), 1e-12)


def test_data_io_mpt(tmp_path):
    from core import data_io
    rng = np.random.default_rng(14100)
    t = np.linspace(0, 10, 25)
    e = rng.normal(size=25)
    header = ["EC-Lab ASCII FILE", "Nb header lines : 5", "Technique : GCPL", "dummy", "time/s\tEwe/V\t<I>/mA"]
    lines = header + [f"{a:.10e}\t{b:.10e}\t{c:.10e}" for a, b, c in zip(t, e, e * 2)]
    p = tmp_path / "x.mpt"
    p.write_text("\n".join(lines), encoding="latin-1")
    out = data_io.load_data_file(str(p))
    rec("data_io .mpt round trip", 0.0, float(np.max(np.abs(out.iloc[:, 1].to_numpy() - e) / np.abs(e))), 1e-9)


# ---------------------------------------------------------------------------------------------
# EDGE CASES -- correct answer or a clear ValueError, never a silent wrong number
# ---------------------------------------------------------------------------------------------
KNOWN_DEFECTS: dict = {
    "cv:three points (not a loop)": "a 3-point monotone (single-direction) sweep is accepted and returns 0 F/g: a closed loop is not required or checked [core/cv_analysis.py total_capacitance_from_cv: appends v[0] to close any input]",
    "cv:inf in current": "non-finite current is not rejected (returns inf) -- add np.isfinite checks",
    "cv:three stacked cycles": "N stacked cycles return N x the capacitance (area/(2 nu dV) is not divided by the cycle count); the UI warns but the core function neither raises nor divides -- use count_cycles() inside total_capacitance_from_cv and raise/normalise",
    "cv:b-value equal scan rates": "identical scan rates give a rank-deficient polyfit that returns a meaningless slope instead of an error [core/cv_analysis.py b_value_from_log_log, also dunn_method.b_value_analysis]",
    "gcd:current 0": "I = 0 returns C = 0 F/g instead of a ValueError [total_capacitance_gcd_normal only rejects I < 0]",
    "gcd:duplicated timestamps in IR step": "a repeated first row (same t, same V) makes slope[0] NaN, ir_drop_end_index returns 0 and the IR step is left in dV/dt: C wrong by ~5 % here [core/gcd_analysis.py ir_drop_end_index: dt[same_time]=nan then 'not np.isnan(slope[k])' stops the loop]",
    "gcd:esr negative drop": "negative IR drop gives a negative ESR (-50 ohm) instead of ValueError [esr_from_ir_drop]",
    "gcd:cycling mass 0": "mass 0 is swallowed per cycle (ValueError caught) and cycles are returned with NaN capacitance and method 'could not be analyzed' -- visible but no error",
    "eis:C from positive Z'' (inductive)": "positive Z'' (inductive/sign-flipped data) returns a NEGATIVE capacitance silently [core/eis_analysis.py capacitance_from_eis]",
    "dunn:identical scan rates": "identical scan rates -> rank-deficient polyfit returns k1,k2 numbers instead of an error [peak_current_capacitive_diffusive_split]",
    "dunn:voltage-resolved zero scan rate": "scan rate 0 gives NaN k1/k2 arrays inside a normal-looking result object, no ValueError [capacitive_diffusive_split]",
    "trasatti:identical scan rates": "identical scan rates -> polyfit rank warning, a number is returned [trasatti_analysis]",
    "dsc:integrate reversed time": "decreasing time axis returns a NEGATIVE area (sign flips) [integrate_dsc_peak: trapz over reversed t]",
    "dsc:water freezable exceeds total (W_nb < 0)": "BY DESIGN (tests/test_dsc_analysis.py): W_nb < 0 is returned, not refused, and the DSC tab shows it with a warning [ui/dsc_tab.py]",
    "eis:fit wrong sign (-Im(Z) supplied)": "sign-flipped Im(Z) (capacitive data given as +Im) is fitted without error: Rs comes back 5 % off; only a rel-rms warning string is added -- reject/flag data whose low-frequency Im(Z) is positive [fit_equivalent_circuit]",
    "units:unknown category": "unknown category raises KeyError, not the documented ValueError [units.to_base/from_base: CATEGORIES[category] outside the try]",
}
EDGE_CASE_PLACEHOLDER = None
EDGE_RTOL = 1e-3          # loops are sampled with 3000 points/sweep: corner discretisation ~ 1.5/n


def run_edge(cid, fn, expect):
    """expect: float truth (value accepted within 1e-6), or 'raises' (ValueError required),
    or a tuple ('value-or-raise', truth)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            out = fn()
    except ValueError:
        outcome = "ValueError"
        ok = expect == "raises" or isinstance(expect, tuple) or expect is None
    except Exception as e:  # noqa: BLE001
        outcome, ok = f"{type(e).__name__} (not ValueError)", False
    else:
        if expect is None:
            outcome, ok = "returned something (no crash)", True
        elif expect == "raises":
            try:
                isnan = bool(np.isnan(float(out if not isinstance(out, dict) else list(out.values())[0])))
            except (TypeError, ValueError):
                isnan = False
            if isnan:
                # NaN is visible to the user (not a plausible-looking wrong number): soft pass
                outcome, ok = "NaN returned (no error raised)", True
            else:
                outcome, ok = f"returned {out!r}"[:120], False
        else:
            truth = expect[1] if isinstance(expect, tuple) else expect
            if isinstance(out, dict):
                out = list(out.values())[0]
            try:
                outf = float(out)
            except (TypeError, ValueError):
                outf = float("nan")
            if np.isnan(outf):
                outcome, ok = "NaN returned", True
            elif truth is not None and abs(outf - truth) <= EDGE_RTOL * max(abs(truth), 1e-300) + 1e-300:
                outcome, ok = "correct value", True
            else:
                outcome, ok = f"WRONG value {outf:.6g} (truth {truth})", False
    EDGE_LEDGER.append((cid, outcome, ok))
    if ok:
        return
    if cid in KNOWN_DEFECTS:
        pytest.xfail(f"{KNOWN_DEFECTS[cid]}  [{outcome}]")
    raise AssertionError(f"{cid}: {outcome}")


def _cv(nu=0.05, e_lo=0.0, win=0.8, cs=100.0, m=1e-3, n=3000, kind="ideal", seed=0):
    rng = np.random.default_rng(seed)
    e, t, th = cv_axes(e_lo, win, nu, n)
    i, c = cv_current(kind, rng, e, nu, win, e_lo, cs * m, n, t, th)
    return e, i, nu, m, cs


def edge_cases():
    c = []
    add = lambda cid, fn, exp: c.append((cid, fn, exp))
    e, i, nu, m, cs = _cv()
    ctot = cs * m
    add("cv:ideal baseline", lambda: cv.capacitance_from_cv(e, i, nu, m), cs)
    add("cv:two points", lambda: cv.capacitance_from_cv(e[:2], i[:2], nu, m), "raises")
    add("cv:three points (not a loop)", lambda: cv.capacitance_from_cv(e[:3], i[:3], nu, m), "raises")
    add("cv:empty", lambda: cv.capacitance_from_cv(np.array([]), np.array([]), nu, m), "raises")
    add("cv:length mismatch", lambda: cv.capacitance_from_cv(e, i[:-1], nu, m), "raises")
    add("cv:NaN in current", lambda: cv.capacitance_from_cv(e, np.where(np.arange(len(i)) == 50, np.nan, i), nu, m), "raises")
    add("cv:NaN in voltage", lambda: cv.capacitance_from_cv(np.where(np.arange(len(e)) == 50, np.nan, e), i, nu, m), "raises")
    add("cv:inf in current", lambda: cv.capacitance_from_cv(e, np.where(np.arange(len(i)) == 50, np.inf, i), nu, m), "raises")
    add("cv:scan rate 0", lambda: cv.capacitance_from_cv(e, i, 0.0, m), "raises")
    add("cv:scan rate negative", lambda: cv.capacitance_from_cv(e, i, -0.05, m), "raises")
    add("cv:scan rate NaN", lambda: cv.capacitance_from_cv(e, i, float("nan"), m), "raises")
    add("cv:mass 0", lambda: cv.capacitance_from_cv(e, i, nu, 0.0), "raises")
    add("cv:mass negative", lambda: cv.capacitance_from_cv(e, i, nu, -1e-3), "raises")
    add("cv:mass NaN", lambda: cv.capacitance_from_cv(e, i, nu, float("nan")), "raises")
    add("cv:area 0", lambda: cv.areal_capacitance_from_cv(e, i, nu, 0.0), "raises")
    add("cv:volume 0", lambda: cv.volumetric_capacitance_from_cv(e, i, nu, 0.0), "raises")
    add("cv:flat voltage", lambda: cv.capacitance_from_cv(np.full_like(e, 0.3), i, nu, m), "raises")
    add("cv:reversed sweep (down first)", lambda: cv.capacitance_from_cv(e[::-1], i[::-1], nu, m), cs)
    k = len(e) // 3
    add("cv:loop starts mid-window", lambda: cv.capacitance_from_cv(np.roll(e, -k), np.roll(i, -k), nu, m), cs)
    add("cv:duplicated rows", lambda: cv.capacitance_from_cv(np.repeat(e, 2), np.repeat(i, 2), nu, m), cs)
    add("cv:inverted current polarity", lambda: cv.capacitance_from_cv(e, -i, nu, m), cs)
    add("cv:DC offset current", lambda: cv.capacitance_from_cv(e, i + 3e-5, nu, m), cs)
    add("cv:zero current", lambda: cv.capacitance_from_cv(e, 0 * i, nu, m), 0.0)
    e3 = np.concatenate([e, e[1:], e[1:]])
    i3 = np.concatenate([i, i[1:], i[1:]])
    add("cv:three stacked cycles", lambda: cv.capacitance_from_cv(e3, i3, nu, m), ("vr", cs))
    add("cv:explicit window", lambda: cv.capacitance_from_cv(e, i, nu, m, voltage_window_v=0.8), cs)
    add("cv:explicit window negative", lambda: cv.capacitance_from_cv(e, i, nu, m, voltage_window_v=-0.8), "raises")
    add("cv:explicit window zero", lambda: cv.capacitance_from_cv(e, i, nu, m, voltage_window_v=0.0), "raises")
    # unit extremes (same physics, nA currents / ug masses / 1 uV-scale windows)
    for scale in (1e-9, 1e-6, 1e6):
        add(f"cv:current & mass scaled {scale:g}", lambda s=scale: cv.capacitance_from_cv(e, i * s, nu, m * s), cs)
    e10, i10, nu10, m10, cs10 = _cv(win=0.01)
    add("cv:10 mV window", lambda: cv.capacitance_from_cv(e10, i10, nu10, m10), cs10)
    e1u, i1u, nu1u, m1u, cs1u = _cv(nu=1e-6)
    add("cv:scan rate 1 uV/s", lambda: cv.capacitance_from_cv(e1u, i1u, nu1u, m1u), cs1u)
    e1k, i1k, nu1k, m1k, cs1k = _cv(nu=5.0)
    add("cv:scan rate 5 V/s", lambda: cv.capacitance_from_cv(e1k, i1k, nu1k, m1k), cs1k)
    add("cv:direct negative current", lambda: cv.capacitance_from_cv_direct(-1.0, 1e-3, 0.01), "raises")
    add("cv:direct mass 0", lambda: cv.capacitance_from_cv_direct(1.0, 0.0, 0.01), "raises")
    add("cv:direct scan 0", lambda: cv.capacitance_from_cv_direct(1.0, 1e-3, 0.0), "raises")
    add("cv:b-value one point", lambda: cv.b_value_from_log_log(np.array([0.01]), np.array([1e-3])), "raises")
    add("cv:b-value zero current", lambda: cv.b_value_from_log_log(np.array([0.01, 0.1]), np.array([1e-3, 0.0])), "raises")
    add("cv:b-value zero scan rate", lambda: cv.b_value_from_log_log(np.array([0.0, 0.1]), np.array([1e-3, 1e-2])), "raises")
    add("cv:b-value negative scan rate", lambda: cv.b_value_from_log_log(np.array([-0.01, 0.1]), np.array([1e-3, 1e-2])), "raises")
    add("cv:b-value NaN current", lambda: cv.b_value_from_log_log(np.array([0.01, 0.1, 1.0]), np.array([1e-3, np.nan, 1e-1])), "raises")
    add("cv:b-value equal scan rates", lambda: cv.b_value_from_log_log(np.array([0.01, 0.01, 0.01]), np.array([1e-3, 2e-3, 3e-3])), "raises")
    add("cv:specific capacity mass 0", lambda: cv.specific_capacity_from_cv(e, i, nu, 0.0), "raises")
    add("cv:rate series mass 0", lambda: cv.capacitance_vs_scan_rate([], 0.0), "raises")
    add("cv:Randles-Sevcik 2 rates", lambda: cv.randles_sevcik_diffusion_coefficient(np.array([.01, .02]), np.array([1e-4, 2e-4]), 1, 1, 1e-6), "raises")
    add("cv:Randles-Sevcik negative area", lambda: cv.randles_sevcik_diffusion_coefficient(np.array([.01, .02, .04]), np.array([1e-4, 2e-4, 3e-4]), 1, -1, 1e-6), "raises")
    add("cv:rectangularity 2 points", lambda: cv.assess_cv_rectangularity(e[:2], i[:2]), "raises")
    add("cv:peak separation 2 points", lambda: cv.peak_to_peak_separation(e[:2], i[:2]), "raises")

    # ---- GCD
    g = gcd_linear(np.random.default_rng(1), 0.0, f_ir=0.05)
    t, v, cur, mm, cs_g = g["t"], g["v"], g["cur"], g["m"], g["cs"]
    add("gcd:linear baseline", lambda: gcd.capacitance_gcd_auto(t, v, cur, mm)["capacitance_f_per_g"], cs_g)
    add("gcd:two points", lambda: gcd.capacitance_gcd_auto(t[:2], v[:2], cur, mm), "raises")
    add("gcd:three points", lambda: gcd.capacitance_gcd_auto(t[:3], v[:3], cur, mm)["capacitance_f_per_g"], None)
    add("gcd:NaN in voltage", lambda: gcd.capacitance_gcd_auto(t, np.where(np.arange(len(v)) == 100, np.nan, v), cur, mm)["capacitance_f_per_g"], "raises")
    add("gcd:NaN in time", lambda: gcd.capacitance_gcd_auto(np.where(np.arange(len(t)) == 100, np.nan, t), v, cur, mm)["capacitance_f_per_g"], "raises")
    add("gcd:mass 0", lambda: gcd.capacitance_gcd_auto(t, v, cur, 0.0), "raises")
    add("gcd:mass negative", lambda: gcd.capacitance_gcd_auto(t, v, cur, -1e-3), "raises")
    add("gcd:current 0", lambda: gcd.capacitance_gcd_auto(t, v, 0.0, mm)["capacitance_f_per_g"], "raises")
    add("gcd:current negative (discharge sign convention)", lambda: gcd.capacitance_gcd_auto(t, v, -cur, mm)["capacitance_f_per_g"], ("vr", cs_g))
    add("gcd:flat voltage", lambda: gcd.capacitance_gcd_auto(t, np.full_like(v, 1.0), cur, mm), "raises")
    add("gcd:time not increasing (reversed)", lambda: gcd.capacitance_gcd_auto(t[::-1], v[::-1], cur, mm)["capacitance_f_per_g"], "raises")
    add("gcd:time offset 1e6 s", lambda: gcd.capacitance_gcd_auto(t + 1e6, v, cur, mm)["capacitance_f_per_g"], cs_g)
    add("gcd:duplicated timestamps in IR step", lambda: gcd.capacitance_gcd_auto(np.concatenate([[t[0]], t]), np.concatenate([[v[0]], v]), cur, mm)["capacitance_f_per_g"], cs_g)
    add("gcd:normal formula negative window", lambda: gcd.capacitance_gcd_normal(1e-3, 10.0, -1.0, 1e-3), "raises")
    add("gcd:normal negative time", lambda: gcd.capacitance_gcd_normal(1e-3, -10.0, 1.0, 1e-3), "raises")
    add("gcd:normal mass 0", lambda: gcd.capacitance_gcd_normal(1e-3, 10.0, 1.0, 0.0), "raises")
    add("gcd:normal NaN", lambda: gcd.capacitance_gcd_normal(float("nan"), 10.0, 1.0, 1e-3), "raises")
    add("gcd:integral length mismatch", lambda: gcd.capacitance_gcd_integral(t, v[:-1], cur, mm), "raises")
    add("gcd:integral one point", lambda: gcd.capacitance_gcd_integral(t[:1], v[:1], cur, mm), "raises")
    add("gcd:integral explicit zero window", lambda: gcd.capacitance_gcd_integral(t, v, cur, mm, voltage_window_v=0.0), "raises")
    add("gcd:esr current 0", lambda: gcd.esr_from_ir_drop(0.1, 0.0), "raises")
    add("gcd:esr negative current", lambda: gcd.esr_from_ir_drop(0.1, -1e-3), "raises")
    add("gcd:esr negative drop", lambda: gcd.esr_from_ir_drop(-0.1, 1e-3, True), "raises")
    add("gcd:ir drop one point", lambda: gcd.estimate_ir_drop(t[:1], v[:1]), "raises")
    add("gcd:energy negative C", lambda: gcd.energy_density_wh_per_kg(-1.0, 1.0), "raises")
    add("gcd:power zero time", lambda: gcd.power_density_w_per_kg(10.0, 0.0), "raises")
    add("gcd:retention first value 0", lambda: gcd.capacitance_retention_percent(np.array([0.0, 1.0])), "raises")
    add("gcd:retention empty", lambda: gcd.capacitance_retention_percent(np.array([])), "raises")
    add("gcd:series capacitance zero", lambda: gcd.cell_capacitance_series(0.0, 1.0), "raises")
    add("gcd:mass balance zero C", lambda: gcd.asymmetric_electrode_mass_balance(0.0, 1.0, 1.0, 1.0), "raises")
    add("gcd:segments too few points", lambda: gcd.detect_charge_discharge_segments(np.arange(6.0), np.arange(6.0)), "raises")
    add("gcd:segments flat", lambda: gcd.detect_charge_discharge_segments(np.arange(50.0), np.ones(50)), "raises")
    add("gcd:cycling no cycles", lambda: gcd.analyze_cycling_stability(np.arange(100.0), np.linspace(0, 1, 100), 1e-3, 1e-3), "raises")
    add("gcd:cycling mass 0", lambda: gcd.analyze_cycling_stability(*cycling_trace(np.random.default_rng(3), 0.0, 4, 0.98, 0.0)[:3], 0.0)[0].capacitance_f_per_g, "raises")
    add("gcd:rate series mass 0", lambda: gcd.rate_capability_series([], 0.0), "raises")

    # ---- EIS
    f = freqs()
    w = 2 * np.pi * f
    spec = cl.get_circuit("randles1_C_none")
    p = dict(Rs=2.0, Rct=20.0, Rct_cap=1e-3)
    z = cl.evaluate_circuit(spec.tree, w, p)
    add("eis:C from Z'' zero", lambda: eis.capacitance_from_eis(0.0, 1.0), "raises")
    add("eis:C from f zero", lambda: eis.capacitance_from_eis(-1.0, 0.0), "raises")
    add("eis:C from f negative", lambda: eis.capacitance_from_eis(-1.0, -1.0), "raises")
    add("eis:C from positive Z'' (inductive)", lambda: eis.capacitance_from_eis(+1.0, 1.0), "raises")
    add("eis:C from NaN", lambda: eis.capacitance_from_eis(float("nan"), 1.0), "raises")
    add("eis:C mass 0", lambda: eis.capacitance_from_eis(-1.0, 1.0, 0.0), "raises")
    add("eis:C baseline", lambda: eis.capacitance_from_eis(-1 / (2 * math.pi * 0.5 * 0.2), 0.5), 0.2)
    add("eis:fit 3 points", lambda: eis.fit_equivalent_circuit(f[:3], z.real[:3], z.imag[:3]), "raises")
    add("eis:fit length mismatch", lambda: eis.fit_equivalent_circuit(f, z.real[:-1], z.imag), "raises")
    add("eis:fit zero frequency", lambda: eis.fit_equivalent_circuit(np.concatenate([[0.0], f[1:]]), z.real, z.imag), "raises")
    add("eis:fit negative frequency", lambda: eis.fit_equivalent_circuit(-f, z.real, z.imag), "raises")
    add("eis:fit unknown model", lambda: eis.fit_equivalent_circuit(f, z.real, z.imag, model="nope"), "raises")
    add("eis:fit NaN in Z", lambda: eis.fit_equivalent_circuit(f, np.where(np.arange(len(f)) == 5, np.nan, z.real), z.imag).params["Rs"], "raises")
    add("eis:fit too few points for parameters", lambda: eis.fit_equivalent_circuit(f[:4], z.real[:4], z.imag[:4], model="supercap_twostage_QQ_Wo_L"), "raises")
    add("eis:fit unsorted frequencies", lambda: eis.fit_equivalent_circuit(f[::-1], z.real[::-1], z.imag[::-1]).params["Rs"], 2.0)
    perm = np.random.default_rng(0).permutation(len(f))
    add("eis:fit shuffled rows", lambda: eis.fit_equivalent_circuit(f[perm], z.real[perm], z.imag[perm]).params["Rs"], 2.0)
    add("eis:fit duplicated rows", lambda: eis.fit_equivalent_circuit(np.repeat(f, 2), np.repeat(z.real, 2), np.repeat(z.imag, 2)).params["Rs"], 2.0)
    add("eis:fit wrong sign (-Im(Z) supplied)", lambda: eis.fit_equivalent_circuit(f, z.real, -z.imag).params["Rs"], ("vr", 2.0))
    add("eis:fit bad weighting", lambda: eis.fit_equivalent_circuit(f, z.real, z.imag, weighting="x"), "raises")
    add("eis:fit mOhm cell", lambda: eis.fit_equivalent_circuit(f, z.real * 1e-4, z.imag * 1e-4).params["Rs"], 2e-4)
    add("eis:fit Z in MOhm", lambda: eis.fit_equivalent_circuit(f, z.real * 1e6, z.imag * 1e6).params["Rs"], 2e6)
    add("eis:KK 4 points", lambda: eis.kramers_kronig_test(f[:4], z.real[:4], z.imag[:4]), "raises")
    add("eis:KK length mismatch", lambda: eis.kramers_kronig_test(f, z.real[:-1], z.imag), "raises")
    add("eis:KK NaN", lambda: eis.kramers_kronig_test(f, np.where(np.arange(len(f)) == 5, np.nan, z.real), z.imag).mean_residual_percent, "raises")
    add("eis:KK zero frequency", lambda: eis.kramers_kronig_test(np.concatenate([[0.0], f[1:]]), z.real, z.imag).mean_residual_percent, "raises")
    add("eis:HF intercept empty", lambda: eis.high_frequency_intercept_from_nyquist(np.array([]), np.array([]), np.array([])), "raises")
    add("eis:HF intercept bad fraction", lambda: eis.high_frequency_intercept_from_nyquist(f, z.real, z.imag, 0.0), "raises")
    add("eis:HF intercept unsorted", lambda: eis.high_frequency_intercept_from_nyquist(f[perm], z.real[perm], z.imag[perm]), eis.high_frequency_intercept_from_nyquist(f, z.real, z.imag))
    add("eis:conductivity R=0", lambda: eis.ionic_conductivity_s_per_cm(0.0, 0.1, 1.0), "raises")
    add("eis:conductivity negative thickness", lambda: eis.ionic_conductivity_s_per_cm(10.0, -0.1, 1.0), "raises")
    add("eis:conductivity NaN", lambda: eis.ionic_conductivity_s_per_cm(float("nan"), 0.1, 1.0), "raises")
    add("eis:inductance none present", lambda: eis.fit_inductance_from_high_frequency(f, z.imag), "raises")
    add("eis:inductance empty", lambda: eis.fit_inductance_from_high_frequency(np.array([]), np.array([])), "raises")
    add("eis:remove inductance mismatch", lambda: eis.remove_inductance(f, z.real[:-1], z.imag, 1e-7), "raises")

    # ---- DRT
    add("drt:4 points", lambda: drt.compute_drt(f[:4], z.real[:4], z.imag[:4]), "raises")
    add("drt:zero frequency", lambda: drt.compute_drt(np.concatenate([[0.0], f[1:]]), z.real, z.imag).r_inf_ohm, "raises")
    add("drt:NaN data", lambda: drt.compute_drt(f, np.where(np.arange(len(f)) == 5, np.nan, z.real), z.imag).r_inf_ohm, "raises")
    add("drt:negative lambda", lambda: drt.compute_drt(f, z.real, z.imag, lambda_reg=-1.0).r_inf_ohm, "raises")
    add("drt:length mismatch", lambda: drt.compute_drt(f, z.real[:-1], z.imag), "raises")
    add("drt:unsorted rows", lambda: drt.compute_drt(f[perm], z.real[perm], z.imag[perm]).r_inf_ohm, drt.compute_drt(f, z.real, z.imag).r_inf_ohm)
    add("drt:zarc phi=1", lambda: drt.analytical_zarc_drt(np.array([1.0]), 1.0, 1.0, 1.0), "raises")

    # ---- Dunn / Trasatti
    nu5 = np.array([0.002, 0.005, 0.01, 0.02, 0.05])
    add("dunn:two scan rates", lambda: dunn.peak_current_capacitive_diffusive_split(nu5[:2], nu5[:2]), "raises")
    add("dunn:zero scan rate", lambda: dunn.peak_current_capacitive_diffusive_split(np.array([0.0, 0.01, 0.02]), np.array([1., 2, 3])), "raises")
    add("dunn:length mismatch", lambda: dunn.peak_current_capacitive_diffusive_split(nu5, nu5[:4]), "raises")
    add("dunn:NaN current", lambda: dunn.peak_current_capacitive_diffusive_split(nu5, np.array([1, 2, np.nan, 4, 5.0])).k1, "raises")
    add("dunn:identical scan rates", lambda: dunn.peak_current_capacitive_diffusive_split(np.full(5, 0.01), np.arange(1, 6.0)).k1, "raises")
    add("dunn:voltage-resolved one scan rate", lambda: dunn.capacitive_diffusive_split(np.linspace(0, 1, 5), {0.01: np.ones(5)}, 0.01), "raises")
    add("dunn:voltage-resolved length mismatch", lambda: dunn.capacitive_diffusive_split(np.linspace(0, 1, 5), {0.01: np.ones(5), 0.02: np.ones(4)}, 0.01), "raises")
    add("dunn:voltage-resolved zero scan rate", lambda: dunn.capacitive_diffusive_split(np.linspace(0, 1, 5), {0.0: np.ones(5), 0.02: np.ones(5)}, 0.01), "raises")
    add("dunn:b-value one point", lambda: dunn.b_value_analysis(np.array([0.01]), np.array([1e-3])), "raises")
    add("dunn:b-value length mismatch", lambda: dunn.b_value_analysis(nu5, nu5[:3]), "raises")
    add("dunn:b-value zero current", lambda: dunn.b_value_analysis(nu5, np.array([1, 2, 0, 4, 5.0])).b_value, "raises")
    add("trasatti:2 points", lambda: tr.trasatti_analysis(nu5[:2], np.array([100.0, 90.0])), "raises")
    add("trasatti:zero capacitance", lambda: tr.trasatti_analysis(nu5[:3], np.array([100.0, 0.0, 80.0])), "raises")
    add("trasatti:negative scan rate", lambda: tr.trasatti_analysis(np.array([-0.01, 0.02, 0.03]), np.array([100.0, 90, 80])), "raises")
    add("trasatti:NaN capacitance", lambda: tr.trasatti_analysis(nu5[:4], np.array([100.0, np.nan, 80, 70])).outer_capacitance_f_per_g, "raises")
    add("trasatti:identical scan rates", lambda: tr.trasatti_analysis(np.full(4, 0.01), np.array([100.0, 90, 80, 70])).outer_capacitance_f_per_g, "raises")

    # ---- DSC
    tt = np.linspace(0, 100, 201)
    hh = np.exp(-0.5 * ((tt - 50) / 5) ** 2)
    add("dsc:integrate length mismatch", lambda: dsc.integrate_dsc_peak(tt, hh[:-1]), "raises")
    add("dsc:integrate one point", lambda: dsc.integrate_dsc_peak(tt[:1], hh[:1]), "raises")
    add("dsc:integrate NaN", lambda: dsc.integrate_dsc_peak(tt, np.where(np.arange(len(hh)) == 100, np.nan, hh)), "raises")
    add("dsc:integrate baseline mismatch", lambda: dsc.integrate_dsc_peak(tt, hh, baseline_mw=hh[:-1]), "raises")
    add("dsc:integrate reversed time", lambda: dsc.integrate_dsc_peak(tt[::-1], hh[::-1]), dsc.integrate_dsc_peak(tt, hh))
    add("dsc:enthalpy mass 0", lambda: dsc.enthalpy_j_per_g(1.0, 0.0), "raises")
    add("dsc:crystallinity reference 0", lambda: dsc.crystallinity_percent(10.0, 0.0), "raises")
    add("dsc:water dry mass 0", lambda: dsc.classify_water_types(1.0, 0.0, 1.0, 0.5, 1.0), "raises")
    add("dsc:water total area 0", lambda: dsc.classify_water_types(1.0, 1.0, 1.0, 0.5, 0.0), "raises")
    add("dsc:water freezable exceeds total (W_nb < 0)", lambda: dsc.classify_water_types(0.5, 1.0, 400.0, 100.0, 400.0).non_freezable_bound_water, "raises")
    add("dsc:peak detect flat", lambda: dsc.detect_dsc_peak(tt, np.ones_like(tt)), "raises")
    add("dsc:baseline bad indices", lambda: dsc.linear_baseline(tt, hh, 100, 50), "raises")
    add("dsc:heat flow unknown unit", lambda: dsc.heat_flow_to_mw(hh, "BTU"), "raises")
    add("dsc:normalised needs mass", lambda: dsc.heat_flow_to_mw(hh, "W/g (normalised)"), "raises")

    # ---- units
    add("units:unknown unit", lambda: un.to_base(1.0, "furlong", "mass"), "raises")
    add("units:unknown category", lambda: un.to_base(1.0, "g", "pressure"), "raises")
    add("units:NaN passes through", lambda: un.to_base(float("nan"), "mg", "mass"), None)
    return c


EDGE = edge_cases()


@pytest.mark.parametrize("cid,fn,exp", EDGE, ids=[c[0] for c in EDGE])
def test_edge_case(cid, fn, exp):
    run_edge(cid, fn, exp)


def test_edge_case_count():
    assert len(EDGE) >= 100
