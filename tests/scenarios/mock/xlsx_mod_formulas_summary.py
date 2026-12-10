import openpyxl
from xlsxhelpers import *

wb = openpyxl.load_workbook(INPUT_XLSX)
ws = wb["Sales"]
ws["E1"] = "Total"
data = [list(r) for r in ws.iter_rows(min_row=2, max_col=4, values_only=True) if any(r)]
data.sort(key=lambda r: (r[2] or 0) * (r[3] or 0), reverse=True)
for idx, row in enumerate(data, start=2):
    for c, val in enumerate(row, start=1):
        ws.cell(row=idx, column=c, value=val)
    ws.cell(row=idx, column=5, value=f"=C{idx}*D{idx}")

append_summary_row(ws, label="Total", cols=["C", "E"], start_row=2, end_row=1 + len(data))
style_header_row(ws, row=1)
set_range_borders(ws, f"A1:E{2 + len(data)}")
format_range(ws, f"D2:E{2 + len(data)}", "#,##0.00")
ws.freeze_panes = "A2"
autofit_columns(ws)
wb.save(OUTPUT_XLSX)
print(f"sorted {len(data)} rows with formulas and summary")
