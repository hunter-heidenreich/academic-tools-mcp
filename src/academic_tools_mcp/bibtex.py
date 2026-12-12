"""BibTeX rendering: citation keys, name formatting and LaTeX escaping."""

import re
from collections.abc import Callable
from typing import Any

from .providers import arxiv, crossref
from .util import doinorm
from .util.jsonshape import as_dict as _dict, as_int, as_str as _str, str_list
from .util.textnorm import fold

# OpenAlex's `type` vocabulary (not Crossref's); anything unlisted falls to
# @misc. Re-derive: `works?group_by=type`.
_TYPE_MAP: dict[str, str] = {
    "article": "article",
    "review": "article",
    "letter": "article",
    "editorial": "article",
    "erratum": "article",
    "retraction": "article",
    "book-review": "article",
    "data-paper": "article",
    "software-paper": "article",
    "conference-paper": "inproceedings",
    "book": "book",
    "book-chapter": "incollection",
    "reference-entry": "incollection",
    # Master's theses land here too; @phdthesis is the closer of the two.
    "dissertation": "phdthesis",
    "report": "techreport",
    # Preprints, datasets, software, abstracts, and other unlisted types default to "misc".
}

# Particles publishers *capitalize*; the case rule covers the rest. Don't grow
# it — a capitalized "Du"/"Bin" is a given name.
_PARTICLES = {"van", "von", "de", "del", "della", "di", "la", "le", "den", "der", "el", "al"}

# First-significant-word stopwords: English closed class, plus the articles,
# prepositions and conjunctions of the other major publication languages.
_TITLE_STOPWORDS = """
a an the and or but nor if than then so yet
of in on at by to for from with within without into onto over under about
above below between among across against after before during through
toward towards upon via per
is are was were be been being do does did has have had
can could may might must shall should will would
this that these those it its their our his her we you they i
how what why when where which who whom whose
no not all any some more most such each both
le la les un une du des et dans sur pour par au aux
el los las una unos unas y en con para por
il lo gli uno di del della nel nella su e
der die das ein eine einer den dem und im von mit auf bei aus uber zur zum
o os as um uma da do dos das na em sobre
het een van voor op
av og och til
"""
_TITLE_SKIP = frozenset(_TITLE_STOPWORDS.split())

# Keeps compounds whole: "Pre-exposure" -> "preexposure", not "pre".
_TITLE_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019-][A-Za-z0-9]+)*")

# Strip a leading one-letter elision, the Romance article case: "L'exil" -> "exil".
_ELISION_RE = re.compile(r"^[A-Za-z]['\u2019]")

# No NFKD decomposition, so fold() leaves them — transliterate to keep keys ASCII.
_TRANSLIT = str.maketrans(
    {"ø": "o", "ł": "l", "đ": "d", "ı": "i", "ð": "d", "þ": "th", "ß": "ss", "æ": "ae", "œ": "oe"}
)

# Consortia and collaborations are brace-wrapped so BibTeX doesn't split off a surname.
_ORG_RE = re.compile(
    r"\b(collaboration|consortium|group|team|project|network|initiative|survey)\b",
    re.IGNORECASE,
)


def _fold_translit(s: str) -> str:
    """Transliterate what ``fold`` leaves intact, then NFKD-fold; lowercased first."""
    return fold(s.lower().translate(_TRANSLIT))


_NON_KEY_RE = re.compile(r"[^a-z0-9]")


def _key_token(s: str) -> str:
    """Fold, lowercase and strip to ``[a-z0-9]`` — the gate for a key's word components."""
    return _NON_KEY_RE.sub("", _fold_translit(s))


def _surname_start(parts: list[str]) -> int:
    """Index where the surname begins (particle run included); callers handle ``len(parts) <= 1``."""
    cased = parts[-1][:1].isupper()
    start = len(parts) - 1
    for i in range(len(parts) - 2, -1, -1):
        token = parts[i]
        if token.lower() not in _PARTICLES and not (cased and token[:1].islower()):
            break
        start = i
    return start


def _extract_last_name(display_name: str) -> str:
    """Key-safe last name: 'van Tilborg' -> 'vantilborg', always ``[a-z0-9]``."""
    parts = display_name.strip().split()
    if len(parts) <= 1:
        return (_key_token(parts[0]) if parts else "") or "unknown"
    return _key_token("".join(parts[_surname_start(parts) :])) or "unknown"


