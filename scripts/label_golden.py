#!/usr/bin/env python3
"""Label a golden set in a spreadsheet, then import the labels back - #96, #100.

The relevance and clustering evals read a golden set: NAME.jsonl, one item per
line, and NAME.topic.json with the Topic's name and keywords. Labelling 300
items is faster in a spreadsheet, where the maintainer can sort by title and
spot stories, so this script moves a set out to a CSV and back.

export writes NAME.csv with the columns id, source, title, text excerpt, link,
relevant and story_id, from an existing golden set or from the live Content
Items of a Topic. relevant is always empty, even when the set being exported
is already labelled, so the maintainer labels relevance blind and no earlier
label or model leads them. story_id holds a draft story group from draft_stories.py,
built from the items alone and never from an earlier label: items whose titles
and named entities overlap, published within about three days of each other.
Every draft id starts with "draft-", and an item alike to no other gets none.
The draft is for correcting, not for keeping. Beside the sheet it writes
NAME.snapshot.json, which holds the Topic and every item whole, with relevant
and story_id set to null. A scraped cell that opens with =, +, -, @ or a
control character is written with a leading apostrophe, so the spreadsheet
shows it as text rather than running it as a formula. Export will not replace
a sheet or snapshot already there, since it may hold labels, unless --force.
--ids FILE narrows the export to the items listed there, one id per line, so a
set bounded by a collection window or a named subject is exported whole and
nothing else; drafts are built among those items only. A listed id the source
does not hold is refused, never skipped.

import reads the filled sheet and its snapshot and writes NAME.jsonl plus
NAME.topic.json. Every field of an item comes from the snapshot except the two
the sheet decides, so full text, translation, Source and Publication Time
survive although the sheet carries only an excerpt, and an exported set filled
with its own labels imports byte for byte. Edits to any other column are
ignored. The import refuses the whole sheet, writing nothing, when any row has
an empty or unreadable relevant value, an unknown or repeated id, or a
story_id that is not lower-case words joined by hyphens, or when an item of
the snapshot has no row; every offending row is named by its spreadsheet row
number. It refuses a story_id still starting with "draft-" too, so a drafted
group reaches a golden set only once the maintainer has checked and renamed
it. A story_id on one item only is kept, since
the evals treat it as a one-off, and reported in case it is a typo. Import
will not replace a golden set already there, since it may be frozen, unless
--force.

    uv run python scripts/label_golden.py export \\
        --golden tests/fixtures/relevance/india_pakistan_border_fulltext.jsonl \\
        --out /tmp/labelling/border.csv

    POSTGRES_URL=postgresql://anveshak:...@localhost:5433/anveshak \\
        uv run python scripts/label_golden.py export \\
        --topic "Cyber Fraud" --out /tmp/labelling/cyber_fraud.csv

    uv run python scripts/label_golden.py import \\
        --sheet /tmp/labelling/cyber_fraud.csv \\
        --out tests/fixtures/relevance/cyber_fraud.jsonl

prelabel asks the deployment's model for its own relevance verdict on every
item of a sheet's snapshot, and writes NAME.prelabels.json beside the sheet;
see prelabel_relevance.py. Run it while or before you label, but do not open
the file until you have imported: the verdicts are there to catch your misses
afterwards, never to lead you, and the terminal shows only progress. Export
and import never read the file, so no verdict reaches the sheet, the snapshot
or the golden set. The model is whichever provider the LLM settings resolve
to through the cloud guard: local Ollama (OLLAMA_HOST, OLLAMA_MODEL), or the
cloud model where LLM_CLOUD_ENABLED is permitted for ENVIRONMENT. Pass
--env-file .env to use the deployment's settings; a variable set in the
environment wins over the file. Do not source .env in a shell instead: the
shell strips the quotes from its JSON list values. Every item whose answer did not validate is listed as missing. A
rerun resumes, asking only items with no verdict yet.

compare reads an imported golden set and the verdict file and writes, as CSV
on stdout or to --out, exactly the items where the model and the maintainer
differ, with both values and the model's reason. Items with no verdict are
named on stderr rather than listed. The maintainer's label is always the one
frozen: reconcile by editing the sheet and importing again.

    OLLAMA_HOST=http://localhost:11434 \\
        uv run python scripts/label_golden.py prelabel \\
        --sheet /tmp/labelling/cyber_fraud.csv --env-file .env

    uv run python scripts/label_golden.py compare \\
        --golden tests/fixtures/relevance/cyber_fraud.jsonl \\
        --verdicts /tmp/labelling/cyber_fraud.prelabels.json

relevant accepts yes/no, y/n, true/false and 1/0 in any case. Save the sheet
as CSV UTF-8 so Devanagari survives the spreadsheet. A live export needs the
workspace (uv run) for the database pool; a golden-set export and an import
need only the standard library. Freeze an imported set in its own commit.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

# `python -I` leaves the script's directory off sys.path; the sibling module
# lives there and nowhere else.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import draft_stories  # noqa: E402

COLUMNS = ("id", "source", "title", "text excerpt", "link", "relevant", "story_id")

# Enough to tell a story at a glance in a spreadsheet cell; the full text stays
# in the snapshot.
EXCERPT_CHARS = 400
ELLIPSIS = chr(0x2026)


# A spreadsheet runs a cell that opens with one of these as a formula. Scraped
# text chooses its own opening, so such a cell is written with a leading
# apostrophe, which the spreadsheet shows as text. The import never reads the
# columns that carry scraped text, so the mark costs the round trip nothing.
FORMULA_OPENERS = ("=", "+", "-", "@", "\t", "\r")

# The fields the spreadsheet decides. The snapshot holds them as null, in place,
# so an imported item keeps the field order of the item it was exported from.
LABEL_FIELDS = ("relevant", "story_id")

RELEVANT_VALUES = {
    "yes": True,
    "y": True,
    "true": True,
    "1": True,
    "no": False,
    "n": False,
    "false": False,
    "0": False,
}


# A Topic is pinned by its id, or by a name only one Topic carries.
SQL_FIND_TOPIC = """
    SELECT id, name, keywords
    FROM topics
    WHERE id = $1 OR name = $1
    ORDER BY id
