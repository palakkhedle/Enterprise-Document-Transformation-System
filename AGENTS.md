# Project setup and verification

- Requires Python 3.10 or newer. The macOS default `python3` is 3.9.6; `/opt/homebrew/bin/python3.13` is available and was verified with this project.
- Create the local environment: `/opt/homebrew/bin/python3.13 -m venv .venv`.
- Install runtime and development dependencies: `.venv/bin/python -m pip install -e '.[dev]'`.
- Run the offline CLI demo: `.venv/bin/docpipeline --samples --metrics`. No API key is required for the default rule-based engine.
- Verify: `.venv/bin/python -m pytest`, `.venv/bin/ruff check .`, and `.venv/bin/python -m pip check`.
- Launch the local web interface: `.venv/bin/python -m docpipeline.web` (http://127.0.0.1:8501). After reinstalling the editable package, `docpipeline-web` also works. The frontend uses Python's standard library and requires no additional dependencies.
- The web interface accepts pasted text and UTF-8 `.txt`/`.md` files, not PDFs or images. It binds only to localhost and has no authentication or durable storage; use synthetic or de-identified documents.
