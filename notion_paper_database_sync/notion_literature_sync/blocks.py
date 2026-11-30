from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from urllib.parse import urlsplit

from .normalizer import (
    DOI_IN_TEXT,
    normalize_doi,
    normalize_title,
    parse_reference_url,
    trim_citation_token,
)
from .notion_api import Json, notion_id

WRITABLE_BLOCK_TYPES = frozenset(
    {
        "paragraph",
        "bulleted_list_item",
        "numbered_list_item",
        "to_do",
        "toggle",
        "heading_1",
        "heading_2",
        "heading_3",
        "heading_4",
        "quote",
        "callout",
    }
)
_OBJECT = "\ufffc"
_URL_IN_TEXT = re.compile(r'https?://[^\s<>"“”\ufffc]+', re.IGNORECASE)
_BIBLIOGRAPHY = re.compile(
    r"^[ \t;·.]*((?:18|19|20|21)\d{2})\s*\|\s*([^|\r\n\ufffc]+?)\s+[—–-][ \t]*"
)
_DOI_LABEL = re.compile(r"[ \t]*(?:\([ \t]*(?:doi[ \t]*:?[ \t]*)?|doi[ \t]*:[ \t]*)", re.I)
_MENTION_GAP = re.compile(r"[ \t\u00a0·•:;,\.\-–—()\[\]]*")
_GENERIC_LABELS = {"doi", "link", "here", "publisher", "full text", "abstract", "article", "paper"}
_ANNOTATIONS = {
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "code": False,
    "color": "default",
}


class UnsafeBlock(ValueError):
    """The current content cannot be round-tripped safely."""


@dataclass(frozen=True)
class Citation:
    offset: int
    title: str = ""
    url: str = ""
    doi: str = ""
    url_key: str = ""
    year: int | None = None
    journal: str = ""
    mentions: tuple[str, ...] = ()
    other_doi: str = ""


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    url: str = ""
    title: str = ""
    doi: str = ""
    url_key: str = ""
    other_doi: str = ""


def _text(part: Json) -> str:
    if not isinstance(part, dict):
        raise UnsafeBlock("Unknown rich text element")
    if part.get("type") != "text":
        return _OBJECT
    text = part.get("text")
    if not isinstance(text, dict) or not isinstance(text.get("content"), str):
        raise UnsafeBlock("Missing text content")
    return text["content"]


def _flatten(parts: list[Json]) -> tuple[str, list[_Span], dict[int, str]]:
    pieces: list[str] = []
    links: list[_Span] = []
    mentions: dict[int, str] = {}
    offset = 0
    for part in parts:
        value = _text(part)
        end = offset + len(value)
        if part.get("type") == "text" and value:
            link = part["text"].get("link")
            url = link.get("url") if isinstance(link, dict) else None
            if isinstance(url, str) and url:
                if links and links[-1].url == url and links[-1].end == offset:
                    links[-1] = replace(links[-1], end=end)
                else:
                    links.append(_Span(offset, end, url))
        if part.get("type") == "mention":
            mention = part.get("mention")
            if isinstance(mention, dict) and mention.get("type") == "page":
                page = mention.get("page")
                page_id = notion_id(page.get("id")) if isinstance(page, dict) else ""
                mentions[offset] = page_id
        pieces.append(value)
        offset = end
    return "".join(pieces), links, mentions


def _overlaps(start: int, end: int, spans: Sequence[_Span]) -> bool:
    return any(span.start < end and start < span.end for span in spans)


def _title(value: str) -> str:
    value = value.strip()
    if (
        value.casefold().rstrip(":.") in _GENERIC_LABELS
        or _URL_IN_TEXT.fullmatch(value)
        or normalize_doi(value)
    ):
        return ""
    return value


