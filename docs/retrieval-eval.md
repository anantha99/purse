# Offline retrieval evaluation

This small regression eval compares Purse's built-in substring fallback against
its Mem0/pgvector retrieval path. Both call `purse.memory.service.search_memory`
against the same workspace and hydrate results from canonical Postgres rows.

## Reproduce

Follow the [local quickstart](../README.md#local-quickstart) through database
startup and dependency installation. With its `DATABASE_URL` still exported,
run from the repository root:

```bash
REQUIRE_DB=1 uv run pytest -q -s tests/memory/test_retrieval_eval_db.py
```

The test harness creates and drops a separate database; use only a local
Postgres with pgvector and a role that can create databases. If
`TEST_DATABASE_URL` is set, it takes precedence. The eval also runs in the
existing database CI job. No paid API key, embedding download, or LLM calls are
needed.

## Results

The [fixture](../tests/memory/test_retrieval_eval_db.py) contains 10 synthetic
memories and eight labeled queries, including an intent with two relevant
memories. For each query, Recall@3 is the fraction of labeled memories in the
top three. MRR@3 is the reciprocal rank of the first relevant memory in the top
three (zero on a miss), averaged across queries.

| Retrieval path | Recall@3 | MRR@3 |
|---|---:|---:|
| Canonical substring match (whole query) | 0.500 | 0.500 |
| Mem0 2.0.19 + pgvector, offline test embedder | 1.000 | 1.000 |

Mem0 uses the existing [deterministic bag-of-words embedder](../tests/memory/fake_embedder.py).
Only the embedding provider is replaced; the index, ranking, workspace
filtering, and canonical hydration are real. The test also checks that each
Mem0 query returns scored hits rather than silently using the fallback.

These results show that the indexed path can retrieve reordered shared
vocabulary on this fixture. They do **not** measure paraphrase handling,
production embedding quality, latency, or corpus-scale behavior. See the
[Mem0 ranking spike](spikes/mem0-ranking-spike.md) for the underlying adapter
and ranking investigation.
