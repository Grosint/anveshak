"""The labelling round trip: export a golden set to a spreadsheet, fill it, import it back.

The maintainer labels relevance in a spreadsheet, so the CSV is what they read
and edit, and the imported NAME.jsonl plus NAME.topic.json is what the eval
scripts read. These tests drive the script's commands and check both files.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
FULLTEXT = ROOT / "tests" / "fixtures" / "relevance" / "india_pakistan_border_fulltext.jsonl"

COLUMNS = ["id", "source", "title", "text excerpt", "link", "relevant", "story_id"]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up in sys.modules while building the class.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


label_golden = _load("label_golden")


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


def _write_csv(path: Path, header: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        writer.writerows(rows)


def _golden(tmp_path: Path, items: list[dict], topic: dict | None = None) -> Path:
    path = tmp_path / "set.jsonl"
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items), encoding="utf-8"
    )
    meta = topic or {"name": "Border", "keywords": ["LoC", "BSF"]}
    path.with_suffix(".topic.json").write_text(json.dumps(meta), encoding="utf-8")
    return path


def _item(item_id: str, **fields) -> dict:
    base = {
        "id": item_id,
        "title": f"Title {item_id}",
        "url": f"https://example.org/{item_id}",
        "source_id": "src-1",
        "source": "NDTV",
        "language": "en",
        "relevant": True,
        "story_id": None,
        "text": f"Full text of {item_id}.",
        "translated_text": None,
    }
    base.update(fields)
    return base


class TestExportFromGoldenSet:
    def test_writes_the_agreed_columns_one_row_per_item(self, tmp_path: Path) -> None:
        golden = _golden(tmp_path, [_item("a"), _item("b", source="BBC Hindi")])
        out = tmp_path / "sheet.csv"

        assert label_golden.main(["export", "--golden", str(golden), "--out", str(out)]) == 0

        header, rows = _read_csv(out)
        assert header == COLUMNS
        assert [(r["id"], r["source"], r["title"], r["link"]) for r in rows] == [
            ("a", "NDTV", "Title a", "https://example.org/a"),
            ("b", "BBC Hindi", "Title b", "https://example.org/b"),
        ]
        assert rows[0]["text excerpt"] == "Full text of a."

    def test_relevant_is_empty_even_when_the_set_is_labelled(self, tmp_path: Path) -> None:
        out = tmp_path / "sheet.csv"

        assert label_golden.main(["export", "--golden", str(FULLTEXT), "--out", str(out)]) == 0

        _header, rows = _read_csv(out)
        assert len(rows) == len(_rows(FULLTEXT))
        assert {r["relevant"] for r in rows} == {""}

    def test_story_id_is_drafted_from_the_items_never_from_earlier_labels(
        self, tmp_path: Path
    ) -> None:
        unlabelled = _golden(
            tmp_path,
            [{**item, "relevant": None, "story_id": None} for item in _rows(FULLTEXT)],
            topic=json.loads(FULLTEXT.with_suffix(".topic.json").read_text(encoding="utf-8")),
        )

        drafts = _drafts(FULLTEXT, tmp_path / "labelled")

        assert drafts == _drafts(unlabelled, tmp_path)
        labels = {r["story_id"] for r in _rows(FULLTEXT) if r["story_id"]}
        assert not labels & set(drafts.values())

    def test_excerpt_is_the_opening_of_the_text_on_one_line(self, tmp_path: Path) -> None:
        text = "First line\n\n  second   line. " + "word " * 200
        golden = _golden(tmp_path, [_item("a", text=text)])
        out = tmp_path / "sheet.csv"

        label_golden.main(["export", "--golden", str(golden), "--out", str(out)])

        excerpt = _read_csv(out)[1][0]["text excerpt"]
        assert excerpt.startswith("First line second line. word word")
        assert "\n" not in excerpt
        assert len(excerpt) <= 401
        assert excerpt.endswith("…")


def _drafts(golden: Path, tmp_path: Path) -> dict[str, str]:
    """The story_id the export drafts for each item, by id."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    sheet = tmp_path / "drafts.csv"
    assert label_golden.main(["export", "--golden", str(golden), "--out", str(sheet)]) == 0
    return {row["id"]: row["story_id"] for row in _read_csv(sheet)[1]}