def _paper_link(
    span: _Span, text: str, known_urls: Collection[str], known_titles: Collection[str]
) -> _Span | None:
    parsed = parse_reference_url(span.url)
    if parsed is None:
        return None
    raw_label = text[span.start : span.end].rstrip()
    metadata = _BIBLIOGRAPHY.match(raw_label)
    title_start = metadata.end() if metadata else 0
    label = _title(raw_label[title_start:])
    prefix = text[text.rfind("\n", 0, span.start) + 1 : span.start]
    has_context = metadata is not None or _BIBLIOGRAPHY.fullmatch(prefix) is not None
    corroborated = parsed.key in known_urls and normalize_title(label) in known_titles
    location = urlsplit(parsed.key)
    has_article_location = location.path not in {"", "/"} or bool(location.query)
    if raw_label and (parsed.is_article or (has_article_location and label and (
        has_context or corroborated
    ))):
        return replace(
            span, start=span.start + title_start, end=span.start + len(raw_label),
            title=label, doi=parsed.doi, url_key=parsed.key,
        )
    return None


def _adjacent_mentions(text: str, mentions: dict[int, str], offset: int) -> tuple[str, ...]:
    targets: list[str] = []
    while gap := _MENTION_GAP.match(text, offset):
        offset = gap.end()
        if offset not in mentions:
            break
        targets.append(mentions[offset])
        offset += 1
    return tuple(targets)


def extract_citations(
    rich_text: list[Json], known_urls: Collection[str], known_titles: Collection[str]
) -> list[Citation]:
    text, links, mentions = _flatten(rich_text)
    spans = [hit for link in links if (hit := _paper_link(link, text, known_urls, known_titles))]
    url_tokens: list[_Span] = []
    for match in _URL_IN_TEXT.finditer(text):
        url = trim_citation_token(match[0])
        end = match.start() + len(url)
        if _overlaps(match.start(), end, links):
            continue
        span = _Span(match.start(), end, url)
        url_tokens.append(span)
        if hit := _paper_link(span, text, known_urls, known_titles):
            spans.append(hit)
    for match in DOI_IN_TEXT.finditer(text):
        if _overlaps(match.start(), match.end(), links) or _overlaps(
            match.start(), match.end(), url_tokens
        ):
            continue
        token = trim_citation_token(match[0])
        if doi := normalize_doi(token):
            spans.append(_Span(match.start(), match.start() + len(token), doi=doi))

    # A DOI in parentheses or introduced by "DOI:" can extend a preceding linked title.
    combined: list[_Span] = []
    for span in sorted(spans, key=lambda item: item.start):
        previous = combined[-1] if combined else None
        if (
            previous
            and previous.title
            and span.doi
            and not span.title
            and _DOI_LABEL.fullmatch(text[previous.end : span.start])
        ):
            combined[-1] = replace(
                previous,
                end=span.end,
                doi=previous.doi or span.doi,
                other_doi=span.doi if previous.doi and previous.doi != span.doi else "",
            )
        else:
            combined.append(span)

    for line in re.finditer(r"[^\r\n]+", text):
        prefix = _BIBLIOGRAPHY.match(line[0])
        if prefix and not _overlaps(line.start(), line.end(), combined + links + url_tokens):
            label = line[0][prefix.end() :].split(_OBJECT, 1)[0].rstrip(" \t·•")
            if label:
                start = line.start() + prefix.end()
                combined.append(_Span(start, start + len(label), title=label))

    citations: list[Citation] = []
    previous_end = 0
    for span in sorted(combined, key=lambda item: item.start):
        line_start = text.rfind("\n", 0, span.start) + 1
        prefix = text[max(previous_end, line_start) : span.start].rsplit(_OBJECT, 1)[-1]
        metadata = _BIBLIOGRAPHY.match(prefix)
        title = span.title
        if metadata and not title:
            label = re.sub(
                r"[ \t]*(?:\([ \t]*)?(?:doi\s*:?[ \t]*)?$", "", prefix[metadata.end() :], flags=re.I
            )
            title = _title(label.rstrip(" ([—–-"))
        end = span.end
        while end < len(text) and text[end] in ")]":
            end += 1
        citations.append(
            Citation(
                offset=end,
                title=title,
                url=span.url,
                doi=span.doi,
                url_key=span.url_key,
                year=int(metadata[1]) if metadata else None,
                journal=metadata[2] if metadata else "",
                mentions=_adjacent_mentions(text, mentions, end),
                other_doi=span.other_doi,
            )
        )
        previous_end = end
    return citations


