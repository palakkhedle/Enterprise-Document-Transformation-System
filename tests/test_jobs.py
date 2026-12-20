import time
from io import BytesIO

import pytest
from docx import Document

from docpipeline.jobs import JobManager, JobStore, job_detail
from docpipeline.transform import DemoEngine, ModelError


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs.sqlite3")


def create(store, **overrides):
    return store.create(
        {
            "text": "Policy EXP-2026. Submit within 30 days.",
            "filename": "policy.docx",
            "requirements": "Use the portal.",
            "engine": "demo",
            **overrides,
        }
    )


def run_job(store, job=None, factory=lambda name: DemoEngine()):
    manager = JobManager(store, workers=0, engine_factory=factory)
    if job is None:
        job = store.claim()
    manager.run(job)
    return store.get(job["id"])


def test_job_lifecycle_and_original_format_export(store):
    job = create(store)
    with pytest.raises(ValueError, match="approve"):
        store.download(job["id"])
    draft = run_job(store)
    assert draft["status"] == "awaiting_review"
    assert "OFFLINE DEMO" in draft["draft"]
    assert draft["completed"] == draft["total"]
    assert "UNIMPLEMENTED" in job_detail(draft)["diff"]
    store.action(job["id"], "approve", "Reviewed the demo output.")
    body, mime, filename = store.download(job["id"])
    assert filename.endswith(".docx")
    assert mime.endswith("wordprocessingml.document")
    assert "OFFLINE DEMO" in "\n".join(p.text for p in Document(BytesIO(body)).paragraphs)


def test_numeric_issues_block_approval(store):
    job = create(store)
    store.patch(job["id"], status="awaiting_review", issues=["Missing numeric value"])
    with pytest.raises(ValueError, match="Blocking"):
        store.action(job["id"], "approve", "Reviewed")
    assert store.action(job["id"], "reject", "Fix the missing number.")["status"] == "rejected"


def test_review_requires_note(store):
    job = create(store)
    store.patch(job["id"], status="awaiting_review")
    with pytest.raises(ValueError, match="review note"):
        store.action(job["id"], "approve", "")


def test_cancel_and_resume(store):
    job = create(store)
    assert store.action(job["id"], "cancel")["status"] == "cancelled"
    assert store.action(job["id"], "resume")["status"] == "queued"


def test_restart_recovers_running_job(store):
    job = create(store)
    store.claim()
    reopened = JobStore(store.path)
    reopened.recover()
    assert reopened.get(job["id"])["status"] == "interrupted"


def test_resume_skips_saved_sections(store):
    job = create(store, text="original text. " * 600)
    calls = []

    class FailSecond(DemoEngine):
        def ask(self, task, payload):
            if task == "analyze":
                calls.append(task)
                if len(calls) == 2:
                    raise ModelError("Temporary service failure.")
            return super().ask(task, payload)

    failed = run_job(store, factory=lambda name: FailSecond())
    assert failed["status"] == "failed"
    assert failed["completed"] == 1
    store.action(job["id"], "resume")

    class ResumeEngine(DemoEngine):
        def ask(self, task, payload):
            if task == "analyze":
                calls.append("resumed")
            return super().ask(task, payload)

    completed = run_job(store, factory=lambda name: ResumeEngine())
    assert completed["status"] == "awaiting_review"
    assert calls.count("resumed") == 1


def test_background_worker_processes_multiple_jobs(store):
    jobs = [create(store) for _ in range(5)]
    manager = JobManager(store)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if all(store.get(job["id"])["status"] == "awaiting_review" for job in jobs):
                break
            time.sleep(0.02)
        assert all(store.get(job["id"])["status"] == "awaiting_review" for job in jobs)
    finally:
        manager.close()


def test_listing_omits_document_content(store):
    create(store)
    listing = store.listing()
    assert listing["total"] == 1
    assert listing["counts"] == {"queued": 1}
    assert "source" not in listing["jobs"][0]
    assert "requirements" not in listing["jobs"][0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"filename": "../secret.docx"},
        {"text": ""},
        {"requirements": ""},
        {"engine": "unknown"},
        {"protected": ["missing"]},
        {"protected": "bad"},
        {"filename": "legacy.doc"},
    ],
)
def test_invalid_jobs(store, overrides):
    with pytest.raises(ValueError):
        create(store, **overrides)


