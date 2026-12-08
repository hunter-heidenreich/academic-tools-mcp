"""Tests for startup migration and re-file sweeps in ``manual``."""

import errno
import os
from pathlib import Path

import pytest

from academic_tools_mcp import manual, papers
from academic_tools_mcp.providers import openalex
from academic_tools_mcp.store import atomic, cache, stems


def _refile_pmid(raw_identifier: str, doi: str) -> int:
    return manual.refile_traded_stems(
        raw_identifier, doi, normalize=openalex.normalize_pmid, prefix="pmid:"
    )


def _refile_work_id(raw_identifier: str, doi: str) -> int:
    return manual.refile_traded_stems(
        raw_identifier, doi, normalize=openalex.normalize_work_id, prefix="openalex:"
    )


@pytest.fixture
def orphans(tmp_path):
    """Empty ``manual/{pdfs,markdown}`` directories inside the isolated cache."""
    for entity in ("pdfs", "markdown"):
        (tmp_path / "manual" / entity).mkdir(parents=True)
    return tmp_path


def _seed_pair(
    namespace: str,
    identifier_or_stem: str,
    text: str = "orphan",
    *,
    raw_stem: bool = False,
) -> None:
    """Seed matching ``.pdf`` and ``.md`` artifacts for a namespace and stem."""
    stem = identifier_or_stem if raw_stem else stems.safe_stem(identifier_or_stem)
    for entity, suffix in (("pdfs", ".pdf"), ("markdown", ".md")):
        directory = cache.cache_dir(namespace, entity)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (stem + suffix)).write_text(text)


# ---------------------------------------------------------------------------
# Old-style arXiv routing, and the migration that follows it
# ---------------------------------------------------------------------------


class TestOldStyleArxivRouting:
    """An old-style arXiv id belongs to arXiv whatever its case or subject class.

    The old-style shape was matched against a *non*-lowercased id with no "."
    in its archive class, so `math.GT/0309136` and `HEP-TH/9901001` fell through
    to the `manual` namespace — under a canonical key that was already arXiv's.
    Two spellings of one paper then cached, downloaded and converted twice.
    """

    @pytest.mark.parametrize(
        "identifier",
        [
            "hep-th/9901001",
            "HEP-TH/9901001",
            "hep-th/9901001v2",
            "math.GT/0309136",
            "cond-mat.stat-mech/0501001",
            "https://arxiv.org/abs/math.GT/0309136",
            # The "Cite as" form arXiv itself prints.
            "arXiv:2301.00001",
            "arxiv:2301.00001v2",
            "ARXIV:hep-th/9901001",
            "arXiv: 2301.00001",
            "arXiv:math.GT/0309136",
            # Nested forms that occur in pasted citations.
            "arXiv:arXiv:2301.00001",
            "arXiv:https://arxiv.org/abs/2301.00001",
        ],
    )
    def test_routes_to_the_arxiv_namespace(self, identifier):
        assert manual.resolve_target(identifier)["namespace"] == "arxiv"
        assert manual.resolve_metadata_source(identifier) == "arxiv"

    def test_the_prefix_is_not_part_of_the_cache_key(self):
        prefixed = manual.resolve_target("arXiv:2301.00001v2")
        bare = manual.resolve_target("2301.00001v2")
        assert prefixed["canonical"] == bare["canonical"] == "2301.00001v2"
        assert prefixed["pdf_path"] == bare["pdf_path"]

    def test_a_freeform_label_that_merely_starts_with_arxiv_is_untouched(self):
        # The prefix strip must not capture a label; only something that is an
        # arXiv id underneath it changes namespace.
        target = manual.resolve_target("arxiv:my-notes")
        assert target["namespace"] == "manual"
        assert target["canonical"] == "arxiv:my-notes"

    def test_case_variants_share_one_cache_key(self):
        upper = manual.resolve_target("HEP-TH/9901001")
        lower = manual.resolve_target("hep-th/9901001")
        assert (upper["namespace"], upper["canonical"]) == (lower["namespace"], lower["canonical"])
        assert upper["pdf_path"] == lower["pdf_path"]

    @pytest.mark.parametrize(
        "identifier", ["10.1101/2024.01.01.123", "10.1038/x", "my-label", "arxiv:my-notes"]
    )
    def test_non_arxiv_identifiers_are_unaffected(self, identifier):
        assert manual.resolve_target(identifier)["namespace"] != "arxiv"


