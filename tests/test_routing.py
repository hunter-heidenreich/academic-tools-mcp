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
    def test_arxiv_new_style(self):
        target = routing.resolve_target("2301.00001")
        assert target["namespace"] == "arxiv"
        assert target["canonical"] == "2301.00001"

    def test_arxiv_with_version(self):
        # The version is part of identity: an imported v2 must not land on
        # top of a cached v1 (or be served in its place).
        target = routing.resolve_target("2301.00001v2")
        assert target["namespace"] == "arxiv"
        assert target["canonical"] == "2301.00001v2"

    def test_arxiv_versions_get_distinct_targets(self):
        v1 = routing.resolve_target("2301.00001v1")
        v2 = routing.resolve_target("2301.00001v2")
        assert v1["canonical"] != v2["canonical"]
        assert v1["pdf_path"] != v2["pdf_path"]

    def test_arxiv_old_style(self):
        target = routing.resolve_target("hep-th/9901001")
        assert target["namespace"] == "arxiv"
        assert target["canonical"] == "hep-th/9901001"

    def test_arxiv_url(self):
        target = routing.resolve_target("https://arxiv.org/abs/2301.00001v2")
        assert target["namespace"] == "arxiv"
        assert target["canonical"] == "2301.00001v2"

    def test_biorxiv_doi(self):
        target = routing.resolve_target("10.1101/2024.01.01.573838")
        assert target["namespace"] == "biorxiv"
        assert target["canonical"] == "10.1101/2024.01.01.573838"

    def test_biorxiv_url(self):
        target = routing.resolve_target("https://doi.org/10.1101/2024.01.01.573838")
        assert target["namespace"] == "biorxiv"

    def test_acl_doi(self):
        target = routing.resolve_target("10.18653/v1/2023.acl-long.1")
        assert target["namespace"] == "acl_anthology"

    def test_acl_doi_url(self):
        target = routing.resolve_target("https://doi.org/10.18653/v1/2023.acl-long.1")
        assert target["namespace"] == "acl_anthology"

    def test_generic_doi_falls_back_to_manual(self):
        target = routing.resolve_target("10.1038/s41586-024-00001-1")
        assert target["namespace"] == "manual"

    def test_freeform_falls_back_to_manual(self):
        target = routing.resolve_target("my-paper-2024")
        assert target["namespace"] == "manual"


class TestResolveMetadataSource:
    def test_arxiv_new_style(self):
        assert routing.resolve_metadata_source("2301.00001") == "arxiv"

    def test_arxiv_with_version(self):
        assert routing.resolve_metadata_source("2301.00001v2") == "arxiv"

    def test_arxiv_old_style(self):
        assert routing.resolve_metadata_source("hep-th/9901001") == "arxiv"

    def test_arxiv_url(self):
        assert routing.resolve_metadata_source("https://arxiv.org/abs/2301.00001") == "arxiv"

    def test_biorxiv_doi(self):
        assert routing.resolve_metadata_source("10.1101/2024.01.01.573838") == "biorxiv"

    def test_biorxiv_url(self):
        assert (
            routing.resolve_metadata_source("https://doi.org/10.1101/2024.01.01.573838")
            == "biorxiv"
        )

    @pytest.mark.parametrize(
        "identifier",
        ["10.18653/v1/2023.acl-long.1", "W04-1013", "https://aclanthology.org/P16-1160/"],
    )
    def test_acl_identifiers_route_to_the_anthology(self, identifier):
        assert routing.resolve_metadata_source(identifier) == "acl_anthology"

    def test_an_acl_volume_doi_routes_to_openalex(self):
        assert routing.resolve_metadata_source("10.18653/v1/W17-47") == "openalex"

    def test_generic_publisher_doi_routes_to_openalex(self):
        assert routing.resolve_metadata_source("10.1038/s41586-024-00001-1") == "openalex"

    def test_doi_url_routes_to_openalex(self):
        assert (
            routing.resolve_metadata_source("https://doi.org/10.1038/s41586-024-00001-1")
            == "openalex"
        )

    def test_doi_prefix_routes_to_openalex(self):
        assert routing.resolve_metadata_source("doi:10.1038/s41586-024-00001-1") == "openalex"

    def test_freeform_label_returns_none(self):
        assert routing.resolve_metadata_source("my-paper-2024") is None

    def test_empty_string_returns_none(self):
        assert routing.resolve_metadata_source("") is None
