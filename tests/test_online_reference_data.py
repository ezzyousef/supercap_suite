"""Checks of the app against OPEN datasets downloaded from the web (see validation_data/<name>/SOURCE.md
for licence, DOI/URL and the reported values). Each test skips when its folder is missing
(validation_data/ is git-ignored). Verdict vocabulary: AGREE / PAPER PROBLEM / SOFTWARE PROBLEM
(strict xfail with the diagnosis) / METHOD-DEPENDENT (asserted only as a sanity range)."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from core import (cv_analysis, data_io, drt_analysis, dunn_method, eis_analysis, gcd_analysis,
                  trasatti_method)

ROOT = Path(__file__).resolve().parent.parent / "validation_data"
TAMP = ROOT / "zenodo_15300633_printed_sc" / "x" / "Carbon Trends Paper Data" / "Folder1"
TIO2 = ROOT / "zenodo_22106814_tio2_trasatti" / "x" / "Folder1"
DRT = ROOT / "drt_pyDRTtools"
IMP = ROOT / "impedancepy_data"
DLC = ROOT / "zenodo_10794584_impedance_systems"


def _need(path):
    if not Path(path).exists():
        pytest.skip(f"dataset not downloaded: {path}")


def _num(series):
    return pd.to_numeric(series, errors="coerce")


# --------------------------------------------------------------------------------------------------
# 1. Tampere printed supercapacitors (Zenodo 15300633, CC BY 4.0): GCD capacitance and ESR
# --------------------------------------------------------------------------------------------------
_MATS = ["YP-80F", "AWC 2-700", "AWC 2-800", "AWC 3-700", "AWC 3-800"]
_MASS_NACL = [0.0088, 0.012, 0.0042, 0.0063, 0.0062]      # g, from "Spec. Cap. from CV and GCD.csv"
_MASS_KHP = [0.0049, 0.0104, 0.0069, 0.0076, 0.0058]


def _tamp_cell(k):
    d = pd.read_csv(TAMP / "Book1.GCD Curves, 1.0 V.csv", skiprows=[1, 2], index_col=0)
    t, v = _num(d.iloc[:, 2 * k]), _num(d.iloc[:, 2 * k + 1])
    ok = t.notna() & v.notna()
    t, v = t[ok].values, v[ok].values
    ip = int(np.argmax(v))
    return t[ip:], v[ip:]


def _tamp_reported(mat, col):
    p = pd.read_csv(TAMP / "Book1.Performance Values, 1.0 V.csv", index_col=0).iloc[1:]
    p = p[(p["Electrode Material"] == mat) & (p.iloc[:, 1] != "Average")]
    return _num(p[col]).dropna().values


def test_tampere_gcd_first_sample_exact():
    """AGREE: YP-80F/NaCl curve = sample 240130P: C 245.31 mF, ESR 5.88 ohm (ESR = IR/(2I), C = I*t/dV)."""
    _need(TAMP)
    t, v = _tamp_cell(0)
    i_a = 0.1 * 0.0088
    r = gcd_analysis.total_capacitance_gcd_auto(t, v, i_a)
    assert r["capacitance_f"] * 1e3 == pytest.approx(245.31, rel=0.03)   # 1.8 % : dV excludes the 10 mV IR step
    esr = gcd_analysis.esr_from_ir_drop(gcd_analysis.estimate_ir_drop(t, v), i_a, current_reverses=True)
    assert esr == pytest.approx(5.88, rel=0.02)


@pytest.mark.parametrize("k", range(10))
def test_tampere_gcd_all_cells_within_reported_spread(k):
    """AGREE: the posted curve of each cell is one (unidentified) sample; the app's C and ESR must fall inside the
    reported sample spread (C: -12 %/+5 %, ESR: -20 %/+20 %)."""
    _need(TAMP)
    mat, nacl = _MATS[k // 2], k % 2 == 0
    mass = (_MASS_NACL if nacl else _MASS_KHP)[k // 2]
    col = "NaCl" if nacl else "KxHyPO4"
    t, v = _tamp_cell(k)
    i_a = 0.1 * mass
    c_mf = gcd_analysis.total_capacitance_gcd_auto(t, v, i_a)["capacitance_f"] * 1e3
    esr = gcd_analysis.esr_from_ir_drop(gcd_analysis.estimate_ir_drop(t, v), i_a, current_reverses=True)
    caps, esrs = _tamp_reported(mat, f"Capacitance ({col})"), _tamp_reported(mat, f"ESR ({col})")
    assert 0.88 * caps.min() <= c_mf <= 1.05 * caps.max()
    assert 0.80 * esrs.min() <= esr <= 1.20 * esrs.max()


def test_tampere_cv_matches_authors_own_current_column():
    """AGREE with the file's own derived column (I/(nu*m) with nu*m = 2.2e-5 -> nu = 2.5 mV/s, m = 8.8 mg).
    PAPER PROBLEM: the sheet lists nu = 0.05 V/s (20x too high) and 'Curve Area' 0.01676 A*V, 6.6x the loop area
    of the posted curve (0.00255 A*V), so its 38.09 F/g cannot be reproduced from the posted data."""
    _need(TAMP)
    d = pd.read_csv(TAMP / "Book1.CV Curves, 1.0 V.csv", skiprows=[1, 2], index_col=0)
    v, i, s = (_num(d.iloc[:, j]).values for j in range(3))
    area = abs(np.trapezoid(i, v))
    assert area == pytest.approx(0.00255, rel=0.01)
    c_app = cv_analysis.capacitance_from_cv(v, i, 0.0025, 0.0088)
    assert c_app == pytest.approx(np.nanmean(np.abs(s)), rel=0.03)


# --------------------------------------------------------------------------------------------------
# 2. TiO2/AC supercapacitors (Zenodo 22106814, CC BY 4.0): CV area, Trasatti, GCD, retention
# --------------------------------------------------------------------------------------------------
_TRAS = {"BareAC": (28.754, 0.0289, 5), "TiAC60": (30.748, 0.0217, 4), "TiAC100": (32.707, 0.0209, 4)}


def _tio2_metrics(name):
    m = pd.read_csv(TIO2 / f"Book1.{name} CV before LTC Metrics.csv", skiprows=[1], index_col=0).iloc[:10]
    return m["scan rate"].values * 1e-3, m["Normalized charge"].values, m["CV area"].values


@pytest.mark.parametrize("name", list(_TRAS))
def test_tio2_trasatti_matches_authors_extrapolation(name):
    """AGREE: authors' Q_outer (intercept of Q vs v^-0.5) and 1/Q_total (intercept of 1/Q vs v^0.5)
    reproduced to <0.1 % using the same scan rates (1-3-5 mV/s; BareAC outer uses 1-10 mV/s)."""
    _need(TIO2)
    outer, inv_total, n_outer = _TRAS[name]
    v, q, _ = _tio2_metrics(name)
    ro = trasatti_method.trasatti_analysis(v[:n_outer], q[:n_outer])
    rt = trasatti_method.trasatti_analysis(v[:4], q[:4])
    assert ro.outer_capacitance_f_per_g == pytest.approx(outer, abs=0.002)
    assert rt.total_fit_intercept == pytest.approx(inv_total, abs=5e-5)
    assert rt.total_capacitance_f_per_g == pytest.approx(1 / inv_total, rel=2e-3)
    assert ro.outer_fit_slope * np.sqrt(1e3) > 0          # slope in V-based units (authors: mV/s units)


def test_tio2_cv_area_equals_authors_area():
    """AGREE: enclosed CV loop area (A*V) from the raw curves = authors' 'CV area' at all 10 scan rates (ratio 1.000000)."""
    _need(TIO2)
    d = pd.read_csv(TIO2 / "Book1.BareAC CV before LTC.csv", skiprows=[1, 2], index_col=0)
    sr, _, area = _tio2_metrics("BareAC")
    for k in range(10):
        v, i = _num(d.iloc[:, 2 * k]), _num(d.iloc[:, 2 * k + 1])
        ok = v.notna() & i.notna()
        v, i = v[ok].values, i[ok].values
        c = cv_analysis.total_capacitance_from_cv(v, i, sr[k])
        assert c * 2 * sr[k] * (v.max() - v.min()) == pytest.approx(area[k], rel=1e-6)


