import docx
from docxhelpers import *
doc = docx.Document()
doc.add_heading("Cloud Migration Review", 0)
add_toc(doc.add_paragraph())
for chapter in ["Background", "Findings", "Recommendations"]:
    doc.add_page_break()
    doc.add_heading(chapter, 1)
    for i in range(2):
        doc.add_paragraph(f"{chapter} paragraph {i + 1}. " + "The migration moved 40 services to the cloud. " * 15)
footer = doc.sections[0].footer.paragraphs[0]
footer.text = "Page "
add_page_number_field(footer, with_total=True)
doc.save(OUTPUT_DOCX)
print("report saved: TOC, 3 chapters on new pages, Page X of Y footer")
