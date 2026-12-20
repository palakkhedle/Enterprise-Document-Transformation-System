"""Human-in-the-loop review: pause a run that needs a person, then finish it.

The retry loop rescues documents the pipeline can fix by itself. What it cannot
fix is a document that is genuinely missing something — a clinical note with no
plan recorded anywhere in it. Today those come out ``needs_review``, which is
honest but terminal: the record is dropped on a queue and whatever a reviewer
does next happens outside the pipeline, unvalidated.

This module closes that loop. Built with ``interrupt_on_review=True``, the graph
stops *before* finalizing such a document and hands back a
:class:`ReviewRequest` naming exactly which fields are blank. A caller supplies
them and resumes; the ``review`` node re-runs the pipeline's own checks against
the corrected record and the run finishes normally — ``ok`` if the corrections
completed it, ``needs_review`` if they did not.

    session = review_document(text, doc_id="note-07")
    if session.paused:
        print(session.request.render())        # → needs: plan
        session.resume({"plan": "Chest x-ray; azithromycin 5-day course"})
    result = session.result                    # status 'ok', trace records the human step

Two things the design refuses to do, both for the same reason — a human in the
loop is a source of input, not a bypass:

* **Corrections are validated, not trusted.** They go through
  :func:`docpipeline.agents.check_fields`, the same function the automated pass
  uses. Filling in three of four blanks still ends ``needs_review``.
* **The pause is recorded.** The ``trace`` carries the review step and what was
  supplied, so a completed record always shows which fields a machine extracted
  and which a person typed.

Documents that never reached extraction — ``unknown``, or classified too weakly
to trust — are *not* paused on. There is nothing coherent to ask a reviewer
there: the pipeline has no fields to show and no type it believes in, so the
correction is not "fill in this blank" but "tell me what this document is",
which is re-classification rather than review. They go to ``needs_review`` as
before.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .agents import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MIN_CONFIDENCE,
    ConfidencePolicy,
    missing_required,
)
from .engine import Engine
from .graph import build_pipeline, initial_state

__all__ = [
    "ReviewRequest",
    "ReviewSession",
    "render_review",
    "review_document",
    "review_pipeline",
]

# The node the graph parks on when it wants a human.
REVIEW_NODE = "review"

# Distinct thread ids per session, so running the same doc_id through one shared
# pipeline twice starts a fresh run instead of resuming the previous one.
_thread_ids = itertools.count(1)


@dataclass(frozen=True)
class ReviewRequest:
    """What the pipeline needs from a person before it can finish a document.

    Attributes:
        doc_id: the document waiting.
        doc_type: what it was classified as — the correction is scoped to this
            type's rules, so the reviewer is filling a known form.
        missing: required fields that are blank. This is the form.
        errors: the outstanding validation errors, verbatim.
        fields: what extraction did manage to get, so a reviewer can see the
            record they are completing rather than a bare list of names.
        attempts: extraction passes already spent before giving up.
    """

    doc_id: str
    doc_type: str
    missing: tuple[str, ...]
    errors: tuple[str, ...]
    fields: dict[str, Any]
    attempts: int

    def render(self) -> str:
        """One line: the document, its type, and the blanks to fill."""
        needs = ", ".join(self.missing) or "no missing required fields"
        return f"  {self.doc_id}  [{self.doc_type}, {self.attempts} pass(es)]  needs: {needs}"

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable view."""
        return {
            "doc_id": self.doc_id,
            "doc_type": self.doc_type,
            "missing": list(self.missing),
            "errors": list(self.errors),
            "fields": dict(self.fields),
            "attempts": self.attempts,
        }


