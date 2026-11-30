from __future__ import annotations

import json
import logging
import os
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .blocks import (
    WRITABLE_BLOCK_TYPES,
    UnsafeBlock,
    add_page_mentions,
    comparable_rich_text,
    extract_citations,
)
from .matcher import Candidate, LiteratureIndex, Paper, page_title
from .notion_api import (
    ATTEMPTS,
    Json,
    NotionAPI,
    NotionError,
    is_inactive,
    is_source_page,
    notion_id,
    wait_to_retry,
)

_LOG = logging.getLogger(__name__)
_EXCLUDED_SUBTREES = {"synced_block", "child_page", "child_database"}


@dataclass
class ReportRow:
    lab_name: str = ""
    lab_page_id: str = ""
    block_id: str = ""
    citation_offset: int | None = None
    citation_title: str = ""
    citation_url: str = ""
    extracted_doi: str = ""
    matched_literature_title: str = ""
    matched_literature_page_id: str = ""
    match_method: str = ""
    match_score: float | None = None
    action: str = "skip"
    status: str = "skipped"
    error_message: str = ""
    candidates: tuple[Candidate, ...] = ()
    existing_page_ids: tuple[str, ...] = ()
    backup_file: str = ""


@dataclass
class SyncReport:
    mode: str
    rows: list[ReportRow] = field(default_factory=list)
    lab_pages: int = 0
    literature_entries: int = 0
    indexed_literature_entries: int = 0
    api_errors: int = 0
    local_errors: int = 0

    def summary(self) -> dict[str, int]:
        citations = [row for row in self.rows if row.citation_offset is not None]
        methods = Counter(row.match_method for row in citations)
        statuses = Counter(row.status for row in citations)
        return {
            "lab_pages": self.lab_pages,
            "literature_entries": self.literature_entries,
            "indexed_literature_entries": self.indexed_literature_entries,
            "citations": len(citations),
            "doi_exact": methods["doi_exact"],
            "url_exact": methods["url_exact"],
            "title_exact": methods["title_exact"],
            "fuzzy_candidates": sum(
                len(row.candidates) for row in citations if row.match_method == "title_fuzzy"
            ),
            "already_linked": statuses["already_linked"],
            "planned_mentions": statuses["planned"],
            "added_mentions": statuses["applied"],
            "unmatched": statuses["unmatched"] + statuses["review"],
            "conflicts": statuses["conflict"],
            "skipped_blocks": len(
                {row.block_id for row in self.rows if row.status == "skipped" and row.block_id}
            ),
            "api_errors": self.api_errors,
            "local_errors": self.local_errors,
        }

    def issue(self, status: str, message: str, **location: str) -> None:
        self.rows.append(ReportRow(status=status, error_message=message, **location))
        if status == "api_error":
            self.api_errors += 1
        elif status == "error":
            self.local_errors += 1
        log = _LOG.info if status == "skipped" else _LOG.warning
        log("%s %s", location.get("block_id") or location.get("lab_page_id") or "Sync", message)


@dataclass
class _BlockPlan:
    block: Json
    payload: Json
    rows: list[ReportRow]


def _walk_blocks(
    api: NotionAPI, report: SyncReport, lab_name: str, lab_page_id: str
) -> Iterator[Json]:
    pending = [lab_page_id]
    seen = {lab_page_id}
    while pending:
        parent_id = pending.pop()
        try:
            for block in api.list_children(parent_id):
                block_id = notion_id(block.get("id"))
                block_type = block.get("type")
                location = {"lab_name": lab_name, "lab_page_id": lab_page_id, "block_id": block_id}
                if not block_id or not isinstance(block_type, str):
                    report.issue("api_error", "Invalid block in the children response", **location)
                    continue
                if block_id in seen:
                    report.issue("api_error", "Repeated block in the Lab tree", **location)
                    continue
                seen.add(block_id)
                if is_inactive(block):
                    report.issue("skipped", "Block is archived or trashed", **location)
                    continue
                if block_type in _EXCLUDED_SUBTREES:
                    report.issue("skipped", f"Excluded subtree of type {block_type}", **location)
                    continue
                if block.get("has_children") is True:
                    pending.append(block_id)
                yield block
        except NotionError as exc:
            report.issue(
                "api_error",
                str(exc),
                lab_name=lab_name,
                lab_page_id=lab_page_id,
                block_id=parent_id if parent_id != lab_page_id else "",
            )


