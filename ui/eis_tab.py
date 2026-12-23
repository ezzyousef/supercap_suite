"""EIS analysis tab: load Nyquist data (Z_re, Z_im, frequency), plot
Nyquist/Bode, compute low-frequency capacitance, ESR, ionic conductivity,
and fit a Randles-type equivalent circuit."""
from pathlib import Path

import numpy as np
import pandas as pd

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton, QLabel,
    QComboBox, QDoubleSpinBox, QFileDialog, QMessageBox, QGroupBox,
    QTextEdit, QSplitter, QApplication, QCheckBox, QInputDialog
)
from PySide6.QtCore import Qt

from core.data_io import load_data_file, list_excel_sheets, find_column, zim_is_negated, DataLoadError
from core import eis_analysis as eis
from core import circuit_library as circuits
from .widgets import (
    make_cancel_button, attach_cancel,
    invalidate_results, for_current_data,
    PlotWidget, PlotPanel, DataFrameModel, make_table_view, make_export_button, RecordLogPanel,
    make_resizable_results_panel, configure_collapsible_main_splitter, make_maximize_results_button,
    make_scrollable_panel, ResultCard, CollapsibleSection, show_toast, show_empty_state,
    attach_section_restore_menu, yield_to_event_loop, install_undo_redo_shortcuts,
    warn_if_multiple_cycles_not_selected,
)
from .workers import AnalysisWorker, set_controls_busy
from .circuit_diagram import draw_circuit
from . import theme, formula_sources


