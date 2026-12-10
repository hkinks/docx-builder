import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
src = docx.Document(INPUT_FILES["merge_source_styled.docx"])
try:
    section_blocks(src, "Budget")
    raise SystemExit("unexpected: Budget exists")
except ValueError as e:
    print("section not found:", e)
main.save(OUTPUT_DOCX)   # unchanged copy of the first document
# FINAL: The second document has no section Budget, so nothing was inserted and the first document is unchanged.
