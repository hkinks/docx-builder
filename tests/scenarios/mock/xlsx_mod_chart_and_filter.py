import openpyxl
from xlsxhelpers import *

wb = openpyxl.load_workbook(INPUT_XLSX)
ws = wb["Sales"]
ws.auto_filter.ref = f"A1:D{ws.max_row}"
ws.freeze_panes = "A2"
add_bar_chart(ws, data_ref=f"C1:C{ws.max_row}", cats_ref=f"A2:A{ws.max_row}", title="Units by Region", anchor="F2")
add_comment(ws["C2"], "Please verify units count for North", author="Agent")
autofit_columns(ws)
wb.save(OUTPUT_XLSX)
print("added AutoFilter, freeze panes, chart, and comment")
