"""Tests for ``server.py`` itself.

Nearly everything reachable as ``server.<tool>`` is defined in
``tools/`` and tested there. What is left is the debug-tool gate,
tool-group configuration, and FastMCP protocol round-trip checks.
"""

import json
import os
import subprocess
import sys

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from academic_tools_mcp import server
from academic_tools_mcp.providers import arxiv
from tests.conftest import _EMPTY_ENV_FILE
from tests.helpers.provider_fakes import make_arxiv_paper, stub_async

# ---------------------------------------------------------------------------
# Debug tools are NOT registered in the default configuration
# ---------------------------------------------------------------------------


class TestDebugToolsGating:
    """get_server_stats exists in the codebase but must only register
    when ENABLE_DEBUG_TOOLS is truthy in the env. The default-off
    posture matters because the snapshot exposes operational data
    (counter values, in-flight queues) that agents shouldn't branch on.
    """

    def test_debug_tool_not_registered_by_default(self):
        # The env var was unset on import, so the @mcp.tool block was
        # skipped and the function should not exist at module scope.
        assert not hasattr(server, "get_server_stats"), (
            "get_server_stats must NOT be registered when "
            "ENABLE_DEBUG_TOOLS is unset — agents would see it"
        )
        assert server._DEBUG_TOOLS_ENABLED is False


class TestToolMetadataAndInstructions:
    @pytest.mark.asyncio
    async def test_every_tool_declares_complete_annotations(self) -> None:
        tools = await server.mcp.list_tools()
        assert len(tools) >= 34

        write_tools = {"download_pdf", "convert_paper", "import_paper"}
        local_tools = {
            "get_paper_sections",
            "get_paper_section",
            "get_paper_markdown",
            "get_paper_links",
            "get_paper_page_text",
            "render_paper_page",
            "find_in_paper",
            "search_cached_papers",
            "import_paper",
            "list_cached_papers",
            "get_server_stats",
        }

        for tool in tools:
            ann = tool.annotations
            assert ann is not None, f"{tool.name} is missing ToolAnnotations"
            assert ann.destructiveHint is False, f"{tool.name} should not be destructive"
            assert ann.idempotentHint is True, f"{tool.name} should be idempotent"
            expected_read_only = tool.name not in write_tools
            assert ann.readOnlyHint is expected_read_only, (
                f"{tool.name}: expected readOnlyHint={expected_read_only}, got {ann.readOnlyHint}"
            )
            expected_open_world = tool.name not in local_tools
            assert ann.openWorldHint is expected_open_world, (
                f"{tool.name}: expected openWorldHint={expected_open_world}, got {ann.openWorldHint}"
            )

    def test_instructions_do_not_claim_citations_takes_source_auto(self) -> None:
        instructions = server.mcp.instructions or ""
        assert "get_paper_references and get_paper_citations default to source='auto'" not in (
            instructions
        )
        assert "get_paper_citations defaults to source='opencitations'" in instructions

    @pytest.mark.asyncio
    async def test_get_paper_versions_schema_uses_preprint_identifier(self) -> None:
        tools = {t.name: t for t in await server.mcp.list_tools()}
        desc = tools["get_paper_versions"].parameters["properties"]["identifier"]["description"]
        assert "Preprint identifier" in desc
        assert "refused locally" in desc


class TestDisabledToolGroups:
    @pytest.mark.asyncio
    async def test_tool_groups_cover_every_registered_tool(self) -> None:
        registered = {t.name for t in await server.mcp.list_tools()}
        grouped = {name for names in server.TOOL_GROUPS.values() for name in names}
        assert registered == grouped

    def test_resolve_disabled_tools_parses_groups_case_insensitively(self) -> None:
        disabled = server.resolve_disabled_tools(" Wikipedia , paperswithcode , unknown_group ")
        assert disabled == {
            *server.TOOL_GROUPS["wikipedia"],
            *server.TOOL_GROUPS["paperswithcode"],
        }
        assert server.resolve_disabled_tools(None) == set()
        assert server.resolve_disabled_tools("") == set()


