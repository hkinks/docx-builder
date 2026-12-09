import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
find_paragraphs(doc, contains="Section B", style="Heading 1")[0].paragraph_format.page_break_before = True
doc.save(OUTPUT_DOCX)
print("Section B starts on a new page")
