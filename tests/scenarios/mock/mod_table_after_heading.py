import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
heading = find_paragraphs(doc, contains="Section A", style="Heading 1")[0]
t = doc.add_table(rows=1, cols=2); t.style = "Table Grid"
t.cell(0, 0).text, t.cell(0, 1).text = "Metric", "Value"
for k, v in [("Revenue", "1.2M"), ("Growth", "12%")]:
    c = t.add_row().cells; c[0].text, c[1].text = k, v
heading._element.addnext(t._element)
doc.save(OUTPUT_DOCX)
print("table inserted after 'Section A'")
