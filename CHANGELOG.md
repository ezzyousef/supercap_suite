# Changelog

## 2.5.0 (2026-12-23)

### Added
- **Impedance files from other instruments** can now be opened in the EIS and DRT tabs:
  - Gamry `.DTA`, from its ZCURVE table;
  - Scribner ZPlot `.z` and ZView "Z60W" `.txt`;
  - Princeton Applied Research VersaStudio `.par`.

  Each loads as frequency, Re(Z) and signed Im(Z), with the file's other columns kept.

### Fixed (results change)
- **GCD IR step:** a one-sample IR step is now also found when the first point lies off the curve through the points after it.
  - The new check catches steps of 0.05–1 % of the window, which the slope-ratio test missed. Those steps stayed in ΔV and made C low by the step fraction.
  - With noise, the threshold is 4σ of the measured noise.
- **GCD end voltages:** start and end voltages now come from a cubic fit over 20 % of the trace (up to 200 points). This replaces a quadratic over 5 %, and roughly halves the noise these estimates add to C in the integral method.
  - The check that falls back to the raw end point now uses the median of the three end points. One outlying point (an undetected IR step) can no longer replace the fit and put the step into ΔV; in one case this had made C 3 % low.

- **Equivalent-circuit fits:** several circuits ended in local minima with residuals of 0.1–13 % on their own noise-free spectra, with parameters off by up to 100×:
  - CPE + finite-Warburg Randles circuits;
  - two-stage transmission lines, with and without L;
  - Q + Ma supercapacitor circuits, with and without L;
  - two-branch and two-stage supercapacitor circuits.

  Multistart now adds a global stage: 24 Latin-hypercube starts over the whole parameter window, the best 6 polished, then basin hopping around the 3 best distinct minima. It is seeded, so fits are reproducible. Every library circuit now reproduces its own spectrum.
- **Search windows:** the Y0, B and τ windows now also cover every value that can shape the measured frequency window. The old windows were centred on the heuristic seed and could exclude the true value (for example τ beyond the lowest frequency).
- **Multistart is the default** for `fit_equivalent_circuit`, as the EIS tab already used. A fit takes about 2–10 s. Auto-fit's screening pass and shortlist keep the faster search, and its winner gets the full one.
- **Sign check:** spectra where more than 80 % of points have Im(Z) > 0 are refused with a message about the Im(Z) sign setting, instead of being fitted about 5 % off.
- **DRT:** residuals are weighted by 1/|Z| (`weighting="modulus"`, the new default; `"unit"` gives the old behaviour), and so is λ selection.
  - Unweighted fits let the large low-frequency |Z| dominate: over-smoothed results missed the high-frequency points by 5–19 % of |Z|.
  - A ridge on the collocation points beyond the measured range stops noise being fitted there as spurious resistance. At 0.5–2 % noise the total polarisation resistance had been 7–90 % too high.
  - The "still rising" warning for blocking-electrode tails is now judged at the last measured τ.

## 2.4.0 (2026-12-23)

Checked against downloaded reference data (CHI, Parstat, Powersuite and BioLogic files, published GCD/CV/Trasatti datasets) and a known-answer test suite of about 840 seeded cases. See `tests/test_online_reference_data.py` and `tests/test_known_truth_sweep.py`.

### Fixed (results change)
- **GCD with voltage noise:** ΔV was max(v) − min(v), inflated by about 3σ at each end, so capacitance was biased low; the integral form referenced min(v), about 3σ low, which biased it high (about +12 % at 2 % noise). Start and end voltages now come from short local fits, and a linear discharge uses the least-squares slope when it agrees with the chord.
- **IR step:**
  - The steep, continuous start of a pseudocapacitive discharge was cut off as an IR step, skewing capacitance, energy and power by 2–16 %. A step must now be a jump, and nearly instantaneous.
  - A repeated first timestamp no longer turns off IR-step exclusion.
- **ESR:** `esr_from_ir_drop` now defaults to the charge→discharge convention (ΔV/2I), as the GCD tab already did.
- **Stacked CV cycles:** N cycles gave N × the capacitance. The loop area is now divided by the number of closed cycles, and the tab's warning says the result is an average. A one-direction sweep is refused.
- **Cycling stability with noise:** noise maxima on a ramp split half-cycles, and turns were placed at the noisiest sample. Coulombic efficiency (a time ratio) was off by up to about 10 % at 2 % noise. Turning points now need 8σ prominence and are refined by a two-piece line fit that allows an IR jump; error is now under 2.5 %.
- **DSC peak area:** the absolute value of the signal was integrated, so noise inflated the area by up to 5 %; the signed signal is integrated now.

