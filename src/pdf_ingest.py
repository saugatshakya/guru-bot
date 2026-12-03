import tempfile
from pathlib import Path
from pypdf import PdfReader


def extract_pdf_pages(pdf_bytes: bytes, filename: str = "document.pdf") -> list[tuple[int, str]]:
    """Extract page-numbered text using opendataloader-pdf first, falling back to pypdf."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = Path(tmp) / Path(filename).name
        pdf_path.write_bytes(pdf_bytes)

        # Primary: opendataloader-pdf (preserves layout, tables, headings)
        try:
            import opendataloader_pdf  # type: ignore

            out_dir = Path(tmp) / "odl_out"
            out_dir.mkdir(exist_ok=True)
            opendataloader_pdf.convert(input_path=[str(pdf_path)], output_dir=str(out_dir), format="markdown")
            md_files = list(out_dir.glob("*.md"))
            if md_files:
                md_text = md_files[0].read_text(encoding="utf-8", errors="ignore").strip()
                if md_text:
                    # Split into ~2500-char logical sections labeled as sequential sections/pages
                    sections = [md_text[i : i + 2500] for i in range(0, len(md_text), 2500)]
                    return [(idx + 1, sec) for idx, sec in enumerate(sections)]
        except Exception:
            pass

        # Fallback: pypdf per-page extraction
        reader = PdfReader(str(pdf_path))
        pages: list[tuple[int, str]] = []
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append((idx, text))
        return pages
