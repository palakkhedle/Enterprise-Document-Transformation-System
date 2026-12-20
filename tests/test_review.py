"""Human-in-the-loop review: where the graph pauses, and what resuming does."""

import pytest

from docpipeline import run_document
from docpipeline.agents import review_node
from docpipeline.graph import build_pipeline
from docpipeline.review import review_document, review_pipeline

# A clinical note with no Plan: anywhere in it. No extraction pass can recover
# what the document does not contain, so it exhausts its budget and is exactly
# the case a human is for.
INCOMPLETE_NOTE = (
    "Chief Complaint: Persistent cough for three weeks\n"
    "Patient Name: Rosa Delgado\n"
    "MRN: 55-2211\n"
    "DOB: 04/11/1979\n"
    "Assessment: Likely post-viral bronchitis\n"
)
CLEAN_NOTE = "Chief Complaint: cough\nAssessment: bronchitis\nPlan: rest\nPatient Name: Sam Roe"
PLAN = "Chest x-ray; azithromycin 5-day course"


# --------------------------------------------------------------------------- #
# Where the graph stops
# --------------------------------------------------------------------------- #


def test_incomplete_document_pauses_before_finishing():
    session = review_document(INCOMPLETE_NOTE, doc_id="note-07")
    assert session.paused
    assert session.result is None  # not finished, so there is no result to hand out
    # It stopped before summarize, so no status was ever written.
    assert "status" not in session.state


def test_paused_request_names_the_blanks_and_shows_the_partial_record():
    request = review_document(INCOMPLETE_NOTE, doc_id="note-07").request
    assert request.doc_id == "note-07"
    assert request.doc_type == "clinical_note"
    assert request.missing == ("plan",)
    assert request.attempts == 2  # the retry loop tried everything first
    assert any("plan" in e for e in request.errors)
    # The reviewer sees the record they are completing, not just a list of names.
    assert request.fields["patient_name"] == "Rosa Delgado"
    assert "plan" in request.render()
    assert request.as_dict()["missing"] == ["plan"]


def test_clean_document_never_pauses():
    session = review_document(CLEAN_NOTE)
    assert not session.paused
    assert session.request is None  # nothing to ask
    assert session.result["status"] == "ok"


def test_unknown_document_finishes_without_asking_a_human():
    # It never reached extraction, so there is no form to hand a reviewer: the
    # correction it needs is a document type, which is re-classification.
    session = review_document("random meeting notes about logistics and shipping")
    assert not session.paused
    assert session.result["status"] == "needs_review"


def test_low_confidence_document_finishes_without_asking_a_human():
    session = review_document(CLEAN_NOTE, min_confidence=1.01)
    assert not session.paused
    assert session.result["status"] == "needs_review"


# --------------------------------------------------------------------------- #
# Resuming
# --------------------------------------------------------------------------- #


def test_supplied_correction_completes_the_document():
    session = review_document(INCOMPLETE_NOTE, doc_id="note-07")
    result = session.resume({"plan": PLAN})

    assert not session.paused
    assert result["status"] == "ok"
    assert result["errors"] == []
    assert result["fields"]["plan"] == PLAN
    # The machine's extractions survive the merge.
    assert result["fields"]["assessment"] == "Likely post-viral bronchitis"
    assert session.result == result


def test_the_human_step_is_recorded_in_the_trace():
    session = review_document(INCOMPLETE_NOTE)
    trace = session.resume({"plan": PLAN})["trace"]
    assert any("human supplied 1 field(s): plan" in line for line in trace)
    assert any("review → resolved all 1 error(s)" in line for line in trace)
    # And in order: the correction arrives, then it is re-checked, then finalized.
    supplied = next(i for i, t in enumerate(trace) if "human supplied" in t)
    rechecked = next(i for i, t in enumerate(trace) if t.startswith("review →"))
    assert supplied < rechecked < len(trace) - 1


def test_partial_correction_is_not_waved_through():
    # Two blanks, one filled: a human touching the record does not make it complete.
    session = review_document("Chief Complaint: cough\nPatient Name: Sam Roe\n")
    assert set(session.request.missing) == {"assessment", "plan"}

    result = session.resume({"assessment": "viral URI"})
    assert result["status"] == "needs_review"
    assert [e for e in result["errors"] if "plan" in e]
    assert not [e for e in result["errors"] if "assessment" in e]
    assert any("resolved 1 of 2 error(s), 1 remain" in line for line in result["trace"])


