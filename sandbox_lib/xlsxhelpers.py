"""Helpers preloaded for sandboxed spreadsheet code (openpyxl 3.1.5 + lxml).

Import with `from xlsxhelpers import *`. Every helper is exercised by tests/test_checks.py.
"""
import openpyxl
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.table import Table, TableStyleInfo

__all__ = [
    "style_header_row", "set_cell_fill", "set_range_borders", "autofit_columns",
    "format_range", "replace_everywhere", "find_cells", "append_summary_row",
    "add_table", "add_bar_chart", "add_line_chart", "add_highlight_rule",
    "add_comment", "set_print_setup", "outline",
]


def _hex(color):
    return color.lstrip("#").upper()


def set_cell_fill(cell, fill_hex):
    """Set solid background color on a cell, e.g. set_cell_fill(ws['A1'], 'D9E2F3')."""
    c = _hex(fill_hex)
    cell.fill = PatternFill(fill_type="solid", start_color=c, end_color=c)


def style_header_row(ws, row=1, fill_hex="1F4E79", font_color="FFFFFF", bold=True, height=22):
    """Style all populated cells in `row` as a header (fill, bold font, alignment, bottom border)."""
    fill = PatternFill(fill_type="solid", start_color=_hex(fill_hex), end_color=_hex(fill_hex))
    font = Font(bold=bold, color=_hex(font_color))
    align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    bottom = Side(style="medium", color=_hex(fill_hex))
    max_col = ws.max_column or 1
    for col in range(1, max_col + 1):
        cell = ws.cell(row=row, column=col)
        if cell.value is None and col > 1:
            continue
        cell.fill = fill
        cell.font = font
        cell.alignment = align
        cell.border = Border(bottom=bottom)
    if height:
        ws.row_dimensions[row].height = height


def set_range_borders(ws, cell_range, style="thin", color="BFBFBF"):
    """Apply uniform borders to every cell in `cell_range` (e.g. 'A1:E10')."""
    side = Side(style=style, color=_hex(color))
    border = Border(left=side, right=side, top=side, bottom=side)
    for row in ws[cell_range]:
        for cell in (row if isinstance(row, tuple) else (row,)):
            cell.border = border


def autofit_columns(ws, min_width=10, max_width=50, padding=3):
    """Resize column widths to fit cell contents (handles formulas reasonably)."""
    for col_cells in ws.columns:
        col_idx = col_cells[0].column
        longest = 0
        for cell in col_cells:
            if cell.value is None:
                continue
            text = str(cell.value)
            if text.startswith("="):
                longest = max(longest, 12)
            else:
                for line in text.splitlines():
                    longest = max(longest, len(line))
        width = max(min_width, min(max_width, longest + padding))
        ws.column_dimensions[get_column_letter(col_idx)].width = width


def format_range(ws, cell_range, number_format):
    """Apply an Excel number format (e.g. '#,##0.00', '0.0%', 'yyyy-mm-dd') to `cell_range`."""
    for row in ws[cell_range]:
        for cell in (row if isinstance(row, tuple) else (row,)):
            cell.number_format = number_format


def replace_everywhere(wb, old, new, sheets=None):
    """Replace `old` with `new` in non-formula string cells across all (or listed) sheets. Returns count."""
    if not old:
        return 0
    count = 0
    names = sheets if sheets is not None else wb.sheetnames
    for name in names:
        ws = wb[name]
        for row in ws.iter_rows():
            for cell in row:
                v = cell.value
                if isinstance(v, str) and not v.startswith("=") and old in v:
                    count += v.count(old)
                    cell.value = v.replace(old, new)
    return count


def find_cells(ws, contains=None, exact=None):
    """Return list of cells in `ws` matching substring `contains` and/or `exact` value."""
    out = []
    for row in ws.iter_rows():
        for cell in row:
            v = cell.value
            if exact is not None and v != exact:
                continue
            if contains is not None and (v is None or contains not in str(v)):
                continue
            out.append(cell)
    return out


def append_summary_row(ws, label="Total", cols=None, func="SUM", start_row=2, end_row=None, fill_hex="E9EDF4"):
    """Append a bold summary row using Excel formulas (e.g. =SUM(B2:B10)). Returns the new row index."""
    end_row = end_row if end_row is not None else ws.max_row
    target = end_row + 1
    ws.cell(row=target, column=1, value=label)
    if cols is None:
        cols = []
        for c in range(2, (ws.max_column or 1) + 1):
            vals = [ws.cell(row=r, column=c).value for r in range(start_row, end_row + 1)]
            if any(isinstance(v, (int, float)) or (isinstance(v, str) and v.startswith("=")) for v in vals):
                cols.append(c)
    col_indices = [openpyxl.utils.column_index_from_string(c) if isinstance(c, str) else c for c in cols]
    for c in col_indices:
        letter = get_column_letter(c)
        ws.cell(row=target, column=c, value=f"={func}({letter}{start_row}:{letter}{end_row})")
    top = Side(style="thin", color="44546A")
    bottom = Side(style="double", color="44546A")
    for c in range(1, (ws.max_column or 1) + 1):
        cell = ws.cell(row=target, column=c)
        cell.font = Font(bold=True)
        set_cell_fill(cell, fill_hex)
        cell.border = Border(top=top, bottom=bottom)
    return target


