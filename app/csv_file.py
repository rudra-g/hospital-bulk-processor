"""Reads and checks a CSV of hospitals. Knows nothing about the web or the database."""

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field
from itertools import zip_longest

from app.errors import Code, Problem, problem

REQUIRED = {"name", "address"}
HOSPITAL_COLUMNS = REQUIRED | {"phone"}
# Added by our error CSV. Ignored on upload, so that users can send the same file back.
OUR_COLUMNS = {"row", "problem", "how_to_fix"}

FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
FEWEST_PHONE_DIGITS = 3
MOST_ROW_NUMBER_DIGITS = 6
LONGEST_COLUMN_SHOWN = 50  # characters
PHONE = re.compile(r"[0-9+\-(). /#]+( *(x|ext\.?) *[0-9]+)?", re.IGNORECASE)
# These join letters in several Indian and Middle Eastern scripts, so they are not junk.
JOINERS = {"\u200c", "\u200d"}
# By Unicode category. Phones copied from web pages and contact apps often have these.
PLAIN_IN_PHONES = {"Zs": " ", "Pd": "-", "Cf": ""}  # spaces, dashes and invisible characters
LOST = "\ufffd"  # stands for a character that we, or another program, could not keep


@dataclass
class HospitalRow:
    number: int  # 1 is the first hospital
    line: int  # 1 is the header, as a spreadsheet shows it
    name: str
    address: str
    phone: str | None
    problem: Problem | None = None

    @property
    def key(self) -> tuple[str, str, str | None]:
        return (self.name, self.address, self.phone)

    @property
    def match_key(self) -> str:
        return match_key(self.name, self.address)


@dataclass
class ParsedFile:
    rows: list[HospitalRow] = field(default_factory=list)
    total: int = 0
    # Set when the file as a whole cannot be used. `rows` is then empty.
    problem: Problem | None = None

    @property
    def valid(self) -> bool:
        return self.problem is None and all(row.problem is None for row in self.rows)