class TestMigrateMisroutedArxiv:
    @pytest.fixture
    def misrouted(self, tmp_path):
        for entity, suffix in (("pdfs", ".pdf"), ("markdown", ".md")):
            directory = tmp_path / "manual" / entity
            directory.mkdir(parents=True)
            (directory / f"cond-mat.stat-mech_0501001{suffix}").write_text("stale")
            (directory / f"hep-th_9901001v2{suffix}").write_text("stale")
            # An "arXiv:"-prefixed id: safe_stem percent-encodes the colon, so
            # recovering it needs the unquote as well as the slash repair.
            (directory / f"arxiv%3A2301.00001{suffix}").write_text("stale")
            (directory / f"arxiv%3Ahep-th_9901001{suffix}").write_text("stale")
            # Genuinely manual: a freeform label and a publisher DOI.
            (directory / f"my-imported-paper{suffix}").write_text("keep")
            (directory / f"10.1038_s41586-021-03819-2{suffix}").write_text("keep")
        return tmp_path

    def test_refiles_only_the_misrouted_files(self, misrouted):
        """Each file lands under the stem the arXiv namespace reads.

        A prefixed stem is not a plain move: the legacy ``manual`` key kept the
        ``arXiv:`` prefix, so reusing the source name files the paper under a
        stem no arXiv lookup ever builds. A stem carrying no such prefix is
        linked rather than moved — a freeform label could have written it — so
        it stays readable under ``manual`` too.
        """
        assert manual.migrate_misrouted_arxiv() == 8

        for entity, suffix in (("pdfs", ".pdf"), ("markdown", ".md")):
            arxiv_dir = misrouted / "arxiv" / entity
            manual_dir = misrouted / "manual" / entity
            assert {p.name for p in arxiv_dir.iterdir()} == {
                f"cond-mat.stat-mech_0501001{suffix}",
                f"hep-th_9901001v2{suffix}",
                f"2301.00001{suffix}",
                f"hep-th_9901001{suffix}",
            }
            assert {p.name for p in manual_dir.iterdir()} == {
                f"my-imported-paper{suffix}",
                f"10.1038_s41586-021-03819-2{suffix}",
                f"cond-mat.stat-mech_0501001{suffix}",
                f"hep-th_9901001v2{suffix}",
            }

    def test_an_ambiguous_stem_keeps_its_manual_file(self, misrouted):
        """A label ``safe_stem`` cannot distinguish from an arXiv id is not lost.

        ``safe_stem`` percent-encodes ``/`` to ``_`` and leaves a literal ``_``
        alone, so ``cond-mat.stat-mech_0501001`` is both a legacy arXiv import
        and a freeform label an operator imported under that name. Linking
        serves both readings off one inode.
        """
        manual.migrate_misrouted_arxiv()

        source = misrouted / "manual" / "pdfs" / "cond-mat.stat-mech_0501001.pdf"
        target = misrouted / "arxiv" / "pdfs" / "cond-mat.stat-mech_0501001.pdf"
        assert source.exists()
        assert source.stat().st_ino == target.stat().st_ino

    def test_a_linked_markdown_keeps_its_manual_section_index(self, misrouted):
        """Only a moved markdown orphans its index; a linked one is still readable."""
        for stem in ("cond-mat.stat-mech_0501001", "arxiv%3Ahep-th_9901001"):
            cache.put(manual.NAMESPACE, "sections", stems.sections_key_for_stem(stem), {"s": 1})

        manual.migrate_misrouted_arxiv()

        linked = stems.sections_key_for_stem("cond-mat.stat-mech_0501001")
        moved = stems.sections_key_for_stem("arxiv%3Ahep-th_9901001")
        assert cache.get(manual.NAMESPACE, "sections", linked) is not None
        assert cache.get(manual.NAMESPACE, "sections", moved) is None

    def test_is_idempotent(self, misrouted):
        assert manual.migrate_misrouted_arxiv() == 8
        assert manual.migrate_misrouted_arxiv() == 0

    def test_never_overwrites_an_existing_target(self, misrouted):
        target_dir = misrouted / "arxiv" / "pdfs"
        target_dir.mkdir(parents=True)
        (target_dir / "hep-th_9901001v2.pdf").write_text("the real one")

        manual.migrate_misrouted_arxiv()

        assert (target_dir / "hep-th_9901001v2.pdf").read_text() == "the real one"
        assert (misrouted / "manual" / "pdfs" / "hep-th_9901001v2.pdf").exists()

    def test_a_subdirectory_is_not_a_paper(self, misrouted):
        (misrouted / "manual" / "pdfs" / "hep-th_9901002").mkdir()

        assert manual.migrate_misrouted_arxiv() == 8

    def test_a_refile_that_fails_leaves_the_file_for_the_next_run(self, misrouted, monkeypatch):
        """Neither re-filing path raises out of the lifespan; a skip is for the next run."""

        def failing_rename(self, target):
            raise OSError("read-only filesystem")

        def failing_link(source, target):
            raise OSError("filesystem has no hard links")

        monkeypatch.setattr(Path, "rename", failing_rename)
        monkeypatch.setattr(os, "link", failing_link)

        assert manual.migrate_misrouted_arxiv() == 0
        assert (misrouted / "manual" / "pdfs" / "hep-th_9901001v2.pdf").exists()

    def test_empty_cache_is_a_no_op(self):
        assert manual.migrate_misrouted_arxiv() == 0

    @pytest.mark.parametrize(
        "identifier",
        [
            "cond-mat.stat-mech/0501001",
            "hep-th/9901001v2",
            # The prefixed spellings: findable only because the destination
            # name is rebuilt from the recovered id, not copied from the source.
            "arXiv:2301.00001",
            "arXiv:hep-th/9901001",
        ],
    )
    def test_a_migrated_paper_is_findable_under_its_arxiv_identifier(self, misrouted, identifier):
        manual.migrate_misrouted_arxiv()

        target = manual.resolve_target(identifier)
        assert stems.markdown_path(target["namespace"], target["canonical"]).exists()

    def test_a_moved_markdown_drops_its_stale_manual_section_index(self, misrouted):
        """The index is namespaced, so the entry left behind is unreachable."""
        # The legacy manual key: `doinorm.normalize` strips `doi:`, not `arXiv:`.
        canonical = "arxiv:2301.00001"
        md_path = stems.markdown_path("manual", canonical)
        papers.store_markdown_and_index("manual", canonical, md_path, "# T", "imported")
        assert cache.get("manual", "sections", stems.sections_key(canonical)) is not None

        manual.migrate_misrouted_arxiv()

        assert cache.get("manual", "sections", stems.sections_key(canonical)) is None
        assert stems.markdown_path("arxiv", "2301.00001").exists()

    def test_a_refiled_markdown_keeps_its_imported_marker(self, misrouted):
        """The index rides along, or a hand-written paper is cascaded away.

        Re-deriving at the new key resets ``conversion_mode`` to null, and null
        is not ``"imported"`` — so the next ``download_pdf`` that lands new bytes
        deletes markdown no converter can reproduce.
        """
        canonical = "arxiv:2301.00001"
        md_path = stems.markdown_path("manual", canonical)
        papers.store_markdown_and_index("manual", canonical, md_path, "# T", "imported")

        manual.migrate_misrouted_arxiv()

        assert papers.recorded_conversion_mode("arxiv", "2301.00001") == "imported"

    def test_a_linked_markdown_carries_its_index_and_keeps_it(self, misrouted):
        """A linked file is readable under both names, so both keep an entry."""
        canonical = "cond-mat.stat-mech/0501001"
        md_path = stems.markdown_path("manual", canonical)
        papers.store_markdown_and_index("manual", canonical, md_path, "# T", "imported")

        manual.migrate_misrouted_arxiv()

        assert papers.recorded_conversion_mode("manual", canonical) == "imported"
        assert papers.recorded_conversion_mode("arxiv", canonical) == "imported"


