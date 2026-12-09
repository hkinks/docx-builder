import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
p1 = find_paragraphs(doc, contains="12 percent")[0]
p2 = find_paragraphs(doc, contains="The meeting is postponed")[0]
add_comment(doc, p1.runs, "Please verify this figure", author="Agent")
add_comment(doc, p2.runs, "Needs a date", author="Agent")
doc.save(OUTPUT_DOCX)
print("2 comments added")
