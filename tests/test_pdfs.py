"""The PDFs under docs/pdf/ are current: every source file they were built from has the hash in docs/pdf/SOURCES.txt.
No browser needed; `python scripts/gen_pdfs.py` rebuilds the PDFs and SOURCES.txt."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import gen_pdfs  # noqa: E402

PDF = ROOT / "docs" / "pdf"


def recorded() -> dict:
    return gen_pdfs.parse_sources((PDF / "SOURCES.txt").read_text(encoding="utf-8"))


def stale(name: str, rec: dict | None = None) -> list[str]:
    """What is wrong with PDF `name`: a missing PDF, a changed, new or removed source file."""
    rec = recorded() if rec is None else rec
    out = []
    pdf = PDF / f"{name}.pdf"
    if not pdf.is_file() or pdf.stat().st_size < 1000:
        out.append(f"{pdf.name} missing or empty")
    now, was = gen_pdfs.digest(name), rec.get(name, {})
    for f in sorted(set(now) | set(was)):
        if f not in was:
            out.append(f"{f}: not in SOURCES.txt")
        elif f not in now:
            out.append(f"{f}: no longer a source")
        elif now[f] != was[f]:
            out.append(f"{f}: changed since {pdf.name} was built")
    return out


def test_every_pdf_is_listed_and_current():
    rec = recorded()
    assert sorted(rec) == sorted(gen_pdfs.NAMES)
    problems = {n: stale(n, rec) for n in gen_pdfs.NAMES}
    assert not any(problems.values()), f"rebuild with python scripts/gen_pdfs.py: {problems}"


def test_a_changed_source_makes_the_pdf_stale():
    rec = recorded()
    rec["LAB"]["docs/LAB.md"] = "0" * 64          # as if docs/LAB.md had changed after the build
    assert stale("LAB", rec) == ["docs/LAB.md: changed since LAB.pdf was built"]
    assert stale("DESIGN", rec) == []


def test_a_missing_pdf_is_stale():
    global PDF
    real, PDF = PDF, ROOT / "docs" / "no-such-dir"
    try:
        assert any("missing" in p for p in stale("DESIGN", {"DESIGN": gen_pdfs.digest("DESIGN")}))
    finally:
        PDF = real


def test_no_private_source():
    for n in gen_pdfs.NAMES:
        assert not [f for f in gen_pdfs.source_files(n) if "CICD" in f or "/private/" in f]


def test_readme_is_current():
    assert (PDF / "README.md").read_text(encoding="utf-8") == gen_pdfs.readme()