def test_tio2_bare_ac_first_row_charge_is_paper_problem():
    """PAPER PROBLEM: Normalized charge at 1 mV/s (32.87 C/g) is 3 % above area/(nu*m) with the m = 0.015 g that
    reproduces all other rows (31.91). Arithmetic: 0.00047870207/(0.001*0.015) = 31.913."""
    _need(TIO2)
    v, q, area = _tio2_metrics("BareAC")
    assert area[3] / (v[3] * 0.015) == pytest.approx(q[3], rel=1e-3)
    assert area[0] / (v[0] * 0.015) == pytest.approx(31.913, rel=1e-3)
    assert q[0] / (area[0] / (v[0] * 0.015)) == pytest.approx(1.03, abs=0.005)


@pytest.mark.parametrize("name,cycle", [(n, c) for n in ("Bare AC", "TiAC60", "TiAC100") for c in (1, 10000)])
def test_tio2_gcd_discharge_time_and_capacitance(name, cycle):
    """AGREE: discharge time reproduced to <1 s of ~350-415 s; Cs within 1.5 % (METHOD-DEPENDENT: app removes the ~10 mV
    IR step from dV, authors divide by the nominal 1.2 V)."""
    _need(TIO2)
    cs = pd.read_csv(TIO2 / "Book1.Cs values at 0.1 A_g LTC.csv", skiprows=[1], index_col=0)
    mat, rep = None, {}
    for _, r in cs.iterrows():
        mat = r["A"] if isinstance(r["A"], str) else mat
        rep[(mat, int(r["B"]))] = (r["s"], r["F/g"], r["%"])
    fn = name.replace(" ", "") if name == "Bare AC" else name
    d = pd.read_csv(TIO2 / f"Book1.{'Bare AC' if name == 'Bare AC' else fn} 0.1 A_g GCD at 10k.csv",
                    skiprows=[1, 2], index_col=0)
    k = 0 if cycle == 1 else 9
    t, v = _num(d.iloc[:, 2 * k]), _num(d.iloc[:, 2 * k + 1])
    ok = t.notna() & v.notna()
    t, v = t[ok].values, v[ok].values
    ip = int(np.argmax(v))
    r = gcd_analysis.capacitance_gcd_auto(t[ip:], v[ip:], 0.1, 1.0)
    t_rep, c_rep, _ = rep[(name, cycle)]
    assert r["discharge_time_s"] == pytest.approx(t_rep, abs=1.0)
    assert r["capacitance_f_per_g"] == pytest.approx(c_rep, rel=0.015)


