<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# datasheets/

Local space for text extracted from vendor documents for the `datasheet2timing`
agent (`agents.md`). Vendor manuals and extracts are not shipped with the
repository because the documents are their vendors' copyright.

To prepare input for a timing description, obtain a document you are entitled
to use and extract the relevant pages with:

```bash
python3 scripts/extract_pages.py <manual.pdf> <first-page> <last-page> datasheets/<name>.txt
```

Pages are 1-based PDF page numbers. `*.txt` and `*.pdf` under `datasheets/`
are ignored by git; do not commit vendor manual text or verbatim extracts.