class TestRefilePmidStems:
    """An import filed under a PMID spelling is re-filed onto the DOI stem.

    Lazy rather than a startup sweep: a PMID stem's destination is the paper's
    DOI, which only a network lookup knows, so ``resolve_paper_identifier`` is
    the one place that can name it. Moved for a spelling nothing but a PMID
    writes, linked for a bare digit run a freeform label could have written.
    """

    DOI = "10.1234/example"

    def test_a_prefixed_stem_is_moved_onto_the_doi_stem(self, orphans):
        """``pmid:`` is a marker nothing but a PMID writes, so the move is safe."""
        _seed_pair("manual", "pmid:20079334")

        assert _refile_pmid("pmid:20079334", self.DOI) == 2

        assert stems.markdown_path("manual", self.DOI).read_text() == "orphan"
        assert not stems.markdown_path("manual", "pmid:20079334").exists()

    def test_a_bare_digit_stem_is_linked_so_a_label_reading_survives(self, orphans):
        """A bare run could equally be a freeform label, so the original stays."""
        _seed_pair("manual", "20079334")

        assert _refile_pmid("20079334", self.DOI) == 2

        source = stems.markdown_path("manual", "20079334")
        target = stems.markdown_path("manual", self.DOI)
        assert source.exists()
        assert source.stat().st_ino == target.stat().st_ino

    def test_the_callers_own_url_spelling_is_re_filed(self, orphans):
        """The URL forms are unbounded, so only the caller's spelling reaches one."""
        url = "https://pubmed.ncbi.nlm.nih.gov/20079334/"
        _seed_pair("manual", url.lower())

        assert _refile_pmid(url, self.DOI) == 2
        assert stems.markdown_path("manual", self.DOI).read_text() == "orphan"

    def test_a_moved_markdown_carries_its_index_rather_than_re_deriving_it(self, orphans):
        """``conversion_mode`` survives the re-key.

        Re-deriving would reset it to null, and with it the ``"imported"``
        marker that keeps an operator's own markdown out of the download
        cascade.
        """
        _seed_pair("manual", "pmid:20079334", text="# Intro\n\nbody\n")
        cache.put(
            "manual",
            "sections",
            stems.sections_key("pmid:20079334"),
            {
                "sections": [],
                "sections_detected": True,
                "markdown_checksum": stems.checksum_text("# Intro\n\nbody\n"),
                "conversion_mode": "imported",
            },
        )

        _refile_pmid("pmid:20079334", self.DOI)

        moved = cache.get("manual", "sections", stems.sections_key(self.DOI))
        assert moved is not None
        assert moved["conversion_mode"] == "imported"
        assert cache.get("manual", "sections", stems.sections_key("pmid:20079334")) is None

    def test_an_existing_doi_stem_is_never_overwritten(self, orphans):
        """The destination is what every reader resolves to; the orphan is not."""
        _seed_pair("manual", "pmid:20079334")
        atomic.write_text(stems.markdown_path("manual", self.DOI), "live")

        _refile_pmid("pmid:20079334", self.DOI)

        assert stems.markdown_path("manual", self.DOI).read_text() == "live"

    def test_is_idempotent(self, orphans):
        """A second resolve of the same PMID re-files nothing."""
        _seed_pair("manual", "pmid:20079334")

        assert _refile_pmid("pmid:20079334", self.DOI) == 2
        assert _refile_pmid("pmid:20079334", self.DOI) == 0

    def test_a_biorxiv_doi_re_files_into_the_biorxiv_namespace(self, orphans):
        """The destination asks the router too — not every DOI lands in ``manual``."""
        _seed_pair("manual", "pmid:20079334")

        assert _refile_pmid("pmid:20079334", "10.1101/2024.01.01.573000") == 2
        assert stems.markdown_path("biorxiv", "10.1101/2024.01.01.573000").exists()

    def test_a_failed_move_leaves_the_file_for_the_next_run(self, orphans, monkeypatch):
        """A re-file that raises is a skip, never an exception out of a resolve."""
        _seed_pair("manual", "pmid:20079334")

        def boom(self, target):
            raise OSError(errno.EXDEV, "cross-device link")

        monkeypatch.setattr("pathlib.Path.rename", boom)

        assert _refile_pmid("pmid:20079334", self.DOI) == 0
        assert stems.markdown_path("manual", "pmid:20079334").exists()


