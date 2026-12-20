from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .documents import MAX_TEXT_BYTES, generate_document
from .transform import (
    ModelError,
    audit_document,
    build_transform_graph,
    get_transform_engine,
    preservation_issues,
    split_sections,
)

SUMMARY_KEYS = (
    "id",
    "batch_id",
    "filename",
    "engine",
    "status",
    "created",
    "updated",
    "completed",
    "total",
    "stage",
    "error",
    "usage",
)


def job_summary(job: dict) -> str:
    return json.dumps({key: job[key] for key in SUMMARY_KEYS})


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS jobs "
                "(id TEXT PRIMARY KEY, status TEXT NOT NULL, created REAL, data TEXT, summary TEXT)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created)")
        os.chmod(path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, payload: dict) -> dict:
        text, requirements = payload.get("text"), payload.get("requirements")
        filename = payload.get("filename", "document.txt")
        engine = payload.get("engine", "azure")
        protected = payload.get("protected", [])
        batch_id = payload.get("batch_id", "")
        numeric_changes = payload.get("numeric_changes", {})
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_TEXT_BYTES:
            raise ValueError("Provide non-empty document text, up to 500 KB.")
        if (
            not isinstance(requirements, str)
            or not requirements.strip()
            or len(requirements) > 12000
        ):
            raise ValueError("Provide process requirements, up to 12,000 characters.")
        if (
            not isinstance(filename, str)
            or not filename
            or len(filename) > 180
            or any(char in filename for char in "/\\\r\n\x00")
            or Path(filename).suffix.lower() not in (".pdf", ".docx", ".txt", ".md")
        ):
            raise ValueError("Provide a simple PDF, DOCX, TXT or MD filename.")
        if engine not in ("azure", "demo"):
            raise ValueError("Choose azure or demo.")
        if (
            not isinstance(protected, list)
            or len(protected) > 50
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 300
                for item in protected
            )
        ):
            raise ValueError("Provide at most 50 protected phrases, up to 300 characters each.")
        if any(phrase not in text for phrase in protected):
            raise ValueError("Each protected phrase must appear in the source document.")
        if not isinstance(batch_id, str) or len(batch_id) > 80:
            raise ValueError("Invalid batch identifier.")
        if (
            not isinstance(numeric_changes, dict)
            or len(numeric_changes) > 50
            or any(
                not isinstance(value, str)
                or len(value) > 40
                or not re.fullmatch(r"\d[\d.,:/-]*\b", value)
                for pair in numeric_changes.items()
                for value in pair
            )
        ):
            raise ValueError("Provide at most 50 numeric replacements as old-to-new values.")
        source_numbers = set(re.findall(r"\b\d[\d.,:/-]*\b", text))
        if any(old not in source_numbers or old == new for old, new in numeric_changes.items()):
            raise ValueError("Numeric replacements must change values present in the source.")
        job = {
            "id": uuid.uuid4().hex,
            "batch_id": batch_id,
            "filename": filename,
            "source": text,
            "requirements": requirements,
            "protected": protected,
            "numeric_changes": numeric_changes,
            "engine": engine,
            "status": "queued",
            "created": time.time(),
            "updated": time.time(),
            "sections": [],
            "total": len(split_sections(text)),
            "completed": 0,
            "stage": "queued",
            "error": "",
            "draft": "",
            "issues": [],
            "audit": {},
            "review": None,
            "model": {},
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "requests": 0},
        }
        with self.lock, self.connect() as db:
            if (
                db.execute(
                    "SELECT count(*) FROM jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
                >= 1000
            ):
                raise ValueError("Queue is full. Complete current jobs before adding more.")
            db.execute(
                "INSERT INTO jobs VALUES (?, ?, ?, ?, ?)",
                (job["id"], job["status"], job["created"], json.dumps(job), job_summary(job)),
            )
        return job

    def get(self, job_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError("Job not found.")
        return json.loads(row[0])

    def patch(self, job_id: str, **changes) -> dict:
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise KeyError("Job not found.")
            job = json.loads(row[0])
            job.update(changes, updated=time.time())
            db.execute(
                "UPDATE jobs SET status = ?, data = ?, summary = ? WHERE id = ?",
                (job["status"], json.dumps(job), job_summary(job), job_id),
            )
        return job

    def listing(self, offset: int = 0) -> dict:
        with self.connect() as db:
            rows = db.execute(
                "SELECT summary FROM jobs ORDER BY created DESC LIMIT 100 OFFSET ?", (offset,)
            ).fetchall()
            count = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
            counts = dict(db.execute("SELECT status, count(*) FROM jobs GROUP BY status"))
        return {
            "jobs": [json.loads(row[0]) for row in rows],
            "total": count,
            "counts": counts,
            "offset": offset,
        }

    def claim(self) -> dict | None:
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT data FROM jobs WHERE status = 'queued' ORDER BY created LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job = json.loads(row[0])
            job.update(status="running", stage="starting", updated=time.time())
            db.execute(
                "UPDATE jobs SET status = 'running', data = ?, summary = ? WHERE id = ?",
                (json.dumps(job), job_summary(job), job["id"]),
            )
        return job

    def recover(self):
        with self.connect() as db:
            ids = db.execute(
                "SELECT id FROM jobs WHERE status IN ('running','cancelling')"
            ).fetchall()
        for (job_id,) in ids:
            status = "cancelled" if self.get(job_id)["status"] == "cancelling" else "interrupted"
            self.patch(
                job_id,
                status=status,
                stage=status,
                error="Server stopped. Resume to continue from the last saved section.",
            )

    def action(self, job_id: str, action: str, note: str = "") -> dict:
        with self.lock:
            job = self.get(job_id)
            if action == "cancel" and job["status"] in ("queued", "running"):
                status = "cancelling" if job["status"] == "running" else "cancelled"
                return self.patch(job_id, status=status, stage=status)
            if action == "resume" and job["status"] in ("failed", "interrupted", "cancelled"):
                return self.patch(job_id, status="queued", stage="queued", error="")
            if action in ("approve", "reject") and job["status"] == "awaiting_review":
                if not isinstance(note, str) or not note.strip() or len(note) > 2000:
                    raise ValueError("Enter a review note (up to 2,000 characters).")
                if action == "approve" and job["issues"]:
                    raise ValueError("Blocking validation issues must be resolved before approval.")
                status = "approved" if action == "approve" else "rejected"
                return self.patch(
                    job_id,
                    status=status,
                    stage=status,
                    review={"decision": action, "note": note, "at": time.time()},
                )
            raise ValueError("This action is not valid for the current job status.")

    def download(self, job_id: str, output_format: str | None = None):
        job = self.get(job_id)
        if job["status"] != "approved":
            raise ValueError("Review and approve the document before downloading it.")
        output_format = output_format or Path(job["filename"]).suffix.lower().lstrip(".")
        body, mime = generate_document(job["draft"], output_format)
        return body, mime, f"transformed-document.{output_format}"


def job_detail(job: dict) -> dict:
    result = dict(job)
    result["diff"] = (
        "\n".join(
            difflib.unified_diff(
                job["source"].splitlines(),
                job["draft"].splitlines(),
                fromfile="original",
                tofile="draft",
                lineterm="",
            )
        )
        if job["draft"]
        else ""
    )
    return result


class JobManager:
    def __init__(
        self, store: JobStore, workers: int = 2, engine_factory: Callable = get_transform_engine
    ):
        self.store = store
        self.engine_factory = engine_factory
        self.stop = threading.Event()
        self.wake = threading.Event()
        store.recover()
        self.threads = [threading.Thread(target=self.work, daemon=True) for _ in range(workers)]
        for thread in self.threads:
            thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        for thread in self.threads:
            thread.join(timeout=2)

    def work(self):
        while not self.stop.is_set():
            job = self.store.claim()
            if job is None:
                self.wake.wait(1)
                self.wake.clear()
                continue
            self.run(job)

    def interrupted(self, job_id: str, usage: dict | None = None) -> bool:
        with self.store.lock:
            current = self.store.get(job_id)
            if current["status"] in ("cancelled", "interrupted"):
                return True
            if current["status"] == "cancelling" or self.stop.is_set():
                status = "cancelled" if current["status"] == "cancelling" else "interrupted"
                self.store.patch(
                    job_id,
                    status=status,
                    stage=status,
                    **({"usage": usage} if usage is not None else {}),
                )
                return True
        return False

    def run(self, job: dict):
        engine = None
        baseline = dict(job["usage"])

        def usage():
            fresh = getattr(engine, "usage", {})
            return {key: value + fresh.get(key, 0) for key, value in baseline.items()}

        try:
            engine = self.engine_factory(job["engine"])
            config = getattr(engine, "config", None)
            if config:
                model = {
                    "endpoint": config.endpoint,
                    "deployment": config.deployment,
                    "api_version": config.api_version,
                }
                if job.get("model") and model != job["model"]:
                    raise ModelError(
                        "Azure deployment changed. Submit a new job to avoid mixing drafts."
                    )
                self.store.patch(job["id"], model=model)
            graph = build_transform_graph(engine)
            requirements = job["requirements"]
            if job.get("numeric_changes"):
                requirements += "\nAuthorised numeric replacements: " + json.dumps(
                    job["numeric_changes"]
                )
            sections = list(job["sections"])
            for index, source in enumerate(split_sections(job["source"])):
                if self.interrupted(job["id"], usage()):
                    return
                if index < len(sections):
                    continue
                self.store.patch(
                    job["id"], stage=f"transforming section {index + 1}/{job['total']}"
                )
                for section in graph.stream(
                    {
                        "source": source,
                        "requirements": requirements,
                        "protected": job["protected"],
                        "numeric_changes": job.get("numeric_changes", {}),
                        "attempts": 0,
                    },
                    stream_mode="values",
                ):
                    if self.interrupted(job["id"], usage()):
                        return
                    if section.get("trace"):
                        self.store.patch(
                            job["id"],
                            stage=(f"section {index + 1}/{job['total']} · {section['trace'][-1]}"),
                            usage=usage(),
                        )
                sections.append(dict(section))
                self.store.patch(
                    job["id"], sections=sections, completed=len(sections), usage=usage()
                )
            if self.interrupted(job["id"], usage()):
                return
            self.store.patch(job["id"], stage="document-wide requirements audit")

            def before_audit_request():
                if self.interrupted(job["id"], usage()):
                    raise InterruptedError

            audit = audit_document(engine, requirements, sections, before_audit_request)
            issues = [
                f"Section {index + 1}: {issue}"
                for index, section in enumerate(sections)
                for issue in section["issues"]
            ] + audit["issues"]
            draft = (
                job["source"]
                if job["engine"] == "demo"
                else "\n\n".join(section["draft"] for section in sections)
            )
            issues.extend(
                preservation_issues(
                    job["source"], draft, job["protected"], job.get("numeric_changes")
                )
            )
            if job["engine"] == "demo":
                draft = (
                    "OFFLINE DEMO — NOT AI-TRANSFORMED\n\n"
                    + draft
                    + "\n\nUNIMPLEMENTED PROCESS REQUIREMENTS (DEMO ADDENDUM)\n"
                    + job["requirements"]
                )
            with self.store.lock:
                if self.interrupted(job["id"], usage()):
                    return
                self.store.patch(
                    job["id"],
                    status="awaiting_review",
                    stage="awaiting human review",
                    draft=draft,
                    audit=audit,
                    issues=issues,
                    usage=usage(),
                )
        except Exception as error:
            if self.interrupted(job["id"], usage()):
                return
            message = (
                str(error)
                if isinstance(error, (ModelError, ValueError))
                else ("Transformation failed unexpectedly. Check configuration and retry.")
            )
            self.store.patch(
                job["id"], status="failed", stage="failed", error=message, usage=usage()
            )
