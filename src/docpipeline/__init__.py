"""Document classification, extraction, validation and summarization with LangGraph.

Uses an offline rule-based engine by default, with an optional OpenAI engine.
"""

from .batch import (
    BatchMetrics,
    BatchResult,
    ThresholdSuggestion,
    TypeStats,
    calibrate_thresholds,
    run_batch,
    summarize_batch,
)
from .graph import build_pipeline, run_document
from .review import ReviewRequest, ReviewSession, review_document, review_pipeline
from .state import DOC_TYPES, DocState
from .stream import PipelineEvent, stream_document, stream_pipeline

__version__ = "0.5.0"

__all__ = [
    "DOC_TYPES",
    "BatchMetrics",
    "BatchResult",
    "DocState",
    "PipelineEvent",
    "ReviewRequest",
    "ReviewSession",
    "ThresholdSuggestion",
    "TypeStats",
    "build_pipeline",
    "calibrate_thresholds",
    "review_document",
    "review_pipeline",
    "run_batch",
    "run_document",
    "stream_document",
    "stream_pipeline",
    "summarize_batch",
]