def match_key(name: str, address: str) -> str:
    """The same for the same hospital, even if capitals, spacing or the phone number differ."""
    parts = [" ".join(_tidy(part).casefold().split()) for part in (name, address)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def parse(data: bytes, max_rows: int, max_length: int, *, corrections: bool = False) -> ParsedFile:
    """Reads a file. With `corrections`, rows are numbered by their 'row' column instead."""
    try:
        # utf-8-sig also removes the marker that Excel puts at the start.
        text = io.StringIO(data.decode("utf-8-sig"), newline="")
        # Without skipinitialspace, a quote after ", " would count as part of the value.
        records = list(csv.reader(text, strict=True, skipinitialspace=True))
    except UnicodeDecodeError:
        return _refuse(Code.UNREADABLE_FILE, reason="It is not saved as UTF-8 text.")
    except csv.Error:
        reason = "Check the quotes: one is not closed, or has text between it and the next comma."
        return _refuse(Code.UNREADABLE_FILE, reason=reason)

    records = [[_tidy(cell) for cell in record] for record in records]
    lines = [(line, record) for line, record in enumerate(records, start=1) if any(record)]
    if not lines:
        return _refuse(Code.EMPTY_FILE)

    (_, header), *body = lines
    header = [column.lower() for column in header]
    if reason := _header_fault(header):
        return _refuse(Code.BAD_COLUMNS, reason=reason)
    if not body:
        return _refuse(Code.EMPTY_FILE)
    if len(body) > max_rows:
        refused = _refuse(Code.TOO_MANY_ROWS, count=len(body), limit=max_rows)
        refused.total = len(body)
        return refused

    if corrections and "row" not in header:
        return _refuse(Code.BAD_COLUMNS, reason="It has no 'row' column.")
    escaped = corrections or "problem" in header  # our error CSV, which people may edit
    rows = []
    for position, (line, record) in enumerate(body, start=1):
        cells = dict(zip(header, record, strict=False))
        if escaped:
            cells = {column: unescape_formula(value) for column, value in cells.items()}
        number = _row_number(cells.get("row")) if corrections else position
        if number is None:
            return _refuse(Code.BAD_COLUMNS, reason=f"Line {line} has no valid row number.")
        row = _make_row(number, line, cells)
        # Usually an address with a comma but no quotes. Empty extra cells are harmless, and a row
        # that is too short is reported as a missing name or address.
        if any(cell and not column for column, cell in zip_longest(header, record)):
            row.problem = problem(Code.EXTRA_VALUES)
        rows.append(row)

    check_rows(rows, max_length)
    return ParsedFile(rows=rows, total=len(rows))


def _make_row(number: int, line: int, cells: dict[str, str]) -> HospitalRow:
    return HospitalRow(
        number=number,
        line=line,
        name=cells.get("name", ""),
        address=cells.get("address", ""),
        phone=_plain_phone(cells.get("phone", "")) or None,
    )


def check_rows(rows: list[HospitalRow], max_length: int) -> None:
    """Sets `problem` on every bad row. Rows that already have a problem keep it."""
    seen: dict[tuple, int] = {}
    for row in rows:
        if row.problem:
            continue
        problems = _value_problems(row, max_length)
        if not problems and (other := seen.setdefault(row.key, row.number)) != row.number:
            problems = [problem(Code.DUPLICATE_ROW, other=other)]
        if problems:
            row.problem = _merge(problems)


def _value_problems(row: HospitalRow, max_length: int) -> list[Problem]:
    found = []
    if not row.name:
        found.append(problem(Code.NAME_MISSING))
    if not row.address:
        found.append(problem(Code.ADDRESS_MISSING))
    for label, value in (("name", row.name), ("address", row.address), ("phone", row.phone or "")):
        if len(value) > max_length:
            found.append(
                problem(Code.VALUE_TOO_LONG, field=label, length=len(value), limit=max_length)
            )
    # An address may cover several lines.
    one_line_address = row.address.replace("\r", "").replace("\n", "")
    for label, value in (("name", row.name), ("address", one_line_address)):
        if _has_hidden(value):
            found.append(problem(Code.HIDDEN_CHARACTERS, field=label))
    # The pattern is slow on long text, so a huge value here could freeze the service.
    if row.phone and len(row.phone) <= max_length and not _is_phone(row.phone):
        found.append(problem(Code.PHONE_INVALID))
    return found


def _merge(problems: list[Problem]) -> Problem:
    """One entry per row, so a row with two faults explains both."""
    return Problem(
        code=problems[0].code,
        message=" ".join(p.message for p in problems),
        how_to_fix=" ".join(p.how_to_fix for p in problems),
        can_retry=False,
    )


def _header_fault(header: list[str]) -> str | None:
    named = [column for column in header if column]
    if len(named) == 1 and ";" in named[0]:  # as Excel saves it in much of Europe
        return "The values are separated by semicolons instead of commas."
    if missing := sorted(REQUIRED - set(named)):
        return f"The first line must name the columns, but it has no '{missing[0]}'."
    if len(named) != len(set(named)):
        return "Two columns have the same name."
    if unknown := sorted(set(named) - HOSPITAL_COLUMNS - OUR_COLUMNS):
        return f"The column '{printable(unknown[0])[:LONGEST_COLUMN_SHOWN]}' is not expected."
    return None


def _tidy(value: str) -> str:
    # NFC gives letters like é one spelling, so that identical names compare as equal.
    return unicodedata.normalize("NFC", value).strip()


def _plain_phone(value: str) -> str:
    return "".join(PLAIN_IN_PHONES.get(unicodedata.category(c), c) for c in value).strip()


def _is_phone(value: str) -> bool:
    return bool(PHONE.fullmatch(value)) and sum(c.isdigit() for c in value) >= FEWEST_PHONE_DIGITS


def _is_hidden(character: str) -> bool:
    if character in JOINERS:
        return False
    return character == LOST or unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp"}


def _has_hidden(value: str) -> bool:
    return any(map(_is_hidden, value))


def _row_number(value: str | None) -> int | None:
    # isdecimal alone would accept digits that int() reads but nobody typed, such as Bengali ones.
    usable = value and value.isascii() and value.isdecimal()
    return int(value) if usable and len(value) <= MOST_ROW_NUMBER_DIGITS else None


def _refuse(code: Code, **details: object) -> ParsedFile:
    return ParsedFile(problem=problem(code, **details))


def printable(value: str) -> str:
    """A copy that is safe to store and show. Postgres cannot store null bytes, for example."""
    return "".join(LOST if _is_hidden(c) and c not in "\r\n" else c for c in value)


def escape_formula(value: str) -> str:
    """Stops spreadsheets from running a value such as =HYPERLINK(...) as a formula."""
    return f"'{value}" if _looks_like_formula(value) else value


def unescape_formula(value: str) -> str:
    return value[1:] if value.startswith("'") and _looks_like_formula(value) else value


def _looks_like_formula(value: str) -> bool:
    # Counting values that already start with a quote lets us undo the escaping exactly.
    return value.lstrip("'").startswith(FORMULA_STARTS)


def write_error_csv(rows: list[HospitalRow]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["name", "address", "phone", "row", "problem", "how_to_fix"])
    for row in rows:
        assert row.problem
        values = [row.name, row.address, row.phone or ""]
        writer.writerow(
            [*map(escape_formula, values), row.number, row.problem.message, row.problem.how_to_fix]
        )
    return output.getvalue()
