"""Batch metadata tests for ``get_papers_metadata`` in ``tools/paper.py``.

Covers singleton fan-outs, per-entry error enrichment, resolution disagreement,
arXiv id_list batching, throttle backpressure under cold 20-ID batches, and
search-to-metadata cache chaining.
"""

import asyncio
import json
from typing import ClassVar
from urllib.parse import parse_qs

import httpx
import pytest

from academic_tools_mcp import openaccess, routing, server
from academic_tools_mcp.download import streaming
from academic_tools_mcp.net import clients
from academic_tools_mcp.providers import arxiv, biorxiv, openalex
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import make_biorxiv_paper, make_openalex_work, stub_async


class TestBatchUncoveredBranches:
    @pytest.mark.asyncio
    async def test_a_biorxiv_doi_routes_through_the_singleton_fan_out(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(title="Preprint", server="bioRxiv"),
        )

        async def fake_batch(dois, **kwargs):
            raise AssertionError("a bioRxiv DOI must not reach the OpenAlex batch")

        monkeypatch.setattr(openalex, "get_works_batch", fake_batch)

        result = await server.get_papers_metadata(identifiers=["10.1101/2024.01.01.123"])
        entry = result["papers"][0]
        assert entry["_source"] == "biorxiv"
        assert entry["_input"] == "10.1101/2024.01.01.123"
        assert entry["title"] == "Preprint"

    @pytest.mark.asyncio
    async def test_a_batch_entry_that_errored_is_enriched_not_dropped(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            {
                "10.1234/ok": make_openalex_work(title="Fine"),
                "10.1234/bad": {"error": "No work found for DOI: 10.1234/bad", "not_found": True},
            },
        )

        result = await server.get_papers_metadata(identifiers=["10.1234/ok", "10.1234/bad"])
        ok, bad = result["papers"]
        assert ok["_source"] == "openalex"
        assert bad["_input"] == "10.1234/bad"
        assert bad["not_found"] is True
        assert bad["suggestion"] == paper._METADATA_HINT_BY_SOURCE["openalex"]

    @pytest.mark.asyncio
    async def test_the_enrichment_does_not_mutate_the_shared_batch_entry(self, monkeypatch):
        """Batch entries are not deep-copied the way `cache.cached_lookup`'s
        are, and two spellings of one DOI share a single entry across two
        slots. Enriching in place would write a suggestion into it."""
        shared = {"error": "No work found for DOI: 10.1234/x", "not_found": True}

        async def fake_batch(dois, **kwargs):
            return {"10.1234/x": shared}

        monkeypatch.setattr(openalex, "get_works_batch", fake_batch)

        await server.get_papers_metadata(identifiers=["10.1234/X", "doi:10.1234/x"])
        assert "suggestion" not in shared


class TestBatchResolutionDisagreement:
    """`get_papers_metadata` resolves each identifier twice — once to route it
    into the singleton fan-out, and again inside `_fetch_source`. The guard in
    `_singleton_one` is what stops a disagreement between the two from
    indexing `_METADATA_HINT_BY_SOURCE` with `None` and raising a KeyError out
    of the whole batch instead of answering the other papers.
    """

    @pytest.mark.asyncio
    async def test_singleton_is_resolved_only_once(self, monkeypatch):
        """Each singleton identifier is routed once via ``resolve_metadata`` and
        fetched directly, so a second resolution cannot disagree."""
        real = routing.resolve_metadata
        calls: list[str] = []

        def counting(identifier):
            calls.append(identifier)
            return real(identifier)

        monkeypatch.setattr(routing, "resolve_metadata", counting)
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            {"doi": "10.1101/2024.01.01.123", "title": "Preprint"},
        )

        result = await server.get_papers_metadata(identifiers=["10.1101/2024.01.01.123"])
        entry = result["papers"][0]
        assert entry["_input"] == "10.1101/2024.01.01.123"
        assert entry["_source"] == "biorxiv"
        assert calls == ["10.1101/2024.01.01.123"]