def _first_key_word(title: str) -> str:
    """First significant (non-stopword) title word, as a key-safe token."""
    for word in _TITLE_WORD_RE.findall(_fold_translit(title)):
        token = _key_token(_ELISION_RE.sub("", word))
        # "100 Years of..." distinguishes nothing; "3D" does — hence the letter test.
        if token in _TITLE_SKIP or not any(c.isalpha() for c in token):
            continue
        return token
    return "untitled"


def _biblio_scalar(value: Any) -> str:
    """A biblio field (volume, issue, page) as a string, dropping non-scalars."""
    if isinstance(value, str):
        return value
    if (num := as_int(value)) is not None and num:
        return str(num)
    return ""


def _author_display_name(authorship: Any) -> str:
    """Display name out of an OpenAlex authorship, which nulls keys it lacks."""
    return _str(_dict(_dict(authorship).get("author")).get("display_name"))


def _flat_author_name(author: Any) -> str:
    """Display name out of a flat ``{"name": ...}`` author/editor dict."""
    return _str(_dict(author).get("name"))


def _key_year(value: Any) -> str:
    """Year as a key component: ASCII digits or nothing, so keys stay ``[a-z0-9]``."""
    year = str(value or "")
    return year if year.isascii() and year.isdigit() else ""


def _year_from_date(paper: dict[str, Any], field: str) -> str:
    """Leading year of a flat provider's date field ('2017-06-12T...' -> '2017')."""
    return _key_year(_str(paper.get(field))[:4])


def _build_key(first_author: str, year: str, title: str) -> str:
    """Assemble a BibTeX citation key from pre-extracted ``(first_author, year, title)``."""
    last_name = _extract_last_name(first_author) if first_author else "unknown"
    return f"{last_name}{year}{_first_key_word(title)}"


def _format_one_name(display_name: str) -> str:
    """Format one display name as 'Last, First'; brace-wrap an organisation."""
    name = _escape_bibtex(display_name.strip())
    if _ORG_RE.search(name):
        return f"{{{name}}}"
    parts = name.split()
    if len(parts) <= 1:
        return name
    last_start = _surname_start(parts)
    first = " ".join(parts[:last_start])
    last = " ".join(parts[last_start:])
    return f"{last}, {first}" if first else last


def _format_names(items: Any, name_of: Callable[[Any], str]) -> str:
    """Join names with ' and ', skipping blanks; non-lists yield ``""``."""
    if not isinstance(items, list):
        return ""
    names = (_format_one_name(name_of(item) or "") for item in items)
    return " and ".join(name for name in names if name)


def _init_entry(
    title: str,
    authors: Any,
    year: str,
    name_of: Callable[[Any], str],
    *,
    key_people: Any = None,
) -> tuple[str, list[tuple[str, str]], list[Any]]:
    """Build citation key, initial ``(title, author)`` fields, and validated author list."""
    author_list = authors if isinstance(authors, list) else []
    people = (
        author_list if key_people is None else (key_people if isinstance(key_people, list) else [])
    )
    first = name_of(people[0]) if people else ""
    key = _build_key(first, year, title)
    fields: list[tuple[str, str]] = [_title_field(title)]
    _add_braced(fields, "author", _format_names(author_list, name_of))
    return key, fields, author_list