### Files
- A headerless numeric CSV kept its first data row as column names; it now loads all rows.
- A BioLogic `.mpt` whose header has fewer names than its data rows is refused instead of shifting columns.
- The Im(Z) sign is read from each column name (CHI, Parstat and Powersuite store the signed Im(Z)). This also applies in batch import.

### Clear errors instead of wrong numbers
- **CV:** NaN or inf current or voltage, NaN scan rate, and b-value fits with fewer than two distinct scan rates.
- **GCD:** I = 0, NaN in the segment, and a negative IR drop (ESR shows n/a).
- **EIS:** positive Z″ at the frequency used for C (a sign mix-up or inductive data).
- **Dunn and Trasatti:** repeated or zero scan rates.
- **Units:** an unknown unit category.

## 2.3.0 (2026-11-15, upgrade/03-supercap)

### Fixed
- A CSV with a row wider than its header could load values that are not in the file (the extra values were taken as row labels). Such files are now refused with the line number, and nothing is loaded.
- Excel "Unicode Text" (UTF-16) exports load. An empty file says it is empty.

### Added
- `tests/test_oracle_equations.py`: 24 independent physics oracles, one or more per equation in `docs/EQUATIONS.md`, and `docs/EQUATION_REGRESSION_REPORT.md` with the worked numbers.
- `tests/test_hostile_files.py`: 16 tests with malformed and hostile input files.
- Licence status dialog (enforcement off) and labkit 1.2.0.

## 2.2.1

- **Cancel long fits:** a Cancel button appears while EIS auto-fit, batch fit, single fits, DRT/DCT and cycling stability run. Auto-fit stops after the current circuit, batch fit after the current file, and λ selection after the current candidate; the others discard their result.
- **Progress:** auto-fit shows "Auto-fit: 37/91 circuits (…)", batch fit shows the files done.

## 2.2.0

- **Figures in the lab's house style (Figure Studio's):** the "Review" palette and Figure Studio's Light/Dark colours, DejaVu Sans with bold axis titles and tick labels, an open frame, outward ticks, a horizontal grid only and a frameless legend — on screen and in every PNG/SVG/PDF export.
- **Accessibility (WCAG 2.2 AA), from a UX/accessibility review:**
  - Visible keyboard focus on buttons, inputs, check boxes, radio buttons and table items.
  - Input and check-box outlines that meet 3:1 contrast.
  - Accent-coloured text (selected tabs, link-style buttons) at 4.5:1 or better in both themes.
  - Readable section headings in the side bar.
  - Labels tied to their inputs (Alt+letter focuses the field; screen readers announce it).
- **Cycling stability runs in the background:** large cycling files no longer freeze the window; the button shows "Analyzing cycles…" until it finishes.
- **Bode plot:** the phase axis has its own right-hand frame and readable dark text ("Phase (degrees, dashed)") instead of light cyan.
- **Dark-theme plots** use the house dark background.
- **Normalisation inputs** (mass, area, volume) are labelled for screen readers and Alt+letter.
- **Undo is Ctrl+Z** (it was Ctrl+X, which means Cut everywhere else and silently undid a removal); Redo stays Ctrl+Y.
- **Keyboard:** visible focus on Export, Record, Formula & source and the section buttons; Tab leaves tables; the plot toolbar is reachable with Tab; every caption on every tab is tied to its input for screen readers and Alt+letter.
- While cycling stability runs, Open, Batch import and downsampling wait too.
- Legends and titles use the house sizes; the empty-plot placeholder has the house open frame; accent-coloured text uses the readable tint in dark mode.
- Switching theme twice no longer recolours the plot background.

## 2.1.0

See `docs/REVIEW_LOG.md` for every review finding and what was done.

- **GCD:**
  - the integral formula is corrected for windows that do not end at 0 V;
  - the IR drop is excluded from ΔV;
  - ESR uses ΔV_IR/2I after a current reversal;
  - no energy or power is given for three-electrode data.
- **Cycling:** coulombic efficiency is computed from charge when a current column exists; the retention baseline can average the first N cycles.
- **CV:** warns about stacked cycles. An ideal rectangle now scores 1 on the rectangularity check.
- **EIS:**
  - modulus-weighted fitting, which no longer depends on units;
  - AICc model ranking;
  - a misfit warning;
  - the classic Randles circuit;
  - the 10 F ceiling is lifted;
  - interchangeable stages are reported fastest first.
- **Kramers–Kronig:** series C and L (lin-KK), modulus weighting, and a flag for a systematic trend (drift).
- **DRT:** optional λ chosen by real/imaginary cross-validation.
- **DSC:** heat-flow unit selector; overlapping peaks split; temperature axis when X is temperature.
- **Reliability:**
  - stale results are cleared when a file loads;
  - fits on old data are discarded;
  - quitting is safe during a fit;
  - European CSV files are read correctly;
  - several export bugs are fixed.
- **Windows build** on GitHub Actions.