def test_persistence_and_diff(store):
    job = create(store)
    draft = run_job(store)
    reopened = JobStore(store.path)
    assert reopened.get(job["id"])["draft"] == draft["draft"]
    assert "--- original" in job_detail(draft)["diff"]


def test_transformed_business_document_export(store):
    from pypdf import PdfReader

    class BusinessEngine(DemoEngine):
        def ask(self, task, payload):
            if task == "rewrite":
                return {
                    "text": payload["source"].replace("paper form", "employee portal"),
                    "changes": ["Moved submission to the employee portal."],
                }
            return super().ask(task, payload)

    job = create(
        store,
        engine="azure",
        filename="policy.pdf",
        text="Policy EXP-2026: Use a paper form within 30 days.",
    )
    completed = run_job(store, factory=lambda name: BusinessEngine())
    assert completed["status"] == "awaiting_review"
    assert "employee portal" in completed["draft"]
    assert "OFFLINE DEMO" not in completed["draft"]
    store.action(job["id"], "approve", "Checked the process change and preserved deadline.")
    data, mime, filename = store.download(job["id"])
    assert filename.endswith(".pdf")
    assert mime == "application/pdf"
    assert "employee portal" in "".join(
        page.extract_text() for page in PdfReader(BytesIO(data)).pages
    )


def test_numeric_changes_are_audited_and_validated(store):
    class NumberEngine(DemoEngine):
        def ask(self, task, payload):
            if task == "rewrite":
                return {
                    "text": payload["source"].replace("30 days", "45 days"),
                    "changes": ["Extended the deadline as authorised."],
                }
            return super().ask(task, payload)

    job = create(store, engine="azure", numeric_changes={"30": "45"})
    result = run_job(store, factory=lambda name: NumberEngine())
    assert result["issues"] == []
    assert result["numeric_changes"] == {"30": "45"}
    assert "45 days" in result["draft"]
    assert (
        store.action(job["id"], "approve", "Verified authorised deadline change.")["status"]
        == "approved"
    )


@pytest.mark.parametrize(
    "changes", [{"absent": "20"}, {"30": "30"}, {"999": "20"}, {"30": "invalid"}, []]
)
def test_invalid_numeric_authorisations(store, changes):
    with pytest.raises(ValueError):
        create(store, numeric_changes=changes)


def test_document_audit_can_block_approval(store):
    class AuditFailure(DemoEngine):
        def ask(self, task, payload):
            if task == "audit":
                return {"issues": ["Notification requirement not covered."], "evidence": []}
            return super().ask(task, payload)

    job = create(store)
    result = run_job(store, factory=lambda name: AuditFailure())
    assert result["issues"] == ["Notification requirement not covered."]
    with pytest.raises(ValueError, match="Blocking"):
        store.action(job["id"], "approve", "Reviewed")


def test_cancellation_stops_before_next_model_call(store):
    job = create(store)
    calls = []

    class CancelDuringAnalysis(DemoEngine):
        def ask(self, task, payload):
            calls.append(task)
            store.action(job["id"], "cancel")
            return super().ask(task, payload)

    result = run_job(store, factory=lambda name: CancelDuringAnalysis())
    assert result["status"] == "cancelled"
    assert calls == ["analyze"]


def test_thousand_job_queue_and_pagination(store):
    for index in range(1000):
        create(store, filename=f"policy-{index}.txt", text="Synthetic process policy.")
    listing = store.listing()
    assert listing["total"] == 1000
    assert len(listing["jobs"]) == 100
    assert listing["counts"]["queued"] == 1000
    assert len(store.listing(900)["jobs"]) == 100
    with pytest.raises(ValueError, match="Queue is full"):
        create(store)


def test_no_double_claim(store):
    create(store)
    assert store.claim() is not None
    assert store.claim() is None
