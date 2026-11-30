from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from html import unescape
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

DOI_IN_TEXT = re.compile(r'\b10\.[0-9]{4,9}(?:/|%2f)[^\s<>"“”\ufffc]+', re.IGNORECASE)
_DOI_IN_PATH = re.compile(r'(?:^|/)(10\.[0-9]{4,9}/[^\s<>"“”\ufffc]+)$', re.IGNORECASE)
_DOI_HOSTS = {"doi.org", "dx.doi.org"}
_WWW_ALIASES = {"nature.com", "science.org", "cell.com", "sciencedirect.com", "ncbi.nlm.nih.gov"}
_TRACKING = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid"}
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


@dataclass(frozen=True)
class ReferenceURL:
    key: str
    doi: str
    is_article: bool


def normalize_title(value: str) -> str:
    title = unicodedata.normalize("NFKC", unescape(value)).casefold()
    title = title.translate(str.maketrans("", "", "'’‘ʼ"))
    return " ".join(
        "".join(
            " " if unicodedata.category(char).startswith("P") else char for char in title
        ).split()
    )


def trim_citation_token(value: str) -> str:
    """Remove punctuation surrounding a URL or DOI in prose."""
    while value:
        trimmed = value.rstrip(".,;:!?。；，")
        for left, right in (("(", ")"), ("[", "]"), ("{", "}")):
            if trimmed.endswith(right) and trimmed.count(right) > trimmed.count(left):
                trimmed = trimmed[:-1]
        if trimmed == value:
            return value
        value = trimmed
    return value


def _http_url(value: str) -> SplitResult | None:
    try:
        parts = urlsplit(unescape(value.strip()))
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
            and parts.password is None
        ):
            if parts.port != 0 and not any(char.isspace() for char in parts.geturl()):
                return parts
    except ValueError:
        pass
    return None


def _doi_from_url(parts: SplitResult) -> str:
    path = unquote(parts.path)
    if parts.hostname == "link.springer.com" and path.startswith("/content/pdf/"):
        path = path.removesuffix(".pdf")
    match = _DOI_IN_PATH.search(path)
    return match[1].casefold() if match else ""


def normalize_doi(value: str) -> str:
    value = re.sub(r"^doi\s*:\s*", "", unescape(value.strip()), flags=re.IGNORECASE)
    value = value.strip('<>"“”')
    if parts := _http_url(value):
        return _doi_from_url(parts)
    value = trim_citation_token(unquote(re.split(r"[?#]", value, maxsplit=1)[0]).strip())
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1]
    match = _DOI_IN_PATH.fullmatch(value)
    return match[1].casefold() if match else ""


def _article_path(host: str, path: str, doi: str) -> tuple[str, str] | None:
    if host in _DOI_HOSTS and doi:
        return "doi.org", f"/{quote(doi, safe='/()_:;+-')}"
    if host == "nature.com":
        match = re.fullmatch(r"/articles/([a-z0-9-]*[0-9][a-z0-9-]*)(?:\.pdf)?/?", path, re.I)
        if match:
            return host, f"/articles/{match[1]}"
    if doi:
        wiley = host == "onlinelibrary.wiley.com" or host.endswith(".onlinelibrary.wiley.com")
        if (host == "science.org" or wiley) and path.startswith("/doi/"):
            return host, f"/doi/{quote(doi, safe='/()_:;+-')}"
        if host == "link.springer.com" and path.startswith(("/article/", "/content/pdf/")):
            return host, f"/article/{quote(doi, safe='/()_:;+-')}"
    if host in {"pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"}:
        prefix = "/pubmed" if host == "ncbi.nlm.nih.gov" else ""
        if match := re.fullmatch(rf"{prefix}/([1-9][0-9]*)/?", path):
            return "pubmed.ncbi.nlm.nih.gov", f"/{match[1]}/"
    if host in {"pmc.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"}:
        prefix = "/pmc" if host == "ncbi.nlm.nih.gov" else ""
        if match := re.fullmatch(rf"{prefix}/articles/(PMC[0-9]+)(?:/pdf/[^/]*)?/?", path, re.I):
            return "pmc.ncbi.nlm.nih.gov", f"/articles/{match[1].upper()}/"
    if host in {"cell.com", "sciencedirect.com", "linkinghub.elsevier.com"}:
        if re.search(r"/(?:article/(?:abs/)?pii|retrieve/pii|fulltext|abstract|pdf)/", path):
            pii = re.sub(
                r"[-()]", "", path.rstrip("/").rsplit("/", 1)[-1].upper().removesuffix(".PDF")
            )
            if re.fullmatch(r"S[0-9]{15}[0-9X]", pii):
                return "sciencedirect.com", f"/science/article/pii/{pii}"
    return None


def parse_reference_url(value: str) -> ReferenceURL | None:
    parts = _http_url(value)
    if parts is None or parts.hostname is None:
        return None
    host = parts.hostname
    default_port = parts.port is None or parts.port == {"http": 80, "https": 443}[parts.scheme]
    doi = _doi_from_url(parts)
    scheme = parts.scheme
    if default_port and host.startswith("www.") and host[4:] in _WWW_ALIASES:
        host = host[4:]

    def normalize_escape(match: re.Match[str]) -> str:
        char = chr(int(match[0][1:], 16))
        return char if char in _UNRESERVED else match[0].upper()

    path = re.sub(r"%[0-9a-fA-F]{2}", normalize_escape, parts.path or "/")
    article = _article_path(host, unquote(path), doi) if default_port else None
    if article:
        host, path = article
        scheme = "https"
    elif not default_port:
        host = f"[{host}]:{parts.port}" if ":" in host else f"{host}:{parts.port}"
    elif ":" in host:
        host = f"[{host}]"

    params = [
        (name, val)
        for name, val in parse_qsl(parts.query, keep_blank_values=True)
        if not name.casefold().startswith("utm_") and name.casefold() not in _TRACKING
    ]
    query = "" if host == "doi.org" and doi else urlencode(sorted(params, key=lambda pair: pair[0]))
    return ReferenceURL(urlunsplit((scheme, host, path, query, "")), doi, bool(article or doi))


def normalize_url(value: str) -> str:
    normalized = parse_reference_url(value)
    return normalized.key if normalized else ""