def test_tio2_capacitance_retention_matches_reported_percent():
    """AGREE: capacitance_retention_percent on the reported Cs series = reported retention % (exact)."""
    _need(TIO2)
    cs = pd.read_csv(TIO2 / "Book1.Cs values at 0.1 A_g LTC.csv", skiprows=[1], index_col=0)
    c = _num(cs["F/g"]).values[11:22]          # TiAC60, cycles 1..10000
    pct = _num(cs["%"]).values[11:22]
    assert gcd_analysis.capacitance_retention_percent(c) == pytest.approx(pct, rel=1e-6)
    assert pct[-1] == pytest.approx(97.55, abs=0.01)


def test_tio2_dunn_vs_trasatti_is_method_dependent():
    """METHOD-DEPENDENT (no independent Dunn value reported for these data): AC is EDLC-like, so Dunn's capacitive share
    (~98 %, b ~ 1.04) is higher than Trasatti's 'outer' share (83 %); only the qualitative picture is asserted."""
    _need(TIO2)
    d = pd.read_csv(TIO2 / "Book1.BareAC CV before LTC.csv", skiprows=[1, 2], index_col=0)
    sr, _, _ = _tio2_metrics("BareAC")
    vg = np.linspace(0.15, 1.05, 50)
    cur = {}
    for k in range(10):
        v, i = _num(d.iloc[:, 2 * k]), _num(d.iloc[:, 2 * k + 1])
        ok = v.notna() & i.notna()
        v, i = v[ok].values, i[ok].values
        ip = int(np.argmax(v))
        o = np.argsort(v[:ip + 1])
        cur[sr[k]] = np.interp(vg, v[:ip + 1][o], i[:ip + 1][o])
    split = dunn_method.capacitive_diffusive_split(vg, cur, max(cur))
    assert split.capacitive_charge_fraction > 90.0
    b = dunn_method.b_value_analysis(np.array(sorted(cur)), np.array([cur[k][25] for k in sorted(cur)])).b_value
    assert 0.95 < b < 1.10