"""

# Every Content Item of the Topic: collected for it, or linked to it by
# backfill. low_quality items are kept, so every item collected is labelled,
# and each carries its content_quality so an eval can leave them out as the
# analyst does.
SQL_TOPIC_ITEMS = """
    SELECT ci.id, ci.title, ci.url, ci.source_id, s.name AS source, ci.language,
           ci.published_at, ci.clean_text, ci.translated_text, ci.content_quality
    FROM content_items ci
    JOIN sources s ON s.id = ci.source_id
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
    ORDER BY COALESCE(ci.published_at, ci.captured_at), ci.id
"""


# Lower-case words joined by hyphens, as in "malik-visit". A typed space or
# capital is refused rather than folded, so two spellings of one story cannot
# become two stories.
STORY_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

# Defaults of the prelabel command. They live here rather than in
# prelabel_relevance so the parser builds without pydantic installed.
# Item text sent to the model: the opening of an article carries its subject,
# and a CPU run over hundreds of items pays for every character.
DEFAULT_PRELABEL_MAX_CHARS = 3000
# A verdict is a short JSON object; the budget leaves room for its reason.
DEFAULT_PRELABEL_MAX_TOKENS = 256
# One CPU answer under load; a slower call is recorded as missing.
DEFAULT_PRELABEL_TIMEOUT_S = 300

# The header is the spreadsheet's row 1, so the first item is row 2.
FIRST_ROW = 2


class ExportError(ValueError):
    """The export cannot pin what it was asked to export."""


class SheetError(ValueError):
    """The sheet cannot be imported; each problem names the row it is on."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = list(problems)


def excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    """The opening of the text with its whitespace collapsed onto one line."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rstrip() + ELLIPSIS


def read_golden(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """NAME.topic.json and the items of NAME.jsonl, each of which needs its own id.

    The id is how a sheet row finds its item again, so an item without one, or
    with one another item has, cannot be labelled.
    """
    meta = json.loads(path.with_suffix(".topic.json").read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = []
    problems: list[str] = []
    first_line: dict[str, int] = {}
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for number, line in enumerate(lines, start=1):
        item = json.loads(line)
        item_id = item.get("id")
        if not item_id:
            problems.append(f"line {number}: no id")
        elif item_id in first_line:
            problems.append(f"line {number}: id {item_id!r} repeats line {first_line[item_id]}")
        else:
            first_line[item_id] = number
        items.append(item)
    if problems:
        raise ExportError(f"{path} cannot be labelled:\n  " + "\n  ".join(problems))
    return meta, items


def read_ids(path: Path) -> list[str]:
    """The item ids listed one per line; blank lines and # comments are skipped."""
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    ids = [line for line in lines if line and not line.startswith("#")]
    if not ids:
        raise ExportError(f"{path} lists no id")
    return ids