class TestMcpProtocolRoundTrip:
    """End-to-end JSON-RPC checks through FastMCP's in-memory ``Client(mcp)``."""

    @pytest.mark.asyncio
    async def test_call_tool_returns_structured_json_over_mcp_protocol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(id="http://arxiv.org/abs/2301.00001v1", title="Protocol Check"),
        )

        async with Client(server.mcp) as client:
            result = await client.call_tool("get_paper_metadata", {"identifier": "2301.00001"})

        assert not result.is_error
        payload = (
            result.data if isinstance(result.data, dict) else json.loads(result.content[0].text)
        )
        assert payload["_source"] == "arxiv"
        assert payload["_canonical_id"] == "2301.00001"
        assert payload["title"] == "Protocol Check"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "arguments"),
        [
            ("get_paper_authors", {"identifier": "2301.00001", "page": 0}),
            ("search_arxiv", {"query": "transformers", "max_results": 999}),
        ],
    )
    async def test_pydantic_bounds_reject_invalid_arguments_over_protocol(
        self, tool_name: str, arguments: dict
    ) -> None:
        async with Client(server.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool(tool_name, arguments)

    @pytest.mark.asyncio
    async def test_disabled_tool_groups_hides_tools_from_mcp_client(self) -> None:
        disabled = server.resolve_disabled_tools("wikipedia")
        server.mcp.disable(names=disabled, components={"tool"})
        try:
            async with Client(server.mcp) as client:
                listed = {t.name for t in await client.list_tools()}
            assert disabled.isdisjoint(listed)
            assert "get_paper_metadata" in listed
        finally:
            server.mcp.enable(names=disabled, components={"tool"})

        async with Client(server.mcp) as client:
            restored = {t.name for t in await client.list_tools()}
        assert disabled <= restored

    @pytest.mark.asyncio
    async def test_read_cached_resource_over_mcp_protocol(self) -> None:
        async with Client(server.mcp) as client:
            contents = await client.read_resource("papers://cached")

        assert len(contents) == 1
        data = json.loads(contents[0].text)
        assert data["total_papers"] == 0
        assert data["papers"] == []

    def test_stdio_transport_stays_valid_json_on_mupdf_font_error(self, tmp_path) -> None:
        pytest.importorskip("pymupdf")
        broken_font_pdf = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >> endobj\n"
            b"4 0 obj << /Type /Font /Subtype /TrueType /BaseFont /BrokenFont /FontDescriptor 5 0 R >> endobj\n"
            b"5 0 obj << /Type /FontDescriptor /FontName /BrokenFont /Flags 32 /FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile2 7 0 R >> endobj\n"
            b"6 0 obj << /Length 48 >> stream\nBT /F1 12 Tf 72 720 Td (Hello broken font) Tj ET\nendstream endobj\n"
            b"7 0 obj << /Length 16 >> stream\nNOT_A_VALID_FONT\nendstream endobj\n"
            b"trailer << /Root 1 0 R >>\n%%EOF\n"
        )
        pdf_path = tmp_path / "arxiv" / "pdfs" / "2408.15646.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(broken_font_pdf)

        child_env = {
            k: v for k, v in os.environ.items() if k not in {"PYMUPDF_MESSAGE", "PYMUPDF_LOG"}
        }
        child_env.update(
            {
                "ACADEMIC_TOOLS_ENV_FILE": _EMPTY_ENV_FILE,
                "CACHE_DIR": str(tmp_path),
                "FASTMCP_SHOW_SERVER_BANNER": "false",
            }
        )

        proc = subprocess.Popen(
            [sys.executable, "-m", "academic_tools_mcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:

            def _send(msg: dict) -> None:
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()

            _send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.1"},
                    },
                }
            )
            init_line = proc.stdout.readline()
            assert json.loads(init_line)["id"] == 1

            _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            for req_id in (2, 3):
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {
                            "name": "get_paper_page_text",
                            "arguments": {
                                "identifier": "2408.15646",
                                "start_page": 1,
                                "end_page": 1,
                            },
                        },
                    }
                )

            responses: dict[int, dict] = {}
            while len(responses) < 2:
                raw_line = proc.stdout.readline()
                assert raw_line, (
                    f"server exited early; stderr={proc.stderr.read() if proc.stderr else ''}"
                )
                assert "MuPDF error" not in raw_line, raw_line
                msg = json.loads(raw_line)
                if msg.get("id") in {2, 3}:
                    responses[msg["id"]] = msg

            for req_id in (2, 3):
                text = responses[req_id]["result"]["content"][0]["text"]
                assert "Hello broken font" in text
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=10)
