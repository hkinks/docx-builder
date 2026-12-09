import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
p = find_paragraphs(doc, contains="Status: draft.")[0]
run = p.runs[0]
rest = run.text[len("Status: draft."):]
run.text = "Status: draft."
deleted = tracked_delete_run(run, author="Reviewer")
inserted = tracked_insert(p, "Status: final.", author="Reviewer")
deleted.addnext(inserted)
p.add_run(rest)
doc.save(OUTPUT_DOCX)
print("tracked deletion + insertion added")
