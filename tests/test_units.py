import re

import pytest

from eval.metrics import mrr, ndcg_at_k, recall_at_k, source_key
from verity.index.inverted import bm25_scan
from verity.ingest.chunker import chunk_records, chunk_text
from verity.retrieval.hybrid import rrf_fuse, tokenize
from verity.retrieval.structured import SpecError, build_pipeline
from verity.security import redact

DOC = """# Title

Intro paragraph.

## Data Tier

ledger-db runs a single primary.

### Failover

Automatic within 60 seconds.
"""


def test_chunker_keeps_section_paths_and_offsets():
    chunks = chunk_text(DOC, max_tokens=50)
    paths = [c.section_path for c in chunks]
    assert ["Title", "Data Tier", "Failover"] in paths
    fail = next(c for c in chunks if c.section_path[-1] == "Failover")
    assert DOC[fail.char_start:fail.char_end] == "Automatic within 60 seconds."
    assert fail.text.startswith("Title › Data Tier › Failover")


def test_chunker_respects_budget():
    text = "# H\n\n" + "\n\n".join(f"para {i} " + "word " * 40 for i in range(10))
    chunks = chunk_text(text, max_tokens=120)
    assert len(chunks) > 3


def test_records_keep_typed_fields():
    c = chunk_records([{"service": "PAY-API", "minutes_down": 47}], "Incidents")[0]
    assert c.fields["minutes_down"] == 47 and "PAY-API" in c.text


def test_rrf_rewards_agreement():
    s = rrf_fuse([(["a", "b", "c"], 1.0), (["b", "d"], 1.0)], k=60)
    assert max(s, key=s.get) == "b"


def test_bm25_exact_code():
    docs = ["database failover", "upstream timeout ERR-4471 on PAY-API"]
    assert [i for i, _ in bm25_scan("ERR-4471", docs, tokenize)] == [1]


def test_structured_spec_is_whitelisted():
    p = build_pipeline("e", {"match": {"severity": {"in": ["SEV1"]}}, "group_by": "service", "metric": "count"})
    assert p[0]["$match"]["fields.severity"] == {"$in": ["SEV1"]}
    for bad in ({"group_by": "service; drop"}, {"match": {"$where": "1"}}, {"group_by": "s", "metric": "eval:x"},
                {"match": {"a": {"$regex": "."}}}):
        with pytest.raises(SpecError):
            build_pipeline("e", bad)


def test_metrics():
    got = ["a", "x", "b"]
    assert recall_at_k(got, ["a", "b"], 2) == 0.5
    assert mrr(["x", "a"], ["a"]) == 0.5
    assert 0 < ndcg_at_k(got, ["a", "b"], 3) < 1
    assert source_key("arch-overview@v2#7") == "arch-overview"
    assert source_key("acme-payments:arch-overview@v2#7") == "arch-overview"


def test_redaction():
    out, f = redact("service key sk-live-abcdefghijklmnop1234 and password: hunter22")
    assert "hunter22" not in out and "sk-live" not in out


def test_grouped_citations_normalized_and_hallucinations_dropped():
    from verity.agents.nodes import normalize_citations
    assert normalize_citations("x [S7, S8; S9] y [S2]", {"S7", "S9", "S2"}) == "x [S7][S9] y [S2]"


def test_bare_list_means_any_of():
    p = build_pipeline("e", {"match": {"severity": ["SEV1", "SEV2"]}, "group_by": "service"})
    assert p[0]["$match"]["fields.severity"] == {"$in": ["SEV1", "SEV2"]}


def test_answer_metrics_and_bootstrap():
    from eval.metrics import bootstrap_ci, fact_recall, violates
    assert fact_recall("Black Friday 3,600 rps vs 2800 tested", ["3,600|3600", "2,800|2800"]) == 1.0
    assert fact_recall("only 3600", ["3,600|3600", "2,800|2800"]) == 0.5
    assert violates("The platform has NO MATERIAL RISKS.", ["no material risks"])
    lo, hi = bootstrap_ci([1.0] * 40 + [0.0] * 10)
    assert lo < 0.8 < hi and lo > 0.6 and hi <= 0.92


def test_source_spec_validated():
    with pytest.raises(SpecError):
        build_pipeline("e", {"source": "../etc", "group_by": "service"})
    p = build_pipeline("e", {"source": "deploys-2024", "group_by": "service"})
    assert p[0]["$match"]["source_id"] == {"$regex": "^e:" + re.escape("deploys-2024") + "@"}


def test_persistent_embedding_cache(tmp_path):
    from verity.embeddings import CachedEmbedder, HashEmbedder, SqliteVectorStore

    class Counting(HashEmbedder):
        calls = 0

        def embed(self, texts, kind="document", engagement_id=None):
            Counting.calls += len(texts)
            return super().embed(texts, kind)

    path = str(tmp_path / "e.sqlite")
    a = CachedEmbedder(Counting(64), SqliteVectorStore(path))
    v1 = a.embed(["alpha", "beta"])
    b = CachedEmbedder(Counting(64), SqliteVectorStore(path))  # new process / instance, same file
    v2 = b.embed(["beta", "alpha", "gamma"])
    assert Counting.calls == 3 and v2[1] == v1[0] and b.hits == 2
