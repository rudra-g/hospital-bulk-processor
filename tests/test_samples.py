"""Keeps the sample files true to what samples/README.md says about them."""

from pathlib import Path

import pytest

from app import duplicates
from app.csv_file import parse
from app.errors import Code

SAMPLES = Path(__file__).parent.parent / "samples"
REJECTED = {
    "21-rows": Code.TOO_MANY_ROWS,
    "empty": Code.EMPTY_FILE,
    "header-only": Code.EMPTY_FILE,
    "no-header": Code.BAD_COLUMNS,
    "wrong-column-name": Code.BAD_COLUMNS,
    "semicolons": Code.BAD_COLUMNS,
    "address-comma-without-quotes": Code.EXTRA_VALUES,
    "quote-never-closed": Code.UNREADABLE_FILE,
    "not-utf-8": Code.UNREADABLE_FILE,
    "picture-renamed-to-csv": Code.UNREADABLE_FILE,
    "same-row-twice": Code.DUPLICATE_ROW,
    "hidden-characters": Code.HIDDEN_CHARACTERS,
    "bad-phones": Code.PHONE_INVALID,
    "name-too-long": Code.VALUE_TOO_LONG,
    "many-problems": Code.NAME_MISSING,
}


def read(path: Path):
    return parse(path.read_bytes(), max_rows=20, max_length=255)


@pytest.mark.parametrize("path", sorted(SAMPLES.glob("live-*.csv")), ids=lambda path: path.stem)
def test_live_samples_are_valid_and_labelled(path):
    parsed = read(path)

    assert parsed.valid
    assert all(row.name.upper().startswith("TEST") for row in parsed.rows)


@pytest.mark.parametrize("path", sorted(SAMPLES.glob("rejected/*")), ids=lambda path: path.stem)
def test_rejected_samples_fail_for_the_stated_reason(path):
    parsed = read(path)

    found = [parsed.problem] if parsed.problem else [row.problem for row in parsed.rows]
    assert REJECTED[path.stem] == next(problem.code for problem in found if problem)


def test_every_sample_is_explained():
    text = (
        (SAMPLES / "README.md")
        .read_text()
        .replace("`-b`, `-c`", "`live-together-b.csv` `live-together-c.csv`")
    )

    assert [path.name for path in SAMPLES.rglob("*.csv") if f"`{path.name}`" not in text] == []


def test_overlapping_sample_matches_the_one_it_names(postgres):
    first = {row.match_key for row in read(SAMPLES / "live-test-3.csv").rows}
    overlapping = read(SAMPLES / "live-overlaps-with-live-test-3.csv").rows

    assert [row.number for row in overlapping if row.match_key in first] == [1, 3]
    assert list(duplicates.find(read(SAMPLES / "live-near-duplicates.csv").rows)) == [2]
