import openpyxl
from xlsxhelpers import *

wb = openpyxl.Workbook()
summary = wb.active
summary.title = "Summary"
exp = wb.create_sheet("Expenses")

exp.append(["Category", "Planned", "Actual", "Variance"])
rows = [
    ("Housing", 1400, 1400),
    ("Groceries", 500, 560),
    ("Transport", 180, 150),
    ("Utilities", 220, 245),
    ("Savings", 800, 800),
]
for i, (cat, planned, actual) in enumerate(rows, start=2):
    exp.append([cat, planned, actual, f"=B{i}-C{i}"])

append_summary_row(exp, label="Total", cols=["B", "C", "D"], start_row=2, end_row=6)
style_header_row(exp, row=1)
set_range_borders(exp, "A1:D7")
format_range(exp, "B2:D7", "#,##0.00")
exp.freeze_panes = "A2"
add_highlight_rule(exp, "D2:D6", "lessThan", "0")
autofit_columns(exp)

summary.append(["Metric", "Amount"])
summary.append(["Total Planned", "=Expenses!B7"])
summary.append(["Total Actual", "=Expenses!C7"])
summary.append(["Net Variance", "=Expenses!D7"])
style_header_row(summary, row=1)
format_range(summary, "B2:B4", "#,##0.00")
autofit_columns(summary)

wb.save(OUTPUT_XLSX)
print("created 2-sheet budget workbook")
