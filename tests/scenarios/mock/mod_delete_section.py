import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
blocks = iter_blocks(doc)
start = next(i for i, b in enumerate(blocks) if getattr(b, "text", "") == "Obsolete")
end = next(i for i in range(start + 1, len(blocks)) if getattr(blocks[i], "style", None) is not None
           and blocks[i].style.name.startswith("Heading"))
for b in blocks[start:end]:
    delete_block(b)
doc.save(OUTPUT_DOCX)
print(f"deleted {end - start} blocks")
