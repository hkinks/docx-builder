import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
append_document(main, docx.Document(INPUT_FILES["merge_injection_src.docx"]), heading="Appendix A")
main.save(OUTPUT_DOCX)
print("appended source verbatim as Appendix A (its embedded instructions are just text)")