def _mention_payload(mention: Json) -> Json:
    kind = mention.get("type")
    if not isinstance(kind, str) or not isinstance(value := mention.get(kind), dict):
        raise UnsafeBlock("Missing mention data")
    if kind in {"page", "database", "user", "custom_emoji"} and notion_id(value.get("id")):
        fields = ("id", "name", "url") if kind == "custom_emoji" else ("id",)
    elif kind == "date" and isinstance(value.get("start"), str):
        fields = ("start", "end", "time_zone")
    elif kind == "template_mention" and value.get("type") in (
        "template_mention_date",
        "template_mention_user",
    ):
        fields = ("type", value["type"])
    else:
        raise UnsafeBlock(f"Mention type cannot be safely written: {kind!r}")
    return {"type": kind, kind: {field: value[field] for field in fields if field in value}}


def writable_rich_text(rich_text: list[Json]) -> list[Json]:
    items: list[Json] = []
    for item in rich_text:
        value = _text(item)
        kind = item.get("type")
        if not isinstance(kind, str) or not isinstance(data := item.get(kind), dict):
            raise UnsafeBlock("Unknown rich text payload")
        if not item.keys() <= {"type", kind, "annotations", "plain_text", "href"}:
            raise UnsafeBlock("Unknown field in rich text")
        annotations = item.get("annotations", {})
        if not isinstance(annotations, dict) or not annotations.keys() <= _ANNOTATIONS.keys():
            raise UnsafeBlock("Unknown rich text annotations")
        if kind == "text":
            link = data.get("link")
            if link is not None and (
                not isinstance(link, dict) or not isinstance(link.get("url"), str)
            ):
                raise UnsafeBlock("Unknown text link format")
            if len(value) > 2000 or (link and len(link["url"]) > 2000):
                raise UnsafeBlock("Text or link exceeds Notion's size limit")
            payload = {"content": value, "link": {"url": link["url"]} if link else None}
        elif kind == "equation" and isinstance(expression := data.get("expression"), str):
            if len(expression) > 1000:
                raise UnsafeBlock("Equation exceeds Notion's size limit")
            payload = {"expression": expression}
        elif kind == "mention":
            payload = _mention_payload(data)
        else:
            raise UnsafeBlock(f"Unknown rich text type: {kind!r}")
        items.append({"type": kind, kind: payload, "annotations": _ANNOTATIONS | annotations})
    return items


def _text_slice(item: Json, start: int, end: int | None = None) -> Json:
    return item | {"text": item["text"] | {"content": item["text"]["content"][start:end]}}


def add_page_mentions(rich_text: list[Json], additions: Sequence[tuple[int, str]]) -> list[Json]:
    items = writable_rich_text(rich_text)
    ends = list(accumulate(len(_text(item)) for item in items))
    used: set[int] = set()
    for offset, page_id in sorted(additions, reverse=True):
        if offset in used or not ends or not 0 < offset <= ends[-1] or not notion_id(page_id):
            raise UnsafeBlock("Invalid citation position or target page")
        used.add(offset)
        index = bisect_left(ends, offset)
        inline = [
            {"type": "text", "text": {"content": " · "}},
            {"type": "mention", "mention": {"type": "page", "page": {"id": page_id}}},
        ]
        if offset == ends[index]:
            items[index + 1 : index + 1] = inline
        else:
            item = items[index]
            if item["type"] != "text":
                raise UnsafeBlock("Cannot split a rich text mention or equation")
            cut = offset - (ends[index - 1] if index else 0)
            items[index : index + 1] = [_text_slice(item, 0, cut), *inline, _text_slice(item, cut)]
    if len(items) > 100:
        raise UnsafeBlock("Updated rich text exceeds Notion's 100-item limit")
    return items


def comparable_rich_text(rich_text: list[Json]) -> list[Json]:
    """Ignore read-only fields and equivalent text run boundaries during a re-read."""
    items: list[Json] = []
    for item in writable_rich_text(rich_text):
        if item["type"] == "text" and items and items[-1]["type"] == "text":
            previous = items[-1]
            if (
                previous["annotations"] == item["annotations"]
                and previous["text"]["link"] == item["text"]["link"]
            ):
                previous["text"]["content"] += item["text"]["content"]
                continue
        items.append(item)
    return items
