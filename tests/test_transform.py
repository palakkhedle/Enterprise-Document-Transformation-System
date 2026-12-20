import json
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from docpipeline.transform import (
    AzureConfig,
    AzureEngine,
    DemoEngine,
    ModelError,
    audit_document,
    azure_status,
    build_transform_graph,
    preservation_issues,
    split_sections,
)


def test_sections_preserve_all_content():
    text = ("Heading\n" + "Policy content. " * 550 + "\n\n") * 3
    sections = split_sections(text)
    assert "".join(sections) == text
    assert max(map(len, sections)) <= 6000
    assert len(sections) > 1


def test_sections_handle_unbroken_text():
    assert "".join(split_sections("a" * 15001)) == "a" * 15001


def test_missing_azure_configuration(monkeypatch):
    for name in ("ENDPOINT", "DEPLOYMENT", "API_VERSION", "API_KEY"):
        monkeypatch.delenv("AZURE_OPENAI_" + name, raising=False)
    assert not azure_status()["configured"]
    with pytest.raises(ValueError, match="AZURE_OPENAI_ENDPOINT"):
        AzureConfig.from_env()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://example.com",
        "https://user:secret@example.com",
        "https://example.com/path",
        "https://example.com?key=secret",
    ],
)
def test_invalid_azure_endpoint(monkeypatch, endpoint):
    for name, value in {
        "ENDPOINT": endpoint,
        "DEPLOYMENT": "deployment",
        "API_VERSION": "version",
        "API_KEY": "test-secret",
    }.items():
        monkeypatch.setenv("AZURE_OPENAI_" + name, value)
    with pytest.raises(ValueError):
        AzureConfig.from_env()


def response(content, finish="stop"):
    data = {
        "choices": [{"finish_reason": finish, "message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 10},
    }
    mock = Mock()
    mock.__enter__ = Mock(return_value=BytesIO(json.dumps(data).encode()))
    mock.__exit__ = Mock(return_value=False)
    return mock


def engine():
    instance = AzureEngine(
        AzureConfig(
            "https://resource.openai.azure.com", "my deployment", "2024-10-21", "test-secret"
        )
    )
    instance.transport = Mock()
    return instance


def test_azure_structured_call():
    instance = engine()
    instance.transport.open.return_value = response({"analysis": "Plan", "changes": []})
    assert (
        instance.ask("analyze", {"source": "source-data-sentinel", "requirements": "Update"})[
            "analysis"
        ]
        == "Plan"
    )
    request = instance.transport.open.call_args.args[0]
    body = json.loads(request.data)
    assert "my%20deployment" in request.full_url
    assert body["response_format"] == {"type": "json_object"}
    assert "source-data-sentinel" not in body["messages"][0]["content"]
    assert instance.usage == {"prompt_tokens": 30, "completion_tokens": 10, "requests": 1}
    assert "test-secret" not in repr(instance.config)


def test_azure_rate_limit_retry(monkeypatch):
    monkeypatch.setattr("docpipeline.transform.time.sleep", lambda delay: None)
    instance = engine()
    instance.transport.open.side_effect = [
        HTTPError("url", 429, "limited", {}, None),
        response({"issues": [], "evidence": []}),
    ]
    assert instance.ask("audit", {})["issues"] == []
    assert instance.usage["requests"] == 2


def test_azure_auth_error_is_sanitized():
    instance = engine()
    instance.transport.open.side_effect = HTTPError("test-secret", 401, "test-secret", {}, None)
    with pytest.raises(ModelError, match="authentication") as error:
        instance.ask("analyze", {})
    assert "test-secret" not in str(error.value)


def test_azure_rejects_truncated_response():
    instance = engine()
    instance.transport.open.return_value = response({"text": "partial"}, finish="length")
    with pytest.raises(ModelError, match="truncated"):
        instance.ask("rewrite", {})


def test_explicit_numeric_authorisation():
    assert (
        preservation_issues("Submit within 30 days.", "Submit within 45 days.", [], {"30": "45"})
        == []
    )
    assert preservation_issues("Submit within 30 days.", "Submit within 30 days.", [], {"30": "45"})
    assert preservation_issues(
        "Submit within 30 days.", "Submit within 45 days.", ["30 days"], {"30": "45"}
    )


def test_numeric_and_protected_fact_validation():
    issues = preservation_issues("Policy ABC: 30 days, USD 500", "Policy: 40 days", ["ABC"])
    assert any("ABC" in issue for issue in issues)
    assert any("30" in issue and "500" in issue for issue in issues)


def test_demo_graph_is_explicit_and_preserves_content():
    result = build_transform_graph(DemoEngine()).invoke(
        {
            "source": "Keep 30 days.",
            "requirements": "Change approval routing",
            "protected": [],
            "attempts": 0,
        }
    )
    assert result["draft"] == "Keep 30 days."
    assert "no AI" in result["analysis"]
    assert result["attempts"] == 1


class RevisionEngine(DemoEngine):
    def __init__(self, recover=True):
        self.calls = 0
        self.recover = recover

    def ask(self, task, payload):
        if task == "rewrite":
            self.calls += 1
            return {
                "text": "Keep 30 days." if self.calls > 1 and self.recover else "Changed.",
                "changes": ["Updated"],
            }
        return super().ask(task, payload)


def test_graph_recovers_from_validation_failure():
    result = build_transform_graph(RevisionEngine()).invoke(
        {"source": "Keep 30 days.", "requirements": "Update", "protected": [], "attempts": 0}
    )
    assert result["attempts"] == 2
    assert result["issues"] == []
    assert len(result["trace"]) == 5


def test_graph_stops_after_bounded_revisions():
    result = build_transform_graph(RevisionEngine(recover=False)).invoke(
        {"source": "Keep 30 days.", "requirements": "Update", "protected": [], "attempts": 0}
    )
    assert result["attempts"] == 2
    assert result["issues"]


def test_long_document_audit_reduces_evidence():
    calls = []

    class EvidenceEngine(DemoEngine):
        def ask(self, task, payload):
            calls.append(task)
            assert len(json.dumps(payload)) < 53000
            return super().ask(task, payload)

    section = {"analysis": "a" * 4000, "changes": ["Update"], "evidence": ["Covered"]}
    result = audit_document(EvidenceEngine(), "Use portal", [section] * 20)
    assert "summarize_evidence" in calls
    assert calls[-1] == "audit"
    assert result["issues"] == []


def test_audit_honours_cancellation_before_network_request():
    instance = Mock()

    def cancel():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        audit_document(instance, "Update", [], before_request=cancel)
    instance.ask.assert_not_called()


def test_graph_rejects_malformed_model_outputs():
    instance = Mock()
    instance.ask.return_value = {"analysis": "test", "changes": "not a list"}
    with pytest.raises(ModelError, match="invalid changes"):
        build_transform_graph(instance).invoke(
            {"source": "text", "requirements": "Update", "protected": [], "attempts": 0}
        )
