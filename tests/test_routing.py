"""Tests for pure identifier routing and cache-path resolution."""

import pytest

from academic_tools_mcp import routing
from academic_tools_mcp.store import stems

# ---------------------------------------------------------------------------
# PDF filename
# ---------------------------------------------------------------------------


class TestPdfFilename:
    def test_doi_slashes_replaced(self):
        assert (
            stems.pdf_path(routing.NAMESPACE, "10.1038/s41586-024-00001-1").name
            == "10.1038_s41586-024-00001-1.pdf"
        )

    def test_colons_replaced(self):
        assert stems.pdf_path(routing.NAMESPACE, "some:label").name == "some%3Alabel.pdf"

    def test_space_and_underscore_do_not_collide(self):
        # Regression: both used to become "a_b.pdf", so importing "a b" after
        # "a_b" silently replaced the other paper's cached PDF.
        assert (
            stems.pdf_path(routing.NAMESPACE, "a b").name
            != stems.pdf_path(routing.NAMESPACE, "a_b").name
        )

    def test_freeform(self):
        assert stems.pdf_path(routing.NAMESPACE, "my-paper").name == "my-paper.pdf"

    def test_strips_shell_metacharacters(self):
        # The filename is fed to the converter subprocess, so an exotic
        # identifier must not carry shell metacharacters into the name.
        name = stems.pdf_path(routing.NAMESPACE, 'x"$(touch pwned)`id`;rm /|y').name
        assert name.endswith(".pdf")
        for bad in ('"', "$", "(", ")", "`", ";", "|", " ", "/"):
            assert bad not in name


# ---------------------------------------------------------------------------
# Provider routing
# ---------------------------------------------------------------------------


class TestResolveTarget:
    @pytest.mark.parametrize(
        ("identifier", "expected_namespace", "expected_canonical"),
        [
            ("2301.00001", "arxiv", "2301.00001"),
            ("2301.00001v2", "arxiv", "2301.00001v2"),
            ("hep-th/9901001", "arxiv", "hep-th/9901001"),
            ("https://arxiv.org/abs/2301.00001v2", "arxiv", "2301.00001v2"),
            ("10.1101/2024.01.01.573838", "biorxiv", "10.1101/2024.01.01.573838"),
            ("https://doi.org/10.1101/2024.01.01.573838", "biorxiv", "10.1101/2024.01.01.573838"),
            ("10.18653/v1/2023.acl-long.1", "acl_anthology", "2023.acl-long.1"),
            ("https://doi.org/10.18653/v1/2023.acl-long.1", "acl_anthology", "2023.acl-long.1"),
            ("10.1038/s41586-024-00001-1", "manual", "10.1038/s41586-024-00001-1"),
            ("my-paper-2024", "manual", "my-paper-2024"),
        ],
    )
    def test_routes_identifier_to_namespace_and_canonical(
        self, identifier, expected_namespace, expected_canonical
    ):
        target = routing.resolve_target(identifier)
        assert target["namespace"] == expected_namespace
        assert target["canonical"] == expected_canonical

    def test_arxiv_versions_get_distinct_targets(self):
        v1 = routing.resolve_target("2301.00001v1")
        v2 = routing.resolve_target("2301.00001v2")
        assert v1["canonical"] != v2["canonical"]
        assert v1["pdf_path"] != v2["pdf_path"]


class TestResolveMetadata:
    @pytest.mark.parametrize(
        ("identifier", "expected_source", "expected_canonical"),
        [
            ("2301.00001", "arxiv", "2301.00001"),
            ("2301.00001v2", "arxiv", "2301.00001v2"),
            ("hep-th/9901001", "arxiv", "hep-th/9901001"),
            ("https://arxiv.org/abs/2301.00001", "arxiv", "2301.00001"),
            ("10.1101/2024.01.01.573838", "biorxiv", "10.1101/2024.01.01.573838"),
            ("https://doi.org/10.1101/2024.01.01.573838", "biorxiv", "10.1101/2024.01.01.573838"),
            ("10.18653/v1/2023.acl-long.1", "acl_anthology", "2023.acl-long.1"),
            ("W04-1013", "acl_anthology", "W04-1013"),
            ("https://aclanthology.org/P16-1160/", "acl_anthology", "P16-1160"),
            ("10.18653/v1/W17-47", "openalex", "10.18653/v1/w17-47"),
            ("10.1038/s41586-024-00001-1", "openalex", "10.1038/s41586-024-00001-1"),
            (
                "https://doi.org/10.1038/s41586-024-00001-1",
                "openalex",
                "10.1038/s41586-024-00001-1",
            ),
            ("doi:10.1038/s41586-024-00001-1", "openalex", "10.1038/s41586-024-00001-1"),
            ("W4312223440", "openalex", "w4312223440"),
            ("https://openalex.org/W4312223440", "openalex", "w4312223440"),
            ("my-paper-2024", None, None),
            ("", None, None),
        ],
    )
    def test_resolve_metadata_and_source(self, identifier, expected_source, expected_canonical):
        assert routing.resolve_metadata(identifier) == (expected_source, expected_canonical)
        assert routing.resolve_metadata_source(identifier) == expected_source
