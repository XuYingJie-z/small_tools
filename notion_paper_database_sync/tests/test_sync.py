from __future__ import annotations

import csv
import json
import os
from contextlib import chdir
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from notion_literature_sync import cli, sync
from notion_literature_sync.blocks import Citation, writable_rich_text
from notion_literature_sync.matcher import LiteratureIndex, Paper
from notion_literature_sync.normalizer import normalize_doi, normalize_title, normalize_url
from notion_literature_sync.notion_api import Json, NotionAPI, NotionError


def uid(number: int) -> str:
    return str(UUID(int=number))


LAB_SOURCE, LITERATURE_SOURCE, TOGGLE, CITATIONS, WRONG_LINK = map(uid, range(1, 6))
LAB = "Schahram Akbarian"
LAB_PAGE = "4275a9a0-d942-814c-84fd-e7d93a445870"
PAPER_A = "4235a9a0-d942-811f-9ed0-ebea2abf4b57"
PAPER_B = "4235a9a0-d942-81c1-a1ca-d2605d8c1124"
PAPER_C = "4235a9a0-d942-81c6-8c12-e13aa5ff7b0a"
TITLE_A = (
    "Neuron-specific signatures in the chromosomal connectome associated with schizophrenia risk"
)
TITLE_B = "Functional implications of polygenic risk for schizophrenia in human neurons"
TITLE_C = (
    "Downregulated transcription in chromosomal domains of midbrain "
    "dopamine neurons linked to schizophrenia"
)
SCIENCE_DOI = "10.1126/science.aat4311"
SCIENCE_URL = f"https://www.science.org/doi/full/{SCIENCE_DOI}?utm_source=lab"
NATURE_URL = "https://www.nature.com/articles/s41467-025-67959-z"


def text(value: str, url: str | None = None, **annotations: str | bool) -> Json:
    return {
        "type": "text",
        "text": {"content": value, "link": {"url": url} if url else None},
        "plain_text": value,
        "href": url,
        "annotations": annotations,
    }


def page(page_id: str, source: str, **properties: Json) -> Json:
    return {
        "id": page_id,
        "object": "page",
        "in_trash": False,
        "parent": {"type": "data_source_id", "data_source_id": source},
        "properties": properties,
    }


def paper(page_id: str, title: str, url: str, year: int, journal: str) -> Json:
    return page(
        page_id,
        LITERATURE_SOURCE,
        **{
            "Title": {"type": "title", "title": [text(title)]},
            "URL": {"type": "url", "url": url},
            "Year": {"type": "number", "number": year},
            "Journal": {"type": "select", "select": {"name": journal}},
        },
    )


class FakeNotion(NotionAPI):
    def __init__(self, directory: Path) -> None:
        self.pages = {
            LAB_PAGE: page(LAB_PAGE, LAB_SOURCE, PI={"type": "title", "title": [text(LAB)]}),
            PAPER_A: paper(PAPER_A, TITLE_A, f"https://doi.org/{SCIENCE_DOI}", 2018, "Science"),
            PAPER_B: paper(PAPER_B, TITLE_B, NATURE_URL, 2025, "Nature Communications"),
        }
        self.blocks = {
            TOGGLE: self.block(TOGGLE, "toggle", [text("Representative papers")], LAB_PAGE),
            CITATIONS: self.block(
                CITATIONS,
                "numbered_list_item",
                [
                    text("2018 | Science — ", bold=True),
                    text(TITLE_A[:15], SCIENCE_URL, color="blue"),
                    text(TITLE_A[15:], SCIENCE_URL, italic=True),
                    text("\n2025 | Nature Communications — "),
                    text(TITLE_B, NATURE_URL + ".pdf#Sec2"),
                    text(f"\nAgain (DOI: {SCIENCE_DOI})."),
                    text("\n"),
                    text(TITLE_C, "https://www.nature.com/articles/s41467-026-71281-7"),
                    text("\nLab Website", "https://example.edu/people/akbarian"),
                ],
                TOGGLE,
            ),
            WRONG_LINK: self.block(
                WRONG_LINK,
                "paragraph",
                [
                    text(TITLE_A, SCIENCE_URL),
                    text(" · "),
                    {"type": "mention", "mention": {"type": "page", "page": {"id": PAPER_B}}},
                ],
                CITATIONS,
            ),
        }
        self.blocks[CITATIONS]["numbered_list_item"]["list_start_index"] = 7
        self.writes: list[tuple[str, Json]] = []
        self.directory = directory
        self.interrupt_after_write = False
        self.incomplete_index = False

    @staticmethod
    def block(block_id: str, kind: str, parts: list[Json], parent: str) -> Json:
        parent_type = "page_id" if parent == LAB_PAGE else "block_id"
        return {
            "id": block_id,
            "type": kind,
            "object": "block",
            "in_trash": False,
            "parent": {"type": parent_type, parent_type: parent},
            "has_children": block_id in {TOGGLE, CITATIONS},
            kind: {"rich_text": parts, "color": "gray"},
        }

    def _request(self, method: str, path: str, body: Json | None = None) -> Json:
        parsed = urlsplit(path)
        resource, item_id, *tail = parsed.path.strip("/").split("/")
        if method == "POST" and resource == "data_sources" and tail == ["query"]:
            assert body and body["archive_status"] == "active"
            results = [
                row for row in self.pages.values() if row["parent"]["data_source_id"] == item_id
            ]
            start = int(body.get("start_cursor", "0"))
            response = self.listing(results, start)
            if self.incomplete_index and item_id == LITERATURE_SOURCE and start > 0:
                response["request_status"] = {"type": "incomplete"}
            return response
        if method == "GET" and resource == "blocks" and tail == ["children"]:
            results = [
                block for block in self.blocks.values() if item_id in block["parent"].values()
            ]
            start = int(parse_qs(parsed.query).get("start_cursor", ["0"])[0])
            return self.listing(results, start)
        if method == "GET" and resource == "blocks" and not tail:
            return deepcopy(self.blocks[item_id])
        if method == "GET" and resource == "pages" and not tail:
            return deepcopy(self.pages[item_id])
        if method == "PATCH" and resource == "blocks" and not tail:
            assert body and item_id == CITATIONS
            assert list(self.directory.glob(f"backups/*/{item_id}.json"))
            kind = self.blocks[item_id]["type"]
            assert body.keys() == {kind} and body[kind].keys() == {"rich_text"}
            self.writes.append((item_id, deepcopy(body)))
            self.blocks[item_id][kind].update(body[kind])
            if self.interrupt_after_write:
                raise NotionError("Simulated timeout", retryable=True)
            return deepcopy(self.blocks[item_id])
        raise AssertionError(f"Unexpected API call {method} {path}")

    @staticmethod
    def listing(results: list[Json], start: int) -> Json:
        more = start + 1 < len(results)
        return {
            "results": deepcopy(results[start : start + 1]),
            "has_more": more,
            "next_cursor": str(start + 1) if more else None,
        }


