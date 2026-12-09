# step 1 deliberately calls a helper that does not exist (tests the fix iteration)
import docx
from docxhelpers import *
doc = docx.Document()
doc.add_heading("Platform team weekly, 8 December 2026", 1)
t = doc.add_table(rows=1, cols=4)
shade_cell(t.cell(0, 0), "DDEBF7")
doc.save(OUTPUT_DOCX)
# --- step
import docx
from docxhelpers import *
doc = docx.Document()
doc.add_heading("Platform team weekly, 8 December 2026", 1)
doc.add_paragraph("Attendees: Anna, Peeter, Kati")
for point in ["Release schedule for January", "On-call rotation changes", "Budget for monitoring tools"]:
    doc.add_paragraph(point, style="List Number")
doc.add_heading("Action items", 2)
t = doc.add_table(rows=1, cols=4); t.style = "Table Grid"
for cell, h in zip(t.rows[0].cells, ["Action", "Owner", "Due date", "Status"]):
    cell.text = ""; cell.paragraphs[0].add_run(h).bold = True
    set_cell_shading(cell, "DDEBF7")
for row in [("Draft release notes", "Anna", "2026-12-15", "Open"), ("Update rota", "Peeter", "2026-12-12", "Open"),
            ("Collect tool quotes", "Kati", "2026-12-19", "Open")]:
    for cell, v in zip(t.add_row().cells, row):
        cell.text = v
doc.save(OUTPUT_DOCX)
print("minutes saved with 4x4 action table")
