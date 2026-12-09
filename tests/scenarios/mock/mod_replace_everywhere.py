import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
n = replace_everywhere(doc, "Acme Corp", "Globex Ltd")
doc.save(OUTPUT_DOCX)
print(f"replaced {n} occurrences")