def _plan_block(
    block: Json, report: SyncReport, index: LiteratureIndex, lab_name: str, lab_page_id: str
) -> _BlockPlan | None:
    block_id = notion_id(block["id"])
    kind = block["type"]
    body = block.get(kind)
    location = {"lab_name": lab_name, "lab_page_id": lab_page_id, "block_id": block_id}
    rich_text = body.get("rich_text") if isinstance(body, dict) else None
    if kind not in WRITABLE_BLOCK_TYPES:
        if kind == "unsupported" or (
            isinstance(body, dict) and (rich_text or body.get("cells") or body.get("caption"))
        ):
            report.issue("skipped", f"Cannot safely update {kind} content", **location)
        return None
    if not isinstance(rich_text, list):
        report.issue("skipped", "Missing or invalid rich_text", **location)
        return None
    try:
        citations = extract_citations(rich_text, index.by_url.keys(), index.by_title.keys())
    except UnsafeBlock as exc:
        report.issue("skipped", str(exc), **location)
        return None

    planned: list[ReportRow] = []
    for citation in citations:
        match = index.match(citation)
        paper = match.paper
        row = ReportRow(
            **location,
            citation_offset=citation.offset,
            citation_title=citation.title,
            citation_url=citation.url,
            extracted_doi="; ".join(filter(None, (citation.doi, citation.other_doi))),
            matched_literature_title=paper.title if paper else "",
            matched_literature_page_id=paper.page_id if paper else "",
            match_method=match.method,
            match_score=match.candidates[0].score if match.method == "title_fuzzy" else None,
            candidates=match.candidates,
            existing_page_ids=citation.mentions,
        )
        report.rows.append(row)
        if match.conflict:
            row.status, row.action, row.error_message = "conflict", "review", match.conflict
        elif paper is None:
            if match.candidates:
                row.status, row.action = "review", "review"
            else:
                row.status = "unmatched"
        elif citation.mentions and set(citation.mentions) != {paper.page_id}:
            row.status, row.action = "conflict", "review"
            row.error_message = "An adjacent Page Mention points to a different or unknown page"
        elif citation.mentions:
            row.status = "already_linked"
        else:
            row.status, row.action = "planned", "add_mention"
            planned.append(row)

    if not planned:
        return None
    try:
        updated = add_page_mentions(
            rich_text,
            [
                (row.citation_offset, row.matched_literature_page_id)
                for row in planned
                if row.citation_offset is not None
            ],
        )
        payload = {kind: {"rich_text": updated}}
        if len(json.dumps(payload, ensure_ascii=False).encode()) > 500_000:
            raise UnsafeBlock("Updated block exceeds Notion's payload size limit")
    except UnsafeBlock as exc:
        for row in planned:
            row.status, row.action, row.error_message = "skipped", "skip", str(exc)
        _LOG.info("%s %s", block_id, exc)
        return None
    return _BlockPlan(block, payload, planned)


