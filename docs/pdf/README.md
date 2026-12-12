# PDF copies of the docs

These PDFs are written by `python scripts/gen_pdfs.py`; do not edit them by hand. Each is built only from files in this repository, so you can read the design, the lab and the drawings without a browser or a clone.

| PDF | What it is |
| --- | --- |
| `DESIGN.pdf` | `docs/DESIGN.md` with its drawings. Wide drawings are on their own landscape pages. |
| `LAB.pdf` | `docs/LAB.md` with its drawings. |
| `lab-full.pdf` | The lab option `full` alone: a title page, the topology, the packet walks that apply and the run card with the commands. |
| `lab-one-switch.pdf` | The lab option `one-switch` alone: a title page, the topology, the packet walks that apply and the run card with the commands. |
| `lab-dc1-path.pdf` | The lab option `dc1-path` alone: a title page, the topology, the packet walks that apply and the run card with the commands. |
| `lab-dc1-dc2-path.pdf` | The lab option `dc1-dc2-path` alone: a title page, the topology, the packet walks that apply and the run card with the commands. |
| `fabric-diagrams.pdf` | Every drawing of the 72-switch lab (the pods in `objects/`), one per page, with a contents page that lists the view, the unit and the page number. |

`SOURCES.txt` lists the sha256 of every file each PDF was built from. `tests/test_pdfs.py` recomputes them and fails when a source changed and its PDF was not rebuilt, or when a PDF is missing.

## Rebuild

Install the packages `markdown` and `playwright`, then `playwright install chromium`, and run:

```
python scripts/gen_pdfs.py
```

To rebuild one PDF, name it: `python scripts/gen_pdfs.py --only lab-full`. Rebuild after you change a doc or a drawing (`python scripts/gen_doc_diagrams.py` first), then commit the PDFs and `SOURCES.txt` with the change. A rebuild gives the same pages; the bytes differ because a PDF stores its creation time.
