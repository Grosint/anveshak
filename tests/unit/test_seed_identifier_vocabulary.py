"""Seeded identifiers must be spelled the way the extractor writes them - issue #67.

Situation Binding, Engine C identifier clustering, the identifier partial index
and the provenance queries all match `extracted_entities.entity_type` and
`identifier_clusters.identifier_type` against the extractor's vocabulary in
`services/analyst/anveshak/analyst/identifiers.py`. A seed that writes `UPI_ID`
where the extractor writes `UPI` produces rows every one of those consumers
ignores, with no error: the Youth Grievance seed did exactly that, and its
identifiers weighed 0.0 in binding.

The value has to match as well as the type. The extractor stores the
normalised form (`9876543210`, not `+91-98765-43210`; `cjp_updates`, not
`@cjp_updates`), and Engine C joins entity rows to identifier clusters on the
exact value. A seed whose entity rows and cluster rows disagree on the form
makes Engine C build a second cluster for the same number.

The guard globs every `scripts/seed_*.sql` and denies by default, so a new
seed is covered the day it is added. Types that no extractor or NER model
produces, written by agency scenario seeds to show a capability the pipeline
does not have yet, are listed in KNOWN_UNPRODUCED_TYPES with a reason,
following the EXEMPT_MODELS pattern in scripts/verify_labels.py. That list is
debt made visible; it must only ever shrink.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

import pytest
from anveshak.analyst import identifiers
from anveshak.analyst.identifiers import IDENTIFIER_TYPES, extract_identifiers

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SEED_DIR = REPO_ROOT / "scripts"
SEEDS = sorted(SEED_DIR.glob("seed_*.sql"))

# The labels en_core_web_md emits (OntoNotes 5). NER runs on English only;
# non-English content is translated before it, so no other label set reaches
# extracted_entities.
NER_LABELS = frozenset(
    {
        "CARDINAL",
        "DATE",
        "EVENT",
        "FAC",
        "GPE",
        "LANGUAGE",
        "LAW",
        "LOC",
        "MONEY",
        "NORP",
        "ORDINAL",
        "ORG",
        "PERCENT",
        "PERSON",
        "PRODUCT",
        "QUANTITY",
        "TIME",
        "WORK_OF_ART",
    }
)

# Spellings of an extractor type that the extractor never writes. These are
# never exemptible: each one names a type the pipeline does produce, under a
# key nothing matches.
ALIASES = {"UPI_ID": "UPI", "PHONE": "PHONE_IN", "CRYPTO_WALLET": "CRYPTO_BTC/ETH/TRC20"}

# (seed, table, type) -> reason. Must only ever shrink.
KNOWN_UNPRODUCED_TYPES = {
    ("seed_bidadi_demo.sql", "extracted_entities", "BSE_CODE"): (
        "Bidadi land scenario; no BSE scrip code extractor yet"
    ),
    ("seed_bidadi_demo.sql", "extracted_entities", "NGO_REG"): (
        "Bidadi land scenario; no NGO registration extractor yet"
    ),
    ("seed_bidadi_demo.sql", "extracted_entities", "SEBI_ORDER"): (
        "Bidadi land scenario; SEBI_REG is extracted, SEBI order numbers are not"
    ),
    ("seed_bidadi_demo.sql", "extracted_entities", "SURVEY_NO"): (
        "Bidadi land scenario; no land survey number extractor yet"
    ),
    ("seed_bidadi_demo.sql", "identifier_clusters", "NGO_REG"): (
        "Bidadi land scenario; no NGO registration extractor yet"
    ),
    ("seed_bidadi_demo.sql", "identifier_clusters", "SURVEY_NO"): (
        "Bidadi land scenario; no land survey number extractor yet"
    ),
    ("seed_bidadi_demo.sql", "identifier_clusters", "PERSON"): (
        "Bidadi land scenario clusters on named people; Engine C clusters identifiers only"
    ),
    ("seed_bidadi_demo.sql", "identifier_clusters", "ORG"): (
        "Bidadi land scenario clusters on an organisation; Engine C clusters identifiers only"
    ),
    ("seed_airforce_bengaluru_demo.sql", "identifier_clusters", "AIRCRAFT_ID"): (
        "IAF scenario; the API lists AIRCRAFT_ID but no extractor produces it yet"
    ),
    ("seed_demo_full.sql", "extracted_entities", "FACILITY"): (
        "Full demo predates the OntoNotes label set, whose spelling is FAC; "
        "the reporter's location query reads FACILITY"
    ),
    ("seed_demo_full.sql", "extracted_entities", "WEAPON"): (
        "Full demo scenario; en_core_web_md has no weapon label"
    ),
}

# (table, type column, value column)
_TABLES = (
    ("extracted_entities", "entity_type", "entity_text"),
    ("identifier_clusters", "identifier_type", "identifier_value"),
)


# ---------------------------------------------------------------------------
# A small reader for the literal INSERT shapes the seeds use:
#   INSERT INTO t (cols) VALUES (...), (...) [ON CONFLICT ...];
#   INSERT INTO t (cols) SELECT ... FROM (VALUES (...), (...)) AS e(cols) ...;
# It is not a SQL parser. A statement it cannot read raises, rather than
# yielding nothing, so an unreadable seed fails instead of passing vacuously.
# ---------------------------------------------------------------------------


def _scan(sql: str) -> Iterator[tuple[int, bool]]:
    """(index, quoted) for each character of sql outside a line comment.

    quoted is True for every character of a single-quoted literal, its quotes
    included; '' inside a literal is an escaped quote, not the end of it. Every
    helper that looks for a delimiter reads the SQL through this, so none of
    them tracks quoting itself. Skipping comments here as well means the
    helpers stay correct even on SQL that _strip_line_comments has not seen.
    _literal only decodes a field already found this way.
    """
    i, quoted = 0, False
    while i < len(sql):
        if quoted:
            yield i, True
            if sql[i] == "'":
                if sql[i + 1 : i + 2] == "'":
                    i += 1
                    yield i, True
                else:
                    quoted = False
        elif sql[i] == "'":
            quoted = True
            yield i, True
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = len(sql) if end < 0 else end
            continue
        else:
            yield i, False
        i += 1


def _strip_line_comments(sql: str) -> str:
    return "".join(sql[i] for i, _ in _scan(sql))


def _statement(sql: str) -> str:
    """sql up to the first semicolon outside a quoted literal."""
    for i, quoted in _scan(sql):
        if sql[i] == ";" and not quoted:
            return sql[:i]
    return sql


def _top_level_tuples(body: str) -> Iterator[str]:
    """Yield the inside of each top-level (...) until the VALUES list ends."""
    depth, start = 0, 0
    for i, quoted in _scan(body):
        c = body[i]
        if quoted:
            continue
        if c == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                yield body[start:i]
        elif depth == 0 and not (c.isspace() or c == ","):
            return


def _split_fields(row: str) -> list[str]:
    fields: list[str] = []
    depth, start = 0, 0
    for i, quoted in _scan(row):
        c = row[i]
        if quoted:
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            fields.append(row[start:i].strip())
            start = i + 1
    fields.append(row[start:].strip())
    return fields


def _literal(field: str) -> str | None:
    """The string a quoted literal holds, or None for any other expression."""
    m = re.fullmatch(r"'((?:[^']|'')*)'(?:::\w+)?", field)
    return m.group(1).replace("''", "'") if m else None


def seeded_rows(sql: str, table: str) -> Iterator[dict[str, str | None]]:
    sql = _strip_line_comments(sql)
    for m in re.finditer(rf"INSERT\s+INTO\s+{table}\s*\(([^)]*)\)", sql, re.IGNORECASE):
        columns = [c.strip() for c in m.group(1).split(",")]
        rest = _statement(sql[m.end() :])
        select = re.match(r"\s*SELECT\b.*?\bFROM\s*\(\s*VALUES\b", rest, re.IGNORECASE | re.DOTALL)
        values = re.match(r"\s*VALUES\b", rest, re.IGNORECASE)
        if select:
            body = rest[select.end() :]
            alias = re.search(r"\)\s*AS\s+\w+\s*\(([^)]*)\)", body)
            if alias is None:
                raise ValueError(f"{table}: SELECT FROM (VALUES ...) without a column alias")
            columns = [c.strip() for c in alias.group(1).split(",")]
            body = body[: alias.start() + 1]
        elif values:
            body = rest[values.end() :]
        else:
            # INSERT ... SELECT derived from other tables: no literal to read.
            # Those rows inherit their type from the rows they are built on,
            # which are checked where they are written.
            continue
        for row in _top_level_tuples(body):
            fields = _split_fields(row)
            if len(fields) != len(columns):
                raise ValueError(
                    f"{table}: {len(columns)} columns, {len(fields)} values: {row[:120]}"
                )
            yield dict(zip(columns, (_literal(f) for f in fields)))


def _identifier_rows() -> list[tuple[str, str, str, str]]:
    """(seed, table, type, value) for every literal row in every seed."""
    found = []
    for seed in SEEDS:
        sql = seed.read_text()
        for table, type_col, value_col in _TABLES:
            for row in seeded_rows(sql, table):
                found.append((seed.name, table, row[type_col], row[value_col]))
    return found


ROWS = _identifier_rows()


def _probe(identifier_type: str, value: str) -> tuple[str, str]:
    """Text, and platform hint, in which the extractor would find this value."""
    if identifier_type == "TELEGRAM_HANDLE":
        return f"@{value}", "telegram"
    if identifier_type == "INSTAGRAM_HANDLE":
        return f"@{value}", "instagram"
    if identifier_type == "X_HANDLE":
        return f"https://x.com/{value}", ""
    if identifier_type == "FACEBOOK_HANDLE":
        return f"https://facebook.com/{value}", ""
    if identifier_type == "URL_DOMAIN":
        return f"https://{value}", ""
    return value, ""


# ---------------------------------------------------------------------------
# The vocabulary itself
# ---------------------------------------------------------------------------


class TestExtractorVocabulary:
    def test_every_type_the_extractor_emits_is_listed(self):
        """IDENTIFIER_TYPES is only a guard if it cannot fall behind the code."""
        source = Path(identifiers.__file__).read_text()
        emitted = set(re.findall(r'_add\(\s*"([A-Z0-9_]+)"', source))
        emitted |= set(re.findall(r'\(\s*"([A-Z0-9_]+_HANDLE)",', source))
        assert emitted == set(IDENTIFIER_TYPES)

    def test_no_alias_is_in_the_vocabulary(self):
        assert not set(ALIASES) & IDENTIFIER_TYPES


# ---------------------------------------------------------------------------
# The reader, so the seed checks below cannot pass by reading nothing
# ---------------------------------------------------------------------------


class TestSeedReader:
    def test_reads_values_and_select_from_values_forms(self):
        sql = """
        INSERT INTO extracted_entities (id, entity_type, entity_text) VALUES
        -- a comment, with 'quotes', and (parens)
        ('a', 'UPI', 'x@ybl'),
        ('b', 'ORG', 'O''Brien (Pvt)')
        ON CONFLICT (id) DO NOTHING;
        INSERT INTO extracted_entities (id, entity_type, entity_text, labels)
        SELECT e.id, e.entity_type, e.entity_text, '{}'::jsonb
        FROM (VALUES ('c', 'PHONE_IN', '9876543210')) AS e(id, entity_type, entity_text)
        ON CONFLICT (id) DO NOTHING;
        """
        rows = list(seeded_rows(sql, "extracted_entities"))
        assert [(r["id"], r["entity_type"], r["entity_text"]) for r in rows] == [
            ("a", "UPI", "x@ybl"),
            ("b", "ORG", "O'Brien (Pvt)"),
            ("c", "PHONE_IN", "9876543210"),
        ]

    def test_quote_escapes_hide_every_delimiter(self):
        """A semicolon, comma, paren or comment marker inside a literal, next to
        an escaped quote, is text; an apostrophe in a comment opens nothing."""
        sql = """
        -- the seed's own comment
        INSERT INTO extracted_entities (id, entity_type, entity_text) VALUES
        ('a', 'ORG', 'it''s; a, (b) -- c'''),
        ('b', '', '''');
        INSERT INTO extracted_entities (id, entity_type, entity_text) VALUES ('c', 'ORG', 'd');
        """
        rows = list(seeded_rows(sql, "extracted_entities"))
        assert [(r["id"], r["entity_type"], r["entity_text"]) for r in rows] == [
            ("a", "ORG", "it's; a, (b) -- c'"),
            ("b", "", "'"),
            ("c", "ORG", "d"),
        ]

    def test_a_row_it_cannot_read_raises(self):
        sql = "INSERT INTO extracted_entities (id, entity_type) VALUES ('a', 'UPI', 'extra');"
        with pytest.raises(ValueError):
            list(seeded_rows(sql, "extracted_entities"))

    @pytest.mark.parametrize("seed", SEEDS, ids=lambda p: p.name)
    def test_every_seed_inserting_literal_identifiers_is_read(self, seed: Path):
        sql = _strip_line_comments(seed.read_text())
        for table, _, _ in _TABLES:
            literal_inserts = any(
                re.match(
                    r"\s*(VALUES|SELECT\b.*?\bFROM\s*\(\s*VALUES)",
                    _statement(sql[m.end() :]),
                    re.IGNORECASE | re.DOTALL,
                )
                for m in re.finditer(rf"INSERT\s+INTO\s+{table}\s*\([^)]*\)", sql, re.IGNORECASE)
            )
            if literal_inserts:
                assert any(s == seed.name and t == table for s, t, _, _ in ROWS), (seed.name, table)


# ---------------------------------------------------------------------------
# The seeds
# ---------------------------------------------------------------------------


class TestSeededIdentifierTypes:
    def test_no_seed_uses_an_alias_of_an_extractor_type(self):
        offenders = sorted({(s, t, ty) for s, t, ty, _ in ROWS if ty in ALIASES})
        assert not offenders, "\n".join(
            f"{s}: {t} writes {ty}, the extractor writes {ALIASES[ty]}" for s, t, ty in offenders
        )

    def test_every_seeded_type_is_one_the_pipeline_produces(self):
        offenders = sorted(
            {
                (seed, table, ty)
                for seed, table, ty, _ in ROWS
                if ty not in IDENTIFIER_TYPES
                and not (table == "extracted_entities" and ty in NER_LABELS)
                and (seed, table, ty) not in KNOWN_UNPRODUCED_TYPES
            }
        )
        assert not offenders, "\n".join(
            f"{s}: {t} writes {ty}, which neither the extractor nor NER produces"
            for s, t, ty in offenders
        )

    def test_no_exemption_names_an_alias(self):
        assert not {ty for _, _, ty in KNOWN_UNPRODUCED_TYPES} & set(ALIASES)

    def test_every_exemption_is_still_needed(self):
        """A fixed seed must leave the list, or the list stops meaning anything."""
        used = {(s, t, ty) for s, t, ty, _ in ROWS}
        assert set(KNOWN_UNPRODUCED_TYPES) <= used, set(KNOWN_UNPRODUCED_TYPES) - used

    @pytest.mark.parametrize("seed", SEEDS, ids=lambda p: p.name)
    def test_signal_evidence_names_the_type_its_identifier_cluster_has(self, seed: Path):
        """A seeded identifier_convergence signal copies identifier_clusters'
        type into its evidence JSONB, as the signal job does. The NCB seed
        once said CRYPTO_WALLET there, so it is held to the cluster rule."""
        for ty in re.findall(r'"identifier_type"\s*:\s*"([A-Za-z0-9_]+)"', seed.read_text()):
            assert ty not in ALIASES, f"{seed.name}: evidence says {ty}"
            assert (
                ty in IDENTIFIER_TYPES
                or (seed.name, "identifier_clusters", ty) in KNOWN_UNPRODUCED_TYPES
            ), f"{seed.name}: evidence says {ty}, which no identifier cluster can have"


class TestSeededIdentifierValues:
    def test_every_identifier_value_is_in_the_form_the_extractor_stores(self):
        offenders = []
        for seed, table, ty, value in ROWS:
            if ty not in IDENTIFIER_TYPES:
                continue
            text, platform = _probe(ty, value or "")
            stored = {
                m.normalized_value
                for m in extract_identifiers(text, platform)
                if m.identifier_type == ty
            }
            if value not in stored:
                offenders.append(
                    f"{seed}: {table} {ty} {value!r}, extractor stores {sorted(stored)}"
                )
        assert not offenders, "\n".join(offenders)
