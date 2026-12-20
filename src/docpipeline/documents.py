from __future__ import annotations

import json
from importlib.resources import files
from io import BytesIO
from pathlib import PurePath
from xml.sax.saxutils import escape
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from pypdf import PdfReader
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

REPORT_FONT = TTFont("ReportVera", str(files("reportlab").joinpath("fonts", "Vera.ttf")))
pdfmetrics.registerFont(REPORT_FONT)

MAX_FILE_BYTES = 500_000
MAX_TEXT_BYTES = 500_000
MAX_PAGES = 50
MAX_EXPANDED_BYTES = 10_000_000
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Choose a file smaller than 500 KB.")
    extension = PurePath(filename).suffix.lower()
    if extension not in {".txt", ".md", ".pdf", ".docx"}:
        raise ValueError(
            "Supported formats: .txt, .md, .pdf and .docx. Convert legacy .doc files first."
        )
    try:
        if extension == ".pdf":
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted:
                raise ValueError(
                    "Encrypted PDFs are not supported. Supply an unencrypted document."
                )
            if len(reader.pages) > MAX_PAGES:
                raise ValueError("PDFs must contain no more than 50 pages.")
            parts = []
            for page in reader.pages:
                parts.append(page.extract_text() or "")
                if sum(len(part.encode("utf-8")) for part in parts) > MAX_TEXT_BYTES:
                    raise ValueError("Extracted text exceeds the 500 KB limit.")
            text = "\n".join(parts)
        elif extension == ".docx":
            with ZipFile(BytesIO(data)) as archive:
                if sum(info.file_size for info in archive.infolist()) > MAX_EXPANDED_BYTES:
                    raise ValueError("Word document exceeds the 10 MB expanded-content limit.")
            document = Document(BytesIO(data))
            parts = []
            for element in document.element.body:
                if element.tag == qn("w:p"):
                    parts.append("".join(node.text or "" for node in element.iter(qn("w:t"))))
                elif element.tag == qn("w:tbl"):
                    for row in element.findall(qn("w:tr")):
                        parts.append(
                            " ".join(
                                "".join(node.text or "" for node in cell.iter(qn("w:t")))
                                for cell in row.findall(qn("w:tc"))
                            )
                        )
            text = "\n".join(parts)
        else:
            text = data.decode("utf-8-sig")
    except ValueError:
        raise
    except Exception as error:
        raise ValueError(
            "Could not read this document. It may be corrupted or unsupported."
        ) from error
    if not text.strip():
        raise ValueError(
            "No readable text found. Scanned PDFs and images require OCR, not included."
        )
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError("Extracted text exceeds the 500 KB limit.")
    return text


def generate_report(result: dict, output_format: str) -> tuple[bytes, str]:
    sections = [
        ("Document Processing Report", "Title"),
        ("Structured extraction report; not a rewritten copy of the original document.", "Normal"),
        (f"Document type: {result['doc_type'].replace('_', ' ')}", "Normal"),
        (f"Status: {result['status']}", "Normal"),
        (f"Classification confidence: {result['classification_confidence']:.0%}", "Normal"),
        ("Summary", "Heading2"),
        (result["summary"], "Normal"),
        ("Extracted fields", "Heading2"),
    ]
    for name, value in result.get("fields", {}).items():
        rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)
        sections.append((f"{name.replace('_', ' ')}: {rendered}", "Normal"))
    if not result.get("fields"):
        sections.append(("No fields extracted.", "Normal"))
    sections.append(("Validation", "Heading2"))
    messages = result.get("errors", []) + result.get("warnings", [])
    if not messages:
        messages = [
            "All required fields passed validation."
            if result["status"] == "ok"
            else "Document requires manual review."
        ]
    sections.extend((message, "Normal") for message in messages)
    sections.append(("Processing trace", "Heading2"))
    sections.extend(
        (line.replace("→", "->").replace("←", "<-") if output_format == "pdf" else line, "Normal")
        for line in result.get("trace", [])
    )
    output = BytesIO()
    if output_format == "docx":
        document = Document()
        for text, style in sections:
            document.add_paragraph(text, style="Heading 2" if style == "Heading2" else style)
        document.save(output)
        return output.getvalue(), DOCX_MIME
    if output_format == "pdf":
        return render_pdf(sections, "Document Processing Report"), "application/pdf"
    raise ValueError("Choose pdf or docx for report export.")


def render_pdf(sections: list[tuple[str, str]], title: str) -> bytes:
    output = BytesIO()
    styles = getSampleStyleSheet()
    for style in styles.byName.values():
        style.fontName = "ReportVera"
    story = []
    for text, style in sections:
        if any(
            ord(char) not in REPORT_FONT.face.charToGlyph for char in text if not char.isspace()
        ):
            raise ValueError("PDF font does not support some characters. Download Word instead.")
        story.extend([Paragraph(escape(text).replace("\n", "<br/>"), styles[style]), Spacer(1, 8)])
    SimpleDocTemplate(output, title=title).build(story)
    return output.getvalue()


def generate_document(text: str, output_format: str) -> tuple[bytes, str]:
    if not text.strip():
        raise ValueError("Cannot export an empty document.")
    if output_format in ("txt", "md"):
        return text.encode("utf-8"), "text/plain; charset=utf-8"
    paragraphs = text.splitlines()
    if output_format == "docx":
        document = Document()
        for paragraph in paragraphs:
            document.add_paragraph(paragraph)
        output = BytesIO()
        document.save(output)
        return output.getvalue(), DOCX_MIME
    if output_format == "pdf":
        return render_pdf(
            [(paragraph or " ", "Normal") for paragraph in paragraphs], "Transformed Document"
        ), "application/pdf"
    raise ValueError("Supported output formats: pdf, docx, txt and md.")