class TestMigrateAclStems:
    """DOI-keyed and ACL-shaped ``manual`` stems move onto the Anthology ID."""

    @pytest.mark.parametrize(
        ("namespace", "stem", "key"),
        [
            ("acl_anthology", "10.18653_v1_p16-1160", "P16-1160"),
            ("acl_anthology", "10.18653_v1_2023.acl-long.1", "2023.acl-long.1"),
            ("manual", "w04-1013", "W04-1013"),
            ("manual", "10.3115_v1_w15-2301", "W15-2301"),
            ("manual", "https%3A__aclanthology.org_p16-1160", "P16-1160"),
        ],
    )
    def test_refiles_onto_the_anthology_id(self, namespace, stem, key):
        _seed_pair(namespace, stem, text="acl", raw_stem=True)

        assert manual.migrate_acl_stems() == 2

        target = manual.resolve_target(key)
        assert target["pdf_path"].read_text() == "acl"
        assert stems.markdown_path("acl_anthology", key).read_text() == "acl"
        assert not stems.markdown_path_for_stem(namespace, stem).exists()

    def test_leaves_everything_else(self):
        _seed_pair("acl_anthology", "P16-1160", text="acl", raw_stem=True)
        _seed_pair("manual", "10.1038_nature12373", text="acl", raw_stem=True)
        _seed_pair("manual", "my-paper", text="acl", raw_stem=True)

        assert manual.migrate_acl_stems() == 0

    def test_is_idempotent(self):
        _seed_pair("acl_anthology", "10.18653_v1_p16-1160", text="acl", raw_stem=True)

        assert manual.migrate_acl_stems() == 2
        assert manual.migrate_acl_stems() == 0

    def test_never_overwrites_an_existing_target(self):
        _seed_pair("acl_anthology", "P16-1160", text="current", raw_stem=True)
        _seed_pair("acl_anthology", "10.18653_v1_p16-1160", text="legacy", raw_stem=True)

        assert manual.migrate_acl_stems() == 0
        assert stems.markdown_path("acl_anthology", "P16-1160").read_text() == "current"

    def test_skips_in_flight_temp_files(self):
        pdfs = cache.cache_dir("acl_anthology", "pdfs")
        pdfs.mkdir(parents=True)
        (pdfs / "10.18653_v1_p16-1160.pdf.tmp").write_text("partial")

        assert manual.migrate_acl_stems() == 0

    def test_empty_cache_is_a_no_op(self):
        assert manual.migrate_acl_stems() == 0

    def test_a_refiled_markdown_keeps_its_imported_marker(self):
        legacy = "10.18653/v1/p16-1160"
        md_path = stems.markdown_path("acl_anthology", legacy)
        papers.store_markdown_and_index("acl_anthology", legacy, md_path, "# T", "imported")

        manual.migrate_acl_stems()

        assert papers.recorded_conversion_mode("acl_anthology", "P16-1160") == "imported"
        assert papers.recorded_conversion_mode("acl_anthology", legacy) is None


