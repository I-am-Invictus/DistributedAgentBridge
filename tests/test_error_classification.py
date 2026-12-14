"""Phase 4B: deterministic error-classification tests.

``classify_job_error`` maps the bridge's controlled failure-message formats
onto the taxonomy without inference (Phase 4A §11.4). These tests pin every
mapping and the conservative defaults.
"""

import pytest

from agent_bridge.models import (
    ERROR_CLASSES,
    ERROR_CLASS_CANCELLED,
    ERROR_CLASS_INFRASTRUCTURE,
    ERROR_CLASS_SEMANTIC,
    ERROR_CLASS_UNKNOWN,
    ERROR_CLASS_WORKER,
    classify_job_error,
)


def test_taxonomy_is_closed():
    assert ERROR_CLASSES == {
        ERROR_CLASS_INFRASTRUCTURE,
        ERROR_CLASS_WORKER,
        ERROR_CLASS_SEMANTIC,
        ERROR_CLASS_CANCELLED,
        ERROR_CLASS_UNKNOWN,
    }


@pytest.mark.parametrize(
    "error,expected",
    [
        # Infrastructure: bridge-side or worker-unreachable failures.
        ("opencode connection error: connection refused", ERROR_CLASS_INFRASTRUCTURE),
        ("dispatch failed: worker gone", ERROR_CLASS_INFRASTRUCTURE),
        (
            "interrupted by server restart; work lost, re-submit the task",
            ERROR_CLASS_INFRASTRUCTURE,
        ),
        (
            "worker 'oc1' unavailable: no healthy session",
            ERROR_CLASS_INFRASTRUCTURE,
        ),
        # Unknown: internal watcher bugs.
        ("opencode watcher error: boom", ERROR_CLASS_UNKNOWN),
        # Worker-side outcomes (stall, wait-bound, no reply, typed errors).
        ("made no progress within the stall window", ERROR_CLASS_WORKER),
        ("did not settle within the wait bound", ERROR_CLASS_WORKER),
        ("produced no assistant reply", ERROR_CLASS_WORKER),
        ("MessageAbortedError: something else", ERROR_CLASS_WORKER),
        ("some arbitrary worker failure", ERROR_CLASS_WORKER),
    ],
)
def test_classification_mappings(error, expected):
    assert classify_job_error(error) == expected


def test_empty_error_is_unknown():
    assert classify_job_error("") == ERROR_CLASS_UNKNOWN
    assert classify_job_error(None) == ERROR_CLASS_UNKNOWN


def test_classification_never_claims_semantic_understanding():
    """The classifier is deterministic string mapping; it never invents a
    ``semantic`` verdict from a message alone (that is a review-layer
    decision)."""
    assert classify_job_error("the implementation looks wrong") != ERROR_CLASS_SEMANTIC
    assert classify_job_error("tests failed") != ERROR_CLASS_SEMANTIC