class TestArxivBatchThroughTheTool:
    @pytest.mark.asyncio
    async def test_twenty_cold_arxiv_ids_are_one_request_and_no_backpressure(self, monkeypatch):
        """Regression: each id was its own request. At arXiv's real pacing the fan-out
        queued past the throttle's burst cap and came back as backpressure errors."""
        ids = [f"2301.{n:05d}" for n in range(20)]
        entries = "".join(
            f"<entry><id>http://arxiv.org/abs/{i}v1</id><title>T {i}</title></entry>" for i in ids
        )
        feed = (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
            f"<opensearch:totalResults>20</opensearch:totalResults>{entries}</feed>"
        )
        requests: list[dict] = []

        class StubResponse:
            status_code = 200
            text = feed
            headers: ClassVar[dict[str, str]] = {}

            def raise_for_status(self):
                pass

        class StubClient:
            async def get(self, url, **kwargs):
                requests.append(kwargs.get("params") or {})
                return StubResponse()

        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: StubClient())
        monkeypatch.setattr(arxiv._throttle, "min_gap_seconds", 0.0)

        result = await server.get_papers_metadata(identifiers=ids)

        assert len(requests) == 1
        papers_out = result["papers"]
        assert [p["_input"] for p in papers_out] == ids
        assert all(p["_source"] == "arxiv" and "error" not in p for p in papers_out)
        assert papers_out[3]["title"] == f"T {ids[3]}"