# --------------------------------------------------------------------------------------------------
# 3. pyDRTtools ZARC (MIT): known R_inf = 10, R_pol = 50, tau = 0.1 s, phi = 0.8
# --------------------------------------------------------------------------------------------------
def _zarc(name):
    d = pd.read_csv(DRT / name)
    return d.iloc[:, 0].values, d.iloc[:, 1].values, d.iloc[:, 2].values


def test_zarc_circuit_fit_recovers_truth_exact_and_noisy():
    """AGREE: Rs 10, Rct 50, n 0.8, Y0 = tau^phi/R = 3.1698e-3 (exact data to 1e-9; noisy data to 0.1 %/1 %)."""
    _need(DRT)
    f, zr, zi = _zarc("1ZARC_exact.csv")
    r = eis_analysis.fit_equivalent_circuit(f, zr, zi, "randles1_Q_none").params
    assert (r["Rs"], r["Rct"], r["Rct_cap_n"]) == pytest.approx((10.0, 50.0, 0.8), rel=1e-6)
    assert r["Rct_cap_Y0"] == pytest.approx(0.1 ** 0.8 / 50, rel=1e-6)
    f, zr, zi = _zarc("1ZARC.csv")
    r = eis_analysis.fit_equivalent_circuit(f, zr, zi, "randles1_Q_none").params
    assert r["Rs"] == pytest.approx(10.0, rel=2e-3)
    assert r["Rct"] == pytest.approx(50.0, rel=2e-3)
    assert r["Rct_cap_n"] == pytest.approx(0.8, rel=0.01)


@pytest.mark.parametrize("lam", [1e-5, 1e-4, 1e-3])
def test_zarc_drt_recovers_rinf_peak_and_area(lam):
    """AGREE: R_inf = 10 (1e-6), peak tau = 0.1004 s (grid node nearest 0.1, <1 %), integral gamma dln(tau) = 50 +-0.5 %,
    peak height within 7 % (10 % at lambda 1e-3) of the closed form 24.49 ohm."""
    _need(DRT)
    f, zr, zi = _zarc("1ZARC_exact.csv")
    x = drt_analysis.compute_drt(f, zr, zi, lam)
    assert x.r_inf_ohm == pytest.approx(10.0, rel=1e-4)
    assert x.tau_s[np.argmax(x.gamma)] == pytest.approx(0.1, rel=0.01)
    assert np.trapezoid(x.gamma, np.log(x.tau_s)) == pytest.approx(50.0, rel=0.005)
    # Peak HEIGHT of a regularised DRT is biased low by the smoothing itself, more so as lambda
    # grows (area and position are not); with 1/|Z| weighting and the extension ridge it is
    # 8.6 % low at lambda = 1e-3 (unweighted: 6.5 %).
    assert x.gamma.max() == pytest.approx(24.49, rel=0.07 if lam <= 1e-4 else 0.10)
    assert len(x.peaks) == 1


# --------------------------------------------------------------------------------------------------
# 4. Real instrument files (impedance.py, MIT) - readers
# --------------------------------------------------------------------------------------------------
def test_reader_biologic_mpt():
    """AGREE: EC-Lab .mpt parsed; first point 1000.3201 Hz, Re 65.470886, -Im 0.38998979 (values in the file)."""
    _need(IMP)
    df = data_io.load_data_file(str(IMP / "exampleDataBioLogic.mpt"))
    assert len(df) == 43
    f, zr, zi = (df[data_io.find_column(df, k)].values for k in ("freq", "z_re", "z_im"))
    assert (f[0], zr[0], zi[0]) == pytest.approx((1000.3201, 65.470886, 0.38998979))


def test_reader_chi_txt_values():
    """AGREE: CHI660E text export: 73 rows, first point 99610 Hz, Z' 98.91, Z'' -2.748."""
    _need(IMP)
    df = data_io.load_data_file(str(IMP / "exampleDataCHInstruments.txt"))
    assert len(df) == 73
    assert df.iloc[0].tolist()[:3] == pytest.approx([99610.0, 98.91, -2.748])


def test_reader_headerless_csv_keeps_first_row():
    """FIXED (was strict xfail): headerless numeric CSV lost its first row to the column names."""
    _need(IMP)
    df = data_io.load_data_file(str(IMP / "exampleData.csv"))
    assert len(df) == 66
    assert df.iloc[0].tolist() == pytest.approx([3.1623e-3, 4.949989776405060160e-02, -2.043869854441892481e-02])


