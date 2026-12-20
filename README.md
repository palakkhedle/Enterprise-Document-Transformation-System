# Enterprise Document Transformation System

A local Python application with two workspaces:

- **Transformation and review:** update business documents against new process requirements using a LangGraph workflow and Azure OpenAI, review changes and export approved documents.
- **Extraction and reports:** classify supported clinical documents, extract structured fields, validate and summarise them with the existing offline rule-based engine.

Azure integration is implemented, but live connectivity and rewriting quality must be verified with your own deployment. No credentials are bundled.

## Setup and start

Requires Python 3.10 or newer. Run from the project folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
docpipeline-web
```

If macOS `python3` is version 3.9, use `/opt/homebrew/bin/python3.13 -m venv .venv` instead.

- Transformation workspace: http://127.0.0.1:8501/transform
- Extraction workspace: http://127.0.0.1:8501

Stop with `Ctrl+C`. Use `docpipeline-web --port 8502` for a different port. Run only one server per database.

## Try it without an API key

1. Open the transformation workspace and leave **Offline demo** selected.
2. Click **Load business-process example**, or upload PDF/Word/text files.
3. Enter the new process requirements and optional exact phrases to preserve.
4. Acknowledge local storage and create jobs.
5. Open a finished job to compare source and draft, inspect the diff, validation and trace.
6. Enter a review note, then approve or reject the draft.
7. Download approved documents in their source format, or choose PDF/Word output.

**Demo mode is not AI rewriting.** It retains the original text and appends the submitted requirements as an unimplemented addendum. Demo outputs are visibly marked. It exists to exercise queues, review and export without API usage or charges.

## Configure Azure OpenAI later

Stop the server, then set these environment variables in the terminal where you will restart it:

```bash
export AZURE_OPENAI_ENDPOINT="https://<your-resource>.openai.azure.com"
export AZURE_OPENAI_DEPLOYMENT="<your-deployment-name>"
export AZURE_OPENAI_API_VERSION="2024-10-21"
printf 'Azure OpenAI API key: '
read -s AZURE_OPENAI_API_KEY
export AZURE_OPENAI_API_KEY
printf '\n'
docpipeline-web
```

Use a supported API version and a Chat Completions deployment compatible with JSON object response mode, `temperature` and `max_tokens` (for example, a compatible GPT-4o deployment). Reasoning-model-specific API parameters and Azure Entra ID authentication are not implemented. The endpoint must be an HTTPS resource root without a path or query string.

The app reads exported environment variables; it does not automatically load `.env` files. Never commit API keys or enter them in document text. The Azure configuration endpoint reports readiness without returning credentials and does not make a connection test.

Once configured, select **Azure OpenAI** and explicitly authorise sending the documents and requirements to Azure. This may incur charges. No automatic fallback to demo occurs if Azure fails.

## Transformation workflow

```text
Import PDF / DOCX / text
    → Split long text into bounded sections
    → Analyse each section and plan changes
    → Rewrite against operator requirements
    → Validate facts, requirements and protected content
    → Retry failed section validation (maximum two rewrite passes)
    → Audit document-wide requirement coverage
    → Human review and approval
    → Generate the updated document
```

Large audit evidence is reduced in bounded groups before the final coverage audit. The source, requirements, section results, change summaries, validation feedback, token usage, line diff and review decision remain available in the job's audit JSON.

Source numeric values are protected by default. Authorise intended replacements explicitly in **Authorised numeric changes**, one `old => new` pair per line (for example, `30 => 45`). Old values must exist in each source, and validators require the replacement values in the draft. Exact protected phrases still take precedence. Numeric authorisations are retained in the audit. Missing unauthorised numbers or protected phrases block approval even if the LLM says validation passed; there is no validation-bypass approval. Demo mode does not apply numeric replacements. Model-based checks do not prove correctness and may miss or falsely flag issues.

Reject drafts with incorrect content, revise the requirements using **Revise as new job** and resubmit. The review screen does not provide in-place editing of generated drafts. New jobs preserve the earlier job's audit history.

## Batch processing and persistence

- Select multiple files to create a batch. Import failures are reported per file without discarding successful submissions.
- Two background workers process jobs. Up to 1,000 queued/running jobs are accepted; the list is paginated in groups of 100.
- Source text, requirements, completed sections and final drafts are saved in `.local-data/jobs.sqlite3`, excluded from Git. Original binary files are not retained.
- Failed, cancelled and interrupted jobs can be resumed from the last fully saved section. Work interrupted inside a section or audit may be repeated and billed again by Azure.
- On restart, previously running jobs are marked interrupted for manual resumption. Already queued jobs continue automatically.
- Cancellation takes effect between workflow calls; an in-flight Azure request cannot be recalled.
- Azure requests use timeouts and bounded retries for transient errors and rate limits. Returned token counts and request attempts are recorded, not monetary costs or a guaranteed billing ledger.
- A 1,000-job queue/pagination test is included. Sustained throughput for thousands of real Azure-transformed documents has not been benchmarked.

An alternative database can be selected with `docpipeline-web --database /path/to/jobs.sqlite3`. Back up the database while the server is stopped. The SQLite schema is intended for this local application, not as a production job-queue service.

## File support and limitations

- Inputs: text-based `.pdf`, Word `.docx`, UTF-8 `.txt` and `.md`.
- Maximum upload/extracted text: 500 KB per document. PDFs: up to 50 pages. DOCX expanded content: up to 10 MB.
- No OCR, scanned or encrypted PDF processing, legacy `.doc` conversion, or image extraction.
- DOCX import includes body paragraphs and tables, not headers, footers or images. Complex layouts may yield imperfect reading order. PDF/Word transformation uses the extracted text; inspect it in the source comparison.
- Approved transformation downloads contain the proposed document, not an extraction report. Source file type is retained by default, but original layout, formatting, images and table structure are not preserved. New Word files contain paragraphs; PDFs are newly typeset.
- PDF export uses a bundled font and rejects unsupported characters rather than silently losing them. Use Word for those outputs.
- Extraction-screen downloads remain processing reports. That screen uses the local rule-based engine, recognises clinical notes, lab reports, discharge summaries and referrals, and does not persist requests.

The app binds to localhost and rejects cross-origin/foreign-host requests. It has no user authentication, encrypted database, role-based access control or automatic retention policy. Local review notes are not authenticated signatures. Use synthetic or de-identified documents for development; do not expose this server to a network or treat it as a compliance-ready production system.

## CLI and verification

The existing CLI retains its text-based extraction workflow:

```bash
docpipeline --samples --metrics
docpipeline --help
```

With the virtual environment activated:

```bash
python -m pytest
ruff check .
python -m pip check
```

Tests cover transformation validation/retry routing, Azure request handling with mocked responses, persistence/resumption, queue capacity, approval gates and file generation. Azure-powered output quality still requires live integration testing and human evaluation after credentials are configured.
