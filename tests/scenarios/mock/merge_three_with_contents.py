import docx
from docxhelpers import *
doc = docx.Document()
doc.add_heading("Contents", 1)
for t in ("Sales", "Operations", "Finance"):
    doc.add_paragraph(t, style="List Bullet")
for n in ("a", "b", "c"):
    src = docx.Document(INPUT_FILES[f"merge_ch_{n}.docx"])
    blocks = iter_blocks(src)
    first = import_blocks(doc, src, blocks)[0]
    first.paragraph_format.page_break_before = True
doc.save(OUTPUT_DOCX)
print("combined 3 documents with contents list")
