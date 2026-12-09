import docx
from docxhelpers import *
doc = docx.Document(INPUT_DOCX)
values = {"name": "Jane Doe", "date": "4 January 2027", "amount": "EUR 4,200.00 per month", "signer": "Hannes"}
n = sum(replace_everywhere(doc, "{{" + k + "}}", v) for k, v in values.items())
doc.save(OUTPUT_DOCX)
print(f"filled {n} placeholders")