# One `str.translate` pass: chained replaces would eat the braces
# `\textbackslash{}` emits with the `{`/`}` deletions in this same table.
_BIBTEX_ESCAPES: dict[str, str | None] = {
    "{": None,
    "}": None,
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_BIBTEX_TABLE = str.maketrans(_BIBTEX_ESCAPES)

# Same table, but a DOI keeps its braces — escaped, not dropped — to stay resolvable.
_DOI_ESCAPES = _BIBTEX_ESCAPES | {"{": r"\{", "}": r"\}"}
_DOI_TABLE = str.maketrans(_DOI_ESCAPES)

# url.sty takes verbatim catcodes, so a backslash escape would land in the
# link target — percent-encode instead.
_URL_TABLE = str.maketrans({ch: f"%{ord(ch):02X}" for ch in "%#\\{}^_&$~ "})


def _escape_bibtex(s: str) -> str:
    """Collapse whitespace and escape LaTeX specials (dropping braces) for a literal field."""
    return " ".join(s.split()).translate(_BIBTEX_TABLE)


def _escape_doi(s: str) -> str:
    """Escape only what would break the entry — a DOI must stay resolvable."""
    return s.translate(_DOI_TABLE)


def _arxiv_eprint_from_doi(doi: str) -> str:
    """Bare, unversioned arXiv ID out of an arXiv DOI (preserving old-style case), or ``""``."""
    return arxiv.strip_version(arxiv.normalize_arxiv_id(doi)) if arxiv.is_arxiv_id(doi) else ""


def _title_field(title: str) -> tuple[str, str]:
    """Title field, double-braced so no style can case-fold acronyms away."""
    return ("title", f"{{{{{_escape_bibtex(title)}}}}}")


def _escaped_url(url: str) -> str:
    """*url* with the characters BibTeX or LaTeX would read percent-encoded."""
    return url.translate(_URL_TABLE)


def _url_field(url: str) -> tuple[str, str]:
    """``howpublished`` pointing at a resolvable URL."""
    return ("howpublished", f"{{\\url{{{_escaped_url(url)}}}}}")


def _add_braced(fields: list[tuple[str, str]], name: str, value: str) -> None:
    """Append ``(name, "{value}")`` when *value* is non-empty."""
    if value:
        fields.append((name, f"{{{value}}}"))


def _add_escaped(fields: list[tuple[str, str]], name: str, value: str) -> None:
    """Append ``(name, "{_escape_bibtex(value)}")`` when *value* is non-empty."""
    if value:
        _add_braced(fields, name, _escape_bibtex(value))


def _add_doi(fields: list[tuple[str, str]], name: str, value: str) -> None:
    """Append ``(name, "{_escape_doi(value)}")`` when *value* is non-empty."""
    if value:
        _add_braced(fields, name, _escape_doi(value))


def _add_venue(
    fields: list[tuple[str, str]],
    entry_type: str,
    venue: str,
    *,
    school: str = "",
    institution: str = "",
) -> None:
    """Append the venue field matching ``entry_type`` (journal / booktitle / school / institution)."""
    if entry_type == "article":
        _add_escaped(fields, "journal", venue)
    elif entry_type in ("inproceedings", "incollection"):
        _add_escaped(fields, "booktitle", venue)
    elif entry_type == "phdthesis":
        _add_escaped(fields, "school", school)
    elif entry_type == "techreport":
        _add_escaped(fields, "institution", institution or venue)


def _add_arxiv_eprint(fields: list[tuple[str, str]], eprint: str) -> None:
    """Append ``eprint`` and ``archiveprefix={arXiv}`` when *eprint* is non-empty."""
    if eprint:
        _add_doi(fields, "eprint", eprint)
        fields.append(("archiveprefix", "{arXiv}"))


def _add_preprint_locator(
    fields: list[tuple[str, str]], doi: str, *, fallback_url: str = ""
) -> None:
    """Append the best preprint locator: arXiv eprint, DOI resolver URL, or *fallback_url*."""
    if eprint := _arxiv_eprint_from_doi(doi):
        _add_arxiv_eprint(fields, eprint)
    elif doi:
        fields.append(_url_field(f"https://doi.org/{doi}"))
    elif fallback_url:
        fields.append(_url_field(fallback_url))


def _render_entry(entry_type: str, key: str, fields: list[tuple[str, str]]) -> str:
    """Assemble ``@type{key, ...}`` — the one formatting site. Values arrive brace-delimited."""
    body = ",\n".join(f"  {name}={value}" for name, value in fields)
    return f"@{entry_type}{{{key},\n{body}\n}}"


def _render_work_entry(
    entry_type: str,
    key: str,
    fields: list[tuple[str, str]],
    *,
    venue: str,
    school: str = "",
    institution: str = "",
    volume: str,
    number: str,
    pages: str,
    year: str,
    publisher: str,
    doi: str,
    is_preprint: bool,
    fallback_url: str = "",
) -> str:
    """Emit the shared bibliographic tail for OpenAlex and Crossref work entries."""
    _add_venue(fields, entry_type, venue, school=school, institution=institution)
    _add_escaped(fields, "volume", volume)
    _add_escaped(fields, "number", number)
    _add_braced(fields, "pages", pages)
    _add_braced(fields, "year", year)
    _add_escaped(fields, "publisher", publisher)
    _add_doi(fields, "doi", doi)
    if is_preprint:
        _add_preprint_locator(fields, doi, fallback_url=fallback_url)
    return _render_entry(entry_type, key, fields)


def generate_bibtex(work: dict[str, Any]) -> str:
    """Generate a BibTeX entry from an OpenAlex work object."""
    work_type = _str(work.get("type"))
    entry_type = _TYPE_MAP.get(work_type, "misc")
    year = _key_year(work.get("publication_year"))
    key, fields, authorships = _init_entry(
        _str(work.get("title")), work.get("authorships"), year, _author_display_name
    )
    doi = doinorm.normalize(_str(work.get("doi")))

    biblio = _dict(work.get("biblio"))
    source = _dict(_dict(work.get("primary_location")).get("source"))
    venue_name = _str(source.get("display_name"))
    publisher = _str(source.get("host_organization_name"))

    school = (
        next(
            (
                name
                for a in authorships
                if isinstance(insts := _dict(a).get("institutions"), list)
                for inst in insts
                if (name := _str(_dict(inst).get("display_name")))
            ),
            "",
        )
        if entry_type == "phdthesis"
        else ""
    )
    pages = ""
    if first_page := _biblio_scalar(biblio.get("first_page")):
        pages = _escape_bibtex(first_page)
        if last_page := _biblio_scalar(biblio.get("last_page")):
            pages += f"--{_escape_bibtex(last_page)}"

    return _render_work_entry(
        entry_type,
        key,
        fields,
        venue=venue_name,
        school=school,
        volume=_biblio_scalar(biblio.get("volume")),
        number=_biblio_scalar(biblio.get("issue")),
        pages=pages,
        year=year,
        publisher=publisher,
        doi=doi,
        is_preprint=work_type == "preprint",
        fallback_url=_str(_dict(work.get("ids")).get("openalex")),
    )


def generate_arxiv_bibtex(paper: dict[str, Any]) -> str:
    """Generate a BibTeX entry from a parsed arXiv paper dict."""
    year = _year_from_date(paper, "published")
    key, fields, _ = _init_entry(
        _str(paper.get("title")), paper.get("authors"), year, _flat_author_name
    )
    journal_ref = _str(paper.get("journal_ref"))
    doi = doinorm.normalize(_str(paper.get("doi")))

    entry_type = "article" if journal_ref else "misc"
    eprint_id = arxiv.strip_version(arxiv.id_from_entry(paper))

    _add_escaped(fields, "journal", journal_ref)
    _add_braced(fields, "year", year)
    _add_arxiv_eprint(fields, eprint_id)
    _add_doi(fields, "primaryclass", _str(paper.get("primary_category")))
    _add_doi(fields, "doi", doi)

    return _render_entry(entry_type, key, fields)


def generate_biorxiv_bibtex(paper: dict[str, Any]) -> str:
    """Generate a BibTeX entry from a parsed bioRxiv/medRxiv paper dict.

    ``@article`` on a ``published_doi``, with ``journal`` and the journal's year when
    known. Otherwise ``@misc``, ``publisher`` naming the server and a resolver URL only
    if the preprint has a DOI.
    """
    doi = doinorm.normalize(_str(paper.get("doi")))
    published_doi = doinorm.normalize(_str(paper.get("published_doi")))
    server = _str(paper.get("server")) or "biorxiv"

    entry_type = "article" if published_doi else "misc"
    date_field = "published_date" if published_doi and _str(paper.get("published_date")) else "date"
    year = _year_from_date(paper, date_field)
    key, fields, _ = _init_entry(
        _str(paper.get("title")), paper.get("authors"), year, _flat_author_name
    )
    if published_doi:
        _add_escaped(fields, "journal", _str(paper.get("published_journal")))
        _add_doi(fields, "doi", published_doi)
    _add_braced(fields, "year", year)
    if entry_type == "misc":
        server_name = "medRxiv" if server == "medrxiv" else "bioRxiv"
        _add_braced(fields, "publisher", server_name)
        if doi:
            _add_doi(fields, "doi", doi)
            fields.append(_url_field(f"https://doi.org/{doi}"))

    return _render_entry(entry_type, key, fields)


# Crossref's `type` vocabulary (distinct from OpenAlex's `_TYPE_MAP`).
_CROSSREF_TYPE_MAP: dict[str, str] = {
    "journal-article": "article",
    "proceedings-article": "inproceedings",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "reference-book": "book",
    "book-chapter": "incollection",
    "book-section": "incollection",
    "book-part": "incollection",
    "reference-entry": "incollection",
    "dissertation": "phdthesis",
    "report": "techreport",
    "report-component": "techreport",
    # posted-content, dataset, component, peer-review, standard, other default to "misc".
}

_CROSSREF_PREPRINT_TYPE = "posted-content"

# A page range as BibTeX wants it: `270-273` / `270–273` -> `270--273`. Only a
# range between two runs, so a single page and an article number are untouched.
_PAGE_RANGE_RE = re.compile(r"^(\S+?)\s*[-\u2013\u2014]\s*(\S+)$")


def _crossref_first(value: Any) -> str:
    """Return the first string element of a Crossref list-valued field, or ``""``."""
    if isinstance(value, str):
        return value
    strs = str_list(value)
    return strs[0] if strs else ""


def _pages(page: Any) -> str:
    """A freeform page string as a BibTeX range, ``""`` for none."""
    text = _str(page)
    if not text.strip():
        return ""
    escaped = _escape_bibtex(text)
    if m := _PAGE_RANGE_RE.match(escaped):
        return f"{m.group(1)}--{m.group(2)}"
    return escaped


def generate_crossref_bibtex(work: dict[str, Any], *, year: Any = None) -> str:
    """Generate a BibTeX entry from a Crossref work object (the response ``message``).

    ``year`` is passed by the caller (e.g. from ``crossref.work_date``).
    """
    work_type = _str(work.get("type"))
    entry_type = _CROSSREF_TYPE_MAP.get(work_type, "misc")

    year_token = _key_year(year)
    key, fields, _ = _init_entry(
        _crossref_first(work.get("title")), work.get("author"), year_token, crossref.author_name
    )

    doi = doinorm.normalize(_str(work.get("DOI")))
    venue = _crossref_first(work.get("container-title"))
    publisher = _str(work.get("publisher"))

    school = crossref.institution_name(work.get("institution")) if entry_type == "phdthesis" else ""
    return _render_work_entry(
        entry_type,
        key,
        fields,
        venue=venue,
        school=school,
        institution=venue or publisher,
        volume=_str(work.get("volume")),
        number=_str(work.get("issue")),
        pages=_pages(work.get("page")),
        year=year_token,
        publisher=publisher,
        doi=doi,
        is_preprint=work_type == _CROSSREF_PREPRINT_TYPE,
    )


# Emitted bare, so a style can localise them.
_MONTH_MACROS = {
    name: name[:3]
    for name in (
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    )
}

# "Computational Linguistics, Volume 49, Issue 1" → the journal precedes the volume.
_JOURNAL_FROM_BOOKTITLE_RE = re.compile(r"^(.*?),\s*Volume\b")


def _month_field(month: Any) -> tuple[str, str] | None:
    """A bare macro for one month, else an escaped literal (``July–August``)."""
    text = _str(month)
    if not text.strip():
        return None
    if macro := _MONTH_MACROS.get(text.strip().lower()):
        return ("month", macro)
    return ("month", f"{{{_escape_bibtex(text)}}}")


def generate_acl_bibtex(paper: dict[str, Any]) -> str:
    """Generate a BibTeX entry from a parsed ACL Anthology paper record.

    ``@article`` for a journal volume, else ``@inproceedings``. Front matter keys on
    its editors; a paper without a DOI gets its Anthology ``url``.
    """
    authors = paper.get("authors")
    editors = paper.get("editors")
    year = _year_from_date(paper, "year")
    key_people = (
        authors
        if isinstance(authors, list) and authors
        else (editors if isinstance(editors, list) else [])
    )
    key, fields, _ = _init_entry(
        _str(paper.get("title")), authors, year, _flat_author_name, key_people=key_people
    )
    doi = doinorm.normalize(_str(paper.get("doi")))
    booktitle = _str(paper.get("booktitle"))
    is_journal = paper.get("volume_type") == "journal"

    if is_journal:
        m = _JOURNAL_FROM_BOOKTITLE_RE.match(booktitle)
        _add_escaped(fields, "journal", m.group(1) if m else booktitle)
        _add_escaped(fields, "volume", _biblio_scalar(paper.get("journal_volume")))
        _add_escaped(fields, "number", _biblio_scalar(paper.get("journal_issue")))
    else:
        _add_braced(fields, "editor", _format_names(editors, _flat_author_name))
        _add_escaped(fields, "booktitle", booktitle)

    if month := _month_field(paper.get("month")):
        fields.append(month)
    _add_braced(fields, "year", year)
    if not is_journal:
        _add_escaped(fields, "address", _str(paper.get("address")))
    _add_escaped(fields, "publisher", _str(paper.get("publisher")))
    _add_braced(fields, "pages", _pages(paper.get("pages")))
    if doi:
        _add_doi(fields, "doi", doi)
    elif url := _str(paper.get("url")):
        _add_braced(fields, "url", _escaped_url(url))

    entry_type = "article" if is_journal else "inproceedings"
    return _render_entry(entry_type, key, fields)


def generate_openreview_bibtex(note: dict[str, Any]) -> str:
    """Return OpenReview's verbatim ``_bibtex`` entry, or synthesize a fallback if absent."""
    raw = _str(note.get("bibtex")).strip()
    if raw:
        return raw

    authors = str_list(note.get("authors"))
    raw_year = as_int(note.get("year"))
    year = str(raw_year) if raw_year is not None and raw_year > 0 else _year_from_date(note, "year")
    key, fields, _ = _init_entry(
        _str(note.get("title")),
        authors,
        year,
        lambda name: name if isinstance(name, str) else "",
    )
    venue = _str(note.get("venue")).strip()
    if venue:
        _add_escaped(fields, "booktitle", venue)
    _add_braced(fields, "year", year)
    if url := _str(note.get("url")).strip():
        _add_braced(fields, "url", _escaped_url(url))
    return _render_entry("inproceedings" if venue else "misc", key, fields)


def generate_pmlr_bibtex(paper: dict[str, Any]) -> str:
    """Return PMLR's verbatim ``@InProceedings`` BibTeX, or synthesize a fallback if absent."""
    raw = _str(paper.get("bibtex")).strip()
    if raw:
        return raw

    authors = paper.get("authors")
    raw_year = as_int(paper.get("year"))
    year = str(raw_year) if raw_year is not None and raw_year > 0 else ""
    key, fields, _ = _init_entry(_str(paper.get("title")), authors, year, _flat_author_name)
    if venue := _str(paper.get("venue")).strip():
        _add_escaped(fields, "booktitle", venue)
    _add_braced(fields, "year", year)
    _add_braced(fields, "pages", _pages(paper.get("pages")))
    if url := _str(paper.get("url")).strip():
        _add_braced(fields, "url", _escaped_url(url))
    return _render_entry("inproceedings", key, fields)


def generate_neurips_bibtex(paper: dict[str, Any]) -> str:
    """Return NeurIPS's verbatim ``@inproceedings`` BibTeX, or synthesize a fallback if absent."""
    raw = _str(paper.get("bibtex")).strip()
    if raw:
        return raw

    authors = paper.get("authors")
    raw_year = as_int(paper.get("year"))
    year = str(raw_year) if raw_year is not None and raw_year > 0 else ""
    key, fields, _ = _init_entry(_str(paper.get("title")), authors, year, _flat_author_name)
    _add_escaped(
        fields,
        "booktitle",
        _str(paper.get("venue")) or "Advances in Neural Information Processing Systems",
    )
    _add_escaped(fields, "volume", _str(paper.get("volume")))
    _add_braced(fields, "year", year)
    _add_braced(fields, "pages", _pages(paper.get("pages")))
    if doi := doinorm.normalize(_str(paper.get("doi"))):
        _add_doi(fields, "doi", doi)
    if url := _str(paper.get("url")).strip():
        _add_braced(fields, "url", _escaped_url(url))
    return _render_entry("inproceedings", key, fields)
