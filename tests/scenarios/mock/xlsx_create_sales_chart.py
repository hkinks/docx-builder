import openpyxl
from xlsxhelpers import *

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Sales"
ws.append(["Region", "Product", "Units", "Unit Price", "Revenue"])
data = [
    ("North", "Widget", 40, 25.0),
    ("South", "Gadget", 65, 18.0),
    ("East", "Sprocket", 30, 42.0),
    ("West", "Gizmo", 55, 31.0),
]
for i, (reg, prod, units, price) in enumerate(data, start=2):
    ws.append([reg, prod, units, price, f"=C{i}*D{i}"])

add_table(ws, "A1:E5", name="SalesTable")
append_summary_row(ws, label="Total", cols=["C", "E"], start_row=2, end_row=5)
style_header_row(ws, row=1)
format_range(ws, "D2:E6", "#,##0.00")
add_bar_chart(ws, data_ref="E1:E5", cats_ref="A2:A5", title="Revenue by Region", anchor="G2")
autofit_columns(ws)
wb.save(OUTPUT_XLSX)
print("created sales workbook with table and bar chart")