def only_listed(items: Sequence[dict[str, Any]], ids: Sequence[str]) -> list[dict[str, Any]]:
    """The items whose id is listed, in their own order.

    A listed id the source does not hold is refused rather than dropped, since
    it means the list was built against a different set than the one exported.
    """
    known = {item["id"] for item in items}
    missing = sorted(set(ids) - known)
    if missing:
        raise ExportError(f"{len(missing)} listed id(s) are not in the set: {', '.join(missing)}")
    wanted = set(ids)
    return [item for item in items if item["id"] in wanted]


def as_text(cell: str | None) -> str:
    """A scraped cell the spreadsheet shows as text, never runs as a formula."""
    if cell and cell.startswith(FORMULA_OPENERS):
        return "'" + cell
    return cell or ""


def write_sheet(path: Path, items: Sequence[dict[str, Any]]) -> None:
    drafts = draft_stories.draft_story_ids(items)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for item, draft in zip(items, drafts, strict=True):
            writer.writerow(
                [
                    item["id"],
                    as_text(item.get("source")),
                    as_text(item["title"]),
                    as_text(excerpt(item["text"])),
                    item.get("url"),
                    "",
                    draft or "",
                ]
            )


async def create_pool(postgres_url: str) -> Any:
    # Imported here so a golden-set export needs nothing beyond the standard library.
    from anveshak.db import create_db_pool

    return await create_db_pool(postgres_url, min_size=1, max_size=1)


def _live_item(row: Mapping[str, Any]) -> dict[str, Any]:
    published = row["published_at"]
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "url": row["url"],
        "source_id": row["source_id"],
        "source": row["source"],
        "language": row["language"],
        "published_at": published.isoformat() if published is not None else None,
        "relevant": None,
        "story_id": None,
        "text": row["clean_text"],
        "translated_text": row["translated_text"],
        "content_quality": row["content_quality"],
    }


