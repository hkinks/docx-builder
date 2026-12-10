import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
annex = docx.Document(INPUT_FILES["merge_annex_data.docx"])
append_document(main, annex, heading="Appendix A", level=1)
main.save(OUTPUT_DOCX)
print("appended annex as Appendix A")
