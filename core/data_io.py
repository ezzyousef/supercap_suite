"""
File loading and validation for electrochemical data.

No Qt imports here on purpose -- keeps this testable headlessly and reusable
outside the GUI.

Supported inputs
-----------------
- Excel workbooks (.xlsx, .xls) -- including multi-sheet EC-Lab Excel exports
- CSV / TSV text files
- EC-Lab native text export (.mpt)
- EC-Lab binary export (.mpr), via the third-party `galvani` package

EC-Lab's binary .mpr format has never been officially published by
BioLogic -- this app does NOT hand-roll its own guess at the byte layout
(that was a deliberate choice: an unverified from-scratch guess risks
silently wrong numbers that look identical to correct ones). Instead,
.mpr files are read through `galvani` (pip install galvani), a
community-maintained, widely-used reverse-engineered parser in the
battery/electrochemistry Python ecosystem -- a materially different risk
profile from a one-off in-house guess, but still not an officially
verified spec. If `galvani` is not installed, or fails to parse a given
file, this raises a clear DataLoadError telling the user to re-export as
.mpt or .xlsx instead of silently returning wrong data. Cross-check a few
values against EC-Lab's own display (or a parallel .mpt/Excel export of
the same run) before trusting .mpr-derived numbers for a publication.
"""
from pathlib import Path
import io
import numpy as np
import pandas as pd


class DataLoadError(ValueError):
    """Raised for any file we can't confidently parse."""


# Column-name aliases seen across EC-Lab versions / user re-exports.
# Matching is case-insensitive and substring-tolerant (see _find_column).
COLUMN_ALIASES = {
    "time_s": ["time/s", "time (s)", "t/s", "time"],
    "ewe_v": ["ewe/v", "ewe (v)", "voltage/v", "voltage", "potential/v", "e/v", "ecell/v"],
    "i_ma": ["<i>/ma", "i/ma", "current/ma", "current (ma)"],
    "i_a": ["i/a", "current/a", "current (a)"],
    "cycle": ["cycle number", "cycle", "cycle_number"],
    "ns": ["ns", "sequence"],
    "mode": ["mode"],
    "q_charge": ["q charge/discharge/ma.h", "q charge/discharge/mah", "capacity/ma.h"],
    # CHI (Z'/ohm, Z"/ohm), Parstat/VersaStudio (Zre (ohms), Zim (ohms)) and Powersuite (Zre, Zimg)
    # write the SIGNED imaginary part; only names starting with "-" hold -Im(Z) (see zim_is_negated).
    "z_re": ["re(z)/ohm", "z_re", "re(z)", "z'/ohm", "zre (ohms)", "zre", "z'"],
    "z_im": ["-im(z)/ohm", "im(z)/ohm", "z_im", "-im(z)", 'z"/ohm', "zim (ohms)", "zimg", "zim", 'z"', "z''"],
    "freq": ["freq/hz", "frequency/hz", "freq"],
    # DSC-specific
    "temp_c": ["temperature/c", "temp/c", "t/c", "temperature (c)", "temperature"],
    "heat_flow": ["heat flow/mw", "heatflow/mw", "heat flow (mw)", "dsc/mw", "heat flow"],
}


def load_data_file(path: str, sheet_name=0) -> pd.DataFrame:
    """Load an Excel, CSV, or EC-Lab .mpt/.mpr export into a DataFrame.

    Raises DataLoadError with a clear message on unsupported/unreadable
    files, rather than letting a cryptic pandas exception bubble up to the UI.

    `sheet_name` is only used for Excel files; pass an int index, a sheet
    name string, or None to get a dict of {sheet_name: DataFrame} for every
    sheet in the workbook.
    """
    p = Path(path)
    suffix = p.suffix.lower()

    if suffix in (".xlsx", ".xls"):
        try:
            df = pd.read_excel(p, sheet_name=sheet_name)
        except ImportError as e:
            missing = "xlrd" if suffix == ".xls" else "openpyxl"
            raise DataLoadError(
                f"Could not read '{p.name}': the '{missing}' package (needed to read "
                f"legacy .xls files) is not installed in this environment. This is a "
                f"packaging issue, not a problem with your file -- if you're running "
                f"this app from source, run `pip install {missing}`; if you're using "
                f"the packaged .exe, this shouldn't happen -- please report it."
            ) from e
        except Exception as e:
            raise DataLoadError(f"Could not read Excel file '{p.name}': {e}") from e

        if isinstance(df, dict):
            return {name: _maybe_fix_multirow_header_excel(p, name, d) for name, d in df.items()}
        return _maybe_fix_multirow_header_excel(p, sheet_name, df)

    if suffix == ".dta":
        return _load_gamry_dta(p)

    if suffix == ".z":
        return _load_zplot(p)

    if suffix == ".par":
        return _load_versastudio_par(p)

    if suffix in (".csv", ".txt"):
        if _zplot_banner(p):
            return _load_zplot(p)
        return _load_csv(p)

    if suffix == ".mpt":
        return _load_mpt(p)

    if suffix == ".mpr":
        return _load_mpr(p)

    if suffix == ".pdf":
        return _load_pdf(p)

    raise DataLoadError(
        f"Unsupported file type: '{suffix}'. Expected .xlsx, .xls, .csv, .txt, .mpt, .mpr, .pdf, "
        f".DTA (Gamry), .z (ZPlot) or .par (VersaStudio)"
    )