async def read_topic(postgres_url: str, topic: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The Topic's name and keywords, and its Content Items in golden-set form."""
    pool = await create_pool(postgres_url)
    try:
        found = await pool.fetch(SQL_FIND_TOPIC, topic)
        if not found:
            raise ExportError(f"no topic named or with id {topic!r}")
        if len(found) > 1:
            ids = ", ".join(row["id"] for row in found)
            raise ExportError(f"{len(found)} topics named {topic!r}: {ids}; pass one id")
        row = found[0]
        items = [_live_item(item) for item in await pool.fetch(SQL_TOPIC_ITEMS, row["id"])]
    finally:
        await pool.close()
    exported = datetime.now(UTC).isoformat(timespec="seconds")
    meta = {
        "name": row["name"],
        "keywords": list(row["keywords"]),
        "provenance": (
            f"Content Items of Topic {row['name']!r} (id {row['id']}) in the live database, "
            f"exported {exported}, low_quality items included."
        ),
    }
    return meta, items


def snapshot_path(sheet: Path) -> Path:
    return sheet.with_suffix(".snapshot.json")


def write_snapshot(path: Path, meta: dict[str, Any], items: Sequence[dict[str, Any]]) -> None:
    blind = [
        {key: (None if key in LABEL_FIELDS else value) for key, value in item.items()}
        for item in items
    ]
    path.write_text(
        json.dumps({"topic": meta, "items": blind}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def read_sheet(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [column for column in COLUMNS if column not in (reader.fieldnames or [])]
        if missing:
            raise SheetError([f"missing column {column}" for column in missing])
        return list(reader)


def _row_ranges(numbers: Sequence[int]) -> str:
    """Row numbers as runs, "2-5, 7, 11-13", so an unlabelled stretch is one line."""
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _empty_rows(numbers: Sequence[int]) -> str:
    if len(numbers) == 1:
        return f"relevant is empty on row {numbers[0]}"
    return f"relevant is empty on {len(numbers)} rows: {_row_ranges(numbers)}"


def _draft_problem(story: str, numbers: Sequence[int]) -> str:
    rows = f"row {numbers[0]}" if len(numbers) == 1 else f"rows {_row_ranges(numbers)}"
    return (
        f"story_id {story!r} on {rows} is a draft; check the group, then give it "
        "the story's name or clear it"
    )


def labelled_items(
    items: Sequence[dict[str, Any]], rows: Sequence[dict[str, str]]
) -> list[dict[str, Any]]:
    """Each snapshot item with the sheet's labels, or SheetError naming every bad row.

    Rows left unlabelled are reported as row ranges on one line, since a sheet
    imported half-done would otherwise print a line for each of hundreds of rows.
    """
    known = {item["id"] for item in items}
    problems: list[str] = []
    empty: list[int] = []
    # Draft groups left as drafted, with their rows: one line per group.
    drafts: dict[str, list[int]] = {}
    labels: dict[str, tuple[bool, str | None]] = {}
    first_row: dict[str, int] = {}
    for number, row in enumerate(rows, start=FIRST_ROW):
        item_id = (row["id"] or "").strip()
        where = f"row {number} ({item_id})"
        if item_id not in known:
            problems.append(f"{where}: unknown id")
            continue
        if item_id in first_row:
            problems.append(f"{where}: duplicate id, first on row {first_row[item_id]}")
            continue
        first_row[item_id] = number
        value = (row["relevant"] or "").strip()
        relevant = RELEVANT_VALUES.get(value.lower())
        story = (row["story_id"] or "").strip() or None
        if not value:
            empty.append(number)
        elif relevant is None:
            problems.append(f"{where}: relevant {value!r} is not yes or no")
        if story is not None and not STORY_ID.fullmatch(story):
            problems.append(
                f"{where}: story_id {story!r} is not lower-case words joined by hyphens"
            )
        elif story is not None and story.startswith(draft_stories.DRAFT_PREFIX):
            drafts.setdefault(story, []).append(number)
        # A bad row has added a problem, and any problem raises before labels is read.
        if relevant is not None:
            labels[item_id] = (relevant, story)
    if empty:
        problems.insert(0, _empty_rows(empty))
    problems.extend(_draft_problem(story, numbers) for story, numbers in drafts.items())
    problems.extend(
        f"{item['id']}: no row in the sheet" for item in items if item["id"] not in first_row
    )
    if problems:
        raise SheetError(problems)
    return [
        {
            **item,
            "relevant": labels[item["id"]][0],
            "story_id": labels[item["id"]][1],
        }
        for item in items
    ]


def lone_stories(items: Sequence[dict[str, Any]]) -> list[str]:
    """story_ids carried by one item only: harmless to the evals, but often a typo."""
    counts = Counter(item["story_id"] for item in items if item["story_id"])
    return sorted(story for story, count in counts.items() if count == 1)


def write_golden(path: Path, meta: dict[str, Any], items: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items), encoding="utf-8"
    )
    path.with_suffix(".topic.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def export_command(args: argparse.Namespace) -> int:
    written = [path for path in (args.out, snapshot_path(args.out)) if path.exists()]
    if written and not args.force:
        names = ", ".join(str(path) for path in written)
        print(
            f"not exported: {names} exists and may hold labels; pass --force to replace it",
            file=sys.stderr,
        )
        return 1
    postgres_url = os.environ.get("POSTGRES_URL")
    if args.golden is None and not postgres_url:
        print("POSTGRES_URL is not set; refusing to guess a database.", file=sys.stderr)
        return 1
    try:
        if args.golden is not None:
            meta, items = read_golden(args.golden)
        else:
            meta, items = asyncio.run(read_topic(str(postgres_url), args.topic))
        if args.ids is not None:
            items = only_listed(items, read_ids(args.ids))
            narrowed = f"Narrowed to the {len(items)} items listed in {args.ids.name}."
            earlier = meta.get("provenance")
            meta = {**meta, "provenance": f"{earlier} {narrowed}" if earlier else narrowed}
    except ExportError as error:
        print(f"not exported: {error}", file=sys.stderr)
        return 1
    write_sheet(args.out, items)
    write_snapshot(snapshot_path(args.out), meta, items)
    return 0


def import_command(args: argparse.Namespace) -> int:
    written = [path for path in (args.out, args.out.with_suffix(".topic.json")) if path.exists()]
    if written and not args.force:
        names = ", ".join(str(path) for path in written)
        print(
            f"not imported: {names} exists and may be a frozen set; pass --force to replace it",
            file=sys.stderr,
        )
        return 1
    snapshot_file = snapshot_path(args.sheet)
    if not snapshot_file.exists():
        print(
            f"not imported: {snapshot_file} is missing; it holds the full items and is "
            "written by export beside the sheet",
            file=sys.stderr,
        )
        return 1
    snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
    try:
        items = labelled_items(snapshot["items"], read_sheet(args.sheet))
    except SheetError as error:
        print(f"{args.sheet}: not imported, {len(error.problems)} problem(s):", file=sys.stderr)
        for problem in error.problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    for story in lone_stories(items):
        print(f"note: story_id {story!r} is on one item only", file=sys.stderr)
    write_golden(args.out, snapshot["topic"], items)
    return 0


def prelabel_command(args: argparse.Namespace) -> int:
    # Imported here so export and import still need only the standard library.
    import prelabel_relevance as prelabel
    from anveshak.llm import CloudProviderRefusedError, generate

    snapshot_file = snapshot_path(args.sheet)
    if not snapshot_file.exists():
        print(
            f"not pre-labelled: {snapshot_file} is missing; it holds the full items and "
            "is written by export beside the sheet",
            file=sys.stderr,
        )
        return 1
    if args.env_file is not None and not args.env_file.is_file():
        print(f"not pre-labelled: {args.env_file} is not a file", file=sys.stderr)
        return 1
    try:
        resolved = prelabel.resolve_model(args.env_file)
    except CloudProviderRefusedError as error:
        print(f"not pre-labelled: {error}", file=sys.stderr)
        return 1
    snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
    out = prelabel.verdicts_path(args.sheet)
    record = prelabel.empty_record(resolved, snapshot["topic"])
    if out.exists() and not args.force:
        existing = json.loads(out.read_text(encoding="utf-8"))
        reason = prelabel.why_not_resumable(existing, resolved, snapshot["topic"])
        if reason is not None:
            print(
                f"not pre-labelled: {out} cannot be resumed, {reason}; pass --force to start over",
                file=sys.stderr,
            )
            return 1
        record = existing

    async def ask(prompt: str) -> str:
        # The guarded path: generate() resolves the provider again on every
        # call, and the local path checks the host on every call.
        return await generate(
            prompt,
            local_model=resolved.model,
            local_host=resolved.host,
            local_timeout_s=args.timeout_s,
            # temperature 0 so a rerun asks the same question the same way.
            local_options={"num_predict": args.max_tokens, "temperature": 0},
            max_tokens=args.max_tokens,
            settings=resolved.llm,
        )

    try:
        asyncio.run(
            prelabel.prelabel(
                snapshot["topic"],
                snapshot["items"],
                ask,
                record,
                max_chars=args.max_chars,
                save=lambda current: prelabel.write_record(out, current),
            )
        )
    except CloudProviderRefusedError as error:
        print(f"not pre-labelled: {error}", file=sys.stderr)
        return 1
    prelabel.write_record(out, record)
    missing = record["missing"]
    print(
        f"{out}: {len(record['verdicts'])} verdict(s) from the {resolved.provider} model "
        f"{resolved.model}, {len(missing)} missing",
        file=sys.stderr,
    )
    for item_id, reason in missing.items():
        print(f"  missing {item_id}: {reason}", file=sys.stderr)
    return 0


DISAGREEMENT_COLUMNS: list[str] = ["id", "title", "maintainer", "model", "model reason"]


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def disagreements(
    items: Sequence[dict[str, Any]], verdicts: Mapping[str, Any]
) -> list[dict[str, str]]:
    """The items whose label and validated verdict differ, in the set's order, with both."""
    rows = []
    for item in items:
        verdict = verdicts.get(item["id"])
        if verdict is None or verdict.relevant == item["relevant"]:
            continue
        rows.append(
            {
                "id": as_text(item["id"]),
                "title": as_text(item.get("title")),
                "maintainer": _yes_no(item["relevant"]),
                "model": _yes_no(verdict.relevant),
                # The reason is model output about scraped text, so it is
                # escaped like any scraped cell.
                "model reason": as_text(verdict.reason),
            }
        )
    return rows


def _write_disagreements(handle: TextIO, rows: Sequence[dict[str, str]]) -> None:
    writer = csv.DictWriter(handle, fieldnames=DISAGREEMENT_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)


def compare_command(args: argparse.Namespace) -> int:
    # Imported here so export and import still need only the standard library.
    import prelabel_relevance as prelabel

    try:
        meta, items = read_golden(args.golden)
        record = prelabel.read_verdict_file(args.verdicts)
    except (ExportError, prelabel.VerdictFileError) as error:
        print(f"not compared: {error}", file=sys.stderr)
        return 1
    unlabelled = [item["id"] for item in items if not isinstance(item.get("relevant"), bool)]
    if unlabelled:
        print(f"not compared: {args.golden} is not fully labelled:", file=sys.stderr)
        for item_id in unlabelled:
            print(f"  {item_id}: relevant is not true or false", file=sys.stderr)
        return 1
    if not prelabel.same_topic(meta, record.topic):
        print(
            f"not compared: {args.verdicts} holds verdicts for topic "
            f"{record.topic.get('name')!r} {record.topic.get('keywords')}, but {args.golden} "
            f"is {meta.get('name')!r} {meta.get('keywords')}",
            file=sys.stderr,
        )
        return 1
    model, verdicts = record.model, record.verdicts
    for item_id, problem in record.invalid.items():
        print(f"{item_id}: {problem}, so it is not compared", file=sys.stderr)
    rows = disagreements(items, verdicts)
    if args.out is not None:
        with args.out.open("w", encoding="utf-8-sig", newline="") as handle:
            _write_disagreements(handle, rows)
    else:
        _write_disagreements(sys.stdout, rows)
    compared = sum(1 for item in items if item["id"] in verdicts)
    print(
        f"{len(rows)} of {compared} compared items disagree with {model}; "
        "the maintainer's label is the one frozen",
        file=sys.stderr,
    )
    unasked = [item["id"] for item in items if item["id"] not in verdicts]
    if unasked:
        print(
            f"{len(unasked)} item(s) have no verdict from {model}: {', '.join(unasked)}",
            file=sys.stderr,
        )
    known = {item["id"] for item in items}
    stray = sorted((set(verdicts) | set(record.invalid)) - known)
    if stray:
        print(
            f"{len(stray)} verdict(s) are for items not in the set: {', '.join(stray)}",
            file=sys.stderr,
        )
    return 0


def positive_int(value: str) -> int:
    """An argparse type: a budget of zero or less means no budget at all to Ollama."""
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"{value} is not a positive whole number")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write a spreadsheet to label")
    source = export.add_mutually_exclusive_group(required=True)
    source.add_argument("--golden", type=Path, help="an existing NAME.jsonl")
    source.add_argument("--topic", help="a Topic id or name; reads POSTGRES_URL")
    export.add_argument(
        "--ids",
        type=Path,
        help="export only the items listed in this file, one id per line, "
        "such as those inside a collection window",
    )
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--force", action="store_true", help="replace an existing sheet")
    export.set_defaults(handler=export_command)
    imp = commands.add_parser("import", help="write a golden set from a filled spreadsheet")
    imp.add_argument("--sheet", type=Path, required=True)
    imp.add_argument("--out", type=Path, required=True)
    imp.add_argument("--force", action="store_true", help="replace an existing golden set")
    imp.set_defaults(handler=import_command)
    pre = commands.add_parser(
        "prelabel", help="ask the local model for a relevance verdict on every item"
    )
    pre.add_argument("--sheet", type=Path, required=True, help="a sheet written by export")
    pre.add_argument("--max-chars", type=positive_int, default=DEFAULT_PRELABEL_MAX_CHARS)
    pre.add_argument("--max-tokens", type=positive_int, default=DEFAULT_PRELABEL_MAX_TOKENS)
    pre.add_argument("--timeout-s", type=positive_int, default=DEFAULT_PRELABEL_TIMEOUT_S)
    pre.add_argument(
        "--env-file",
        type=Path,
        help="read LLM and Ollama settings from this file too, such as .env; "
        "the environment wins over it",
    )
    pre.add_argument("--force", action="store_true", help="discard earlier verdicts")
    pre.set_defaults(handler=prelabel_command)
    cmp = commands.add_parser(
        "compare", help="list the items where the model and the imported labels differ"
    )
    cmp.add_argument("--golden", type=Path, required=True, help="an imported NAME.jsonl")
    cmp.add_argument("--verdicts", type=Path, required=True, help="a NAME.prelabels.json")
    cmp.add_argument("--out", type=Path, help="write the list here instead of stdout")
    cmp.set_defaults(handler=compare_command)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