class TestSync(TestCase):
    def _temp_dir(self) -> Path:
        directory = self.enterContext(TemporaryDirectory(dir=os.getenv("NOTION_SYNC_TEST_TMP")))
        return Path(directory)

    def test_normalization_and_matches(self) -> None:
        tmp_path = self._temp_dir()
        for value in (
            SCIENCE_URL,
            " DOI:10.1126%2FScience.AAT4311 ",
            "https://dx.doi.org/" + SCIENCE_DOI,
        ):
            assert normalize_doi(value) == SCIENCE_DOI
        for left, right in (
            (NATURE_URL + ".pdf#Methods", NATURE_URL + "?utm_source=lab"),
            ("https://www.ncbi.nlm.nih.gov/pubmed/1234", "https://pubmed.ncbi.nlm.nih.gov/1234/"),
            (
                "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1234/",
                "https://pmc.ncbi.nlm.nih.gov/articles/PMC1234",
            ),
            (
                "https://www.cell.com/cell/fulltext/S0092-8674(21)01411-5",
                "https://www.sciencedirect.com/science/article/pii/S0092867421014115",
            ),
            (
                "https://link.springer.com/content/pdf/10.1007/s12345-019-0123-4.pdf",
                "https://link.springer.com/article/10.1007/s12345-019-0123-4",
            ),
            (
                "https://onlinelibrary.wiley.com/doi/full/10.1111/ABC.123",
                "https://onlinelibrary.wiley.com/doi/10.1111/abc.123",
            ),
        ):
            assert normalize_url(left) == normalize_url(right)
        assert not normalize_doi("https://www.cell.com/cell/fulltext/S0092-8674(21)01411-5")
        assert normalize_url(NATURE_URL + "?article=2&amp;utm_source=lab#S2").endswith("?article=2")
        assert (
            normalize_title("The &quot;Gene–Network&quot; in Cafe\u0301’s cells")
            == "the gene network in cafés cells"
        )

        api = FakeNotion(tmp_path)
        first, second = (Paper.from_page(api.pages[key]) for key in (PAPER_A, PAPER_B))
        assert first is not None and second is not None
        index = LiteratureIndex([first, second])
        for citation, method, target in (
            (Citation(1, doi=SCIENCE_DOI), "doi_exact", first),
            (Citation(1, url_key=normalize_url(NATURE_URL + ".pdf")), "url_exact", second),
            (Citation(1, title=TITLE_A.replace("-", "–")), "title_exact", first),
        ):
            result = index.match(citation)
            assert (result.method, result.paper) == (method, target)
        fuzzy = index.match(Citation(1, title=TITLE_B.replace("implications", "implicatons")))
        assert fuzzy.paper is None and fuzzy.candidates[0].page_id == PAPER_B
        assert index.match(Citation(1, doi=SCIENCE_DOI, title=TITLE_B)).conflict

        duplicate = replace(first, page_id=uid(12), year=2020)
        duplicates = LiteratureIndex([first, duplicate])
        assert len(duplicates.match(Citation(1, doi=SCIENCE_DOI)).candidates) == 2
        assert duplicates.match(Citation(1, title=TITLE_A, year=2018)).paper == first

    def test_preview_apply_and_repeat(self) -> None:
        tmp_path = self._temp_dir()
        api = FakeNotion(tmp_path)
        self.enterContext(chdir(tmp_path))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        Path(".env").write_text(
            'NOTION_TOKEN="file-token" # test\n'
            f"LAB_DATA_SOURCE_ID={LAB_SOURCE}\n"
            f"LITERATURE_DATA_SOURCE_ID={LITERATURE_SOURCE}\n",
            encoding="utf-8",
        )
        client = self.enterContext(mock.patch.object(cli, "NotionAPI", return_value=api))

        original = deepcopy(api.blocks[CITATIONS])
        assert cli.main(["--lab", LAB, "--report", "reports/preview.json"]) == 0
        client.assert_called_once_with("file-token")
        preview = json.loads(Path("reports/preview.json").read_text())
        assert preview["summary"]["planned_mentions"] == 3
        assert preview["summary"]["conflicts"] == 1
        assert preview["summary"]["unmatched"] == 1
        assert preview["summary"]["citations"] == 5
        assert preview["summary"]["literature_entries"] == 2
        assert not api.writes and not Path("backups").exists()

        os.environ["NOTION_TOKEN"] = "exported-token"
        assert cli.main(["--lab", LAB, "--apply", "--report", "reports/applied.csv"]) == 0
        client.assert_called_with("exported-token")
        with Path("reports/applied.csv").open(newline="") as report_file:
            assert sum(row["status"] == "applied" for row in csv.DictReader(report_file)) == 3
        block_id, payload = api.writes[0]
        assert block_id == CITATIONS and len(api.writes) == 1
        original_parts = original["numbered_list_item"]["rich_text"]
        parts = payload["numbered_list_item"]["rich_text"]
        assert parts[:3] == writable_rich_text(original_parts[:3])
        assert parts[3]["text"]["content"] == " · "
        assert parts[4] == {"type": "mention", "mention": {"type": "page", "page": {"id": PAPER_A}}}
        assert [item["mention"]["page"]["id"] for item in parts if item["type"] == "mention"] == [
            PAPER_A,
            PAPER_B,
            PAPER_A,
        ]
        assert api.blocks[CITATIONS]["numbered_list_item"]["list_start_index"] == 7
        assert api.blocks[CITATIONS]["has_children"]
        backup = json.loads(next(Path("backups").glob("*/*.json")).read_text())
        assert backup["before"] == original and backup["after"] == payload

        repeat = sync.run_sync(api, LAB_SOURCE, LITERATURE_SOURCE, apply=True)
        assert repeat.summary()["added_mentions"] == 0 and len(api.writes) == 1
        assert repeat.summary()["already_linked"] == 3
        api.pages[PAPER_C] = paper(
            PAPER_C,
            TITLE_C,
            "https://doi.org/10.1038/s41467-026-71281-7",
            2026,
            "Nature Communications",
        )
        new = sync.run_sync(api, LAB_SOURCE, LITERATURE_SOURCE, apply=True)
        assert new.summary()["added_mentions"] == 1 and len(api.writes) == 2
        assert any(
            row.status == "applied" and row.matched_literature_page_id == PAPER_C
            for row in new.rows
        )

    def test_write_checks(self) -> None:
        for condition in ("edited", "backup_error", "incomplete", "interrupted"):
            with self.subTest(condition=condition):
                self._check_write(condition)

    def _check_write(self, condition: str) -> None:
        tmp_path = self._temp_dir()
        api = FakeNotion(tmp_path)
        backup_dir = tmp_path / "backups"
        if condition == "edited":
            get_block = api.get_block

            def edited_block(block_id: str) -> Json:
                block = get_block(block_id)
                block["numbered_list_item"]["rich_text"].append(text("Edited by a person"))
                return block

            self.enterContext(mock.patch.object(api, "get_block", edited_block))
        elif condition == "backup_error":
            backup_dir.touch()
        elif condition == "incomplete":
            api.incomplete_index = True
        else:
            api.interrupt_after_write = True
            self.enterContext(mock.patch.object(sync, "wait_to_retry", return_value=None))

        report = sync.run_sync(
            api, LAB_SOURCE, LITERATURE_SOURCE, apply=True, backup_dir=backup_dir
        )
        summary = report.summary()
        if condition == "interrupted":
            assert len(api.writes) == 1 and summary["added_mentions"] == 3
        else:
            assert not api.writes and summary["added_mentions"] == 0
            if condition == "edited":
                assert any("changed after scanning" in row.error_message for row in report.rows)
            elif condition == "backup_error":
                assert summary["local_errors"] == 1
            else:
                assert summary["api_errors"] == 1 and not summary["lab_pages"]
