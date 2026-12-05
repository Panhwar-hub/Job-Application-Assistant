"""Convert PDF pages and Word sections to source excerpts."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from pypdf import PdfReader


# The route catches this exception type and displays its message to the user.
class DocumentError(ValueError):
    pass


# This is the parser entry point. PDF and Word both return a list of dictionaries
# with label and text keys, which gives the UI one shape to work with.
def extract_sections(filename: str, content: bytes) -> list[dict[str, str]]:
    extension = Path(filename).suffix.lower()
    if extension not in {".pdf", ".docx"}:
        raise DocumentError("Choose a PDF or Word (.docx) file.")

    # A filename extension picks a parser. Opening the bytes with that parser is
    # what reveals a malformed file. The generic error keeps that detail readable.
    try:
        sections = pdf_pages(content) if extension == ".pdf" else word_sections(content)
    except DocumentError:
        raise
    except Exception as error:
        raise DocumentError("This file could not be opened. Check that it is a valid PDF or Word document.") from error

    # Keep a source label available even when the file produced no text sections.
    # That gives the user a source to select when entering a fact by hand.
    return sections or [{"label": "Original file", "text": ""}]


def pdf_pages(content: bytes) -> list[dict[str, str]]:
    # BytesIO wraps the uploaded bytes in a file-like object for PdfReader.
    # The parser can read and seek through it directly in memory.
    reader = PdfReader(BytesIO(content))
    if reader.is_encrypted:
        raise DocumentError("Save an unlocked copy of this PDF and upload it again.")
    if len(reader.pages) > 250:
        raise DocumentError("Choose a PDF with up to 250 pages.")

    # Keep one excerpt per page so its label still matches the original page number.
    # Image-only pages can have empty text because this parser does not perform OCR.
    return [
        {"label": f"Page {number}", "text": page.extract_text().strip()}
        for number, page in enumerate(reader.pages, start=1)
    ]


def word_sections(content: bytes) -> list[dict[str, str]]:
    # A .docx file is a ZIP archive. Check the combined uncompressed size before
    # opening the document because a small upload can expand considerably.
    with ZipFile(BytesIO(content)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 60 * 1024 * 1024:
            raise DocumentError("This Word document expands beyond the supported size.")

    document = Document(BytesIO(content))
    sections = []
    heading = "Beginning of document"
    lines = []
    # Walk through paragraphs and tables in document order. Join cells so skills
    # and other text laid out in tables also show up in the extracted excerpts.
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            lines.extend(
                " | ".join(cell.text.strip() for cell in row.cells)
                for row in block.rows
            )
            continue

        paragraph = block.text.strip()
        if not paragraph:
            continue
        # A Word heading ends the previous section and gives the next one its label.
        # Collect the remaining lines after the loop to keep the last section too.
        if block.style and block.style.name.startswith("Heading"):
            if lines:
                sections.append({"label": heading, "text": "\n".join(lines)})
            heading = paragraph
            lines = []
        lines.append(paragraph)

    if lines:
        sections.append({"label": heading, "text": "\n".join(lines)})
    return sections
