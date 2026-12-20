# Enterprise Document Transformation System

A local document-processing application built with Python and LangGraph. Upload a document or paste text to classify it, extract structured fields, validate the results and generate a summary. Download results as JSON or as a PDF/Word processing report.

The default engine is rule-based and runs offline without an API key. It currently recognises clinical notes, lab reports, discharge summaries and referrals; other documents are flagged for review.

## Setup

Requires Python 3.10 or newer. Run these commands from the project folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

If `python3` points to macOS Python 3.9, use the installed Python 3.13 to create the environment instead:

```bash
/opt/homebrew/bin/python3.13 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Start the web interface

```bash
source .venv/bin/activate
docpipeline-web
```

Open http://127.0.0.1:8501 in your browser. Stop the server with `Ctrl+C`.

1. Choose a fictional sample, upload a document or paste text.
2. Review the extracted text after uploading a file.
3. Click **Process document**.
4. View the summary, extracted fields, validation messages and processing trace.
5. Download a JSON result, PDF report or Word report.

To use a different port:

```bash
docpipeline-web --port 8502
```

## Supported files and limits

- Uploads: text-based `.pdf`, Word `.docx`, UTF-8 `.txt` and `.md`.
- Maximum upload size: 500 KB.
- PDFs: up to 50 pages; scanned and encrypted PDFs are not supported.
- Word import reads body paragraphs and tables, not headers, footers or images. Legacy `.doc` files must be converted to `.docx` first.
- Extracted text may need manual correction, particularly for complex layouts.
- Downloads are newly formatted processing reports, not rewritten or layout-preserved copies of the source document.
- PDF export rejects characters unsupported by its bundled font; use Word export for those documents.
- Azure OpenAI integration, business-process rewriting and OCR are not included.

This app is intended for local use. It has no authentication or persistent document storage. Use synthetic or de-identified documents.

## Run from the terminal

Process the bundled samples and show metrics:

```bash
docpipeline --samples --metrics
```

See all CLI options:

```bash
docpipeline --help
```

PDF/Word import and report downloads are available through the web interface; the CLI retains its existing text-based input workflow.

## Verification

With the virtual environment activated:

```bash
python -m pytest
ruff check .
python -m pip check
```
