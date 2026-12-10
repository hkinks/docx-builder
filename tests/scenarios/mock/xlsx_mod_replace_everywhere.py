import openpyxl
from xlsxhelpers import *

wb = openpyxl.load_workbook(INPUT_XLSX)
n = replace_everywhere(wb, "Acme Corp", "Globex Ltd")
wb.save(OUTPUT_XLSX)
print(f"replaced {n} occurrences across all sheets")
