import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
src = docx.Document(INPUT_FILES["merge_source_paras.docx"])
blocks = blocks_between(src, "Source paragraph 3.", "Source paragraph 5.")
after = find_paragraphs(main, contains="Atlas is the 2027")[0]
import_blocks(main, src, blocks, after=after)
main.save(OUTPUT_DOCX)
print(f"copied {len(blocks)} paragraphs")