def _together(drafts: dict[str, str], a: str, b: str) -> bool:
    return bool(drafts[a]) and drafts[a] == drafts[b]


# Items of the frozen border set, named by the story the maintainer gave them.
NITISH_SETU = ("196e68f8-956d-43e1-9d76-c0cd65a2be97", "407f4425-0a40-4698-8b48-371873a97917")
MANIPUR_HOOCH = ("14f41326-4cc5-4bdb-a33c-2c0d3cb70026", "69433498-707c-499c-856d-fe92712e8d52")
# The Hindi BBC item and an English The Hindu item of one story.
SIANG_DAM = ("341bbbaa-605a-45fb-974f-6f4db98240b4", "2d5e9aaf-3cbe-44d9-a152-5a3da8faab07")
MALIK_VISIT = "06fbd725-99a5-42d0-890f-fceaf237f93e"


class TestDraftStoryGroups:
    """The export drafts story_id so the maintainer corrects groups, not builds them."""

    def test_known_stories_of_the_border_set_are_drafted_plausibly(self, tmp_path: Path) -> None:
        drafts = _drafts(FULLTEXT, tmp_path)

        assert _together(drafts, *NITISH_SETU)
        assert _together(drafts, *MANIPUR_HOOCH)
        assert _together(drafts, *SIANG_DAM)
        assert not _together(drafts, NITISH_SETU[0], SIANG_DAM[1])
        assert not _together(drafts, MALIK_VISIT, MANIPUR_HOOCH[0])
        assert not _together(drafts, MANIPUR_HOOCH[1], NITISH_SETU[1])


def _fill(sheet: Path, labels: dict[str, tuple[bool, str | None]]) -> None:
    """Fill the sheet the way the maintainer would, from known labels by id."""
    header, rows = _read_csv(sheet)
    for row in rows:
        relevant, story = labels[row["id"]]
        row["relevant"] = "yes" if relevant else "no"
        row["story_id"] = story or ""
    _write_csv(sheet, header, rows)


class TestRoundTrip:
    def test_export_fill_import_reproduces_the_frozen_set_byte_for_byte(
        self, tmp_path: Path
    ) -> None:
        sheet = tmp_path / "border.csv"
        out = tmp_path / "golden" / "border.jsonl"
        label_golden.main(["export", "--golden", str(FULLTEXT), "--out", str(sheet)])
        _fill(sheet, {r["id"]: (r["relevant"], r["story_id"]) for r in _rows(FULLTEXT)})

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0

        assert out.read_bytes() == FULLTEXT.read_bytes()
        assert (
            out.with_suffix(".topic.json").read_bytes()
            == FULLTEXT.with_suffix(".topic.json").read_bytes()
        )


def _exported(tmp_path: Path, ids: list[str]) -> Path:
    golden = _golden(tmp_path, [_item(i) for i in ids])
    sheet = tmp_path / "sheet.csv"
    label_golden.main(["export", "--golden", str(golden), "--out", str(sheet)])
    return sheet


def _edit(sheet: Path, edit: Callable[[list[dict[str, str]]], object]) -> None:
    """Label every row relevant, then apply `edit`.

    `edit` changes the rows in place, or returns a new list of rows to write.
    """
    header, rows = _read_csv(sheet)
    for row in rows:
        row["relevant"] = "yes"
    replaced = edit(rows)
    _write_csv(sheet, header, replaced if isinstance(replaced, list) else rows)