def add_table(ws, ref, name="Table1", style="TableStyleMedium9"):
    """Add a formatted Excel Table over `ref` (e.g. 'A1:D10')."""
    tbl = Table(displayName=name, ref=ref)
    tbl.tableStyleInfo = TableStyleInfo(name=style, showFirstColumn=False, showLastColumn=False,
                                        showRowStripes=True, showColumnStripes=False)
    ws.add_table(tbl)
    return tbl


def _make_ref(ws, ref_str):
    if "!" in ref_str:
        sheet_name, addr = ref_str.split("!", 1)
        src_ws = ws.parent[sheet_name.strip("'")]
    else:
        src_ws, addr = ws, ref_str
    min_col, min_row, max_col, max_row = range_boundaries(addr)
    return Reference(src_ws, min_col=min_col, min_row=min_row, max_col=max_col, max_row=max_row)


def add_bar_chart(ws, data_ref, cats_ref=None, title="", anchor="G2", chart_type="col", titles_from_data=True):
    """Add a column ('col') or horizontal bar ('bar') chart anchored at `anchor`."""
    chart = BarChart()
    chart.type = chart_type
    chart.title = title
    chart.add_data(_make_ref(ws, data_ref), titles_from_data=titles_from_data)
    if cats_ref:
        chart.set_categories(_make_ref(ws, cats_ref))
    ws.add_chart(chart, anchor)
    return chart


def add_line_chart(ws, data_ref, cats_ref=None, title="", anchor="G2", titles_from_data=True):
    """Add a line chart anchored at `anchor`."""
    chart = LineChart()
    chart.title = title
    chart.add_data(_make_ref(ws, data_ref), titles_from_data=titles_from_data)
    if cats_ref:
        chart.set_categories(_make_ref(ws, cats_ref))
    ws.add_chart(chart, anchor)
    return chart


def add_highlight_rule(ws, cell_range, operator, formula, fill_hex="FFC7CE", font_color="9C0006"):
    """Add a CellIsRule conditional format (operators: lessThan, greaterThan, equal, between, ...)."""
    formulas = list(formula) if isinstance(formula, (list, tuple)) else [str(formula)]
    fill = PatternFill(start_color=_hex(fill_hex), end_color=_hex(fill_hex), fill_type="solid")
    font = Font(color=_hex(font_color), bold=True)
    rule = CellIsRule(operator=operator, formula=formulas, stopIfTrue=True, fill=fill, font=font)
    ws.conditional_formatting.add(cell_range, rule)
    return rule


def add_comment(cell, text, author="Agent"):
    """Attach an Excel cell comment (note)."""
    cell.comment = Comment(text, author)
    return cell.comment


def set_print_setup(ws, landscape=False, fit_to_page=True):
    """Configure orientation and fit-to-one-page-wide printing."""
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE if landscape else ws.ORIENTATION_PORTRAIT
    if fit_to_page:
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0


def outline(path, max_sheets=20, max_rows=30, max_cols=20, max_cell=60, max_bytes=None):
    """Compact JSON-able description of an .xlsx workbook (used by the server as model context).
    max_bytes: shrink to fit (fewer preview rows per sheet, then sheets dropped and counted)."""
    import json
    wb = openpyxl.load_workbook(path, data_only=False)
    result = _outline(wb, max_sheets, max_rows, max_cols, max_cell)
    while max_bytes and max_rows > 1 and len(json.dumps(result, ensure_ascii=True)) > max_bytes:
        max_rows //= 2
        result = _outline(wb, max_sheets, max_rows, max_cols, max_cell)
    while max_bytes and result["sheets"] and len(json.dumps(result, ensure_ascii=True)) > max_bytes:
        result["sheets"].pop()
        result["omitted_sheets"] = result.get("omitted_sheets", 0) + 1
    return result


def _outline(wb, max_sheets, max_rows, max_cols, max_cell):
    sheets = []
    for name in wb.sheetnames[:max_sheets]:
        ws = wb[name]
        rows = []
        for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=min(ws.max_row or 0, max_rows),
                                                 max_col=min(ws.max_column or 0, max_cols), values_only=True), 1):
            if all(v is None for v in row):
                continue
            vals = [None if v is None else str(v)[:max_cell] for v in row]
            rows.append({"r": r_idx, "v": vals})
        sheets.append({
            "name": name,
            "rows": ws.max_row or 0,
            "cols": ws.max_column or 0,
            "freeze_panes": str(ws.freeze_panes) if ws.freeze_panes else None,
            "auto_filter": ws.auto_filter.ref if ws.auto_filter and ws.auto_filter.ref else None,
            "merged": [str(m) for m in list(ws.merged_cells.ranges)[:20]],
            "tables": list(ws.tables.keys()),
            "charts": len(ws._charts),
            "preview": rows,
            "truncated": (ws.max_row or 0) > max_rows or (ws.max_column or 0) > max_cols,
        })
    return {
        "format": "xlsx",
        "sheets": sheets,
        "defined_names": sorted(wb.defined_names.keys())[:30],
    }