class EisTab(QWidget):
    def __init__(self):
        super().__init__()
        self.df: pd.DataFrame | None = None
        self._undo_df_snapshot: pd.DataFrame | None = None
        self._redo_df_snapshot: pd.DataFrame | None = None
        self._bode_twin_ax = None  # tracks the Bode plot's phase twin-axis, if currently shown -- see _reset_plot_axes
        self.last_result: dict | None = None
        self.last_raw_df: pd.DataFrame | None = None
        self.batch_df: pd.DataFrame | None = None
        self._last_fit_spec = None    # circuit_library.CircuitSpec of the most recent fit, for diagram redraws
        self._last_fit_params: dict | None = None
        # Keep a reference to whichever fit worker is currently running --
        # QThread objects with no live Python reference can be garbage-
        # collected mid-run, which would silently kill the fit.
        self._fit_worker: AnalysisWorker | None = None
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)

        file_row = QHBoxLayout()
        open_btn = QPushButton("📂 Open EIS file (Excel / CSV / .mpt)…")
        open_btn.clicked.connect(self.on_open_file)
        self.sheet_combo = QComboBox()
        self.sheet_combo.setEnabled(False)
        self.sheet_combo.currentIndexChanged.connect(self.on_sheet_changed)
        self.status_label = QLabel("No file loaded")
        file_row.addWidget(open_btn)
        file_row.addWidget(QLabel("Sheet:"))
        file_row.addWidget(self.sheet_combo)
        file_row.addWidget(self.status_label)
        file_row.addStretch()
        root.addLayout(file_row)

        batch_row = QHBoxLayout()
        self.batch_btn = QPushButton("📚 Import multiple EIS files (batch fit)…")
        self.batch_btn.setToolTip(
            "Loads several EIS spectra at once (one sample/run per file); "
            "for each one, auto-detects Z real/Z imaginary/frequency "
            "columns (prompting for which cycle to use if the file has "
            "more than one spectrum stacked in it), then fits the "
            "CURRENTLY SELECTED circuit below to every spectrum -- "
            "collecting one row per file (fitted parameters + reduced "
            "χ²) in the batch results table. Runs in the background, the "
            "window stays responsive. Uses the same inductive-loop-removal "
            "setting as the single-file flow; the Im(Z) sign is read from "
            "each file's column name (-Im(Z) vs signed Im(Z)). The flow "
            "above stays available for closer inspection of one "
            "spectrum at a time."
        )
        self.batch_btn.clicked.connect(self.on_import_multi_files)
        batch_row.addWidget(self.batch_btn)
        batch_row.addStretch()
        root.addLayout(batch_row)

        splitter = QSplitter(Qt.Horizontal)
        root.addWidget(splitter, stretch=1)

        # --- Left: settings, organized into Data / Configure workflow
        # stages -- Data starts expanded and auto-collapses once the
        # spectrum is first previewed/fit (see on_preview/_render_fit_result);
        # Configure (the three analyses -- capacitance, conductivity,
        # circuit fit -- a user picks from) always stays expanded.
        left = QWidget()
        left_layout = QVBoxLayout(left)

        self.data_section = CollapsibleSection("1) Data", start_expanded=True)
        left_layout.addWidget(self.data_section)

        # Each box below is ALSO independently collapsible (not just the
        # outer Data/Configure stage it lives in) -- closing one you're
        # done with makes room to see the others without scrolling, and
        # clicking its header again brings it straight back.
        col_section = CollapsibleSection("Column mapping", start_expanded=True)
        col_grid = QGridLayout()
        self.zre_combo = QComboBox()
        self.zim_combo = QComboBox()
        self.freq_combo = QComboBox()
        col_grid.addWidget(QLabel("Z real (Ω) column:"), 0, 0)
        col_grid.addWidget(self.zre_combo, 0, 1)
        col_grid.addWidget(QLabel("Z imaginary (Ω) column:"), 1, 0)
        col_grid.addWidget(self.zim_combo, 1, 1)
        col_grid.addWidget(QLabel("Frequency (Hz) column:"), 2, 0)
        col_grid.addWidget(self.freq_combo, 2, 1)
        self.zim_sign_combo = QComboBox()
        self.zim_sign_combo.addItems([
            "Column is -Im(Z) (positive values, common EC-Lab export)",
            "Column is Im(Z) as-measured (usually negative for capacitors)",
        ])
        col_grid.addWidget(QLabel("Im(Z) sign convention:"), 3, 0)
        col_grid.addWidget(self.zim_sign_combo, 3, 1)

        self.cycle_col_combo = QComboBox()
        self.cycle_col_combo.currentIndexChanged.connect(self._on_cycle_column_changed)
        col_grid.addWidget(QLabel("Cycle-number column (optional):"), 4, 0)
        col_grid.addWidget(self.cycle_col_combo, 4, 1)
        self.cycle_value_combo = QComboBox()
        self.cycle_value_combo.setEnabled(False)
        self.cycle_value_combo.currentIndexChanged.connect(self._on_cycle_value_changed)
        col_grid.addWidget(QLabel("Cycle to analyze:"), 5, 0)
        col_grid.addWidget(self.cycle_value_combo, 5, 1)
        cycle_note = QLabel(
            "If your file has multiple PEIS spectra stacked in one sheet "
            "(one cycle-number column, several full frequency sweeps back "
            "to back -- common for \"PEIS every N cycles\" EC-Lab "
            "protocols), select the cycle-number column here, then pick "
            "which cycle's sweep to analyze below. Leave on \"-- all rows "
            "--\" for a file with a single spectrum."
        )
        cycle_note.setWordWrap(True)
        cycle_note.setObjectName("Hint")
        col_grid.addWidget(cycle_note, 6, 0, 1, 2)

        preview_btn = QPushButton("Load && preview spectrum")
        preview_btn.clicked.connect(self.on_preview)
        col_grid.addWidget(preview_btn, 7, 0, 1, 2)
        # Short label: a checkbox cannot wrap, and the long one forced the panel to scroll sideways.
        self.bode_checkbox = QCheckBox("Show as Bode plot instead of Nyquist")
        self.bode_checkbox.setToolTip(
            "Bode plot: |Z| and phase against frequency.\n"
            "|Z| = sqrt(Z'^2 + Z''^2), phase = atan2(Z'', Z') -- the standard "
            "alternative EIS view (every commercial EIS tool offers both): "
            "Bode makes frequency-dependent behavior and phase transitions "
            "explicit in a way the Nyquist plot's Z'/-Z'' axes don't."
        )
        self.bode_checkbox.toggled.connect(self._on_bode_toggle_changed)
        col_grid.addWidget(self.bode_checkbox, 8, 0, 1, 2)
        col_section.addLayout(col_grid)
        self.data_section.addWidget(col_section)

        induct_section = CollapsibleSection("Inductive loop removal (optional)", start_expanded=True)
        induct_grid = QGridLayout()
        induct_note = QLabel(
            "A stray series inductance (cable/connector artifact) shows up "
            "on a standard -Z'' vs Z' Nyquist plot as the trace dipping "
            "BELOW the real axis (Im(Z) becomes positive) at high "
            "frequency. Rather than estimating and subtracting an "
            "inductance value (imprecise on real/noisy data, and any "
            "imprecision then shows up as a smaller version of the same "
            "distortion across the WHOLE curve), this simply DELETES "
            "those points -- the actual inductive loop itself -- from "
            "every calculation/plot below, leaving every remaining point "
            "as untouched raw data. Never modifies the loaded file/table."
        )
        induct_note.setWordWrap(True)
        induct_note.setObjectName("Hint")
        induct_grid.addWidget(induct_note, 0, 0, 1, 2)
        self.inductance_checkbox = QCheckBox("Remove inductive loop points")
        self.inductance_checkbox.setToolTip("Removes the points with Im(Z) > 0 near the highest frequency.")
        self.inductance_checkbox.toggled.connect(self._on_inductance_changed)
        induct_grid.addWidget(self.inductance_checkbox, 1, 0, 1, 2)
        self.inductance_status_label = QLabel("")
        self.inductance_status_label.setWordWrap(True)
        self.inductance_status_label.setObjectName("Hint")
        induct_grid.addWidget(self.inductance_status_label, 2, 0, 1, 2)
        induct_section.addLayout(induct_grid)
        self.data_section.addWidget(induct_section)

        kk_section = CollapsibleSection("Kramers-Kronig validity check (optional)", start_expanded=False)
        kk_grid = QGridLayout()
        kk_note = QLabel(
            "Checks whether this spectrum is even physically fittable by "
            "ANY causal, linear, stable circuit at all -- before spending "
            "time fitting one specific topology below. Fits a generic "
            "Voigt-element chain (Boukamp 1995's standard linear KK test, "
            "also used in NOVA/ZView/RelaxIS) and reports the residual at "
            "every point as a % of |Z|; large residuals point to a "
            "measurement problem (drift, nonlinearity, instrument "
            "artifact), not a bad circuit choice. Uses the same inductive-"
            "loop-cropped data as everything else below."
        )
        kk_note.setWordWrap(True)
        kk_note.setObjectName("Hint")
        kk_grid.addWidget(kk_note, 0, 0, 1, 2)
        kk_btn = QPushButton("▶ Run Kramers-Kronig validity test")
        kk_btn.clicked.connect(self.on_kramers_kronig)
        kk_grid.addWidget(kk_btn, 1, 0, 1, 2)
        self.kk_status_label = QLabel("")
        self.kk_status_label.setWordWrap(True)
        kk_grid.addWidget(self.kk_status_label, 2, 0, 1, 2)
        kk_grid.addWidget(theme.make_source_button(self, "Kramers-Kronig validity test", formula_sources.KRAMERS_KRONIG), 3, 0, 1, 2)
        kk_section.addLayout(kk_grid)
        self.data_section.addWidget(kk_section)

        yield_to_event_loop()  # Data section (often several CollapsibleSections) is fully built by this point -- yield before Configure
        self.configure_section = CollapsibleSection("2) Configure", start_expanded=True)
        left_layout.addWidget(self.configure_section)

        cap_section = CollapsibleSection("Low-frequency capacitance", start_expanded=True)
        cap_grid = QGridLayout()
        self.mass_spin_cap = QDoubleSpinBox(); self.mass_spin_cap.setDecimals(6)
        self.mass_spin_cap.setRange(0, 1000); self.mass_spin_cap.setSuffix(" g (0 = report total C, not specific)")
        cap_grid.addWidget(QLabel("Active mass:"), 0, 0)
        cap_grid.addWidget(self.mass_spin_cap, 0, 1)
        cap_btn = QPushButton("▶ Compute C from lowest-frequency point")
        cap_btn.clicked.connect(self.on_capacitance)
        cap_grid.addWidget(cap_btn, 1, 0, 1, 2)
        cap_grid.addWidget(theme.make_source_button(self, "EIS capacitance", formula_sources.EIS_CAPACITANCE), 2, 0, 1, 2)
        cap_section.addLayout(cap_grid)
        self.configure_section.addWidget(cap_section)

        cond_section = CollapsibleSection("Ionic conductivity (2-electrode ion-blocking cell)", start_expanded=True)
        cond_grid = QGridLayout()
        self.thickness_spin = QDoubleSpinBox(); self.thickness_spin.setDecimals(4)
        self.thickness_spin.setRange(0.0001, 100); self.thickness_spin.setValue(0.18); self.thickness_spin.setSuffix(" cm")
        self.area_spin = QDoubleSpinBox(); self.area_spin.setDecimals(4)
        self.area_spin.setRange(0.0001, 1000); self.area_spin.setValue(1.0); self.area_spin.setSuffix(" cm²")
        cond_grid.addWidget(QLabel("Electrolyte thickness L:"), 0, 0)
        cond_grid.addWidget(self.thickness_spin, 0, 1)
        cond_grid.addWidget(QLabel("Electrode area A:"), 1, 0)
        cond_grid.addWidget(self.area_spin, 1, 1)
        cond_btn = QPushButton("Compute σ from bulk resistance (Nyquist intercept)")
        cond_btn.clicked.connect(self.on_conductivity)
        cond_grid.addWidget(cond_btn, 2, 0, 1, 2)
        cond_grid.addWidget(theme.make_source_button(self, "Ionic conductivity", formula_sources.IONIC_CONDUCTIVITY), 3, 0, 1, 2)
        cond_section.addLayout(cond_grid)
        self.configure_section.addWidget(cond_section)

        fit_section = CollapsibleSection(
            f"Equivalent circuit fit — {len(circuits.all_circuit_names())} preset circuits", start_expanded=True
        )
        fit_grid = QGridLayout()

        recommend_note = QLabel(
            "Recommended starting points: the \"Supercapacitor (recommended)\" "
            "category for a full-spectrum fit (semicircle + bounded Warburg "
            "Wo/Ws + optional low-frequency tail capacitance -- the standard "
            "extended-Randles circuit for supercapacitors); the Transmission "
            "line (porous electrode) category for porous/high-surface-area "
            "carbons, where a plain Randles circuit often under-fits. Avoid "
            "the plain \"W\" (semi-infinite) Warburg for a full spectrum -- it "
            "cannot reproduce the near-vertical low-frequency capacitive turn "
            "and will often fit toward ~0 (see the source note below)."
        )
        recommend_note.setWordWrap(True)
        recommend_note.setObjectName("Hint")
        fit_grid.addWidget(recommend_note, 0, 0, 1, 2)

        self._circuits_by_category = circuits.circuits_by_category()
        self.category_combo = QComboBox()
        self.category_combo.addItems(list(self._circuits_by_category.keys()))
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        fit_grid.addWidget(QLabel("Category:"), 1, 0)
        fit_grid.addWidget(self.category_combo, 1, 1)

        self.model_combo = QComboBox()
        fit_grid.addWidget(QLabel("Circuit:"), 2, 0)
        fit_grid.addWidget(self.model_combo, 2, 1)
        # Default to the recommended full-spectrum supercapacitor circuit:
        # Rs-(Rct||Q)-Wo -- a resolvable charge-transfer semicircle plus the
        # physically-appropriate BOUNDED Warburg (not the plain semi-infinite
        # "W", which cannot reproduce the near-vertical low-frequency turn).
        self._select_circuit("supercap_Q_Wo")

        self.fit_btn = QPushButton("▶ Fit this circuit")
        self.fit_btn.clicked.connect(self.on_fit)
        fit_grid.addWidget(self.fit_btn, 3, 0, 1, 2)
        self.auto_btn = QPushButton(f"▶ Auto-detect best circuit (tries all {len(circuits.all_circuit_names())})")
        self.auto_btn.setToolTip(
            "Fits every circuit in the library to this spectrum and keeps "
            "the one with the lowest reduced χ² -- the results panel lists "
            "the top-ranked models and their fit quality, so the choice is "
            "never hidden, not just the winner. Runs in the background -- "
            "the window stays responsive while it works."
        )
        self.auto_btn.clicked.connect(self.on_auto_fit)
        fit_grid.addWidget(self.auto_btn, 4, 0, 1, 2)
        self.clear_btn = QPushButton("Clear results")
        self.clear_btn.setToolTip(
            "Resets the results panel, plot, circuit diagram, and table -- "
            "so a fresh fit always starts clean and a stale result can't "
            "get exported or recorded by accident."
        )
        self.clear_btn.clicked.connect(self.on_clear_results)
        fit_grid.addWidget(self.clear_btn, 5, 0, 1, 2)
        self.cancel_fit_btn = make_cancel_button("■ Cancel fit")
        fit_grid.addWidget(self.cancel_fit_btn, 6, 0, 1, 2)
        fit_grid.addWidget(theme.make_source_button(self, "Equivalent circuit fit", formula_sources.EIS_CIRCUIT_FIT), 6, 0, 1, 2)
        fit_section.addLayout(fit_grid)
        self.configure_section.addWidget(fit_section)

        left_layout.addStretch()
        yield_to_event_loop()  # right before wrapping in QScrollArea, which forces an expensive full-subtree sizeHint pass
        splitter.addWidget(make_scrollable_panel(left))
        yield_to_event_loop()  # left settings panel is the biggest single chunk -- yield partway through construction

        right = QWidget()
        right_layout = QVBoxLayout(right)

        self.plot = PlotPanel()
        show_empty_state(self.plot, "Load an EIS file, then preview, compute, or fit a circuit")
        self.circuit_diagram = PlotWidget(figsize=(5, 2.6))
        self.circuit_diagram.setMinimumHeight(200)      # a shorter diagram cut off its own title
        self.circuit_diagram.ax.axis("off")
        self.circuit_diagram.ax.set_title("Equivalent circuit diagram (fit a circuit to draw it)",
                                           fontsize=9, color=theme.INK_DIM)
        self.circuit_diagram.draw()

        self.result_card = ResultCard()
        right_layout.addWidget(self.result_card)

        self.results_text = QTextEdit()
        self.results_text.setReadOnly(True)
        self.table = make_table_view()
        self.table_model = DataFrameModel()
        self.table.setModel(self.table_model)

        results_splitter = make_resizable_results_panel(
            ("Plot", self.plot), ("Circuit diagram", self.circuit_diagram),
            ("Results summary", self.results_text), ("Data table", self.table),
            sizes=[320, 200, 160, 160],
        )
        # Guarantees the plot/table area can never be crushed below a
        # usable size now that the right panel is wrapped in a scroll
        # area (see make_scrollable_panel(right) below) -- a too-short
        # window scrolls instead of shrinking the plot to a sliver.
        results_splitter.setMinimumHeight(840)
        right_layout.addWidget(results_splitter, stretch=1)
        yield_to_event_loop()  # plot/table splitter is the other big chunk -- yield again before the remaining (usually lighter) widgets

        table_actions_row = QHBoxLayout()
        remove_rows_btn = QPushButton("🗑 Remove selected row(s) && redraw")
        remove_rows_btn.setToolTip(
            "Excludes the row(s) currently selected in the table above "
            "(click a row, Shift/Ctrl-click for more) from this file's "
            "data -- e.g. to drop an obvious outlier point -- then "
            "re-plots the Nyquist curve from what's left. Only affects "
            "this loaded copy of the data, never the original file."
        )
        remove_rows_btn.clicked.connect(self.on_remove_selected_rows)
        table_actions_row.addWidget(remove_rows_btn)
        self.undo_remove_rows_btn = QPushButton("↶ Undo row removal")
        self.undo_remove_rows_btn.setEnabled(False)
        self.undo_remove_rows_btn.setToolTip(
            "Restores the data table to how it was just before the last "
            "row removal. Shortcut: Ctrl+Z (while the data table has focus)."
        )
        self.undo_remove_rows_btn.clicked.connect(self.on_undo_remove_rows)
        table_actions_row.addWidget(self.undo_remove_rows_btn)
        self.redo_remove_rows_btn = QPushButton("↷ Redo row removal")
        self.redo_remove_rows_btn.setEnabled(False)
        self.redo_remove_rows_btn.setToolTip(
            "Re-applies the last row removal after an Undo. "
            "Shortcut: Ctrl+Y (while the data table has focus)."
        )
        self.redo_remove_rows_btn.clicked.connect(self.on_redo_remove_rows)
        table_actions_row.addWidget(self.redo_remove_rows_btn)
        table_actions_row.addStretch()
        right_layout.addLayout(table_actions_row)
        install_undo_redo_shortcuts(self.table, self.on_undo_remove_rows, self.on_redo_remove_rows)

        diagram_export_row = QHBoxLayout()
        self.diagram_values_checkbox = QCheckBox("Show fitted values on diagram")
        self.diagram_values_checkbox.setChecked(True)
        self.diagram_values_checkbox.setToolTip(
            "Uncheck to draw/export just the bare circuit schematic (element "
            "symbols and topology only) with no fitted numbers on it -- e.g. "
            "for a publication figure where the values are reported "
            "separately in a table."
        )
        self.diagram_values_checkbox.toggled.connect(self._redraw_circuit_diagram)
        diagram_export_row.addWidget(self.diagram_values_checkbox)
        self.export_diagram_btn = QPushButton("⬇ Export circuit diagram as image…")
        self.export_diagram_btn.setEnabled(False)
        self.export_diagram_btn.clicked.connect(self.on_export_diagram)
        diagram_export_row.addWidget(self.export_diagram_btn)
        diagram_export_row.addStretch()
        right_layout.addLayout(diagram_export_row)
        # On its own row: sharing the diagram row made the results panel 560 px wide.
        maximize_row = QHBoxLayout()
        maximize_row.addStretch()
        maximize_row.addWidget(make_maximize_results_button(splitter))
        right_layout.addLayout(maximize_row)

        self.export_btn = make_export_button(
            self, "EIS", lambda: self.last_result, lambda: self.last_raw_df,
            source_note="EIS (impedance) analysis — Supercapacitor & DSC Analysis Suite",
        )
        right_layout.addWidget(self.export_btn)

        self.record_panel = RecordLogPanel("EIS")
        self.record_panel.bind(lambda: self.last_result)
        right_layout.addWidget(self.record_panel)

        batch_section = CollapsibleSection("Batch results (multiple files)", closable=True)
        self.batch_table = make_table_view()
        self.batch_table_model = DataFrameModel()
        self.batch_table.setModel(self.batch_table_model)
        self.batch_table.setMinimumHeight(160)
        batch_section.addWidget(self.batch_table)
        self.batch_export_btn = make_export_button(
            self, "EIS batch", lambda: {"Files in batch table": len(self.batch_df) if self.batch_df is not None else 0},
            lambda: self.batch_df,
            source_note="EIS batch import (multiple files) — Supercapacitor & DSC Analysis Suite",
        )
        batch_section.addWidget(self.batch_export_btn)
        right_layout.addWidget(batch_section)

        splitter.addWidget(make_scrollable_panel(right))
        splitter.setSizes([420, 700])
        configure_collapsible_main_splitter(splitter)
        attach_section_restore_menu(right, right.findChildren(CollapsibleSection) + right.findChildren(RecordLogPanel))

    # -------------------------------------------------------------- events
    def on_open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open EIS data file", "",
            "Data files (*.xlsx *.xls *.csv *.txt *.mpt *.mpr *.DTA *.z *.par);;All files (*)"
        )
        if not path:
            return
        self._path = path
        if path.lower().endswith((".xlsx", ".xls")):
            try:
                sheets = list_excel_sheets(path)
            except DataLoadError as e:
                QMessageBox.critical(self, "Error", str(e))
                return
            self.sheet_combo.blockSignals(True)
            self.sheet_combo.clear()
            self.sheet_combo.addItems(sheets)
            self.sheet_combo.blockSignals(False)
            self.sheet_combo.setEnabled(True)
            self._load_current_selection()
        else:
            self.sheet_combo.clear()
            self.sheet_combo.setEnabled(False)
            self._load_dataframe(path, sheet_name=0)

    def on_sheet_changed(self):
        if hasattr(self, "_path"):
            self._load_current_selection()

    def _load_current_selection(self):
        self._load_dataframe(self._path, sheet_name=self.sheet_combo.currentText())

    def _load_dataframe(self, path, sheet_name):
        try:
            df = load_data_file(path, sheet_name=sheet_name)
        except DataLoadError as e:
            QMessageBox.critical(self, "Error loading file", str(e))
            return
        invalidate_results(self)
        if isinstance(df, dict):
            df = list(df.values())[0]
        self.df = df
        # A fresh file load makes any pending row-removal undo/redo stale.
        self._undo_df_snapshot = None
        self._redo_df_snapshot = None
        self.undo_remove_rows_btn.setEnabled(False)
        self.redo_remove_rows_btn.setEnabled(False)
        self.status_label.setText(f"Loaded {len(df)} rows, {len(df.columns)} columns")

        cols = list(df.columns)
        for combo in (self.zre_combo, self.zim_combo, self.freq_combo):
            combo.clear()
            combo.addItem("-- select --")
            combo.addItems([str(c) for c in cols])
        zre_guess = find_column(df, "z_re")
        zim_guess = find_column(df, "z_im")
        f_guess = find_column(df, "freq")
        if zre_guess:
            self.zre_combo.setCurrentText(zre_guess)
        if zim_guess:
            self.zim_combo.setCurrentText(zim_guess)
            self.zim_sign_combo.setCurrentIndex(0 if zim_is_negated(zim_guess) else 1)
        if f_guess:
            self.freq_combo.setCurrentText(f_guess)

        self.cycle_col_combo.blockSignals(True)
        self.cycle_col_combo.clear()
        self.cycle_col_combo.addItem("-- none / single spectrum --")
        self.cycle_col_combo.addItems([str(c) for c in cols])
        self.cycle_col_combo.blockSignals(False)
        cycle_guess = find_column(df, "cycle")
        if cycle_guess:
            self.cycle_col_combo.setCurrentText(cycle_guess)  # triggers _on_cycle_column_changed
        else:
            self._on_cycle_column_changed()

        self.table_model.set_dataframe(df)

    def _on_cycle_column_changed(self):
        self.cycle_value_combo.blockSignals(True)
        self.cycle_value_combo.clear()
        col = self.cycle_col_combo.currentText()
        if self.df is None or col == "-- none / single spectrum --" or not col:
            self.cycle_value_combo.addItem("-- all rows --")
            self.cycle_value_combo.setEnabled(False)
        else:
            try:
                values = sorted(self.df[col].dropna().unique().tolist())
            except TypeError:
                values = sorted(self.df[col].dropna().astype(str).unique().tolist())
            self.cycle_value_combo.addItem("-- all rows --")
            for v in values:
                label = f"{v:g}" if isinstance(v, float) else str(v)
                self.cycle_value_combo.addItem(f"Cycle {label}", userData=v)
            self.cycle_value_combo.setEnabled(len(values) > 0)
        self.cycle_value_combo.blockSignals(False)

    def _on_cycle_value_changed(self):
        if self.df is None:
            return
        df = self._current_df()
        if df is not None:
            self.table_model.set_dataframe(df)
        # refresh the Nyquist preview automatically if columns are already picked
        if "-- select --" not in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                                   self.freq_combo.currentText()):
            self.on_preview()

    def _current_df(self) -> pd.DataFrame | None:
        """self.df, filtered to just the selected cycle's rows if a cycle
        column and a specific cycle are chosen -- otherwise the full
        dataframe unchanged."""
        if self.df is None:
            return None
        col = self.cycle_col_combo.currentText()
        if col == "-- none / single spectrum --" or not col:
            return self.df
        if self.cycle_value_combo.currentIndex() <= 0:  # "-- all rows --"
            return self.df
        cycle_value = self.cycle_value_combo.currentData()
        return self.df[self.df[col] == cycle_value]

    def _get_eis_arrays_raw(self):
        """freq/Z_re/Z_im exactly as loaded and column-mapped, with NO
        inductance correction applied -- used directly by
        on_autodetect_inductance (fitting L from data that already had L
        subtracted would be circular) and as the base for
        _get_eis_arrays()."""
        if self.df is None:
            QMessageBox.warning(self, "No data", "Load a file first.")
            return None
        if not warn_if_multiple_cycles_not_selected(self, self.df, self.cycle_col_combo, self.cycle_value_combo):
            return None
        df = self._current_df()
        zre_col, zim_col, f_col = (self.zre_combo.currentText(), self.zim_combo.currentText(),
                                    self.freq_combo.currentText())
        if "-- select --" in (zre_col, zim_col, f_col):
            QMessageBox.warning(self, "Missing columns", "Select Z real, Z imaginary, and frequency columns.")
            return None
        if df.empty:
            QMessageBox.warning(self, "No rows", "The selected cycle has no rows -- pick a different cycle.")
            return None
        try:
            zre = df[zre_col].astype(float).to_numpy()
            zim_raw = df[zim_col].astype(float).to_numpy()
            freq = df[f_col].astype(float).to_numpy()
        except (ValueError, TypeError):
            QMessageBox.critical(self, "Data error", "Selected columns are not numeric.")
            return None

        # normalize to signed Im(Z) as-measured (negative for capacitive systems)
        if self.zim_sign_combo.currentIndex() == 0:
            zim = -zim_raw
        else:
            zim = zim_raw

        order = np.argsort(-freq)  # high to low frequency, standard Nyquist trace order
        return freq[order], zre[order], zim[order]

    def _get_eis_arrays(self):
        """freq/Z_re/Z_im with the inductive-loop points cropped out if
        the user has checked "Remove inductive loop points" -- the single
        choke point every calculation/fit in this tab reads through, so
        toggling the checkbox transparently affects preview, capacitance,
        conductivity, and circuit fitting alike without ever mutating
        self.df."""
        raw = self._get_eis_arrays_raw()
        if raw is None:
            return None
        freq, zre, zim = raw
        if self.inductance_checkbox.isChecked():
            freq, zre, zim = eis.crop_inductive_loop_points(freq, zre, zim)
        return freq, zre, zim

    def _on_inductance_changed(self):
        if self.df is None:
            return
        if "-- select --" in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                               self.freq_combo.currentText()):
            return
        if self.inductance_checkbox.isChecked():
            raw = self._get_eis_arrays_raw()
            if raw is not None:
                freq, _zre, zim = raw
                n_points = eis.inductive_point_count(freq, zim)
                if n_points == 0:
                    self.inductance_status_label.setText(
                        "No inductive loop found at the highest frequency -- nothing removed."
                    )
                else:
                    self.inductance_status_label.setText(
                        f"Removed {n_points} point(s) from the highest-frequency end "
                        f"({len(freq) - n_points} of {len(freq)} points remain)."
                    )
        else:
            self.inductance_status_label.setText("")
        self.on_preview()

    def on_kramers_kronig(self):
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        try:
            result = eis.kramers_kronig_test(freq, zre, zim)
        except ValueError as e:
            QMessageBox.critical(self, "Calculation error", str(e))
            return
        verdict = "PASSED" if result.passed else "FAILED"
        if result.passed and result.systematic_trend:
            verdict = "PASSED, but with a systematic trend"
        theme.set_status_style(self.kk_status_label,
                               "bad" if not result.passed else ("warn" if result.systematic_trend else "good"))
        self.kk_status_label.setText(
            f"Kramers-Kronig test {verdict} -- max residual {result.max_residual_percent:.3g}% "
            f"(mean {result.mean_residual_percent:.3g}%) across {result.num_elements} fitted elements. "
            + ("Data looks physically self-consistent; proceed to circuit fitting."
               if result.passed else
               "Large residuals -- re-check the measurement (drift/nonlinearity/instrument "
               "artifacts) before trusting any circuit fit against this spectrum.")
        )
        lines = [
            f"Kramers-Kronig linear validity test (Boukamp 1995 measurement model): {verdict}",
            f"Max |residual| = {result.max_residual_percent:.4g}% of |Z|",
            f"Mean |residual| = {result.mean_residual_percent:.4g}% of |Z|",
            f"Voigt elements used = {result.num_elements}",
            f"Residual lag-1 autocorrelation = {result.residual_autocorrelation:.2f} "
            "(near 0 = random noise; near 1 = smooth trend, e.g. drift during the sweep)",
            "",
            "Pass/fail threshold is a practical heuristic (max residual <= 5%), not a "
            "value from the source paper -- always also look at whether the residual "
            "vs. frequency trend below looks random (fine) or systematic (a problem).",
        ]
        self.results_text.setPlainText("\n".join(lines))
        self.result_card.set_headline(f"Kramers-Kronig: {verdict}", f"max residual {result.max_residual_percent:.3g}%")
        self.result_card.set_secondary([
            ("Mean residual", f"{result.mean_residual_percent:.3g}%"),
            ("Voigt elements used", str(result.num_elements)),
        ])
        kk_warnings = [] if result.passed else [
            "Spectrum failed the Kramers-Kronig validity check -- see the results panel."]
        if result.systematic_trend:
            kk_warnings.append(
                "The residuals follow a smooth trend with frequency rather than scattering "
                "randomly -- the signature of drift (or a non-steady system) during the sweep, "
                "even though the residuals are small. Re-measure or check the cell stabilised.")
        self.result_card.set_warnings(kk_warnings)

        # Plots the residual trend itself -- the text above can only report
        # a single max/mean number, but a RANDOM-looking scatter around
        # zero vs. a SYSTEMATIC trend with frequency is the actual signal
        # this test is meant to surface (see the module comment above
        # kramers_kronig_test for why), and that distinction isn't visible
        # from the numbers alone.
        self._reset_plot_axes()
        self.plot.ax.axhline(0, color=theme.INK_DIM, linewidth=0.8)
        self.plot.ax.plot(result.frequency_hz, result.residual_re_percent, "o-",
                           color=theme.RAW, markersize=3, linewidth=1, label="Re(Z) residual")
        self.plot.ax.plot(result.frequency_hz, result.residual_im_percent, "s--",
                           color=theme.FIT, markersize=3, linewidth=1, label="Im(Z) residual")
        self.plot.ax.set_xscale("log")
        self.plot.ax.set_xlabel("Frequency (Hz)")
        self.plot.ax.set_ylabel("Residual (% of |Z|)")
        self.plot.ax.set_title(f"Kramers-Kronig residuals — {verdict}")
        self.plot.ax.legend()
        theme.apply_plot_style(self.plot.ax)
        self.plot.fig.tight_layout()
        self.plot.draw()

        self.last_result = {
            "Kramers-Kronig verdict": verdict,
            "Max residual (%)": result.max_residual_percent,
            "Mean residual (%)": result.mean_residual_percent,
            "Voigt elements used": result.num_elements,
        }
        self.last_raw_df = pd.DataFrame({
            "frequency_hz": result.frequency_hz,
            "residual_re_percent": result.residual_re_percent,
            "residual_im_percent": result.residual_im_percent,
        })
        self.export_btn.setEnabled(True)

    def on_remove_selected_rows(self):
        if self.df is None:
            QMessageBox.warning(self, "No data", "Load a file first.")
            return
        displayed_df = self._current_df()
        sel = self.table.selectionModel()
        rows = sorted({idx.row() for idx in sel.selectedIndexes()}) if sel is not None else []
        if not rows:
            QMessageBox.information(self, "Nothing selected", "Select one or more rows in the table first.")
            return
        # Drop by the ORIGINAL index labels of the selected rows, not raw
        # positions -- when a cycle filter is active, `displayed_df` is a
        # subset of self.df with non-contiguous labels, and those labels
        # (not display positions) are what correctly identify the same
        # rows back in the unfiltered self.df.
        labels_to_drop = displayed_df.index[rows]
        new_df = self.df.drop(index=labels_to_drop).reset_index(drop=True)
        if new_df.empty:
            QMessageBox.warning(self, "Cannot remove all rows", "At least one row must remain.")
            return
        self._undo_df_snapshot = self.df
        self._redo_df_snapshot = None  # a new removal starts a new history branch
        self.undo_remove_rows_btn.setEnabled(True)
        self.redo_remove_rows_btn.setEnabled(False)
        self.df = new_df
        self._on_cycle_column_changed()  # cycle-value list may need to shrink
        self.table_model.set_dataframe(self._current_df())
        self.status_label.setText(f"Loaded {len(self.df)} rows, {len(self.df.columns)} columns (rows removed)")
        if "-- select --" not in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                                   self.freq_combo.currentText()):
            self.on_preview()
        show_toast(self, f"Removed {len(rows)} row(s) -- {len(self.df)} rows remain.")

    def on_undo_remove_rows(self):
        if self._undo_df_snapshot is None:
            return
        self._redo_df_snapshot = self.df
        self.df = self._undo_df_snapshot
        self._undo_df_snapshot = None
        self.undo_remove_rows_btn.setEnabled(False)
        self.redo_remove_rows_btn.setEnabled(True)
        self._on_cycle_column_changed()
        self.table_model.set_dataframe(self._current_df())
        self.status_label.setText(f"Loaded {len(self.df)} rows, {len(self.df.columns)} columns (row removal undone)")
        if "-- select --" not in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                                   self.freq_combo.currentText()):
            self.on_preview()
        show_toast(self, f"Undid row removal -- {len(self.df)} rows restored.")

    def on_redo_remove_rows(self):
        if self._redo_df_snapshot is None:
            return
        self._undo_df_snapshot = self.df
        self.df = self._redo_df_snapshot
        self._redo_df_snapshot = None
        self.undo_remove_rows_btn.setEnabled(True)
        self.redo_remove_rows_btn.setEnabled(False)
        self._on_cycle_column_changed()
        self.table_model.set_dataframe(self._current_df())
        self.status_label.setText(f"Loaded {len(self.df)} rows, {len(self.df.columns)} columns (row removal re-applied)")
        if "-- select --" not in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                                   self.freq_combo.currentText()):
            self.on_preview()
        show_toast(self, f"Redid row removal -- {len(self.df)} rows remain.")

    def _reset_plot_axes(self):
        """Clears the main results plot for a fresh redraw. Also removes
        any leftover Bode-plot phase twin-axis first -- ax.clear() only
        clears the axes it's called on, not a sibling twinx() axis, which
        would otherwise linger (a stale phase axis/label) behind a later
        Nyquist or fit-overlay plot drawn on the primary axes."""
        if self._bode_twin_ax is not None:
            self._bode_twin_ax.remove()
            self._bode_twin_ax = None
        self.plot.ax.clear()

    def _on_bode_toggle_changed(self):
        if self.df is None:
            return
        if "-- select --" in (self.zre_combo.currentText(), self.zim_combo.currentText(),
                               self.freq_combo.currentText()):
            return
        self.on_preview()

    def on_preview(self):
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        self._reset_plot_axes()
        if self.bode_checkbox.isChecked():
            order = np.argsort(freq)
            f_sorted = freq[order]
            z_mag = np.sqrt(zre[order] ** 2 + zim[order] ** 2)
            phase_deg = np.degrees(np.arctan2(zim[order], zre[order]))
            self.plot.ax.plot(f_sorted, z_mag, "o-", color=theme.RAW, markersize=3, linewidth=1, label="|Z|")
            self.plot.ax.set_xscale("log")
            self.plot.ax.set_yscale("log")
            self.plot.ax.set_xlabel("Frequency (Hz)")
            self.plot.ax.set_ylabel("|Z| (Ω)", color=theme.RAW)
            self.plot.ax.tick_params(axis="y", labelcolor=theme.RAW)
            self._bode_twin_ax = self.plot.ax.twinx()
            self._bode_twin_ax.plot(f_sorted, phase_deg, "s--", color=theme.FIT, markersize=3, linewidth=1, label="Phase")
            # Readable ink, not the light trace colour; "(dashed)" ties the axis to its curve.
            self._bode_twin_ax.set_ylabel("Phase (degrees, dashed)")
            self.plot.ax.set_title("Bode plot")
        else:
            self.plot.ax.plot(zre, -zim, "o-", color=theme.RAW, markersize=3, linewidth=1)
            self.plot.ax.set_xlabel("Z' (Ω)")
            self.plot.ax.set_ylabel("-Z'' (Ω)")
            self.plot.ax.set_title("Nyquist plot")
            self.plot.ax.set_aspect("equal", adjustable="datalim")
        theme.apply_plot_style(self.plot.ax)
        if self._bode_twin_ax is not None and self._bode_twin_ax in self.plot.fig.axes:
            theme.style_twin_axis(self._bode_twin_ax)
        self.plot.fig.tight_layout()
        self.plot.draw()
        # Column mapping/inductance-removal setup is done with once the
        # spectrum has been successfully previewed -- collapse Data so
        # Configure (pick an analysis) gets the attention.
        self.data_section.set_expanded(False)

    def on_capacitance(self):
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        idx = int(np.argmin(freq))  # lowest frequency point
        mass_g = self.mass_spin_cap.value()
        try:
            c = eis.capacitance_from_eis(zim[idx], freq[idx], mass_g=mass_g if mass_g > 0 else None)
        except ValueError as e:
            QMessageBox.critical(self, "Calculation error", str(e))
            return
        unit = "F/g" if mass_g > 0 else "F"
        esr = eis.high_frequency_intercept_from_nyquist(freq, zre, zim)
        lines = [
            f"Lowest frequency used: {freq[idx]:.6g} Hz",
            f"Z''(that frequency) = {zim[idx]:.6g} Ω",
            f"Capacitance C = {c:.6g} {unit}",
            "",
            f"ESR (real-axis intercept at min |Z''|) = {esr:.4f} Ω",
        ]
        self.results_text.setPlainText("\n".join(lines))
        self.result_card.set_headline("Capacitance C", f"{c:.6g} {unit}")
        self.result_card.set_secondary([
            ("Lowest frequency used", f"{freq[idx]:.6g} Hz"),
            ("ESR", f"{esr:.4f} Ω"),
        ])
        self.result_card.set_warnings([])

        self.last_result = {
            "Lowest frequency used (Hz)": freq[idx],
            "Z''(that frequency) (Ω)": zim[idx],
            f"Capacitance C ({unit})": c,
            "ESR, real-axis intercept (Ω)": esr,
        }
        self.last_raw_df = pd.DataFrame({"frequency_hz": freq, "z_re_ohm": zre, "z_im_ohm": zim})
        self.export_btn.setEnabled(True)

    def on_conductivity(self):
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        r_bulk = eis.bulk_resistance_from_nyquist(zre, zim, frequency_hz=freq)
        try:
            sigma = eis.ionic_conductivity_s_per_cm(r_bulk, self.thickness_spin.value(), self.area_spin.value())
        except ValueError as e:
            QMessageBox.critical(self, "Calculation error", str(e))
            return
        lines = [
            f"Bulk resistance (Nyquist real-axis intercept) R = {r_bulk:.4f} Ω",
            f"Thickness L = {self.thickness_spin.value():.4f} cm",
            f"Area A = {self.area_spin.value():.4f} cm²",
            "",
            f"Ionic conductivity σ = L / (R·A) = {sigma:.6g} S/cm  "
            f"({sigma * 1000:.4f} mS/cm)",
        ]
        self.results_text.setPlainText("\n".join(lines))
        self.result_card.set_headline("Ionic conductivity σ", f"{sigma:.6g} S/cm ({sigma * 1000:.4f} mS/cm)")
        self.result_card.set_secondary([
            ("Bulk resistance R", f"{r_bulk:.4f} Ω"),
            ("Thickness L", f"{self.thickness_spin.value():.4f} cm"),
            ("Area A", f"{self.area_spin.value():.4f} cm²"),
        ])
        self.result_card.set_warnings([])

        self.last_result = {
            "Bulk resistance R, Nyquist real-axis intercept (Ω)": r_bulk,
            "Electrolyte thickness L (cm)": self.thickness_spin.value(),
            "Electrode area A (cm²)": self.area_spin.value(),
            "Ionic conductivity σ (S/cm)": sigma,
            "Ionic conductivity σ (mS/cm)": sigma * 1000,
        }
        self.last_raw_df = pd.DataFrame({"frequency_hz": freq, "z_re_ohm": zre, "z_im_ohm": zim})
        self.export_btn.setEnabled(True)

    def _on_category_changed(self):
        category = self.category_combo.currentText()
        specs = self._circuits_by_category.get(category, [])
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for spec in specs:
            self.model_combo.addItem(spec.display, userData=spec.name)
        self.model_combo.blockSignals(False)

    def _select_circuit(self, model_name: str) -> None:
        """Move the category/circuit combos to match `model_name`, so
        "Fit this circuit" and subsequent exports stay consistent with
        whatever the last auto-fit (or manual pick) put on screen."""
        spec = circuits.get_circuit(model_name)
        cat_idx = self.category_combo.findText(spec.category)
        if cat_idx >= 0:
            self.category_combo.setCurrentIndex(cat_idx)  # triggers _on_category_changed if it moved
        self._on_category_changed()  # idempotent -- guarantees model_combo matches the category either way
        idx = self.model_combo.findData(model_name)
        if idx >= 0:
            self.model_combo.setCurrentIndex(idx)

    def on_clear_results(self):
        # self.table shows the loaded FILE's raw data (unrelated to the fit
        # result), so it's intentionally left alone here.
        self.last_result = None
        self.last_raw_df = None
        self._last_fit_spec = None
        self._last_fit_params = None
        self.results_text.clear()
        self.result_card.clear()
        if self._bode_twin_ax is not None:
            self._bode_twin_ax.remove()
            self._bode_twin_ax = None
        show_empty_state(self.plot, "Load an EIS file, then preview, compute, or fit a circuit")
        self.circuit_diagram.ax.clear()
        self.circuit_diagram.ax.axis("off")
        self.circuit_diagram.ax.set_title("Equivalent circuit diagram (fit a circuit to draw it)",
                                           fontsize=9, color=theme.INK_DIM)
        self.circuit_diagram.draw()
        self.export_btn.setEnabled(False)
        self.export_diagram_btn.setEnabled(False)

    def _fit_control_buttons(self) -> list:
        return [self.fit_btn, self.auto_btn, self.clear_btn, self.batch_btn]

    def on_fit(self):
        if self._fit_worker is not None:
            return  # a fit is already running -- ignore a double-click
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        model = self.model_combo.currentData()
        if not model:
            QMessageBox.warning(self, "No circuit selected", "Choose a circuit from the list first.")
            return

        set_controls_busy(self._fit_control_buttons(), True, busy_texts={self.fit_btn: "Fitting…"})
        self.status_label.setText(f"Fitting {eis.CIRCUIT_DISPLAY_NAMES.get(model, model)}…")

        worker = AnalysisWorker(lambda: eis.fit_equivalent_circuit(freq, zre, zim, model=model, multistart=True))
        self._fit_worker = worker
        attach_cancel(self.cancel_fit_btn, worker, self.status_label, "fit")
        worker.succeeded.connect(for_current_data(self, lambda result: self._render_fit_result(freq, zre, zim, result)))
        worker.failed.connect(lambda msg: QMessageBox.critical(self, "Fit error", msg))
        worker.finished.connect(self._on_fit_worker_finished)
        worker.start()

    def on_auto_fit(self):
        if self._fit_worker is not None:
            return  # a fit is already running -- ignore a double-click
        data = self._get_eis_arrays()
        if data is None:
            return
        freq, zre, zim = data
        n_total = len(circuits.all_circuit_names())

        set_controls_busy(self._fit_control_buttons(), True,
                           busy_texts={self.auto_btn: f"Running auto-fit across {n_total} circuits…"})
        self.status_label.setText(f"Running auto-fit across {n_total} circuits… (window stays responsive)")

        worker = AnalysisWorker(lambda: eis.auto_fit_equivalent_circuit(
            freq, zre, zim, progress_callback=lambda done, total, m: worker.report(done, total, m)))
        self._fit_worker = worker
        attach_cancel(self.cancel_fit_btn, worker, self.status_label, "auto-fit")
        worker.progress.connect(lambda done, total, m: self.status_label.setText(
            f"Auto-fit: {done}/{total} circuits ({eis.CIRCUIT_DISPLAY_NAMES.get(m, m)})…"))
        worker.succeeded.connect(for_current_data(self, lambda result: self._on_auto_fit_done(freq, zre, zim, result)))
        worker.failed.connect(lambda msg: QMessageBox.critical(self, "Auto-detect failed", msg))
        worker.finished.connect(self._on_fit_worker_finished)
        worker.start()

    def _on_auto_fit_done(self, freq, zre, zim, result):
        best, attempts = result

        # move the category/circuit combos to match the winner, so "Fit
        # this circuit" and subsequent exports stay consistent with what's
        # on screen
        self._select_circuit(best.model)

        n_ok = sum(1 for _, r, _ in attempts if r is not None)
        n_failed = len(attempts) - n_ok
        TOP_N = 15
        ranked = sorted(
            (a for a in attempts if a[1] is not None),
            key=lambda item: item[1].aicc,
        )
        ranking_lines = [
            f"Tried {len(attempts)} circuits ({n_ok} fit successfully"
            + (f", {n_failed} could not be fit" if n_failed else "") + ").",
            f"Top {min(TOP_N, len(ranked))} by AICc (lower = better; penalises extra parameters).",
            "Within 2 AICc units of the best, the data cannot tell models apart, and the",
            "simplest one with no parameter at a bound is selected.", "",
        ]
        best_aicc = ranked[0][1].aicc if ranked else 0.0
        for m, r, err in ranked[:TOP_N]:
            name = eis.CIRCUIT_DISPLAY_NAMES.get(m, m)
            marker = "  <-- selected" if m == best.model else ""
            ranking_lines.append(f"  ΔAICc={r.aicc - best_aicc:8.2f}  residual {r.rel_rms_percent:6.2f} %  "
                                  f"({len(r.params)} params)  {name}{marker}")
        ranking_lines.append("")
        ranking_lines.append(
            "Note: models with more free parameters can fit numerically better "
            "even when not physically more appropriate -- the winner is the "
            "best statistical fit among the models tried, not automatically "
            "the most physically correct circuit for your system. Check the "
            "overlay plot and whether the winning circuit makes physical "
            "sense for your electrode/electrolyte before trusting it."
        )
        self._render_fit_result(freq, zre, zim, best, extra_header_lines=ranking_lines)

    def _on_fit_worker_finished(self):
        n_total = len(circuits.all_circuit_names())
        set_controls_busy(
            self._fit_control_buttons(), False,
            busy_texts={self.fit_btn: "Fitting…", self.auto_btn: f"Running auto-fit across {n_total} circuits…"},
        )
        if self.df is not None:
            self.status_label.setText(f"Loaded {len(self.df)} rows, {len(self.df.columns)} columns")
        self._fit_worker = None

    def _render_fit_result(self, freq, zre, zim, result, extra_header_lines=None):
        lines = list(extra_header_lines) if extra_header_lines else []
        lines += [f"Model: {result.display_name}",
                  f"RMS residual = {result.rel_rms_percent:.3g} % of |Z|   (weighting: {result.weighting})",
                  f"AICc = {result.aicc:.6g}   reduced χ² = {result.reduced_chi_squared:.6g}", ""]
        for name, val in result.params.items():
            err = result.param_errors.get(name, float("nan"))
            err_str = f" ± {err:.4g}" if not np.isnan(err) else " (± unavailable)"
            lines.append(f"  {name} = {val:.6g}{err_str}")
        if result.warnings:
            lines.append("")
            lines.append("⚠ Parameter warnings:")
            for w in result.warnings:
                lines.append(f"  - {w}")
        lines.append("")
        lines.append("Fit quality note: nonlinear least squares can converge to a local "
                      "minimum, especially with noisy or sparse spectra -- inspect the "
                      "overlay plot, not just χ², before trusting the fitted values.")
        self.results_text.setPlainText("\n".join(lines))

        # A fit is only "good" if it tracks the data closely AND nothing was flagged: a
        # parameter pinned at a bound or a wrong-topology misfit can hide behind a small χ².
        fit_ok = result.rel_rms_percent < 5.0 and not result.warnings
        self.result_card.set_headline(
            "Model" if fit_ok else "Model — check warnings",
            result.display_name,
        )
        param_pairs = [(name, f"{val:.6g}") for name, val in result.params.items()]
        MAX_SECONDARY_PARAMS = 6
        secondary = [("RMS residual", f"{result.rel_rms_percent:.3g} % of |Z|")] + param_pairs[:MAX_SECONDARY_PARAMS]
        if len(param_pairs) > MAX_SECONDARY_PARAMS:
            secondary.append(("", f"+ {len(param_pairs) - MAX_SECONDARY_PARAMS} more parameter(s) below"))
        self.result_card.set_secondary(secondary)
        self.result_card.set_warnings(list(result.warnings))

        self._reset_plot_axes()
        self.plot.ax.plot(zre, -zim, "o", color=theme.RAW, markersize=4, label="Data (raw)")
        self.plot.ax.plot(result.z_fit_re, -result.z_fit_im, "--", color=theme.FIT, linewidth=1.5,
                           label=f"{result.display_name} fit")
        self.plot.ax.set_xlabel("Z' (Ω)")
        self.plot.ax.set_ylabel("-Z'' (Ω)")
        if fit_ok:
            status = f"residual {result.rel_rms_percent:.2g} % of |Z|"
        elif result.warnings:
            status = f"{len(result.warnings)} warning(s) — see results"
        else:
            status = f"poor fit — residual {result.rel_rms_percent:.2g} % of |Z|"
        self.plot.ax.set_title(f"Equivalent circuit fit — {status}")
        self.plot.ax.set_aspect("equal", adjustable="datalim")
        self.plot.ax.legend()
        theme.apply_plot_style(self.plot.ax)
        self.plot.fig.tight_layout()
        self.plot.draw()

        self.last_result = {"Model": result.display_name, "Reduced χ²": result.reduced_chi_squared,
                            "Weighting": result.weighting,
                            "RMS residual (% of |Z|)": result.rel_rms_percent,
                            "AICc": result.aicc, "Warnings": len(result.warnings)}
        for name, val in result.params.items():
            err = result.param_errors.get(name, float("nan"))
            self.last_result[f"{name} (fitted)"] = val
            if not np.isnan(err):
                self.last_result[f"{name} (± error)"] = err
        # graph_x_/graph_y_ (raw) and graph_fit_x_/graph_fit_y_ (fit) are
        # deliberately SEPARATE x columns, not a shared one -- unlike a
        # scan-rate-vs-metric fit (Trasatti/Dunn's/Randles-Sevcik), a
        # Nyquist plot's fitted Z' differs point-by-point from the
        # measured Z', so core.origin_export needs its own x column for
        # the fit curve to plot the correct Z' vs -Z'' Nyquist shape
        # (not frequency vs. two unrelated Z_re/Z_im line series, which a
        # single shared "first column = x" fallback produced).
        self.last_raw_df = pd.DataFrame({
            "frequency_hz": freq,
            "graph_x_z_re_ohm": zre,
            "graph_y_neg_z_im_ohm": -zim,
            "graph_fit_x_z_re_ohm": result.z_fit_re,
            "graph_fit_y_neg_z_im_ohm": -result.z_fit_im,
        })
        self.export_btn.setEnabled(True)

        self._last_fit_spec = circuits.get_circuit(result.model)
        self._last_fit_params = result.params
        self._redraw_circuit_diagram()
        self.export_diagram_btn.setEnabled(True)

    def _redraw_circuit_diagram(self):
        if self._last_fit_spec is None:
            return
        params = self._last_fit_params if self.diagram_values_checkbox.isChecked() else None
        draw_circuit(self.circuit_diagram.fig, self._last_fit_spec, params=params)
        self.circuit_diagram.draw()

    def on_import_multi_files(self):
        if self._fit_worker is not None:
            QMessageBox.information(self, "Fit already running", "Wait for the current fit/auto-fit to finish first.")
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Import multiple EIS files (batch)", "",
            "Data files (*.xlsx *.xls *.csv *.txt *.mpt *.mpr *.DTA *.z *.par);;All files (*)"
        )
        if not paths:
            return
        model = self.model_combo.currentData()
        if not model:
            QMessageBox.warning(self, "No circuit selected", "Choose a circuit from the list first.")
            return

        inductance_on = self.inductance_checkbox.isChecked()

        # Loading files, auto-detecting columns, and any per-file cycle
        # dialog all touch Qt widgets/dialogs, so this whole pass runs on
        # the MAIN thread first; only the numerically-heavy circuit fits
        # (pure numpy/scipy, no Qt) run inside the background worker below.
        prepared, failures = [], []
        for path in paths:
            fname = Path(path).name
            try:
                df = load_data_file(path, sheet_name=0)
            except DataLoadError as e:
                failures.append(f"{fname}: {e}")
                continue
            if isinstance(df, dict):
                df = list(df.values())[0]

            zre_col = find_column(df, "z_re")
            zim_col = find_column(df, "z_im")
            f_col = find_column(df, "freq")
            if not (zre_col and zim_col and f_col):
                failures.append(f"{fname}: could not auto-detect Z real/Z imaginary/frequency columns, skipped")
                continue

            sub = df
            cycle_col = find_column(df, "cycle")
            if cycle_col:
                cycle_values = sorted(df[cycle_col].dropna().unique().tolist())
                if len(cycle_values) > 1:
                    labels = [f"Cycle {v:g}" if isinstance(v, float) else f"Cycle {v}" for v in cycle_values]
                    label, ok = QInputDialog.getItem(
                        self, f"Select cycle — {fname}",
                        f"'{fname}' has {len(cycle_values)} spectra -- pick one to use:",
                        labels, 0, False,
                    )
                    if not ok:
                        failures.append(f"{fname}: cycle selection cancelled, skipped")
                        continue
                    chosen = cycle_values[labels.index(label)]
                    sub = df[df[cycle_col] == chosen]

            try:
                zre = sub[zre_col].astype(float).to_numpy()
                zim_raw = sub[zim_col].astype(float).to_numpy()
                freq = sub[f_col].astype(float).to_numpy()
            except (ValueError, TypeError):
                failures.append(f"{fname}: selected columns are not numeric, skipped")
                continue

            zim = -zim_raw if zim_is_negated(zim_col) else zim_raw
            order = np.argsort(-freq)
            freq, zre, zim = freq[order], zre[order], zim[order]
            if inductance_on:
                freq, zre, zim = eis.crop_inductive_loop_points(freq, zre, zim)

            prepared.append((fname, freq, zre, zim))

        if not prepared:
            summary = f"Processed 0 of {len(paths)} file(s)."
            if failures:
                summary += "\n\nSkipped:\n" + "\n".join(f"  - {f}" for f in failures)
            QMessageBox.information(self, "Batch import complete", summary)
            return

        set_controls_busy(self._fit_control_buttons(), True,
                           busy_texts={self.batch_btn: f"Batch-fitting {len(prepared)} file(s)…"})
        self.status_label.setText(
            f"Batch-fitting {len(prepared)} file(s) with {eis.CIRCUIT_DISPLAY_NAMES.get(model, model)}… "
            "(window stays responsive)"
        )

        def _run_batch():
            rows, errs = [], []
            for k, (fname, freq, zre, zim) in enumerate(prepared):
                worker.report(k, len(prepared), fname)         # stops here if Cancel was pressed
                try:
                    r = eis.fit_equivalent_circuit(freq, zre, zim, model=model, multistart=True)
                except Exception as e:  # noqa: BLE001 -- report per-file, don't abort the whole batch
                    errs.append(f"{fname}: {e}")
                    continue
                row = {"File": fname, "Model": r.display_name, "Reduced χ²": r.reduced_chi_squared,
                       "RMS residual (% of |Z|)": r.rel_rms_percent, "AICc": r.aicc}
                for name, val in r.params.items():
                    row[f"{name} (fitted)"] = val
                if r.warnings:
                    row["Warnings"] = "; ".join(r.warnings)
                rows.append(row)
            return rows, errs

        worker = AnalysisWorker(_run_batch)
        self._fit_worker = worker
        attach_cancel(self.cancel_fit_btn, worker, self.status_label, "batch fit")
        worker.progress.connect(lambda done, total, f: self.status_label.setText(
            f"Batch fit: {done}/{total} files done (now {f})…"))
        worker.succeeded.connect(lambda result: self._on_batch_fit_done(result, failures))
        worker.failed.connect(lambda msg: QMessageBox.critical(self, "Batch fit error", msg))
        worker.finished.connect(self._on_fit_worker_finished)
        worker.start()

    def _on_batch_fit_done(self, result, pre_failures):
        rows, errs = result
        all_failures = pre_failures + errs
        if rows:
            self.batch_df = pd.DataFrame(rows)
            self.batch_table_model.set_dataframe(self.batch_df)
            self.batch_export_btn.setEnabled(True)
        summary = f"Fitted {len(rows)} file(s) -- see the batch results table."
        if all_failures:
            summary += "\n\nSkipped:\n" + "\n".join(f"  - {f}" for f in all_failures)
        QMessageBox.information(self, "Batch import complete", summary)

    def on_export_diagram(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save circuit diagram as image", "equivalent_circuit.png",
            "PNG image (*.png);;PDF document (*.pdf);;SVG image (*.svg)"
        )
        if not path:
            return
        try:
            self.circuit_diagram.fig.savefig(path, dpi=200, facecolor=self.circuit_diagram.fig.get_facecolor())
        except Exception as e:
            QMessageBox.critical(self, "Export failed", f"Could not save image:\n{e}")
            return
        show_toast(self, f"Circuit diagram saved to {Path(path).name}")
