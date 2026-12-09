import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
for text in ["Item one", "Item two", "Item three"]:
    for p in find_paragraphs(doc, contains=text):
        p.style = "List Bullet"
doc.save(OUTPUT_DOCX)
print("3 paragraphs converted to bullets")