class TestRefileHostedDoiStems:
    """An import filed under a hosted DOI moves onto its Anthology ID's stem."""

    def test_moves_both_artifacts(self):
        doi = "10.1162/tacl.a.63"
        _seed_pair("manual", doi, text="hosted")

        assert manual.refile_hosted_doi_stems(doi, "2026.tacl-1.1") == 2

        assert manual.resolve_target("2026.tacl-1.1")["pdf_path"].read_text() == "hosted"
        assert not manual.resolve_target(doi)["pdf_path"].exists()

    def test_nothing_to_move_is_a_no_op(self):
        assert manual.refile_hosted_doi_stems("10.1162/tacl.a.63", "2026.tacl-1.1") == 0


class TestRefileWorkIdStems:
    """A bare ``W…`` was a valid freeform import label before it resolved, so an
    import under one would orphan the day the trade started. Same two tiers as the
    PMID re-file: an explicit marker moves, a bare id links.
    """

    DOI = "10.1234/example"

    def test_a_prefixed_stem_is_moved_onto_the_doi_stem(self, orphans):
        _seed_pair("manual", "openalex:w4312223440")

        assert _refile_work_id("openalex:W4312223440", self.DOI) == 2

        assert stems.markdown_path("manual", self.DOI).read_text() == "orphan"
        assert not stems.markdown_path("manual", "openalex:w4312223440").exists()

    def test_a_bare_id_stem_is_linked_so_a_label_reading_survives(self, orphans):
        _seed_pair("manual", "w4312223440")

        assert _refile_work_id("W4312223440", self.DOI) == 2

        source = stems.markdown_path("manual", "w4312223440")
        target = stems.markdown_path("manual", self.DOI)
        assert source.exists()
        assert source.stat().st_ino == target.stat().st_ino

    def test_the_callers_own_url_spelling_is_re_filed(self, orphans):
        """The URL forms are unbounded, so only the caller's spelling reaches one."""
        url = "https://openalex.org/W4312223440"
        _seed_pair("manual", url.lower())

        assert _refile_work_id(url, self.DOI) == 2
        assert stems.markdown_path("manual", self.DOI).read_text() == "orphan"

    def test_nothing_to_re_file_is_zero_not_an_error(self, orphans):
        assert _refile_work_id("W4312223440", self.DOI) == 0

    def test_it_is_idempotent(self, orphans):
        _seed_pair("manual", "openalex:w4312223440")

        assert _refile_work_id("openalex:W4312223440", self.DOI) == 2
        assert _refile_work_id("openalex:W4312223440", self.DOI) == 0

    def test_the_destination_asks_the_router_too(self, orphans):
        """A bioRxiv DOI is bioRxiv's stem, not another ``manual`` one."""
        _seed_pair("manual", "openalex:w4312223440")

        assert _refile_work_id("openalex:W4312223440", "10.1101/2024.01.01.573000") == 2