class TestImportRefuses:
    @pytest.mark.parametrize(
        ("edit", "named"),
        [
            (lambda rows: rows[1].update(relevant=""), "relevant is empty on row 3"),
            (lambda rows: rows[1].update(relevant="maybe"), "row 3 (b): relevant 'maybe'"),
            (lambda rows: rows[1].update(id="zz"), "row 3 (zz): unknown id"),
            (
                lambda rows: rows[1].update(story_id="Malik Visit"),
                "row 3 (b): story_id 'Malik Visit'",
            ),
            (lambda rows: [rows[0], rows[1], dict(rows[1])], "row 4 (b): duplicate id"),
            (lambda rows: [rows[0]], "b: no row in the sheet"),
        ],
        ids=["empty", "invalid", "unknown-id", "story-id", "duplicate", "missing"],
    )
    def test_a_bad_row_and_names_it(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        edit: Callable[[list[dict[str, str]]], object],
        named: str,
    ) -> None:
        sheet = _exported(tmp_path, ["a", "b"])
        _edit(sheet, edit)
        out = tmp_path / "golden" / "set.jsonl"

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 1

        assert named in capsys.readouterr().err
        assert not out.exists()
        assert not out.with_suffix(".topic.json").exists()

    def test_names_every_bad_row_not_only_the_first(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sheet = _exported(tmp_path, ["a", "b", "c"])

        def blank_two(rows: list[dict[str, str]]) -> None:
            rows[0]["relevant"] = ""
            rows[2]["relevant"] = "?"

        _edit(sheet, blank_two)

        label_golden.main(["import", "--sheet", str(sheet), "--out", str(tmp_path / "o.jsonl")])

        err = capsys.readouterr().err
        assert "relevant is empty on row 2" in err
        assert "row 4 (c): relevant '?'" in err

    def test_collapses_an_unlabelled_stretch_into_row_ranges(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sheet = _exported(tmp_path, [f"i{n:02d}" for n in range(12)])

        def leave_gaps(rows: list[dict[str, str]]) -> None:
            for index in [0, 1, 2, 3, 5, 9, 10, 11]:
                rows[index]["relevant"] = ""

        _edit(sheet, leave_gaps)

        label_golden.main(["import", "--sheet", str(sheet), "--out", str(tmp_path / "o.jsonl")])

        err = capsys.readouterr().err
        assert "relevant is empty on 8 rows: 2-5, 7, 11-13" in err
        assert len(err.splitlines()) == 2

    def test_a_sheet_missing_a_column(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sheet = _exported(tmp_path, ["a"])
        header, rows = _read_csv(sheet)
        _write_csv(
            sheet,
            [h for h in header if h != "story_id"],
            [{k: v for k, v in r.items() if k != "story_id"} for r in rows],
        )

        assert (
            label_golden.main(["import", "--sheet", str(sheet), "--out", str(tmp_path / "o.jsonl")])
            == 1
        )
        assert "missing column story_id" in capsys.readouterr().err


class TestImportAccepts:
    @pytest.mark.parametrize("value", ["yes", "No", "TRUE", "false", "y", "N", "1", "0"])
    def test_the_usual_spellings_of_a_yes_or_no(self, tmp_path: Path, value: str) -> None:
        sheet = _exported(tmp_path, ["a"])
        _edit(sheet, lambda rows: rows[0].update(relevant=f" {value} "))
        out = tmp_path / "o.jsonl"

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
        assert _rows(out)[0]["relevant"] is (value.lower() in {"yes", "true", "y", "1"})

    def test_extra_columns_the_maintainer_added(self, tmp_path: Path) -> None:
        sheet = _exported(tmp_path, ["a", "b"])
        header, rows = _read_csv(sheet)
        for row in rows:
            row.update(relevant="no", notes="checked")
        rows[0]["story_id"] = rows[1]["story_id"] = "loc-firing"
        _write_csv(sheet, [*header, "notes"], rows)
        out = tmp_path / "o.jsonl"

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
        assert [(r["relevant"], r["story_id"]) for r in _rows(out)] == [
            (False, "loc-firing"),
            (False, "loc-firing"),
        ]
        assert "notes" not in _rows(out)[0]

    def test_a_one_item_story_is_kept_and_reported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sheet = _exported(tmp_path, ["a", "b"])
        _edit(sheet, lambda rows: rows[0].update(story_id="loc-firing"))
        out = tmp_path / "o.jsonl"

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
        assert _rows(out)[0]["story_id"] == "loc-firing"
        assert "loc-firing" in capsys.readouterr().err


class FakePool:
    """Stands in for the asyncpg pool at the database boundary.

    Answers the topic lookup with `topics` and the item query with `items`, and
    records the parameters each query was bound with.
    """

    def __init__(self, topics: list[dict], items: list[dict]) -> None:
        self.topics = topics
        self.items = items
        self.calls: list[tuple[str, tuple]] = []
        self.urls: list[str] = []
        self.closed = False

    async def fetch(self, sql: str, *args: object) -> list[dict]:
        self.calls.append((sql, args))
        return self.topics if sql == label_golden.SQL_FIND_TOPIC else self.items

    async def close(self) -> None:
        self.closed = True


LIVE_URL = "postgresql://u@localhost/anveshak"
TOPIC_ROW = {"id": "t-1", "name": "Cyber Fraud", "keywords": ["UPI fraud", "phishing"]}


def _live_row(item_id: str, **fields) -> dict:
    row = {
        "id": item_id,
        "title": f"Title {item_id}",
        "url": f"https://example.org/{item_id}",
        "source_id": f"src-{item_id}",
        "source": "the420",
        "language": "en",
        "published_at": datetime(2026, 11, 24, 9, 30, tzinfo=UTC),
        "clean_text": f"Full text of {item_id}. " * 100,
        "translated_text": None,
        "content_quality": "ok",
    }
    row.update(fields)
    return row


Live = Callable[[list[dict], list[dict]], "FakePool"]


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[dict], list[dict]], FakePool]:
    """Point the export at a fake pool, as POSTGRES_URL would at a real one."""

    def install(topics: list[dict], items: list[dict]) -> FakePool:
        pool = FakePool(topics, items)

        async def create_pool(url: str) -> FakePool:
            pool.urls.append(url)
            return pool

        monkeypatch.setenv("POSTGRES_URL", LIVE_URL)
        monkeypatch.setattr(label_golden, "create_pool", create_pool)
        return pool

    return install


class TestExportFromLiveTopic:
    def test_writes_the_agreed_columns_for_every_item_of_the_topic(
        self, tmp_path: Path, live: Live
    ) -> None:
        pool = live([TOPIC_ROW], [_live_row("a"), _live_row("b", source="ETCISO", url=None)])
        sheet = tmp_path / "cyber.csv"

        assert label_golden.main(["export", "--topic", "Cyber Fraud", "--out", str(sheet)]) == 0

        header, rows = _read_csv(sheet)
        assert header == COLUMNS
        assert [(r["id"], r["source"], r["link"], r["relevant"], r["story_id"]) for r in rows] == [
            ("a", "the420", "https://example.org/a", "", ""),
            ("b", "ETCISO", "", "", ""),
        ]
        assert pool.urls == [LIVE_URL]
        assert pool.calls[0][1] == ("Cyber Fraud",)
        assert pool.calls[1][1] == ("t-1",)
        assert pool.closed

    def test_round_trip_keeps_text_translation_source_and_publication_time(
        self, tmp_path: Path, live: Live
    ) -> None:
        hindi = "सीमा पर गोलीबारी। " * 80
        live(
            [TOPIC_ROW],
            [
                _live_row("a"),
                _live_row(
                    "b",
                    language="hi",
                    clean_text=hindi,
                    translated_text="Firing on the border. " * 80,
                    published_at=None,
                    source="Amar Ujala",
                ),
                _live_row("c"),
            ],
        )
        sheet = tmp_path / "cyber.csv"
        out = tmp_path / "golden" / "cyber.jsonl"
        label_golden.main(["export", "--topic", "t-1", "--out", str(sheet)])
        _fill(sheet, {"a": (True, "upi-scam"), "b": (True, "upi-scam"), "c": (False, None)})

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0

        rows = {r["id"]: r for r in _rows(out)}
        assert rows["a"]["published_at"] == "2026-11-24T09:30:00+00:00"
        assert rows["a"]["text"] == "Full text of a. " * 100
        assert rows["b"]["published_at"] is None
        assert rows["b"]["text"] == hindi
        assert rows["b"]["translated_text"] == "Firing on the border. " * 80
        assert (rows["b"]["source"], rows["b"]["source_id"]) == ("Amar Ujala", "src-b")
        assert [(r["relevant"], r["story_id"]) for r in rows.values()] == [
            (True, "upi-scam"),
            (True, "upi-scam"),
            (False, None),
        ]
        topic = json.loads(out.with_suffix(".topic.json").read_text(encoding="utf-8"))
        assert (topic["name"], topic["keywords"]) == ("Cyber Fraud", ["UPI fraud", "phishing"])
        assert "t-1" in topic["provenance"]

    def test_imported_set_loads_through_both_evals(
        self, tmp_path: Path, live: Callable[[list[dict], list[dict]], FakePool]
    ) -> None:
        live([TOPIC_ROW], [_live_row("a"), _live_row("b"), _live_row("c")])
        sheet = tmp_path / "cyber.csv"
        out = tmp_path / "golden" / "cyber.jsonl"
        label_golden.main(["export", "--topic", "Cyber Fraud", "--out", str(sheet)])
        _fill(sheet, {"a": (True, "upi-scam"), "b": (True, "upi-scam"), "c": (False, None)})
        label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)])
        eval_clustering = _load("eval_clustering")

        topic, items = eval_clustering.eval_relevance.load_golden(out)
        output = eval_clustering.run(
            out,
            eval_clustering.ClusterConfiguration(
                embedding=eval_clustering.eval_relevance.Configuration(
                    model="fake",
                    encode=lambda texts: np.tile([1.0, 0.0], (len(texts), 1)),
                    max_seq_length=512,
                ),
                # Cosine only: this checks the set loads, not the entity blend.
                entity_blend_weight=0.0,
            ),
            thresholds=[0.9],
            resamples=100,
        )

        assert topic.name == "Cyber Fraud"
        assert [(i.relevant, i.story_id, i.source_id) for i in items] == [
            (True, "upi-scam", "src-a"),
            (True, "upi-scam", "src-b"),
            (False, None, "src-c"),
        ]
        assert "items: 2 (relevant), stories with 2+ items: 1" in output

    def test_keeps_low_quality_items_and_records_the_verdict(
        self, tmp_path: Path, live: Callable[[list[dict], list[dict]], FakePool]
    ) -> None:
        live([TOPIC_ROW], [_live_row("a"), _live_row("b", content_quality="low_quality")])
        sheet = tmp_path / "cyber.csv"
        out = tmp_path / "golden" / "cyber.jsonl"
        label_golden.main(["export", "--topic", "Cyber Fraud", "--out", str(sheet)])
        _fill(sheet, {"a": (True, None), "b": (False, None)})

        label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)])

        assert [(r["id"], r["content_quality"]) for r in _rows(out)] == [
            ("a", "ok"),
            ("b", "low_quality"),
        ]
        assert "low_quality" not in label_golden.SQL_TOPIC_ITEMS

    @pytest.mark.parametrize(
        ("topics", "message"),
        [
            ([], "no topic named or with id 'Cyber Fraud'"),
            ([TOPIC_ROW, {**TOPIC_ROW, "id": "t-2"}], "2 topics named 'Cyber Fraud': t-1, t-2"),
        ],
        ids=["none", "ambiguous"],
    )
    def test_refuses_a_topic_it_cannot_pin(
        self,
        tmp_path: Path,
        live: Callable[[list[dict], list[dict]], FakePool],
        capsys: pytest.CaptureFixture[str],
        topics: list[dict],
        message: str,
    ) -> None:
        live(topics, [_live_row("a")])
        sheet = tmp_path / "cyber.csv"

        assert label_golden.main(["export", "--topic", "Cyber Fraud", "--out", str(sheet)]) == 1
        assert message in capsys.readouterr().err
        assert not sheet.exists()

    def test_refuses_without_postgres_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("POSTGRES_URL", raising=False)

        assert label_golden.main(["export", "--topic", "x", "--out", str(tmp_path / "s.csv")]) == 1
        assert "POSTGRES_URL" in capsys.readouterr().err


