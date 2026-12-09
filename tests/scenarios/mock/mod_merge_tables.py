import copy, docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
first, second = doc.tables[0], doc.tables[1]
for row in second.rows[1:]:
    first._tbl.append(copy.deepcopy(row._tr))
delete_block(second)
doc.save(OUTPUT_DOCX)
print(f"merged: {len(doc.tables[0].rows) - 1} items")