def test_reader_mpt_with_missing_freq_header_is_refused():
    """FIXED (was strict xfail): 17 names over 18 values shifted every column by one; now refused."""
    _need(IMP)
    with pytest.raises(data_io.DataLoadError, match="17 column names"):
        data_io.load_data_file(str(IMP / "exampleDataBioLogic_MissingFreq.mpt"))


@pytest.mark.parametrize("fn, first", [
    ("exampleDataCHInstruments.txt", (99610.0, 98.91, -2.748)),
    ("exampleDataPowersuite.txt", (0.1, 423929.46, -49014.063)),
])
def test_reader_impedance_columns_recognised_with_signed_im(fn, first):
    """FIXED (was strict xfail): CHI/Powersuite impedance columns found, and flagged as SIGNED Im(Z)."""
    _need(IMP)
    df = data_io.load_data_file(str(IMP / fn))
    cols = [data_io.find_column(df, k) for k in ("freq", "z_re", "z_im")]
    assert None not in cols
    assert not data_io.zim_is_negated(cols[2])
    assert tuple(df[c].iloc[0] for c in cols) == pytest.approx(first)


def test_reader_parstat_columns_recognised():
    _need(IMP)
    df = data_io.load_data_file(str(IMP / "exampleDataParstat.txt"))
    assert data_io.find_column(df, "z_re") == "Zre (ohms)"
    assert data_io.find_column(df, "z_im") == "Zim (ohms)"
    assert not data_io.zim_is_negated("Zim (ohms)")


@pytest.mark.parametrize("fn, n, first, last", [
    ("exampleDataGamry.DTA", 72, (200015.6, 825.8584, -1367.239), (0.0158898, 17007.49, -6635.557)),
    ("exampleDataAutolab.txt", 41, (10000.0, 0.013785863964281, 0.007191946305823), (0.1, 0.0345697771923854, -0.00390292888845954)),
    ("exampleDataZPlot.z", 21, (300000.0, 147.77, -11.335), (3000.0, 613.68, -137.13)),
    ("exampleDataVersaStudio.par", 61, (100000.0, 55.31571, 4.575431), (0.02154435, 1516.313, -122.8279)),
])
def test_reader_gamry_dta_autolab_zplot_supported(fn, n, first, last):
    """FIXED (was strict xfail): Gamry .DTA (ZCURVE table), ZView 'Z60W' .txt, ZPlot .z and VersaStudio .par
    exports load with freq / Re(Z) / SIGNED Im(Z) columns. Expected values are the files' own first and last rows
    (row counts: Gamry Pt 0-71, Z60W header '41')."""
    _need(IMP)
    df = data_io.load_data_file(str(IMP / fn))
    assert len(df) == n
    cols = [data_io.find_column(df, k) for k in ("freq", "z_re", "z_im")]
    assert None not in cols
    assert not data_io.zim_is_negated(cols[2])
    assert tuple(df[cols].iloc[0]) == pytest.approx(first)
    assert tuple(df[cols].iloc[-1]) == pytest.approx(last)


# --------------------------------------------------------------------------------------------------
# 5. Maxwell 3400 F double-layer capacitor (Zenodo 10794584, CC BY 4.0)
# --------------------------------------------------------------------------------------------------
def test_maxwell_dlc_eis_capacitance_vs_nameplate():
    """METHOD-DEPENDENT: C = -1/(2 pi f Z'') at the lowest frequency (0.1 Hz) = 2705 F = 80 % of the 3400 F nameplate
    (porous-electrode capacitance is not reached at 0.1 Hz; the curve is still rising). Series resistance at the
    Z''=0 crossing (37 Hz) is 0.142 mohm (0.153 mohm at 978 Hz)."""
    _need(DLC)
    d = json.loads((DLC / "dlc.json").read_text())
    f = np.array(d["f"])
    zr, zi = np.array(d["z_real"]), np.array(d["z_imag"])
    c = eis_analysis.capacitance_from_eis(zi[-1], f[-1])
    assert c == pytest.approx(2705, rel=0.01)
    assert 0.7 * 3400 < c < 3400
    assert eis_analysis.high_frequency_intercept_from_nyquist(f, zr, zi, top_fraction=0.5) == pytest.approx(1.42e-4, rel=0.05)
