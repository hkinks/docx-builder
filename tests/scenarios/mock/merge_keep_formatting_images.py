import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
src = docx.Document(INPUT_FILES["merge_image_src.docx"])
blocks = section_blocks(src, "Architecture")
after = find_paragraphs(main, contains="Atlas is the 2027")[0]
import_blocks(main, src, blocks, after=after)
main.save(OUTPUT_DOCX)
print(f"copied {len(blocks)} blocks incl. picture")
