from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher

from .blocks import Citation
from .normalizer import normalize_doi, normalize_title, normalize_url
from .notion_api import Json, notion_id


def _property(page: Json, name: str, kind: str):
    properties = page.get("properties")
    prop = properties.get(name) if isinstance(properties, dict) else None
    return prop.get(kind) if isinstance(prop, dict) and prop.get("type") == kind else None


def page_title(page: Json, name: str) -> str:
    property_value = _property(page, name, "title")
    if not isinstance(property_value, list):
        return ""
    pieces: list[str] = []
    for item in property_value:
        value = item.get("plain_text") if isinstance(item, dict) else None
        if not isinstance(value, str):
            return ""
        pieces.append(value)
    return "".join(pieces).strip()


@dataclass(frozen=True)
class Paper:
    page_id: str
    title: str
    url: str
    title_key: str
    url_key: str
    doi: str
    year: int | None
    journal: str

    @classmethod
    def from_page(cls, page: Json) -> Paper | None:
        page_id = notion_id(page.get("id"))
        title = page_title(page, "Title")
        url_value = _property(page, "URL", "url")
        url = url_value.strip() if isinstance(url_value, str) else ""
        title_key, url_key, doi = normalize_title(title), normalize_url(url), normalize_doi(url)
        if not page_id or not (title_key or url_key or doi):
            return None
        year_value = _property(page, "Year", "number")
        year = None
        if (
            type(year_value) in {int, float}
            and 0 < year_value <= 9999
            and int(year_value) == year_value
        ):
            year = int(year_value)
        journal_value = _property(page, "Journal", "select")
        journal = journal_value.get("name") if isinstance(journal_value, dict) else ""
        return cls(
            page_id,
            title,
            url,
            title_key,
            url_key,
            doi,
            year,
            journal if isinstance(journal, str) else "",
        )


@dataclass(frozen=True)
class Candidate:
    page_id: str
    title: str
    score: float | None = None
    methods: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    paper: Paper | None = None
    method: str = ""
    candidates: tuple[Candidate, ...] = ()
    conflict: str = ""


class LiteratureIndex:
    def __init__(self, papers: Iterable[Paper]) -> None:
        self.by_id: dict[str, Paper] = {}
        self.by_doi: dict[str, list[Paper]] = defaultdict(list)
        self.by_url: dict[str, list[Paper]] = defaultdict(list)
        self.by_title: dict[str, list[Paper]] = defaultdict(list)
        for paper in papers:
            if paper.page_id in self.by_id:
                if self.by_id[paper.page_id] != paper:
                    raise ValueError("Literature page changed during pagination")
                continue
            self.by_id[paper.page_id] = paper
            for key, index in (
                (paper.doi, self.by_doi),
                (paper.url_key, self.by_url),
                (paper.title_key, self.by_title),
            ):
                if key:
                    index[key].append(paper)

    def match(self, citation: Citation) -> Match:
        title_key = normalize_title(citation.title)
        evidence = {
            "doi_exact": {
                paper.page_id
                for doi in (citation.doi, citation.other_doi)
                for paper in self.by_doi.get(doi, ())
            },
            "url_exact": {paper.page_id for paper in self.by_url.get(citation.url_key, ())},
            "title_exact": {paper.page_id for paper in self.by_title.get(title_key, ())},
        }
        evidence = {method: ids for method, ids in evidence.items() if ids}
        if citation.other_doi:
            return self._conflict(evidence, "Two different DOIs appear in the citation")
        if not evidence:
            candidates = self._fuzzy(title_key)
            return Match(method="title_fuzzy" if candidates else "", candidates=candidates)

        possible = set.intersection(*evidence.values())
        if not possible:
            return self._conflict(evidence, "Exact matching methods point to different pages")
        if citation.doi:
            possible = {
                page_id for page_id in possible if self.by_id[page_id].doi in {"", citation.doi}
            }
            if not possible:
                return self._conflict(evidence, "Citation DOI disagrees with the matched record")

        if len(possible) > 1:
            journal = normalize_title(citation.journal)
            possible = {
                page_id
                for page_id in possible
                if (citation.year is None or self.by_id[page_id].year in {None, citation.year})
                and (not journal or normalize_title(self.by_id[page_id].journal) in {"", journal})
            }
        if len(possible) == 1:
            return Match(self.by_id[next(iter(possible))], next(iter(evidence)))
        reason = "Multiple plausible Literature pages" if possible else "Year or journal disagrees"
        return self._conflict(evidence, reason)

    def _conflict(self, evidence: dict[str, set[str]], reason: str) -> Match:
        candidates = tuple(
            Candidate(
                page_id,
                self.by_id[page_id].title,
                methods=tuple(method for method, ids in evidence.items() if page_id in ids),
            )
            for page_id in sorted(set().union(*evidence.values()))
        )
        return Match(candidates=candidates, conflict=reason)

    def _fuzzy(self, title: str) -> tuple[Candidate, ...]:
        if len(title) < 14:
            return ()
        similar: list[Candidate] = []
        matcher = SequenceMatcher(autojunk=False, b=title)
        words = len(title.split())
        for key, papers in self.by_title.items():
            matcher.set_seq1(key)
            score = matcher.ratio() if matcher.quick_ratio() >= 0.82 else 0.0
            if words >= 4 and len(title) >= len(key) / 2 and f" {title} " in f" {key} ":
                score = max(score, 0.87)
            if score >= 0.82:
                similar.extend(Candidate(p.page_id, p.title, round(100 * score, 1)) for p in papers)
        return tuple(sorted(similar, key=lambda item: (-(item.score or 0), item.page_id))[:5])
