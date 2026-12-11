"""Unit tests for source-level citation metadata helpers (excerpt, doi, source_ref)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from sci_rag.answer.generator import AnswerEngine, _citation_excerpt, _public_source_ref
from sci_rag.config import Settings
from sci_rag.domain import load_domain
from sci_rag.retrieve.types import RetrievalResult, RetrievedItem


def test_citation_excerpt_gates_by_license_class() -> None:
    text = "  Sample A exhibits   28% yield  under standard conditions.  "
    assert (
        _citation_excerpt(text, "public")
        == "Sample A exhibits 28% yield under standard conditions."
    )
    assert _citation_excerpt(text, "open_commercial") is not None
    assert _citation_excerpt(text, "open_noncommercial") is not None
    for blocked in ("restricted", "unknown", "aggregate", "", None):
        assert _citation_excerpt(text, blocked) is None


def test_citation_excerpt_truncates_long_passages() -> None:
    long_text = "word " * 100
    excerpt = _citation_excerpt(long_text, "public")
    assert excerpt is not None
    assert len(excerpt) <= 363
    assert excerpt.endswith("...")


def test_public_source_ref_suppresses_local_filesystem_paths() -> None:
    assert _public_source_ref("https://doi.org/10.1000/test") == "https://doi.org/10.1000/test"
    assert _public_source_ref("http://example.org/report.pdf") == "http://example.org/report.pdf"
    assert _public_source_ref("/var/data/raw/private.pdf") is None
    assert _public_source_ref("data/raw/local.pdf") is None
    assert _public_source_ref(None) is None


class _StubRetriever:
    def __init__(self, items: list[RetrievedItem]) -> None:
        self.items = items
        self.domain = load_domain(Settings().domain_dir)

    async def retrieve(self, query: str, **kwargs: Any) -> RetrievalResult:
        return RetrievalResult(items=self.items, traces=[], profile="deep")


class _StubLLM:
    def describe(self) -> str:
        return "stub-model"

    async def stream(self, prompt: str, *, max_tokens: int = 2048) -> AsyncIterator[str]:
        yield "Supported by [1] and [2]."


@pytest.mark.asyncio
async def test_answer_engine_emits_gated_excerpt_doi_and_url_only_source_ref() -> None:
    items = [
        RetrievedItem(
            kind="chunk",
            id="c1",
            score=0.9,
            layers=["dense"],
            title="Open Study",
            content="Public experimental measurement of 42%.",
            document_id="d1",
            citation="Author A (2025).",
            license_class="public",
            doi="10.1000/open",
            source_ref="https://doi.org/10.1000/open",
        ),
        RetrievedItem(
            kind="chunk",
            id="c2",
            score=0.8,
            layers=["dense"],
            title="Paywalled Study",
            content="Restricted passage that must not appear in excerpt.",
            document_id="d2",
            citation="Author B (2024).",
            license_class="restricted",
            doi="10.1000/closed",
            source_ref="/srv/corpus/raw/paywalled.pdf",
        ),
    ]
    engine = AnswerEngine(
        settings=Settings(),
        retriever=_StubRetriever(items),  # type: ignore[arg-type]
        llm=_StubLLM(),  # type: ignore[arg-type]
    )
    events = [e async for e in engine.answer_stream("test question", include_compression=False)]
    cit_event = next(e for e in events if e.type == "citations")
    citations = cit_event.data["citations"]
    assert len(citations) == 2

    assert citations[0]["doi"] == "10.1000/open"
    assert citations[0]["source_ref"] == "https://doi.org/10.1000/open"
    assert citations[0]["excerpt"] == "Public experimental measurement of 42%."

    assert citations[1]["doi"] == "10.1000/closed"
    assert citations[1]["source_ref"] is None
    assert citations[1]["excerpt"] is None
