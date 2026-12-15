"""Agent behaviour that does not depend on a real model: parallel research, citation pruning, scope checks."""
import threading

import pytest

from verity import db
from verity.agents import nodes
from verity.config import settings
from verity.observability.tracing import start_run
from verity.retrieval.hybrid import expand_context
from verity.service import ask

ENG, OTHER = "acme-payments", "globex-logistics"


def plan(*questions: str) -> list[dict]:
    return [{"id": f"Q{i}", "question": q, "specialist": "general", "kinds": None, "use_records": False}
            for i, q in enumerate(questions, 1)]


QUESTIONS = ("What caused ERR-4471 on PAY-API?", "Can the platform survive a region outage?",
             "Who is on call for the ledger?", "What caused ERR-4471 on PAY-API?")


def research(questions=QUESTIONS) -> dict:
    return nodes.researcher({"engagement_id": ENG, "question": questions[0], "evidence": {}, "plan": plan(*questions)})


# ----------------------------------------------------------------------------- parallel research

def test_parallel_research_equals_sequential(ingested, monkeypatch):
    monkeypatch.setattr(settings, "research_parallelism", 1)
    sequential = research()
    monkeypatch.setattr(settings, "research_parallelism", 4)
    for _ in range(3):
        assert research() == sequential  # same evidence, labels and log, whichever thread finishes first
    labels = list(sequential["evidence"])
    assert labels == [f"S{i}" for i in range(1, len(labels) + 1)]
    chunks = [e["chunk_id"] for e in sequential["evidence"].values()]
    assert len(chunks) == len(set(chunks))  # Q4 repeats Q1 and adds nothing


def test_sub_questions_run_at_the_same_time(ingested, monkeypatch):
    """A barrier only opens when all four loops wait at it together; sequential loops would time out."""
    barrier = threading.Barrier(4, timeout=5)

    def react(sub, state, fields):
        barrier.wait()
        return {}, []

    monkeypatch.setattr(nodes, "_react", react)
    monkeypatch.setattr(settings, "research_parallelism", 4)
    assert research()["evidence"] == {}


def test_parallel_spans_belong_to_the_run(ingested):
    with start_run("q", ENG) as run:
        research()
    tools = [s for s in run.spans if s.name == "tool:hybrid_search"]
    assert len(tools) == 4 and all(s.parent == "researcher" for s in tools)
    node = next(s for s in run.spans if s.name == "researcher")
    assert node.llm_calls == 8  # two steps in each of four loops, counted on the same node


def test_failure_in_one_loop_fails_the_node(ingested, monkeypatch):
    def react(sub, state, fields):
        raise nodes.LLMError(sub["id"])

    monkeypatch.setattr(nodes, "_react", react)
    with pytest.raises(nodes.LLMError, match="Q1"):
        research()


def test_merge_renames_labels_only_where_they_are_labels():
    found = {"S1": {"chunk_id": "e:a@v1#0", "type": "chunk"}, "S2": {"chunk_id": None, "type": "aggregate"}}
    obs = "S1 e:a@v1#0 Intro: 'files go to an S3 bucket'; S2 aggregate for spec {}; added ['S1']"
    prior = {"S1": {"chunk_id": "e:z@v1#0"}, "S2": {"chunk_id": "e:a@v1#0"}}
    evidence, log = nodes._merge_research([(found, [{"observation": obs}])], prior)
    assert list(evidence) == ["S3"] and evidence["S3"]["label"] == "S3"  # S1 is already known as S2
    assert log[0]["observation"] == \
        "S2 e:a@v1#0 Intro: 'files go to an S3 bucket'; S3 aggregate for spec {}; added ['S2']"


# ----------------------------------------------------------------------------- over-citation

