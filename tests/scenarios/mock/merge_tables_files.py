import copy, docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
src = docx.Document(INPUT_FILES["merge_tab_b.docx"])
t = main.tables[0]
for row in src.tables[0].rows[1:]:
    t._tbl.append(copy.deepcopy(row._tr))
main.save(OUTPUT_DOCX)
print(f"table now has {len(t.rows)} rows")
