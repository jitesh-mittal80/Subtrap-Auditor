"""Reliability tests: bounded citation repair, repaired-vs-rejected bookkeeping,
and the Gemini client's retry / backoff / fallback behaviour. All offline."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_verifier_and_graph import (  # noqa: E402
    Q_ARB, Q_RENEW, SOURCE, FakeLLM, finding, plan, run_until_pause,
)

from src.graph import (  # noqa: E402
    DEFAULT_MODEL,
    EmptyResponseError,
    GeminiClient,
    LLMError,
    backoff_delay,
    build_graph,
    citation_repair,
    gemini_chat_kwargs,
    get_pending_interrupt,
    get_sqlite_checkpointer,
    is_transient_error,
    make_config,
)
from src.state import (  # noqa: E402
    MAX_RETRIES,
    AuditPlan,
    FindingsResult,
    RepairDecision,
    RepairResult,
)

BAD = "A completely fabricated clause that appears nowhere in the document."


@pytest.fixture
def checkpointer(tmp_path):
    return get_sqlite_checkpointer(str(tmp_path / "ckpt.sqlite"))


def repair(fid, quote=None, action="repair", reason=""):
    return RepairResult(decisions=[RepairDecision(id=fid, action=action, verbatim_quote=quote, reason=reason)])


# --------------------------------------------------------------------------- #
# Bounded citation repair & clean state bookkeeping
# --------------------------------------------------------------------------- #


def test_repair_cap_constant_is_two():
    assert MAX_RETRIES == 2


def test_repaired_claims_are_recorded_separately_from_rejections(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", Q_RENEW), finding("F2", BAD)])],
        RepairResult: [repair("F2", Q_ARB)],
    })
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, SOURCE)
    v = graph.get_state(config).values

    assert [r["id"] for r in v["rejection_log"]] == ["F2"]
    assert len(v["repaired_findings"]) == 1
    rep = v["repaired_findings"][0]
    assert rep["id"] == "F2" and rep["rejected_quote"] == BAD and rep["repaired_quote"] == Q_ARB and rep["attempt"] == 1
    assert {f["id"]: f.get("repaired", False) for f in v["verified_findings"]} == {"F1": False, "F2": True}
    assert v["dropped_findings"] == [] and v["rejected_findings"] == []


def test_repair_is_attempted_at_most_max_retries_times(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", BAD)])],
        # a "never-ending" supply of still-wrong repairs
        RepairResult: [repair("F1", f"Wrong again, attempt {i} of the model.") for i in range(10)],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)
    v = graph.get_state(config).values

    assert llm.count(RepairResult) == MAX_RETRIES
    assert nodes.count("citation_repair") == MAX_RETRIES and nodes.count("quote_verifier") == MAX_RETRIES + 1
    assert v["retry_count"] == MAX_RETRIES
    assert v["verified_findings"] == [] and v["repaired_findings"] == []
    assert [r["finding"]["id"] for r in v["rejected_findings"]] == ["F1"]  # unresolved, never verified
    assert len(v["rejection_log"]) == MAX_RETRIES + 1
    assert v["friction_score"] == 0


def test_partial_repair_mixes_repaired_dropped_and_unresolved(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", BAD), finding("F2", BAD + " two"), finding("F3", BAD + " three")])],
        RepairResult: [
            RepairResult(decisions=[
                RepairDecision(id="F1", action="repair", verbatim_quote=Q_ARB),
                RepairDecision(id="F2", action="drop", reason="not in source"),
                RepairDecision(id="F3", action="repair", verbatim_quote="Still invented by the model."),
                RepairDecision(id="F99", action="repair", verbatim_quote=Q_RENEW),  # unknown id: ignored
            ]),
            RepairResult(decisions=[RepairDecision(id="F3", action="drop", reason="gave up")]),
        ],
    })
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, SOURCE)
    v = graph.get_state(config).values

    assert [f["id"] for f in v["verified_findings"]] == ["F1"]
    assert [r["id"] for r in v["repaired_findings"]] == ["F1"]
    assert sorted(d["id"] for d in v["dropped_findings"]) == ["F2", "F3"]
    assert v["rejected_findings"] == [] and v["retry_count"] == 2


def test_repair_call_failure_degrades_to_drop_and_does_not_loop(checkpointer):
    llm = FakeLLM({  # no RepairResult scripted -> LLMError inside citation_repair
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", Q_RENEW), finding("F2", BAD)])],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)
    v = graph.get_state(config).values

    assert llm.count(RepairResult) == 1 and nodes.count("citation_repair") == 1
    assert v["retry_count"] == 1 and [f["id"] for f in v["verified_findings"]] == ["F1"]
    assert "Repair call failed" in v["dropped_findings"][0]["reason"]
    assert get_pending_interrupt(graph, config) is not None  # audit still completes up to the gate


def test_citation_repair_node_is_defensively_capped():
    state = {
        "retry_count": MAX_RETRIES,
        "clean_text": SOURCE,
        "rejected_findings": [{"finding": finding("F1", BAD).model_dump(), "reason": "nope", "score": 10.0}],
    }
    llm = FakeLLM({})  # any LLM call would raise
    out = citation_repair(state, llm)
    assert llm.calls == [] and out["findings"] == [] and out["retry_count"] == MAX_RETRIES
    assert out["dropped_findings"][0]["reason"] == "Repair budget exhausted."


def test_make_config_sets_recursion_limit():
    cfg = make_config("abc")
    assert cfg["configurable"]["thread_id"] == "abc" and 20 <= cfg["recursion_limit"] <= 100


# --------------------------------------------------------------------------- #
# Gemini 3.6 client: params, classification, retries, fallback
# --------------------------------------------------------------------------- #


def test_default_model_is_gemini_3_6_flash():
    assert DEFAULT_MODEL == "gemini-3.6-flash"


def test_chat_kwargs_exclude_deprecated_sampling_params():
    kwargs = gemini_chat_kwargs("gemini-3.6-flash", "key")
    assert kwargs["model"] == "gemini-3.6-flash"
    assert not {"temperature", "top_p", "top_k"} & set(kwargs)


@pytest.mark.parametrize("exc,expected", [
    (RuntimeError("503 UNAVAILABLE. The model is overloaded."), True),
    (RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded"), True),
    (RuntimeError("Too Many Requests"), True),
    (TimeoutError("timed out"), True),
    (EmptyResponseError("empty"), True),
    (RuntimeError("400 INVALID_ARGUMENT: bad schema"), False),
    (RuntimeError("401 API key not valid"), False),
    (ValueError("boom"), False),
])
def test_transient_classification(exc, expected):
    assert is_transient_error(exc) is expected


def test_backoff_is_exponential_capped_and_jittered():
    mid = lambda: 0.5  # noqa: E731 - jitter factor exactly 1.0
    assert [backoff_delay(n, 1.0, 8.0, mid) for n in (1, 2, 3, 4, 5)] == [1.0, 2.0, 4.0, 8.0, 8.0]
    assert 0.75 <= backoff_delay(1, 1.0, 8.0, lambda: 0.0) <= backoff_delay(1, 1.0, 8.0, lambda: 1.0) <= 1.25


class FakeChat:
    """Stand-in for ChatGoogleGenerativeAI: behaviours are popped per model."""

    def __init__(self, model, behaviors, log):
        self.model, self.behaviors, self.log = model, behaviors, log

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        self.log.append(self.model)
        item = self.behaviors[self.model].pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make_client(behaviors, **kw):
    log, sleeps = [], []
    client = GeminiClient(
        "key", "primary-model", sleep=sleeps.append,
        chat_factory=lambda m: FakeChat(m, behaviors, log), **kw,
    )
    return client, log, sleeps


OK = AuditPlan(checks=[])


def test_transient_error_is_retried_with_backoff_then_succeeds():
    client, log, sleeps = make_client({"primary-model": [RuntimeError("503 UNAVAILABLE"), OK]}, fallback_model="fb")
    assert client.structured(AuditPlan, "s", "u") is OK
    assert log == ["primary-model", "primary-model"] and len(sleeps) == 1 and client.last_model_used == "primary-model"


def test_falls_back_when_primary_stays_overloaded():
    boom = lambda: RuntimeError("503 UNAVAILABLE")  # noqa: E731
    client, log, sleeps = make_client({"primary-model": [boom(), boom(), boom()], "fb": [OK]}, fallback_model="fb")
    assert client.structured(AuditPlan, "s", "u") is OK
    assert log == ["primary-model"] * 3 + ["fb"] and len(sleeps) == 2 and client.last_model_used == "fb"


def test_rate_limit_429_also_triggers_retry():
    client, log, _ = make_client({"primary-model": [RuntimeError("429 RESOURCE_EXHAUSTED"), OK]}, fallback_model="")
    assert client.structured(AuditPlan, "s", "u") is OK and len(log) == 2


def test_non_transient_error_fails_fast_without_retry_or_fallback():
    client, log, sleeps = make_client({"primary-model": [RuntimeError("400 INVALID_ARGUMENT")], "fb": [OK]}, fallback_model="fb")
    with pytest.raises(LLMError, match="400"):
        client.structured(AuditPlan, "s", "u")
    assert log == ["primary-model"] and sleeps == []


def test_gives_up_after_capped_attempts_on_every_model():
    boom = lambda: RuntimeError("503 UNAVAILABLE")  # noqa: E731
    client, log, _ = make_client({"primary-model": [boom() for _ in range(3)], "fb": [boom() for _ in range(3)]}, fallback_model="fb")
    with pytest.raises(LLMError, match="temporarily unavailable"):
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 6  # 3 attempts x 2 models: bounded, never infinite


def test_fallback_disabled_or_identical_to_primary():
    boom = lambda: RuntimeError("503 UNAVAILABLE")  # noqa: E731
    client, log, _ = make_client({"primary-model": [boom() for _ in range(3)]}, fallback_model="")
    with pytest.raises(LLMError):
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 3
    same, _, _ = make_client({}, fallback_model="primary-model")
    assert same.fallback_model is None


def test_empty_structured_output_is_retried_and_dicts_are_validated():
    client, log, _ = make_client({"primary-model": [None, {"checks": []}]}, fallback_model="")
    result = client.structured(AuditPlan, "s", "u")
    assert isinstance(result, AuditPlan) and len(log) == 2
