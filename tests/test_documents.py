from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from pypdf import PdfReader

from docpipeline.documents import extract_text, generate_document, generate_report
from docpipeline.graph import run_document
from docpipeline.samples import load_samples


@pytest.fixture
def result():
    return run_document(load_samples()[0]["text"])


@pytest.mark.parametrize("output_format", ["pdf", "docx", "txt", "md"])
def test_generated_document_is_content_not_a_report(output_format):
    data, _ = generate_document(
        "Updated policy\nUse the employee portal within 30 days.", output_format
    )
    text = extract_text("updated." + output_format, data)
    assert "employee portal" in text
    assert "Document Processing Report" not in text


def test_docx_paragraphs_and_tables():
    document = Document()
    document.add_paragraph("Patient Name: Test Person")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Plan:"
    table.cell(0, 1).text = "Follow up"
    output = BytesIO()
    document.save(output)
    text = extract_text("test.docx", output.getvalue())
    assert "Patient Name: Test Person" in text
    assert "Plan: Follow up" in text


def test_pdf_report_roundtrip(result):
    data, mime = generate_report(result, "pdf")
    assert mime == "application/pdf"
    assert len(PdfReader(BytesIO(data)).pages) >= 1
    text = extract_text("report.pdf", data)
    assert "Jane A. Carter" in text
    assert "Document Processing Report" in text


def test_docx_report_roundtrip(result):
    data, mime = generate_report(result, "docx")
    assert mime.endswith("wordprocessingml.document")
    text = extract_text("report.docx", data)
    assert "Jane A. Carter" in text
    assert "Processing trace" in text
    assert "Validation" in text


@pytest.mark.parametrize("name", ["file.doc", "file.exe", "file.pdf", "file.docx"])
def test_invalid_document(name):
    with pytest.raises(ValueError):
        extract_text(name, b"not a document")


def test_empty_pdf():
    from pypdf import PdfWriter

    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(output)
    with pytest.raises(ValueError, match="OCR"):
        extract_text("scan.pdf", output.getvalue())


def test_docx_expansion_limit():
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"x" * 10_000_001)
    with pytest.raises(ValueError, match="expanded"):
        extract_text("large.docx", output.getvalue())


def test_file_size_limit():
    with pytest.raises(ValueError, match="500 KB"):
        extract_text("test.txt", b"x" * 500_001)


def test_text_file():
    assert extract_text("test.TXT", "Café".encode()) == "Café"


def test_invalid_encoding():
    with pytest.raises(ValueError):
        extract_text("test.txt", b"\xff")


def test_pdf_page_limit():
    from pypdf import PdfWriter

    output = BytesIO()
    writer = PdfWriter()
    for _ in range(51):
        writer.add_blank_page(width=100, height=100)
    writer.write(output)
    with pytest.raises(ValueError, match="50 pages"):
        extract_text("long.pdf", output.getvalue())


def test_unicode_pdf_report(result):
    result["summary"] = "Patient José García: café follow-up."
    data, _ = generate_report(result, "pdf")
    assert "José García" in extract_text("report.pdf", data)


def test_unsupported_pdf_characters(result):
    result["summary"] = "患者"
    with pytest.raises(ValueError, match="Download Word"):
        generate_report(result, "pdf")
    data, _ = generate_report(result, "docx")
    assert "患者" in extract_text("report.docx", data)


def test_unsupported_export(result):
    with pytest.raises(ValueError):
        generate_report(result, "html")


def test_report_escapes_markup(result):
    result["summary"] = "<script> & untrusted text"
    data, _ = generate_report(result, "pdf")
    assert "<script> & untrusted text" in extract_text("report.pdf", data)