def _backup(plan: _BlockPlan, current: Json, path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(
            {
                "lab_page_id": plan.rows[0].lab_page_id,
                "block_id": current["id"],
                "before": current,
                "after": plan.payload,
            },
            output,
            ensure_ascii=False,
            indent=2,
        )
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    for row in plan.rows:
        row.backup_file = str(path)


def _apply_block(
    api: NotionAPI, plan: _BlockPlan, index: LiteratureIndex, source_id: str, backup_path: Path
) -> str:
    block_id, kind = notion_id(plan.block["id"]), plan.block["type"]
    before = comparable_rich_text(plan.block[kind]["rich_text"])
    after = comparable_rich_text(plan.payload[kind]["rich_text"])
    targets = dict.fromkeys(row.matched_literature_page_id for row in plan.rows)
    last_error: NotionError | None = None
    for attempt in range(ATTEMPTS + 1):
        if attempt < ATTEMPTS:
            for page_id in targets:
                page = api.get_page(page_id)
                if (
                    not is_source_page(page, source_id)
                    or Paper.from_page(page) != index.by_id[page_id]
                ):
                    raise UnsafeBlock(
                        f"Target Literature page changed or left the data source: {page_id}"
                    )
        current = api.get_block(block_id)
        body = current.get(kind)
        if (
            notion_id(current.get("id")) != block_id
            or current.get("type") != kind
            or is_inactive(current)
            or current.get("parent") != plan.block.get("parent")
            or not isinstance(body, dict)
            or not isinstance(body.get("rich_text"), list)
        ):
            raise UnsafeBlock("Block was moved, removed, or changed type after scanning")
        actual = comparable_rich_text(body["rich_text"])
        if actual == after:
            return "applied" if last_error and last_error.status != 429 else "already_linked"
        if actual != before:
            raise UnsafeBlock("Block rich_text changed after scanning")
        if attempt == ATTEMPTS:
            assert last_error is not None
            raise last_error
        if attempt == 0:
            _backup(plan, current, backup_path)
        try:
            api.update_block(block_id, plan.payload)
        except NotionError as exc:
            if not exc.retryable:
                raise
            last_error = exc
            if attempt < ATTEMPTS - 1:
                wait_to_retry(exc, attempt)
            elif exc.status == 429:
                raise
        else:
            return "applied"
    raise AssertionError("Unreachable")


def run_sync(
    api: NotionAPI,
    lab_source_id: str,
    literature_source_id: str,
    *,
    lab: str | None = None,
    apply: bool = False,
    backup_dir: Path = Path("backups"),
) -> SyncReport:
    """Scan both sources and return an auditable result. Dry-run is the default."""
    report = SyncReport("apply" if apply else "dry-run")
    lab_source_id = notion_id(lab_source_id)
    literature_source_id = notion_id(literature_source_id)
    if not lab_source_id or not literature_source_id or lab_source_id == literature_source_id:
        report.issue("error", "Configure distinct Lab and Literature data source UUIDs")
        return report

    papers: list[Paper] = []
    try:
        for page in api.query_pages(literature_source_id):
            report.literature_entries += 1
            if is_inactive(page):
                continue
            if not is_source_page(page, literature_source_id):
                raise NotionError(
                    "Unexpected page or parent in the Literature data source response"
                )
            if paper := Paper.from_page(page):
                papers.append(paper)
        index = LiteratureIndex(papers)
        report.indexed_literature_entries = len(index.by_id)
        labs = list(api.query_pages(lab_source_id, title=lab))
    except (NotionError, ValueError) as exc:
        report.issue("api_error", str(exc))
        return report

    _LOG.info("Indexed %d of %d Literature pages", len(index.by_id), report.literature_entries)
    seen_labs: set[str] = set()
    plans: list[_BlockPlan] = []
    for page in labs:
        if is_inactive(page):
            continue
        if not is_source_page(page, lab_source_id):
            report.issue("api_error", "Unexpected page or parent in the Lab data source response")
            continue
        lab_page_id = notion_id(page["id"])
        lab_name = page_title(page, "PI")
        if lab_page_id in seen_labs or (lab is not None and lab_name != lab):
            continue
        seen_labs.add(lab_page_id)
        report.lab_pages += 1
        for block in _walk_blocks(api, report, lab_name, lab_page_id):
            if plan := _plan_block(block, report, index, lab_name, lab_page_id):
                plans.append(plan)
    if lab and not report.lab_pages:
        report.issue("error", f"No accessible active Lab page matched {lab!r}")
    if not apply:
        return report

    run_dir = backup_dir / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:12]}"
    for plan in plans:
        block_id = notion_id(plan.block["id"])
        try:
            status = _apply_block(
                api, plan, index, literature_source_id, run_dir / f"{block_id}.json"
            )
        except UnsafeBlock as exc:
            status, message = "conflict", str(exc)
        except NotionError as exc:
            status, message = ("conflict" if exc.status == 409 else "api_error"), str(exc)
            report.api_errors += 1
        except OSError as exc:
            status, message = "backup_error", f"Could not save backup: {exc}"
            report.local_errors += 1
        else:
            message = ""
        for row in plan.rows:
            row.status, row.error_message = status, message
            if status != "applied":
                row.action = "review" if status == "conflict" else "skip"
        if message:
            _LOG.warning("%s %s", block_id, message)
    return report
