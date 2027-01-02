"""Force citation_repair to run AND succeed, using the real repair logic (no LLM).

The python engine slices its quotes straight from the document, so they always
verify and repair is skipped. Here the investigator is replaced with one that
returns a corrupted quote scoring between the two thresholds:

    REPAIR_THRESHOLD (80)  <=  score  <  FUZZY_THRESHOLD (92)

so quote_verifier rejects it and repair_quote can still recover it.
"""
from rapidfuzz import fuzz

import src.graph as graph_module
from src.graph import ENGINE_PYTHON, build_graph, get_sqlite_checkpointer, make_config
from src.verifier import FUZZY_THRESHOLD, REPAIR_THRESHOLD, verify_quote

SOURCE = (
    "1. Cancellation\n"
    "You must send a written request by certified mail at least 60 days before renewal."
)
TRUE_QUOTE = "You must send a written request by certified mail at least 60 days before renewal."
BAD_QUOTE = "You must sent a writen requst by certifed mail atleast 60 day befor renewl."


def test_citation_repair_recovers_a_corrupted_quote(tmp_path, monkeypatch):
    # Guard: the input really is in the "rejected but repairable" window.
    score = fuzz.partial_ratio(BAD_QUOTE.lower(), SOURCE.lower().replace("\n", " "))
    assert REPAIR_THRESHOLD <= score < FUZZY_THRESHOLD, score
    assert not verify_quote(BAD_QUOTE, SOURCE).ok

    def corrupted_investigator(state):
        return {
            "findings": [{
                "id": "F1",
                "category": "Roach Motel",
                "severity": "High",
                "title": "Certified mail only",
                "explanation": "Hard to cancel.",
                "verbatim_quote": BAD_QUOTE,
                "confidence": 0.9,
            }]
        }

    # Must be patched before build_graph(), which captures the function.
    monkeypatch.setattr(graph_module, "deterministic_investigator", corrupted_investigator)

    graph = build_graph(None, get_sqlite_checkpointer(str(tmp_path / "ckpt.sqlite")))
    config = make_config("repair-test")
    updates = list(graph.stream(
        {"raw_input": SOURCE, "engine": ENGINE_PYTHON}, config, stream_mode="updates"
    ))
    nodes = [n for u in updates for n in u if n != "__interrupt__"]
    values = graph.get_state(config).values

    assert nodes == [
        "ingest_parser", "deterministic_investigator",
        "quote_verifier", "citation_repair", "quote_verifier", "risk_scorer",
    ]
    assert values["retry_count"] == 1
    assert values["rejection_log"][0]["quote"] == BAD_QUOTE
    assert values["rejected_findings"] == []
    assert values["dropped_findings"] == []

    [fixed] = values["repaired_findings"]
    assert fixed["rejected_quote"] == BAD_QUOTE
    assert fixed["repaired_quote"] == TRUE_QUOTE

    [verified] = values["verified_findings"]
    assert verified["repaired"] is True
    assert verified["verbatim_quote"] == TRUE_QUOTE

    print(f"\nscore    : {score:.1f}\nrejected : {BAD_QUOTE}\nrepaired : {fixed['repaired_quote']}")