class TestExportOnlyListedIds:
    """--ids narrows an export to a chosen set, such as a collection window."""

    def test_keeps_only_the_listed_items_in_sheet_and_snapshot(self, tmp_path: Path) -> None:
        golden = _golden(tmp_path, [_item("a"), _item("b"), _item("c")])
        ids = tmp_path / "ids.txt"
        ids.write_text("c\n\n# window plus backlog\na\n", encoding="utf-8")
        sheet = tmp_path / "sheet.csv"

        assert (
            label_golden.main(
                ["export", "--golden", str(golden), "--ids", str(ids), "--out", str(sheet)]
            )
            == 0
        )

        assert [row["id"] for row in _read_csv(sheet)[1]] == ["a", "c"]
        snapshot = json.loads(label_golden.snapshot_path(sheet).read_text(encoding="utf-8"))
        assert [item["id"] for item in snapshot["items"]] == ["a", "c"]
        assert snapshot["topic"]["provenance"] == "Narrowed to the 2 items listed in ids.txt."

    def test_a_narrowed_export_imports(self, tmp_path: Path) -> None:
        golden = _golden(tmp_path, [_item("a"), _item("b")])
        ids = tmp_path / "ids.txt"
        ids.write_text("b\n", encoding="utf-8")
        sheet = tmp_path / "sheet.csv"
        label_golden.main(
            ["export", "--golden", str(golden), "--ids", str(ids), "--out", str(sheet)]
        )
        _edit(sheet, lambda rows: rows[0].update(relevant="yes"))
        out = tmp_path / "out.jsonl"

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
        assert [item["id"] for item in _rows(out)] == ["b"]

    def test_refuses_an_id_the_source_does_not_hold(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        golden = _golden(tmp_path, [_item("a")])
        ids = tmp_path / "ids.txt"
        ids.write_text("a\nzz\nyy\n", encoding="utf-8")
        sheet = tmp_path / "sheet.csv"

        assert (
            label_golden.main(
                ["export", "--golden", str(golden), "--ids", str(ids), "--out", str(sheet)]
            )
            == 1
        )
        err = capsys.readouterr().err
        assert "2 listed id(s) are not in the set: yy, zz" in err
        assert not sheet.exists()

    def test_refuses_an_empty_list(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        golden = _golden(tmp_path, [_item("a")])
        ids = tmp_path / "ids.txt"
        ids.write_text("# nothing\n", encoding="utf-8")
        sheet = tmp_path / "sheet.csv"

        assert (
            label_golden.main(
                ["export", "--golden", str(golden), "--ids", str(ids), "--out", str(sheet)]
            )
            == 1
        )
        assert "lists no id" in capsys.readouterr().err
        assert not sheet.exists()


class TestExportRefuses:
    def test_a_set_whose_items_carry_no_id(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        item = _item("a")
        del item["id"]
        golden = _golden(tmp_path, [_item("b"), item])
        sheet = tmp_path / "sheet.csv"

        assert label_golden.main(["export", "--golden", str(golden), "--out", str(sheet)]) == 1
        assert "line 2: no id" in capsys.readouterr().err
        assert not sheet.exists()

    def test_a_set_with_a_repeated_id(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        golden = _golden(tmp_path, [_item("a"), _item("b"), _item("a")])

        assert (
            label_golden.main(["export", "--golden", str(golden), "--out", str(tmp_path / "s.csv")])
            == 1
        )
        assert "line 3: id 'a' repeats line 1" in capsys.readouterr().err

    def test_overwriting_a_sheet_that_may_hold_labels(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sheet = _exported(tmp_path, ["a"])
        _edit(sheet, lambda rows: None)
        before = sheet.read_bytes()
        golden = tmp_path / "set.jsonl"

        assert label_golden.main(["export", "--golden", str(golden), "--out", str(sheet)]) == 1
        assert "--force" in capsys.readouterr().err
        assert sheet.read_bytes() == before

        assert (
            label_golden.main(["export", "--golden", str(golden), "--out", str(sheet), "--force"])
            == 0
        )
        assert _read_csv(sheet)[1][0]["relevant"] == ""


def test_import_needs_the_snapshot_written_beside_the_sheet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet = _exported(tmp_path, ["a"])
    label_golden.snapshot_path(sheet).unlink()

    assert (
        label_golden.main(["import", "--sheet", str(sheet), "--out", str(tmp_path / "o.jsonl")])
        == 1
    )
    assert "snapshot.json" in capsys.readouterr().err


def test_a_scraped_cell_cannot_run_as_a_spreadsheet_formula(tmp_path: Path) -> None:
    golden = _golden(
        tmp_path,
        [
            _item("a", title='=HYPERLINK("http://x")', text="+1 call now"),
            _item("b", title="-5 killed", text="@handle wrote"),
            _item("c", title="Plain = title", text="Plain text"),
        ],
    )
    sheet = tmp_path / "sheet.csv"
    label_golden.main(["export", "--golden", str(golden), "--out", str(sheet)])

    rows = _read_csv(sheet)[1]
    assert [(r["title"], r["text excerpt"]) for r in rows] == [
        ('\'=HYPERLINK("http://x")', "'+1 call now"),
        ("'-5 killed", "'@handle wrote"),
        ("Plain = title", "Plain text"),
    ]

    _fill(sheet, {"a": (True, None), "b": (False, None), "c": (False, None)})
    out = tmp_path / "o.jsonl"
    assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
    assert _rows(out)[0]["title"] == '=HYPERLINK("http://x")'


def test_import_does_not_replace_a_golden_set_without_force(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet = _exported(tmp_path, ["a"])
    _edit(sheet, lambda rows: None)
    out = tmp_path / "golden" / "set.jsonl"
    out.parent.mkdir()
    out.write_text("frozen\n", encoding="utf-8")

    assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 1
    assert "--force" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "frozen\n"

    assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out), "--force"]) == 0
    assert _rows(out)[0]["relevant"] is True


MALIK_TITLE = "Pakistan minister Musadik Malik visits Purana Qila during SCO forum in Delhi"
MALIK_TEXT = (
    "Pakistan's minister Musadik Malik toured the Purana Qila on Sunday, a day after he "
    "addressed the SCO Civilisational Dialogue Forum in New Delhi."
)
UNRELATED = [
    ("Monsoon rain floods Chennai streets", "Heavy rain flooded Chennai and Kanchipuram."),
    ("Sensex climbs on HDFC and ICICI gains", "The Sensex rose as HDFC Bank and ICICI rallied."),
    ("Kohli scores century against Australia", "Virat Kohli hit a century in Perth."),
]


def _story_rows(days: list[float]) -> list[dict]:
    """One story told on each of `days` after 20 November, among unrelated items."""
    start = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
    rows = [
        _live_row(
            f"malik-{n}",
            title=MALIK_TITLE,
            clean_text=MALIK_TEXT,
            published_at=start + timedelta(days=day),
        )
        for n, day in enumerate(days)
    ]
    rows += [
        _live_row(f"other-{n}", title=title, clean_text=text, published_at=start)
        for n, (title, text) in enumerate(UNRELATED)
    ]
    return rows


def _live_drafts(tmp_path: Path, live: Live, rows: list[dict]) -> dict[str, str]:
    live([TOPIC_ROW], rows)
    sheet = tmp_path / "live.csv"
    assert label_golden.main(["export", "--topic", "t-1", "--out", str(sheet)]) == 0
    return {row["id"]: row["story_id"] for row in _read_csv(sheet)[1]}


class TestDraftWindow:
    def test_one_story_within_three_days_is_drafted_together(
        self, tmp_path: Path, live: Live
    ) -> None:
        drafts = _live_drafts(tmp_path, live, _story_rows([0, 2.5]))

        assert _together(drafts, "malik-0", "malik-1")

    def test_items_more_than_three_days_apart_are_never_drafted_together(
        self, tmp_path: Path, live: Live
    ) -> None:
        drafts = _live_drafts(tmp_path, live, _story_rows([0, 3.5]))

        assert not _together(drafts, "malik-0", "malik-1")

    def test_a_chain_of_close_items_never_spans_more_than_three_days(
        self, tmp_path: Path, live: Live
    ) -> None:
        drafts = _live_drafts(tmp_path, live, _story_rows([0, 2.5, 5]))

        assert not _together(drafts, "malik-0", "malik-2")
        assert _together(drafts, "malik-0", "malik-1") or _together(drafts, "malik-1", "malik-2")

    def test_one_story_told_twice_a_week_apart_gets_two_draft_ids(
        self, tmp_path: Path, live: Live
    ) -> None:
        drafts = _live_drafts(tmp_path, live, _story_rows([0, 1, 8, 9]))

        first, second = drafts["malik-0"], drafts["malik-2"]
        assert first == drafts["malik-1"] and second == drafts["malik-3"]
        assert first.startswith("draft-") and second == f"{first}-2"

    def test_a_one_off_item_has_an_empty_story_id(self, tmp_path: Path, live: Live) -> None:
        drafts = _live_drafts(tmp_path, live, _story_rows([0, 1]))

        assert [drafts[f"other-{n}"] for n in range(len(UNRELATED))] == ["", "", ""]
        assert drafts["malik-0"].startswith("draft-")


class TestImportOfDrafts:
    def test_refuses_a_draft_group_left_as_drafted(
        self, tmp_path: Path, live: Live, capsys: pytest.CaptureFixture[str]
    ) -> None:
        live([TOPIC_ROW], _story_rows([0, 1]))
        sheet = tmp_path / "live.csv"
        out = tmp_path / "golden" / "live.jsonl"
        assert label_golden.main(["export", "--topic", "t-1", "--out", str(sheet)]) == 0
        _edit(sheet, lambda rows: None)
        draft = _read_csv(sheet)[1][0]["story_id"]

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 1

        err = capsys.readouterr().err
        assert f"story_id {draft!r} on rows 2-3 is a draft" in err
        assert len(err.splitlines()) == 2
        assert not out.exists()

    def test_keeps_a_draft_group_once_the_maintainer_has_named_it(
        self, tmp_path: Path, live: Live
    ) -> None:
        live([TOPIC_ROW], _story_rows([0, 1]))
        sheet = tmp_path / "live.csv"
        out = tmp_path / "golden" / "live.jsonl"
        assert label_golden.main(["export", "--topic", "t-1", "--out", str(sheet)]) == 0

        def name_the_story(rows: list[dict[str, str]]) -> None:
            for row in rows:
                row["story_id"] = row["story_id"] and "malik-visit"

        _edit(sheet, name_the_story)

        assert label_golden.main(["import", "--sheet", str(sheet), "--out", str(out)]) == 0
        assert [r["story_id"] for r in _rows(out)] == [
            "malik-visit",
            "malik-visit",
            None,
            None,
            None,
        ]


TITLES = [
    "Faridabad police freeze accounts of loan app gang",
    "Noida pensioner loses savings to fake courier call",
    "Hyderabad techie duped by crypto trading group",
    "Pune student targeted with sextortion video",
    "Jaipur jeweller hit by SIM swap fraud",
    "Lucknow doctor falls for digital arrest scam",
    "Kochi retiree tricked by electricity bill message",
    "Indore trader loses money to fake GST refund",
    "Patna youth lured by work-from-home task scam",
    "Surat firm paid fake invoice after email spoof",
]
PROMO = "FCRF Launches Certified Chief Risk Officer (CRO) Program for India's Risk Leaders."


def test_a_line_one_source_prints_under_every_article_drafts_no_story(
    tmp_path: Path, live: Live
) -> None:
    start = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
    rows = [
        _live_row(
            f"the420-{n}",
            source="the420",
            source_id="src-the420",
            title=title,
            clean_text=f"{title}. {PROMO} Amar Ujala Network reports police are probing it.",
            published_at=start + timedelta(hours=n),
        )
        for n, title in enumerate(TITLES)
    ]
    rows += [
        _live_row(
            f"other-{n}", source_id=f"src-{n}", title=title, clean_text=text, published_at=start
        )
        for n, (title, text) in enumerate(UNRELATED)
    ]

    drafts = _live_drafts(tmp_path, live, rows)

    assert {drafts[f"the420-{n}"] for n in range(len(TITLES))} == {""}


def test_a_golden_set_mixing_times_with_and_without_an_offset_still_drafts(
    tmp_path: Path,
) -> None:
    items = [
        _item("a", title=MALIK_TITLE, text=MALIK_TEXT, published_at="2026-11-20T06:00:00"),
        _item("b", title=MALIK_TITLE, text=MALIK_TEXT, published_at="2026-11-21T06:00:00+00:00"),
        *(
            _item(f"other-{n}", title=title, text=text, published_at=None)
            for n, (title, text) in enumerate(UNRELATED)
        ),
    ]

    drafts = _drafts(_golden(tmp_path, items), tmp_path)

    assert _together(drafts, "a", "b")