def find_sheet_with_recognized_columns(path: str, required_key_groups: list[list[str]]) -> str | None:
    """Scan every sheet in a multi-sheet workbook and return the name of
    the one with the MOST rows among those where, for every group in
    `required_key_groups`, at least one key in that group is found via
    find_column -- e.g. [["heat_flow"], ["temp_c", "time_s"]] means "needs
    a heat-flow column AND (a temperature OR a time column)". Returns
    None if no sheet qualifies, so the caller can fall back to its own
    default (e.g. sheet index 0) instead of guessing further.

    Written for instrument exports -- DSC software especially -- that
    bundle one non-data metadata sheet (e.g. "Details": filename,
    instrument, operator, run date) plus one sheet per experiment segment
    (e.g. a 1-row "Equilibrate -50.00 C" stabilization point, then a
    14000-row "Ramp 10.00 C/min to 30.00 C" sweep) in a single workbook.
    Opening such a file and defaulting to sheet index 0 lands on the
    metadata sheet -- which has no recognizable data columns at all --
    instead of a usable data sheet, producing a "select a column" error
    on a perfectly valid file. Picking the RICHEST qualifying sheet
    (rather than just the first one in sheet order) matters here too: a
    short segment can have valid-looking columns but not be the sheet the
    user actually wants to analyze.
    """
    try:
        sheets = list_excel_sheets(path)
    except DataLoadError:
        return None
    best_name, best_rows = None, -1
    for name in sheets:
        try:
            df = load_data_file(path, sheet_name=name)
        except DataLoadError:
            continue
        if isinstance(df, dict):
            continue
        if not all(any(find_column(df, key) is not None for key in group) for group in required_key_groups):
            continue
        if len(df) > best_rows:
            best_name, best_rows = name, len(df)
    return best_name


def list_excel_sheets(path: str) -> list[str]:
    """Return sheet names of an Excel workbook without loading all the data."""
    try:
        xl = pd.ExcelFile(path)
        return xl.sheet_names
    except Exception as e:
        raise DataLoadError(f"Could not open workbook '{Path(path).name}': {e}") from e


