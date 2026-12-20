# Project setup and verification

- Requires Python 3.10 or newer. The macOS default `python3` is 3.9.6; `/opt/homebrew/bin/python3.13` is available and was verified with this project.
- Create the local environment: `/opt/homebrew/bin/python3.13 -m venv .venv`.
- Install runtime and development dependencies: `.venv/bin/python -m pip install -e '.[dev]'`.
- Run the offline CLI demo: `.venv/bin/docpipeline --samples --metrics`. No API key is required for the default rule-based engine.
- Verify: `.venv/bin/python -m pytest`, `.venv/bin/ruff check .`, and `.venv/bin/python -m pip check`.
- Launch the local web interface: `.venv/bin/python -m docpipeline.web` (http://127.0.0.1:8501). After reinstalling the editable package, `docpipeline-web` also works. The web server uses Python's standard library; PDF/Word import and export require the dependencies declared in `pyproject.toml` (`pypdf`, `python-docx`, `reportlab`).
- The web interface accepts pasted text, UTF-8 `.txt`/`.md`, text-based `.pdf` and `.docx` uploads (500 KB maximum, 50-page PDF limit, 10 MB DOCX expanded-content limit). No OCR, encrypted PDF support or legacy `.doc` support is included. DOCX import reads body paragraphs and tables, not headers, footers or images; extracted reading order may need manual correction.
- PDF/Word downloads are newly formatted processing reports, not rewritten or layout-preserved source documents. PDF export uses the bundled Vera font and rejects unsupported characters with a message to use Word instead.
- The app binds only to localhost and has no authentication or durable storage; use synthetic or de-identified documents.