def test_resuming_with_no_corrections_confirms_the_document_as_incomplete():
    # A reviewer who looks and finds nothing to add still finishes the run
    # properly, rather than leaving it parked mid-graph.
    session = review_document(INCOMPLETE_NOTE)
    result = session.resume()
    assert result["status"] == "needs_review"
    assert any("no corrections applied" in line for line in result["trace"])
    assert not session.paused


def test_correcting_a_wrongly_extracted_field_overwrites_it():
    session = review_document(INCOMPLETE_NOTE)
    result = session.resume({"plan": PLAN, "patient_name": "Rosa M. Delgado"})
    assert result["fields"]["patient_name"] == "Rosa M. Delgado"
    assert result["status"] == "ok"


def test_resumed_result_matches_what_a_complete_document_would_have_produced():
    # The human path is not a second, looser code path: a document completed by
    # a reviewer lands on the same status and errors as one that never needed one.
    resumed = review_document(INCOMPLETE_NOTE).resume({"plan": PLAN})
    automatic = run_document(INCOMPLETE_NOTE + f"Plan: {PLAN}\n")
    assert resumed["status"] == automatic["status"] == "ok"
    assert resumed["errors"] == automatic["errors"] == []
    assert resumed["fields"]["plan"] == automatic["fields"]["plan"] == PLAN


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


def test_resuming_a_finished_run_is_an_error():
    session = review_document(CLEAN_NOTE, doc_id="clean")
    with pytest.raises(RuntimeError, match="not paused"):
        session.resume({"plan": PLAN})


def test_resuming_twice_is_an_error():
    session = review_document(INCOMPLETE_NOTE)
    session.resume({"plan": PLAN})
    with pytest.raises(RuntimeError, match="not paused"):
        session.resume({"plan": PLAN})


@pytest.mark.parametrize("value", ["", "   ", "\n"])
def test_blank_corrections_are_refused(value):
    # A blank cannot satisfy a required field, so accepting one would let a
    # reviewer believe they had fixed a document that comes back just as broken.
    session = review_document(INCOMPLETE_NOTE)
    with pytest.raises(ValueError, match="blank correction"):
        session.resume({"plan": value})
    assert session.paused  # and the run is left resumable


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #


def test_default_pipeline_has_no_review_node():
    # The interrupt is opt-in: an unflagged build is the graph it always was.
    assert "review" not in build_pipeline().get_graph().nodes
    assert "review" in build_pipeline(interrupt_on_review=True).get_graph().nodes


def test_default_pipeline_result_is_unchanged_by_the_feature():
    assert run_document(INCOMPLETE_NOTE)["status"] == "needs_review"
    assert run_document(CLEAN_NOTE)["status"] == "ok"


def test_one_compiled_pipeline_serves_many_documents():
    pipeline = build_pipeline(interrupt_on_review=True)
    docs = [("a", INCOMPLETE_NOTE), ("b", CLEAN_NOTE), ("c", INCOMPLETE_NOTE)]
    sessions = [review_pipeline(pipeline, text, doc_id) for doc_id, text in docs]

    assert [s.paused for s in sessions] == [True, False, True]
    for session in (sessions[0], sessions[2]):
        assert session.resume({"plan": PLAN})["status"] == "ok"


def test_the_same_doc_id_twice_starts_a_fresh_run():
    # Sessions are keyed per run, not per doc_id, so a re-run is not mistaken
    # for a resume of the previous one.
    pipeline = build_pipeline(interrupt_on_review=True)
    first = review_pipeline(pipeline, INCOMPLETE_NOTE, "same-id")
    first.resume({"plan": PLAN})

    second = review_pipeline(pipeline, INCOMPLETE_NOTE, "same-id")
    assert second.paused
    assert "plan" not in second.state["fields"]  # not carrying the first run's fix


def test_review_node_reports_nothing_outstanding_when_there_is_nothing_to_fix():
    # Not reachable through the graph — the router only sends documents with
    # errors — but the node should describe an empty state honestly if called.
    out = review_node({"doc_type": "clinical_note", "fields": {}, "errors": []})
    assert out["trace"] == ["review → nothing outstanding"]