class TestBatchBackpressureAndSearchChaining:
    """Large non-DOI and singleton fan-outs in ``get_papers_metadata`` must stay
    within provider throttle concurrency/burst caps, and chaining
    ``search_openalex`` -> ``get_paper_metadata(hit["openalex_id"])`` must hit
    the cross-warmed cache with zero additional HTTP requests."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filter_prefix", "identifiers", "build_result"),
        [
            pytest.param(
                "pmid:",
                [f"pmid:{20000000 + i}" for i in range(20)],
                lambda pmid: {
                    "id": f"https://openalex.org/W{pmid}",
                    "doi": f"https://doi.org/10.1234/p{pmid}",
                    "title": f"Paper {pmid}",
                    "ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"},
                },
                id="pmids",
            ),
            pytest.param(
                "openalex:",
                [f"W{4300000000 + i}" for i in range(20)],
                lambda wid: {
                    "id": f"https://openalex.org/{wid.upper()}",
                    "doi": f"https://doi.org/10.1234/{wid.lower()}",
                    "title": f"Work {wid.upper()}",
                },
                id="work_ids",
            ),
        ],
    )
    async def test_twenty_cold_openalex_ids_complete_without_backpressure(
        self, monkeypatch, filter_prefix, identifiers, build_result
    ):
        monkeypatch.setattr(openalex._throttle, "min_gap_seconds", 0.0)
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0)
            requests.append(request.url.path)
            raw_filter = parse_qs(request.url.query.decode())["filter"][0]
            asked = raw_filter.removeprefix(filter_prefix).split("|")
            payload = {
                "meta": {"count": len(asked)},
                "results": [build_result(item) for item in asked],
            }
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps(payload).encode(),
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)

        result = await server.get_papers_metadata(identifiers=identifiers)

        assert result["count"] == 20
        assert all("error" not in p and p["_source"] == "openalex" for p in result["papers"])
        assert [p["_input"] for p in result["papers"]] == identifiers
        # All 20 IDs resolve and warm `works` in 1 single batch filter request!
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_twenty_cold_biorxiv_dois_complete_without_backpressure(self, monkeypatch):
        monkeypatch.setattr(biorxiv._throttle, "min_gap_seconds", 0.0)
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0)
            requests.append(request.url.path)
            # /details/biorxiv/10.1101/.../na/json
            parts = request.url.path.split("/")
            doi = f"{parts[3]}/{parts[4]}"
            payload = {
                "messages": [{"status": "ok"}],
                "collection": [
                    {
                        "doi": doi,
                        "title": f"Preprint {doi}",
                        "date": "2024-01-01",
                        "version": "1",
                        "server": "biorxiv",
                    }
                ],
            }
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps(payload).encode(),
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)

        dois = [f"10.1101/2024.01.01.{100000 + i}" for i in range(20)]
        result = await server.get_papers_metadata(identifiers=dois)

        assert result["count"] == 20
        assert all("error" not in p and p["_source"] == "biorxiv" for p in result["papers"])
        assert [p["_input"] for p in result["papers"]] == dois
        assert len(requests) == 20

    @pytest.mark.asyncio
    async def test_search_openalex_chained_to_get_paper_metadata_by_openalex_id_is_one_request(
        self, monkeypatch
    ):
        monkeypatch.setattr(openalex._throttle, "min_gap_seconds", 0.0)
        monkeypatch.setattr(openalex._search_gap, "min_gap_seconds", 0.0)
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            payload = {
                "meta": {"count": 1},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": "https://doi.org/10.1234/chained",
                        "title": "Chained Paper",
                        "publication_year": 2024,
                        "cited_by_count": 12,
                    }
                ],
            }
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps(payload).encode(),
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)

        search_out = await server.search_openalex("chained paper")
        hit = search_out["results"][0]
        meta = await server.get_paper_metadata(hit["openalex_id"])

        assert meta["_source"] == "openalex"
        assert meta["_canonical_id"] == "10.1234/chained"
        assert meta["title"] == "Chained Paper"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_search_openalex_doi_less_hit_chains_into_get_paper_metadata_in_one_request(
        self, monkeypatch
    ):
        monkeypatch.setattr(openalex._throttle, "min_gap_seconds", 0.0)
        monkeypatch.setattr(openalex._search_gap, "min_gap_seconds", 0.0)
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            payload = {
                "meta": {"count": 1},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": None,
                        "title": "DOI-less Conference Paper",
                        "publication_year": 2024,
                        "cited_by_count": 5,
                    }
                ],
            }
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps(payload).encode(),
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)

        search_out = await server.search_openalex("doi-less paper")
        hit = search_out["results"][0]
        assert hit["doi"] is None
        meta = await server.get_paper_metadata(hit["openalex_id"])

        assert meta["_source"] == "openalex"
        assert meta["_canonical_id"] == "w4312223440"
        assert meta["doi"] is None
        assert meta["title"] == "DOI-less Conference Paper"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_download_pdf_allow_oa_url_supports_doi_less_openalex_work(
        self, monkeypatch, tmp_path
    ):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
        )
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                id="https://openalex.org/W4312223440",
                doi=None,
                title="OA DOI-less Work",
                best_oa_location={"pdf_url": "https://example.org/paper.pdf"},
            ),
        )

        async def fake_stream(client, url, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            payload = b"%PDF-1.4 fake oa pdf bytes"
            dest.write_bytes(payload)
            return {"path": str(dest), "size_bytes": len(payload), "cached": False}

        monkeypatch.setattr(streaming, "stream_to_file", fake_stream)
        monkeypatch.setattr(openaccess, "_get_client", object)

        result = await server.download_pdf("W4312223440", allow_oa_url=True)

        assert result["size_bytes"] == 26
        assert result["cached"] is False
        target = routing.resolve_target("W4312223440")
        assert target["namespace"] == "manual"
        assert target["canonical"] == "w4312223440"
        assert target["pdf_path"].exists()


def _batch_of(get_paper):
    """An ``arxiv.get_papers_batch`` stub answering each id as the singleton stub would."""

    async def batch(arxiv_ids, *, force_refresh=False):
        return {server.arxiv.canonical_arxiv_id(i): await get_paper(i) for i in arxiv_ids}

    return batch


class TestGetPapersMetadataTool:
    @pytest.mark.asyncio
    async def test_mixed_sources_dispatched_correctly(self, monkeypatch):
        """A mix of arxiv ID + DOI dispatches each to the right backend
        and returns one entry per input in order."""

        async def fake_arxiv(ident, *, force_refresh=False):
            return {
                "id": f"http://arxiv.org/abs/{ident}",
                "title": "ArXiv Paper",
                "authors": [{"name": "A"}],
                "links": [{"title": "pdf", "href": f"http://arxiv.org/pdf/{ident}"}],
                "published": "2023-01-01T00:00:00Z",
            }

        async def fake_batch(dois, *, force_refresh=False):
            return {
                openalex.canonical_doi(d): {
                    "doi": f"https://doi.org/{openalex.canonical_doi(d)}",
                    "title": f"OA {d}",
                    "primary_location": {"source": {"display_name": "Journal"}},
                    "open_access": {"is_oa": True, "oa_status": "gold"},
                }
                for d in dois
            }

        monkeypatch.setattr(server.arxiv, "get_papers_batch", _batch_of(fake_arxiv))
        monkeypatch.setattr(server.openalex, "get_works_batch", fake_batch)

        result = await server.get_papers_metadata(
            identifiers=["2301.00001", "10.1234/foo", "10.5678/bar"]
        )

        assert result["count"] == 3
        papers_out = result["papers"]
        assert len(papers_out) == 3
        assert papers_out[0]["_input"] == "2301.00001"
        assert papers_out[0]["_source"] == "arxiv"
        assert papers_out[1]["_input"] == "10.1234/foo"
        assert papers_out[1]["_source"] == "openalex"
        assert papers_out[2]["_input"] == "10.5678/bar"
        assert papers_out[2]["_source"] == "openalex"
