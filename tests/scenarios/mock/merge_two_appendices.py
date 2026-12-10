import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
append_document(main, docx.Document(INPUT_FILES["merge_annex_data.docx"]), heading="Appendix A: Data")
append_document(main, docx.Document(INPUT_FILES["merge_annex_glossary.docx"]), heading="Appendix B: Glossary")
main.save(OUTPUT_DOCX)
print("appended two appendices")
