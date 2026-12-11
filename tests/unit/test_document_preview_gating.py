from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sci_rag.server.app import create_app
from sci_rag.server.mcp_server import build_mcp_server
from sci_rag.server.service import RagService

_SENTINEL_TEXT = "CONFIDENTIAL_BODY_SENTINEL_9482"


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _FakeSession:
    def __init__(self, docs: dict[str, Any], chunks: dict[str, list[Any]]) -> None:
        self._docs = docs
        self._chunks = chunks
        self._last_doc_id: str | None = None
        self.chunk_queries = 0

    async def get(self, _model: Any, doc_id: str) -> Any:
        self._last_doc_id = doc_id
        return self._docs.get(doc_id)

    async def execute(self, _stmt: Any) -> _FakeResult:
        self.chunk_queries += 1
        return _FakeResult(self._chunks.get(self._last_doc_id or "", []))


def _make_doc(doc_id: str, license_class: str | None) -> Any:
    return SimpleNamespace(
        id=doc_id,
        title=f"Doc {doc_id}",
        source="campaign:test",
        source_ref=f"https://doi.org/10.1000/{doc_id}",
        license_class=license_class,
        authors=["Author A"],
        publication_year=2025,
        doi=f"10.1000/{doc_id}",
        formatted_citation=f"Author A (2025). Doc {doc_id}.",
        page_count=10,
        chunk_count=1,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _make_chunk(doc_id: str) -> Any:
    return SimpleNamespace(
        id=f"c-{doc_id}-0",
        document_id=doc_id,
        chunk_index=0,
        section_path="1. Introduction",
        is_table=False,
        content=f"Excerpt for {doc_id}: {_SENTINEL_TEXT}",
    )


def _build_service() -> tuple[RagService, _FakeSession]:
    docs = {
        "pub-1": _make_doc("pub-1", "public"),
        "open-1": _make_doc("open-1", "open_commercial"),
        "res-1": _make_doc("res-1", "restricted"),
        "unk-1": _make_doc("unk-1", "unknown"),
        "empty-1": _make_doc("empty-1", ""),
        "none-1": _make_doc("none-1", None),
        "cased-1": _make_doc("cased-1", "Public"),
        "padded-1": _make_doc("padded-1", "  Public "),
    }
    chunks = {k: [_make_chunk(k)] for k in docs}
    fake_session = _FakeSession(docs, chunks)

    @asynccontextmanager
    async def session_factory() -> Any:
        yield fake_session

    fake_retriever = SimpleNamespace(
        session_factory=session_factory,
        domain=SimpleNamespace(name="test", description="test"),
    )
    service = RagService(
        settings=SimpleNamespace(api_keys=None, cors_origins="*"),  # type: ignore[arg-type]
        retriever=fake_retriever,  # type: ignore[arg-type]
        answer_engine=SimpleNamespace(),  # type: ignore[arg-type]
    )
    return service, fake_session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("doc_id", "allowlist", "expected_restricted"),
    [
        ("pub-1", ["public", "open_commercial"], False),
        ("open-1", ["public", "open_commercial"], False),
        ("res-1", ["public", "open_commercial"], True),
        ("unk-1", ["public", "open_commercial"], True),
        ("empty-1", ["public"], True),
        ("none-1", ["public"], True),
        # Exact-match parity with ScopeFilter: case or whitespace differences fail closed.
        ("cased-1", ["public"], True),
        ("padded-1", ["public"], True),
        ("pub-1", ["Public"], True),
        # Empty or whitespace-only allowlists fail closed.
        ("pub-1", [], True),
        ("pub-1", ["  "], True),
        # Omitted allowlist preserves backward-compatible open default.
        ("res-1", None, False),
        ("none-1", None, False),
    ],
)
async def test_service_and_mcp_preview_gating_parity(
    doc_id: str,
    allowlist: list[str] | None,
    expected_restricted: bool,
) -> None:
    service, fake_session = _build_service()

    doc, chunks, restricted = await service.get_document_detail(doc_id, license_classes=allowlist)
    assert doc.id == doc_id
    assert restricted is expected_restricted
    if expected_restricted:
        assert chunks == []
        assert fake_session.chunk_queries == 0
    else:
        assert len(chunks) == 1
        assert fake_session.chunk_queries == 1

    # Backward-compatible 2-tuple wrapper stays in sync.
    _, compat_chunks = await service.get_document(doc_id, license_classes=allowlist)
    assert len(compat_chunks) == (0 if expected_restricted else 1)

    # MCP parity.
    _mcp, tools = build_mcp_server(service)
    mcp_payload = await tools["get_document"](doc_id, license_classes=allowlist)
    assert mcp_payload["previews_restricted"] is expected_restricted
    if expected_restricted:
        assert mcp_payload["chunks"] == []
        assert _SENTINEL_TEXT not in json.dumps(mcp_payload)
    else:
        assert len(mcp_payload["chunks"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("doc_id", "query_string", "expected_restricted"),
    [
        ("pub-1", "", False),
        ("res-1", "", False),
        ("pub-1", "?license_classes=public,open_commercial", False),
        ("open-1", "?license_classes=public&license_classes=open_commercial", False),
        ("res-1", "?license_classes=public,open_commercial", True),
        ("unk-1", "?license_classes=public,open_commercial", True),
        ("empty-1", "?license_classes=public", True),
        # Exact-match parity with ScopeFilter.
        ("pub-1", "?license_classes=Public", True),
        ("cased-1", "?license_classes=public", True),
        # Empty, comma-only, and whitespace-only query values fail closed.
        ("pub-1", "?license_classes=", True),
        ("pub-1", "?license_classes=,", True),
        ("pub-1", "?license_classes=%20", True),
    ],
)
async def test_rest_get_document_preview_gating_variants(
    doc_id: str,
    query_string: str,
    expected_restricted: bool,
) -> None:
    service, fake_session = _build_service()
    app = create_app(service=service)
    client = TestClient(app)

    response = client.get(f"/v1/documents/{doc_id}{query_string}")
    assert response.status_code == 200
    body = response.json()
    assert body["previews_restricted"] is expected_restricted
    if expected_restricted:
        assert body["chunks"] == []
        assert _SENTINEL_TEXT not in response.text
        assert fake_session.chunk_queries == 0
    else:
        assert len(body["chunks"]) == 1
        assert fake_session.chunk_queries == 1


@pytest.mark.asyncio
async def test_rest_get_document_404_with_license_classes() -> None:
    service, _ = _build_service()
    app = create_app(service=service)
    client = TestClient(app)

    response = client.get("/v1/documents/does-not-exist?license_classes=public")
    assert response.status_code == 404
    assert response.json()["code"] == "document_not_found"