class ReviewSession:
    """A single document's run, together with the means to finish it.

    A session is either *paused* — parked on the review node with a
    :attr:`request` describing what it needs — or done, with a :attr:`result`.
    It starts in whichever state the run reached: a document that validated
    cleanly is finished on arrival and never had a question to ask.
    """

    def __init__(self, pipeline: Any, config: dict[str, Any], doc_id: str, state: dict[str, Any]):
        self._pipeline = pipeline
        self._config = config
        self.doc_id = doc_id
        self._state = dict(state)
        self._sync()

    def _sync(self) -> None:
        """Re-read whether the graph is still parked, from the graph itself."""
        self._pending = REVIEW_NODE in (self._pipeline.get_state(self._config).next or ())

    @property
    def paused(self) -> bool:
        """Whether the run is waiting on a human."""
        return self._pending

    @property
    def state(self) -> dict[str, Any]:
        """The current state — mid-run while paused, final once resumed."""
        return dict(self._state)

    @property
    def result(self) -> dict[str, Any] | None:
        """The finished state, or ``None`` while the run is still paused."""
        return None if self._pending else dict(self._state)

    @property
    def request(self) -> ReviewRequest | None:
        """What this document needs from a person, or ``None`` if it needs nothing."""
        if not self._pending:
            return None
        doc_type = self._state.get("doc_type", "unknown")
        fields = self._state.get("fields", {})
        return ReviewRequest(
            doc_id=self.doc_id,
            doc_type=doc_type,
            missing=tuple(missing_required(doc_type, fields)),
            errors=tuple(self._state.get("errors", ())),
            fields=dict(fields),
            attempts=int(self._state.get("attempts", 0)),
        )

    def resume(self, corrections: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Apply a reviewer's corrections and run the document to completion.

        Args:
            corrections: ``{field: value}`` to merge into the extracted record.
                Omit them to confirm the document as genuinely incomplete — the
                run still finishes properly, with the review recorded in the
                trace, rather than being abandoned mid-graph.

        Returns:
            The final state, exactly as ``run_document`` would have returned it.

        Raises:
            RuntimeError: if the run is not paused — there is nothing to resume,
                and silently re-running a finished document would be worse.
            ValueError: if a correction supplies a blank value. A blank cannot
                satisfy a required field, so accepting one would mean a reviewer
                believing they had fixed a document that comes back just as
                broken.
        """
        if not self._pending:
            raise RuntimeError(f"{self.doc_id}: run is not paused for review; nothing to resume")

        corrections = dict(corrections or {})
        if blank := sorted(k for k, v in corrections.items() if not str(v).strip()):
            raise ValueError(
                f"{self.doc_id}: blank correction(s) for {', '.join(blank)} — "
                "a correction must supply a value"
            )

        if corrections:
            supplied = ", ".join(sorted(corrections))
            self._pipeline.update_state(
                self._config,
                {
                    "fields": {**self._state.get("fields", {}), **corrections},
                    "trace": [f"review ← human supplied {len(corrections)} field(s): {supplied}"],
                },
            )

        self._state = self._pipeline.invoke(None, self._config)
        self._sync()
        return self.state


def render_review(requests: Sequence[ReviewRequest], resolved: Sequence[str] = ()) -> str:
    """The review block for a run: who was asked, and what came back.

    ``resolved`` names the documents a reviewer's corrections actually
    completed. It is reported next to the number asked because the gap is the
    number worth watching — requests that never come back resolved are a queue
    growing, not a loop closing.
    """
    if not requests:
        return "── review — no document needed a human"

    lines = [f"── review — {len(requests)} document(s) paused for human input"]
    lines.extend(request.render() for request in requests)
    lines.append(f"  resolved: {len(resolved)} of {len(requests)} by supplied corrections")
    return "\n".join(lines)


def review_pipeline(pipeline: Any, text: str, doc_id: str = "doc") -> ReviewSession:
    """Start a review session on an already-compiled interrupting pipeline.

    Takes the compiled graph rather than building one, so a caller working
    through a corpus pays the build cost once — the same reason the batch runner
    and the streaming layer both accept one.

    Args:
        pipeline: a graph built with ``interrupt_on_review=True``.
        text: the raw document.
        doc_id: identifier carried on the session and its request.
    """
    config = {"configurable": {"thread_id": f"{doc_id}:{next(_thread_ids)}"}}
    state = pipeline.invoke(initial_state(text, doc_id), config)
    return ReviewSession(pipeline, config, doc_id, state)


def review_document(
    text: str,
    doc_id: str = "doc",
    engine: Engine | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    min_confidence: ConfidencePolicy = DEFAULT_MIN_CONFIDENCE,
    checkpointer: Any = None,
) -> ReviewSession:
    """Run one document through a freshly built interrupting pipeline.

    The human-in-the-loop counterpart of
    :func:`docpipeline.graph.run_document`, taking the same tuning arguments. A
    document the pipeline can finish on its own comes back already done::

        session = review_document(text)
        if session.paused:
            session.resume({"plan": "..."})
        result = session.result
    """
    pipeline = build_pipeline(
        engine=engine,
        max_attempts=max_attempts,
        min_confidence=min_confidence,
        interrupt_on_review=True,
        checkpointer=checkpointer,
    )
    return review_pipeline(pipeline, text, doc_id)