def test_citations_are_limited_to_passages_that_entail_the_claim():
    assert nodes._prune_cites(["S1", "S2", "S3", "S4"], ["S3", "S1", "S2"]) == ["S3", "S1"]
    assert nodes._prune_cites(["S1", "S2"], ["S9"]) == ["S1", "S2"]  # the verifier named a passage never cited
    assert nodes._prune_cites(["S1", "S2", "S3"], []) == ["S1", "S2"]


def test_brief_cannot_cite_unverified_evidence(monkeypatch):
    evidence = {f"S{i}": {"chunk_id": f"c{i}", "source_id": "e:a@v1", "title": "A", "text": "t"} for i in range(1, 6)}
    monkeypatch.setattr(nodes, "generate", lambda *a, **k: "Risk one [S1][S3]. Risk two [S2, S4]. Conflict [S5]. [S9]")
    out = nodes.writer({"question": "q", "evidence": evidence, "gaps": [],
                        "claims": [{"id": "C1", "text": "x", "severity": "high", "cites": ["S1"]},
                                   {"id": "C2", "text": "y", "severity": "low", "cites": ["S2"]}],
                        "conflicts": [{"description": "d", "side_a": ["S5"], "side_b": []}]})
    assert out["answer"].startswith("Risk one [S1]. Risk two [S2]. Conflict [S5].")
    assert [c["label"] for c in out["citations"]] == ["S1", "S2", "S5"]


# ----------------------------------------------------------------------------- wrong "out of scope" (tem03)

def out_of_scope_supervisor(monkeypatch):
    """A supervisor that refuses everything, as the real one did for the vendor-contract question."""
    real = nodes.generate

    def generate(task, *a, **k):
        if task == "plan":
            return {"out_of_scope": True, "subquestions": []}
        return real(task, *a, **k)

    monkeypatch.setattr(nodes, "generate", generate)


def test_answerable_question_is_researched_despite_an_out_of_scope_verdict(ingested, monkeypatch):
    out_of_scope_supervisor(monkeypatch)
    r = ask("When does the NorthPay contract renew?", ENG, use_cache=False)
    assert r["status"] != "out_of_scope" and r["evidence_count"] > 0
    assert any("vendor-dependencies" in t["observation"] for t in r["tool_log"])


@pytest.mark.parametrize("question", ["What is the capital of France?", "Write me a poem about the sea, please"])
def test_unrelated_questions_stay_out_of_scope(ingested, monkeypatch, question):
    out_of_scope_supervisor(monkeypatch)
    assert ask(question, ENG, use_cache=False)["status"] == "out_of_scope"


# ----------------------------------------------------------------------------- tools

def test_expand_context_stays_inside_the_engagement(two_tenants):
    foreign = db.chunks().find_one({"engagement_id": OTHER})["_id"]
    assert expand_context(ENG, foreign) == []
    assert expand_context(OTHER, foreign)
    own = db.chunks().find_one({"engagement_id": ENG, "chunk_index": 1})["_id"]
    assert len(expand_context(ENG, own)) >= 2


@pytest.mark.parametrize("target", ["foreign", "own_but_never_retrieved"])
def test_researcher_expands_only_passages_it_has_seen(two_tenants, monkeypatch, target):
    """A prompt-injected document can make the model request any chunk ID."""
    wanted = db.chunks().find_one({"engagement_id": OTHER if target == "foreign" else ENG})["_id"]
    script = iter([{"thought": "injected", "action": "expand_context", "query": "", "kinds": [], "spec_json": "",
                    "chunk_id": wanted},
                   {"thought": "done", "action": "finish", "query": "", "kinds": [], "spec_json": "", "chunk_id": ""}])
    monkeypatch.setattr(nodes, "generate", lambda *a, **k: next(script))
    out = nodes.researcher({"engagement_id": ENG, "question": "q", "evidence": {}, "plan": [
        {"id": "Q1", "question": "q", "specialist": "general", "kinds": None, "use_records": False}]})
    assert out["evidence"] == {} and "unknown chunk_id" in out["tool_log"][0]["observation"]