def _sniff_csv(path: Path) -> tuple[list[str], str]:
    """Separator candidates in order of likelihood, and the decimal mark.

    A European export ("1,5;2,25") split on commas first used to come back as
    garbage columns. A separator that appears the same number of times on most lines
    is preferred; tab and semicolon win over comma when consistent, because then a comma
    is far more likely to be the decimal mark."""
    import re
    try:
        with open(path, "r", encoding=_text_encoding(path), errors="replace") as fh:
            lines = [ln.rstrip("\r\n") for _, ln in zip(range(60), fh) if ln.strip()]
    except OSError:
        return [",", "\t", ";"], "."
    tail = lines[len(lines) // 3:] or lines            # skip a possible preamble/header
    consistent = []
    for sep in ("\t", ";", ","):
        counts = [ln.count(sep) for ln in tail]
        if counts and min(counts) > 0:
            modal = max(set(counts), key=counts.count)
            if counts.count(modal) >= 0.8 * len(counts):
                consistent.append(sep)
    order = consistent + [sep for sep in (",", "\t", ";") if sep not in consistent]
    decimal = "."
    if order[0] != ",":
        cells = [c.strip() for ln in tail for c in ln.split(order[0])]
        comma_dec = sum(1 for c in cells if re.fullmatch(r"[+-]?\d+,\d+([eE][+-]?\d+)?", c))
        dot_dec = sum(1 for c in cells if re.fullmatch(r"[+-]?\d+\.\d+([eE][+-]?\d+)?", c))
        if comma_dec > dot_dec:
            decimal = ","
    return order, decimal


def _text_encoding(path: Path) -> str:
    """UTF-16 when the file starts with its byte-order mark (Excel's "Unicode Text" export),
    otherwise UTF-8 with an optional BOM."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(2)
    except OSError:
        return "utf-8-sig"
    return "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"


# --- Impedance exports of other instruments --------------------------------------------------
# Each reader returns the impedance as freq/Hz, Re(Z)/Ohm and the SIGNED Im(Z)/Ohm (the names
# COLUMN_ALIASES knows; Im(Z) < 0 for capacitive data), plus the file's other columns.
EIS_STANDARD_COLUMNS = ("freq/Hz", "Re(Z)/Ohm", "Im(Z)/Ohm")


def _read_text_lines(path: Path) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise DataLoadError(f"Could not open '{path.name}': {e.strerror or e}") from e
    if not raw:
        raise DataLoadError(f"'{path.name}' is empty.")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
    return text.splitlines()


def _to_float(tok: str) -> float | None:
    try:
        return float(tok)
    except ValueError:
        return None


def _eis_frame(rows: list[list[float]], names: list[str], freq: str, zre: str, zim: str,
               path: Path, instrument: str) -> pd.DataFrame:
    if not rows:
        raise DataLoadError(f"No impedance data rows found in '{path.name}' ({instrument} export).")
    df = pd.DataFrame(rows, columns=names)
    df = df.rename(columns={freq: EIS_STANDARD_COLUMNS[0], zre: EIS_STANDARD_COLUMNS[1],
                            zim: EIS_STANDARD_COLUMNS[2]})
    first = list(EIS_STANDARD_COLUMNS)
    df = df[first + [c for c in df.columns if c not in first]]
    if not (df[EIS_STANDARD_COLUMNS[0]] > 0).all():
        raise DataLoadError(f"'{path.name}': frequencies must be positive ({instrument} export).")
    return df.reset_index(drop=True)


def _load_gamry_dta(path: Path) -> pd.DataFrame:
    """Gamry Framework .DTA: the impedance table follows a 'ZCURVE<TAB>TABLE' line, then a
    tab-separated name row (Pt, Time, Freq, Zreal, Zimag, ...) and a unit row; rows start with
    a tab. Zimag is the signed Im(Z)."""
    lines = _read_text_lines(path)
    start = next((i for i, ln in enumerate(lines) if ln.strip().split("\t")[:2] == ["ZCURVE", "TABLE"]), None)
    if start is None:
        raise DataLoadError(
            f"'{path.name}' has no ZCURVE table: only Gamry impedance (EIS) .DTA files are supported.")
    if start + 2 >= len(lines):
        raise DataLoadError(f"'{path.name}': the ZCURVE table is truncated.")
    names = [c.strip() for c in lines[start + 1].strip("\r\n").split("\t")[1:]]
    for need in ("Freq", "Zreal", "Zimag"):
        if need not in names:
            raise DataLoadError(f"'{path.name}': the ZCURVE table has no '{need}' column.")
    rows = []
    for ln in lines[start + 3:]:
        if not ln.startswith("\t"):
            break
        toks = ln.strip("\r\n").split("\t")[1:]
        vals = [_to_float(t.strip()) for t in toks[:len(names)]]
        if len(vals) < len(names):
            break
        rows.append([v if v is not None else np.nan for v in vals])
    df = _eis_frame(rows, names, "Freq", "Zreal", "Zimag", path, "Gamry")
    return df.dropna(subset=list(EIS_STANDARD_COLUMNS)).reset_index(drop=True)


def _zplot_banner(path: Path) -> bool:
    """True for a Scribner ZPlot / ZView text export ('ZPLOT2 ASCII' or 'Z60W Data File')."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
    except OSError:
        return False
    head = head.decode("utf-8-sig", errors="replace").lstrip('\ufeff"').upper()
    return head.startswith("ZPLOT2 ASCII") or head.startswith("Z60W DATA FILE")


# ZPlot/ZView data columns, in file order (the .z header does not name them).
_ZPLOT_COLUMNS = ["Freq (Hz)", "Ampl", "Bias", "Time (s)", "Z' (a)", "Z'' (b)", "GD", "Err", "Range"]


def _load_zplot(path: Path) -> pd.DataFrame:
    """Scribner ZPlot .z ('ZPLOT2 ASCII': data after the 'End Comments' line, whitespace
    separated) and ZView 'Z60W Data File' text (data after the quoted column-name row, comma
    separated). Columns: Freq, Ampl, Bias, Time, Z'(a), Z''(b), GD, Err, Range; Z'' is the
    signed Im(Z)."""
    lines = _read_text_lines(path)
    first = lines[0].lstrip('\ufeff"').upper() if lines else ""
    if first.startswith("ZPLOT2 ASCII"):
        start = next((i + 1 for i, ln in enumerate(lines) if ln.strip().lower() == "end comments"), None)
        if start is None:
            raise DataLoadError(f"'{path.name}': no 'End Comments' line before the ZPlot data.")
        split = str.split
    elif first.startswith("Z60W DATA FILE"):
        start = next((i + 1 for i, ln in enumerate(lines) if "freq" in ln.lower() and "z'" in ln.lower()), None)
        if start is None:
            raise DataLoadError(f"'{path.name}': no column-name row (Freq, Z', Z'') found.")
        split = lambda ln: ln.split(",")  # noqa: E731
    else:
        raise DataLoadError(f"'{path.name}' is not a ZPlot/ZView export (no ZPLOT2 or Z60W banner).")
    rows = []
    for ln in lines[start:]:
        if not ln.strip():
            continue
        vals = [_to_float(t.strip()) for t in split(ln.strip())]
        if len(vals) < 6 or any(v is None for v in vals[:6]):
            break
        vals = (vals + [np.nan] * len(_ZPLOT_COLUMNS))[:len(_ZPLOT_COLUMNS)]
        rows.append(vals)
    return _eis_frame(rows, list(_ZPLOT_COLUMNS), "Freq (Hz)", "Z' (a)", "Z'' (b)", path, "ZPlot/ZView")


def _load_versastudio_par(path: Path) -> pd.DataFrame:
    """Princeton Applied Research VersaStudio .par: rows follow a 'Definition=' line naming the
    comma-separated columns (Frequency(Hz), Z Real, Z Imag, ...) inside a <SegmentN> block.
    Z Imag is the signed Im(Z) (= Im(E/I) of the file's own E and I columns)."""
    lines = _read_text_lines(path)
    rows, names = [], None
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("Definition=") and "Z Imag" in ln:
            cand = [c.strip() for c in ln[len("Definition="):].split(",")]
            if names is not None and cand != names:
                raise DataLoadError(f"'{path.name}': segments with different columns are not supported.")
            names = cand
            i += 1
            while i < len(lines):
                toks = [t.strip() for t in lines[i].strip().split(",")]
                vals = [_to_float(t) for t in toks]
                if len(vals) < len(names) - 1 or any(v is None for v in vals):
                    break
                rows.append((vals + [np.nan] * len(names))[:len(names)])
                i += 1
            continue
        i += 1
    if names is None:
        raise DataLoadError(f"'{path.name}' has no impedance segment (no 'Definition=' line with Z Imag).")
    for need in ("Frequency(Hz)", "Z Real", "Z Imag"):
        if need not in names:
            raise DataLoadError(f"'{path.name}': the segment has no '{need}' column.")
    return _eis_frame(rows, names, "Frequency(Hz)", "Z Real", "Z Imag", path, "VersaStudio")


def _load_csv(path: Path) -> pd.DataFrame:
    # EC-Lab / lab instruments frequently export tab-delimited files with a .csv or
    # .txt extension, and European locales write "1,5" with ";" between fields.
    try:
        if path.stat().st_size == 0:
            raise DataLoadError(f"'{path.name}' is empty.")
    except OSError as e:
        raise DataLoadError(f"Could not open '{path.name}': {e.strerror or e}") from e
    encoding = _text_encoding(path)
    order, decimal = _sniff_csv(path)
    try:
        with open(path, "r", encoding=encoding, errors="replace", newline="") as fh:
            text = fh.read()
    except OSError as e:
        raise DataLoadError(f"Could not open '{path.name}': {e.strerror or e}") from e
    for sep in order:
        dec = decimal if sep != "," else "."
        try:
            # Validate and clean the table at the record level BEFORE pandas sees it: pandas
            # (python engine) takes surplus leading values as row labels, or truncates rows, and
            # either way returns numbers that are not where they were in the file.
            cleaned = _clean_table(text, sep, dec)
        except _RaggedRows as e:
            raise DataLoadError(
                f"'{path.name}' has rows with more values than its header: {e}. Nothing was loaded, "
                "so no value is silently shifted or dropped. Fix or remove those lines and load the "
                "file again.") from None
        if cleaned is None:
            continue
        try:
            df = pd.read_csv(io.StringIO(cleaned), sep=sep, engine="python", decimal=dec, index_col=False)
            if all(_is_number(str(c), dec) for c in df.columns):
                # Headerless file: the first data row was taken as column names and lost.
                df = pd.read_csv(io.StringIO(cleaned), sep=sep, engine="python", decimal=dec,
                                 index_col=False, header=None)
                df.columns = [f"Column {i + 1}" for i in range(df.shape[1])]
            df = df.dropna(how="all")                  # blank lines and empty logger rows
            if df.shape[1] > 1:
                if _needs_header_rescan(df):
                    try:
                        raw = pd.read_csv(io.StringIO(cleaned), sep=sep, engine="python", header=None,
                                          decimal=dec, index_col=False)
                        fixed = _rescan_multirow_header(raw)
                    except Exception:
                        fixed = None
                    if fixed is not None:
                        return fixed
                return df
        except Exception:
            continue
    raise DataLoadError(
        f"Could not parse '{path.name}' as comma-, tab-, or semicolon-delimited text."
    )


class _RaggedRows(Exception):
    pass


def _is_number(cell: str, decimal: str) -> bool:
    s = cell.strip()
    if decimal == ",":
        s = s.replace(",", ".")
    try:
        float(s)
        return True
    except ValueError:
        return False


def _clean_table(text: str, sep: str, decimal: str) -> str | None:
    """The table part of a delimited text file, re-written so pandas can only read it one way.

    - The data starts at the first record (with at least two fields) that is mostly numbers and
      is followed by another such record. The header is the record just before it, plus any
      directly preceding records of the same width that are not numbers (a units row, a
      two-line header). Free-text title lines above that are dropped.
    - Empty trailing fields ("0,1,") are removed: they are not data.
    - A data record that still has MORE values than the header raises _RaggedRows with its line
      number. Shorter records are kept (pandas shows the missing values as NaN).
    Returns None when this separator does not produce a table (fewer than two columns).
    """
    import csv
    try:
        records = [(n, row) for n, row in enumerate(csv.reader(io.StringIO(text), delimiter=sep), start=1)
                   if any(c.strip() for c in row)]
    except csv.Error:
        return None
    if len(records) < 2:
        return None

    def norm(row):
        row = list(row)
        while len(row) > 1 and not row[-1].strip():
            row.pop()
        return row

    def numeric(row):
        cells = [c for c in row if c.strip()]
        return bool(cells) and sum(_is_number(c, decimal) for c in cells) * 2 >= len(cells)

    rows = [(n, norm(r)) for n, r in records]
    data_start = None
    for i, (_, r) in enumerate(rows):
        if len(r) >= 2 and numeric(r) and (i + 1 == len(rows) or numeric(rows[i + 1][1])):
            data_start = i
            break
    if data_start is None:
        return None
    header_idx = data_start - 1 if data_start > 0 and not numeric(rows[data_start - 1][1]) else None
    data = rows[data_start:]
    if header_idx is not None:
        width = len(rows[header_idx][1])
    else:
        widths = [len(r) for _, r in data]
        width = max(set(widths), key=widths.count)
    if width < 2:
        return None
    bad = [(n, len(r)) for n, r in data if len(r) > width]
    if bad:
        line, n = bad[0]
        raise _RaggedRows(f"line {line} has {n} values but the header has {width} ({len(bad)} such line(s) in total)")
    if header_idx is None:
        first = data_start      # no header: let pandas take the first data row, as before
    else:
        first = header_idx
        while first - 1 >= 0 and len(rows[first - 1][1]) == width and not numeric(rows[first - 1][1]):
            first -= 1
    out = io.StringIO()
    writer = csv.writer(out, delimiter=sep, lineterminator="\n")
    for _, r in rows[first:]:
        writer.writerow(r)
    return out.getvalue()


def _maybe_fix_multirow_header_excel(path: Path, sheet_name, df: pd.DataFrame) -> pd.DataFrame:
    """See _needs_header_rescan / _rescan_multirow_header: rebuilds `df`
    from scratch (re-reading the sheet with header=None) if a plain
    header=0 read looks like it landed on a free-text title row instead
    of the real column headers. Falls back to the original `df` untouched
    if the rescan can't confidently identify a header row, or if the
    plain read already looks fine -- never makes an already-working file
    worse."""
    if not _needs_header_rescan(df):
        return df
    try:
        raw = pd.read_excel(path, sheet_name=sheet_name, header=None)
    except Exception:
        return df
    fixed = _rescan_multirow_header(raw)
    return fixed if fixed is not None else df


def _needs_header_rescan(df: pd.DataFrame) -> bool:
    """True if a plain header=0 read produced a table where we don't
    recognize any known logical column (time/voltage/current/heat-flow/
    etc -- see COLUMN_ALIASES) AND no column parsed as numeric. That
    combination is the fingerprint of an instrument export (common from
    DSC software -- TA, Netzsch, Mettler-Toledo, ...) that puts a
    free-text title row (e.g. "Ramp 10.00 C/min to 30.00 C") and/or a
    separate units row ("C", "W/g", "min") before the real header row --
    a plain header=0 read ends up using the title as column names and
    swallowing the real header + units rows as if they were the first
    two data rows, leaving every column as non-numeric object dtype with
    unrecognizable names. A file that's already fine (e.g. a standard
    EC-Lab export) will have at least one recognized alias or numeric
    column and is left untouched.

    A numeric column only counts if at least HALF its rows are actually
    filled in -- some instrument exports pad the sheet with extra
    trailing near-empty columns that pandas reads as float64 (no
    non-numeric string forces them to object dtype) and that can still
    carry a handful of stray non-null values (e.g. 2 out of 14000+ rows)
    despite being essentially blank filler, not real data. A plain
    "has any non-NaN value at all" check would treat that as "this table
    already has real numeric data" and wrongly skip the rescan."""
    if any(find_column(df, key) is not None for key in COLUMN_ALIASES):
        return False
    min_filled = max(1, int(0.5 * len(df)))
    return not any(pd.api.types.is_numeric_dtype(df[c]) and df[c].notna().sum() >= min_filled
                   for c in df.columns)


def _row_looks_numeric(values) -> bool:
    """True if all but at most one non-empty cell in this row parses as
    a float -- used to detect a units row ("C", "W/g", "min") sitting
    between the real header row and the actual numeric data."""
    cells = [v for v in values if not (v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() == "")]
    if not cells:
        return False
    numeric = 0
    for v in cells:
        try:
            float(v)
            numeric += 1
        except (TypeError, ValueError):
            pass
    return numeric >= max(1, len(cells) - 1)


def _find_header_row(raw: pd.DataFrame, max_scan: int = 15) -> int | None:
    """Scan the first `max_scan` rows of a header=None-read table for the
    row most likely to be the real column-name row, scored by how many
    cells match a known column alias (COLUMN_ALIASES), case-insensitively
    and substring-tolerant. Returns None if no row scores above zero, in
    which case the caller should leave the original table alone rather
    than guess."""
    all_aliases = set()
    for alias_list in COLUMN_ALIASES.values():
        all_aliases.update(alias_list)
    all_aliases.update({"temperature", "heat flow", "time"})

    best_row, best_score = None, 0
    for i in range(min(max_scan, len(raw))):
        score = 0
        for v in raw.iloc[i]:
            if v is None or (isinstance(v, float) and pd.isna(v)):
                continue
            text = str(v).strip().lower()
            if not text:
                continue
            if any(alias == text or alias in text for alias in all_aliases):
                score += 1
        if score > best_score:
            best_row, best_score = i, score
    return best_row


def _rescan_multirow_header(raw: pd.DataFrame) -> pd.DataFrame | None:
    """Given a header=None-read raw table, locate the real header row
    (_find_header_row) and rebuild a proper DataFrame from it, skipping a
    units row immediately below the header if present (numeric data
    doesn't start until after it). Returns None if no header row could
    be confidently identified."""
    header_idx = _find_header_row(raw)
    if header_idx is None:
        return None
    columns = [str(c).strip() if not pd.isna(c) else f"col_{i}" for i, c in enumerate(raw.iloc[header_idx])]
    data_start = header_idx + 1
    if data_start < len(raw) and not _row_looks_numeric(raw.iloc[data_start]):
        data_start += 1
    body = raw.iloc[data_start:].reset_index(drop=True).copy()
    body.columns = columns
    for col in body.columns:
        converted = pd.to_numeric(body[col], errors="coerce")
        non_null = body[col].notna().sum()
        if non_null > 0 and converted.notna().sum() >= max(1, int(0.5 * non_null)):
            body[col] = converted
    body = body.dropna(axis=0, how="all")
    return body


def _load_mpt(path: Path) -> pd.DataFrame:
    """Parse an EC-Lab .mpt text export.

    .mpt files start with a metadata header. A line early in the file states
    how many header lines precede the actual data table, e.g.:
        "Nb header lines : 65"
    That count (N) includes the column-name row itself, so with pandas
    `skiprows` we skip N-1 lines and let pandas treat the next line (the
    column-name row) as the header. The line's position is not fixed (a
    banner line usually precedes it), so we scan rather than assume a fixed
    offset.
    """
    n_header = None
    with open(path, "r", encoding="latin-1") as f:
        for _ in range(20):
            line = f.readline()
            if not line:
                break
            if "nb header lines" in line.lower():
                try:
                    n_header = int(line.split(":")[1].strip())
                except (IndexError, ValueError):
                    pass
                break

    if n_header is None:
        raise DataLoadError(
            f"Could not find a 'Nb header lines' line in the first 20 lines of "
            f"'{path.name}'. Confirm this is a standard EC-Lab .mpt text export "
            f"(File > Export as text in EC-Lab)."
        )

    # A header with fewer names than the rows have values (e.g. a dropped 'freq/Hz' name) makes
    # pandas shift every column by one; refuse rather than return mislabelled numbers.
    with open(path, "r", encoding="latin-1") as f:
        lines = [f.readline() for _ in range(n_header + 5)]
    names = lines[n_header - 1].rstrip("\r\n").rstrip("\t").split("\t")
    for row in lines[n_header:]:
        row = row.rstrip("\r\n").rstrip("\t")
        if row and len(row.split("\t")) != len(names):
            raise DataLoadError(
                f"'{path.name}' has {len(names)} column names but its data rows have "
                f"{len(row.split(chr(9)))} values, so the columns cannot be matched to their names. "
                "Nothing was loaded; re-export the file from EC-Lab.")

    try:
        df = pd.read_csv(path, sep="\t", skiprows=n_header - 1, encoding="latin-1")
    except Exception as e:
        raise DataLoadError(f"Found the header marker but could not parse the data table "
                             f"in '{path.name}': {e}") from e

    # Drop fully-empty trailing columns some EC-Lab exports include.
    df = df.dropna(axis=1, how="all")
    return df


def _load_mpr(path: Path) -> pd.DataFrame:
    """Parse an EC-Lab .mpr binary export via the third-party `galvani`
    package (see the module docstring for why this app uses a maintained
    third-party parser here rather than a hand-rolled guess at the .mpr
    byte layout).

    galvani exposes the parsed rows as a numpy structured array
    (`MPRfile.data`) whose field names already match EC-Lab's own column
    naming convention (e.g. 'time/s', 'Ewe/V', 'I/mA', 'Re(Z)/Ohm',
    '-Im(Z)/Ohm', 'freq/Hz', 'cycle number') -- the same names COLUMN_ALIASES
    already recognizes from .mpt/Excel exports, so no separate alias table
    is needed for .mpr.
    """
    try:
        from galvani import BioLogic
    except ImportError as e:
        raise DataLoadError(
            f"Could not read '{path.name}': reading .mpr files requires the "
            f"'galvani' package (pip install galvani), which is not installed "
            f"in this environment. Re-export as .mpt or .xlsx from EC-Lab "
            f"instead, or install galvani and try again."
        ) from e

    try:
        mpr = BioLogic.MPRfile(str(path))
    except Exception as e:
        raise DataLoadError(
            f"Could not parse '{path.name}' as an EC-Lab .mpr file: {e}\n\n"
            f"If this keeps happening, re-export as .mpt or .xlsx from "
            f"EC-Lab (File > Export as text) instead -- those formats are "
            f"parsed directly by this app rather than through a "
            f"reverse-engineered binary reader."
        ) from e

    return pd.DataFrame(mpr.data)


def _load_pdf(path: Path) -> pd.DataFrame:
    """Extract a tabular data export from a PDF report (e.g. a DSC
    software "export to PDF" of a heat-flow table) via the third-party
    `pdfplumber` package. Most instrument-software PDF exports are
    text-native tables (not scanned images), so this reads the
    underlying text directly -- no OCR involved, and it will not work on
    a scanned/image-only PDF.

    Every page's table(s) are extracted and concatenated in page order,
    then run through the SAME multi-row-header rescan used for Excel/CSV
    (_rescan_multirow_header) -- unlike load_data_file's Excel/CSV paths,
    there is no separate "does this even need fixing" gate here, since a
    freshly-extracted PDF table has no pre-existing pandas header
    assumption to preserve; _rescan_multirow_header handles both a
    single clean header row and a title/header/units preamble correctly
    on its own. If a repeated header (e.g. printed again on page 2 of a
    multi-page export) ends up amid the data rows, it becomes a handful
    of unparseable (NaN) rows rather than breaking the load -- callers
    that already drop NaN rows before analysis (e.g. the DSC tab) are
    unaffected.
    """
    try:
        import pdfplumber
    except ImportError as e:
        raise DataLoadError(
            f"Could not read '{path.name}': reading PDF files requires the "
            f"'pdfplumber' package (pip install pdfplumber), which is not "
            f"installed in this environment. Re-export as .xlsx or .csv "
            f"instead, or install pdfplumber and try again."
        ) from e

    rows: list = []
    try:
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages:
                for table in page.extract_tables():
                    rows.extend(table)
    except Exception as e:
        raise DataLoadError(f"Could not parse '{path.name}' as a PDF: {e}") from e

    if not rows:
        raise DataLoadError(
            f"No table found in '{path.name}' -- this PDF may be a scanned "
            f"image (not text-native) or use a layout this app can't detect "
            f"as a table. Re-export as .xlsx or .csv instead."
        )

    max_cols = max(len(r) for r in rows)
    padded = [list(r) + [None] * (max_cols - len(r)) for r in rows]
    raw = pd.DataFrame(padded)

    fixed = _rescan_multirow_header(raw)
    if fixed is not None:
        return fixed

    # _rescan_multirow_header couldn't confidently identify a header row
    # (e.g. no cell matched any known column alias) -- fall back to
    # treating row 0 as a literal header, the simplest possible
    # interpretation, rather than raising on an unusual-but-plausible table.
    df = raw.copy()
    df.columns = [str(c) if c is not None else f"col_{i}" for i, c in enumerate(df.iloc[0])]
    return df.iloc[1:].reset_index(drop=True)


def find_column(df: pd.DataFrame, key: str) -> str | None:
    """Find the actual column name in df matching a known logical field
    (e.g. 'time_s', 'ewe_v') using COLUMN_ALIASES. Case-insensitive.

    Returns the real column name, or None if no match was found. Callers
    must handle the None case explicitly and ask the user rather than
    guessing a fallback column.
    """
    aliases = COLUMN_ALIASES.get(key, [key])
    lower_cols = {str(c).strip().lower(): c for c in df.columns}
    for alias in aliases:
        if alias in lower_cols:
            return lower_cols[alias]
    # substring fallback (handles suffixed/prefixed variants EC-Lab sometimes emits)
    for alias in aliases:
        for lc, orig in lower_cols.items():
            if alias in lc:
                return orig
    return None


def zim_is_negated(column_name: str) -> bool:
    """True when an imaginary-impedance column holds -Im(Z) (EC-Lab '-Im(Z)/Ohm'), False when it
    holds the signed Im(Z) (CHI Z", Parstat Zim, Powersuite Zimg, 'Im(Z)/Ohm')."""
    return str(column_name).strip().startswith("-")


def validate_columns(df: pd.DataFrame, required: list[str]) -> list[str]:
    """Return the subset of logical `required` fields NOT found in df
    (checked via find_column/COLUMN_ALIASES). Caller should surface missing
    columns to the user rather than assume defaults."""
    missing = [key for key in required if find_column(df, key) is None]
    return missing
