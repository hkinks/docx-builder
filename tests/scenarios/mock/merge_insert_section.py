import docx
from docxhelpers import *
main = docx.Document(INPUT_DOCX)
src = docx.Document(INPUT_FILES["merge_source_styled.docx"])
blocks = section_blocks(src, "Risks")
anchor = find_paragraphs(main, contains="Conclusion", style="Heading 1")[0]._element.getprevious()
from docx.text.paragraph import Paragraph
after = Paragraph(anchor, main._body)
import_blocks(main, src, blocks, after=after)
main.save(OUTPUT_DOCX)
print(f"inserted {len(blocks)} blocks")
