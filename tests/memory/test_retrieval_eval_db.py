"""Offline retrieval evaluation against the real Postgres and Mem0 search paths."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from statistics import mean
from uuid import UUID

import pytest
from sqlalchemy.orm import Session

from purse.memory import service
from purse.memory.engine import NullEngine
from purse.memory.mem0_engine import EmbeddingConfig, Mem0Engine
from tests.conftest import StubContext
from tests.memory.fake_embedder import (
    FAKE_PROVIDER,
    register_fake_embedder,
    unregister_fake_embedder,
)

CORPUS = {
    "migrations": "Run Postgres schema migrations on Friday after the release window.",
    "backups": "Verify the Postgres backup restore every Monday.",
    "language": "The frontend uses TypeScript and React.",
    "styles": "The frontend uses Tailwind for styling.",
    "auth": "Agent connections use OAuth with PKCE.",
    "tokens": "Rotate personal access tokens quarterly.",
    "skills": "Skill playbooks are versioned Markdown.",
    "provenance": "Memory updates preserve the previous record and its provenance.",
    "security": "Send private security reports to the maintainers.",
    "oncall": "Primary on-call handoff is Tuesday morning.",
}

QUERIES = (
    ("schema migrations", {"migrations"}),
    ("Monday Postgres restore", {"backups"}),
    ("frontend TypeScript", {"language"}),
    ("frontend uses", {"language", "styles"}),
    ("PKCE agent OAuth", {"auth"}),
    ("personal access tokens", {"tokens"}),
    ("versioned Markdown", {"skills"}),
    ("previous memory provenance", {"provenance"}),
)

K = 3


def score(ranked: Sequence[UUID], relevant: set[UUID]) -> tuple[float, float]:
    top_k = ranked[:K]
    recall = len(relevant.intersection(top_k)) / len(relevant)
    rr = next((1 / rank for rank, item in enumerate(top_k, start=1) if item in relevant), 0.0)
    return recall, rr


@pytest.mark.db
def test_retrieval_eval(
    session: Session,
    ctx: StubContext,
    test_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEM0_TELEMETRY", "false")
    register_fake_embedder()
    try:
        index = Mem0Engine(
            embedding=EmbeddingConfig(api_key="offline-fixture", provider=FAKE_PROVIDER, dims=1536),
            database_url=test_database_url,
            history_db_path=str(tmp_path / "mem0-history.db"),
        )
        ids = {
            label: service.add_memory(
                session, ctx, index, content=content, kind="fact", initiated_by="user"
            ).id
            for label, content in CORPUS.items()
        }

        print(f"Retrieval eval: {len(ids)} memories, {len(QUERIES)} queries")
        print(f"{'Path':<24} Recall@{K}  MRR@{K}")
        for name, engine in (("Substring fallback", NullEngine()), ("Mem0 + pgvector", index)):
            scores = []
            for query, labels in QUERIES:
                hits = service.search_memory(session, ctx, engine, query=query, limit=K)
                if engine is index:
                    assert hits and all(hit.score is not None for hit in hits), query
                scores.append(score([hit.id for hit in hits], {ids[label] for label in labels}))
            recall = mean(row[0] for row in scores)
            mrr = mean(row[1] for row in scores)
            print(f"{name:<24} {recall:>8.3f}  {mrr:>5.3f}")
            if engine is index:
                assert recall >= 0.875
                assert mrr >= 0.875
    finally:
        unregister_fake_embedder()
