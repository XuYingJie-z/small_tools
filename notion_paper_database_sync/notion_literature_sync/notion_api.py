from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

Json = dict[str, Any]
NOTION_VERSION = "2026-03-11"
ATTEMPTS = 4
_LOG = logging.getLogger(__name__)


class NotionError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        retry_after: int = 0,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


def notion_id(value: object) -> str:
    try:
        return str(UUID(value)) if isinstance(value, str) else ""
    except ValueError:
        return ""


def is_inactive(item: Json) -> bool:
    return any(item.get(key) is True for key in ("in_trash", "is_archived", "archived"))


def is_source_page(page: Json, source_id: str) -> bool:
    parent = page.get("parent")
    return (
        page.get("object") == "page"
        and bool(notion_id(page.get("id")))
        and not is_inactive(page)
        and isinstance(parent, dict)
        and parent.get("type") == "data_source_id"
        and notion_id(parent.get("data_source_id")) == source_id
    )


def wait_to_retry(error: NotionError, attempt: int) -> None:
    delay = max(error.retry_after, 2**attempt)
    _LOG.warning("%s. Retrying in %s s", error, delay)
    time.sleep(delay)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NotionAPI:
    def __init__(self, token: str, *, timeout: float = 25.0) -> None:
        self._token = token
        self._timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def _request(self, method: str, path: str, body: Json | None = None) -> Json:
        request = Request(
            f"https://api.notion.com/v1{path}",
            data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method=method,
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                payload = json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    body = json.loads(exc.read(8192))
                except (ValueError, OSError, HTTPException):
                    body = None
            code, message = "", ""
            if isinstance(body, dict):
                code = str(body.get("code", ""))
                message = str(body.get("message", ""))
            detail = f"{' ' + code if code else ''}{'. ' + message if message else ''}"
            detail = " ".join(detail.replace(self._token, "[redacted]").splitlines())[:400]
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            raise NotionError(
                f"Notion HTTP {exc.code}{detail}",
                status=exc.code,
                retryable=exc.code == 429 or 500 <= exc.code < 600,
                retry_after=int(retry_after) if retry_after.isdecimal() else 0,
            ) from None
        except (URLError, OSError, HTTPException, ValueError) as exc:
            raise NotionError(
                f"Notion request failed ({type(exc).__name__})", retryable=True
            ) from None
        if not isinstance(payload, dict):
            raise NotionError("Notion returned an unexpected response", retryable=True)
        return payload

    def _read(self, method: str, path: str, body: Json | None = None) -> Json:
        for attempt in range(ATTEMPTS):
            try:
                return self._request(method, path, body)
            except NotionError as exc:
                if not exc.retryable or attempt == ATTEMPTS - 1:
                    raise
                wait_to_retry(exc, attempt)
        raise AssertionError("Unreachable")

    def _paginate(self, path: str, body: Json | None = None) -> Iterator[Json]:
        options: Json = {"page_size": 100}
        cursors: set[str] = set()
        while True:
            page = (
                self._read("GET", f"{path}?{urlencode(options)}")
                if body is None
                else self._read("POST", path, body | options)
            )
            request_status = page.get("request_status")
            if isinstance(request_status, dict) and request_status.get("type") == "incomplete":
                reason = request_status.get("incomplete_reason", "unknown")
                raise NotionError(f"Notion returned an incomplete listing ({reason})")
            results = page.get("results")
            has_more = page.get("has_more")
            if not isinstance(results, list) or not isinstance(has_more, bool):
                raise NotionError("Notion returned an invalid paginated response")
            if any(not isinstance(item, dict) for item in results):
                raise NotionError("Notion returned an invalid result in a paginated response")
            yield from results
            if not has_more:
                return
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise NotionError("Notion pagination cursor is missing or repeated")
            cursors.add(cursor)
            options["start_cursor"] = cursor

    def query_pages(self, source_id: str, *, title: str | None = None) -> Iterator[Json]:
        body: Json = {"result_type": "page", "archive_status": "active"}
        if title is not None:
            body["filter"] = {"property": "PI", "title": {"equals": title}}
        return self._paginate(f"/data_sources/{notion_id(source_id)}/query", body)

    def list_children(self, block_id: str) -> Iterator[Json]:
        return self._paginate(f"/blocks/{notion_id(block_id)}/children")

    def get_block(self, block_id: str) -> Json:
        return self._read("GET", f"/blocks/{notion_id(block_id)}")

    def get_page(self, page_id: str) -> Json:
        return self._read("GET", f"/pages/{notion_id(page_id)}")

    def update_block(self, block_id: str, payload: Json) -> None:
        # Only the caller can check that a write is still safe to retry.
        self._request("PATCH", f"/blocks/{notion_id(block_id)}", payload)
