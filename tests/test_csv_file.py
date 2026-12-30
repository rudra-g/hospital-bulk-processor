import csv
import io
import time

import pytest

from app.csv_file import escape_formula, parse, unescape_formula, write_error_csv
from app.errors import Code

HEADER = "name,address,phone\n"


def read(content: str | bytes, **options):
    data = content.encode() if isinstance(content, str) else content
    return parse(data, max_rows=20, max_length=50, **options)


def only_problem(line: str):
    (row,) = read(HEADER + line).rows
    return row.problem


def test_reads_hospitals():
    parsed = read(HEADER + "City Hospital, 1 Main St ,555-1234\nNo Phone,2 Main St,")

    assert parsed.valid
    assert [row.key for row in parsed.rows] == [
        ("City Hospital", "1 Main St", "555-1234"),
        ("No Phone", "2 Main St", None),
    ]


@pytest.mark.parametrize(
    "content",
    [
        "name,address\nA,1 Main St",  # the phone column can be left out
        "NAME, Address ,phone\nA,1 Main St,",
        "address,phone,name\n1 Main St,,A",
        "\ufeffname,address,phone\r\nA,1 Main St,\r\n",  # as Excel saves it
        "name,address,phone,,\nA,1 Main St,,,",
        "name,address,phone\nA,1 Main St",
        "\n\nname,address,phone\n\nA,1 Main St,\n,,\n",
    ],
)
def test_accepts_harmless_variations(content):
    parsed = read(content)

    assert parsed.valid
    assert [row.key for row in parsed.rows] == [("A", "1 Main St", None)]


def test_space_before_a_quote_is_harmless():
    parsed = read('"name", "address", "phone"\nCity Hospital, "12 Main St, Delhi", 555-0101')

    assert parsed.valid
    assert parsed.rows[0].key == ("City Hospital", "12 Main St, Delhi", "555-0101")


def test_numbers_rows_and_spreadsheet_lines_separately():
    parsed = read(HEADER + 'A,"1 Main St\nFloor 2",\n\nB,2 Main St,')

    # The spreadsheet shows a value with a line break as one row, and still shows blank rows.
    assert [(row.number, row.line) for row in parsed.rows] == [(1, 2), (2, 4)]


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("", Code.EMPTY_FILE),
        ("name,address,phone\n", Code.EMPTY_FILE),
        ("\n , ,\n", Code.EMPTY_FILE),
        ("City Hospital,1 Main St,555", Code.BAD_COLUMNS),
        ("name;address;phone\nA;B;", Code.BAD_COLUMNS),
        ("name,address,phone_number\nA,B,555", Code.BAD_COLUMNS),
        ("name,address,name\nA,B,C", Code.BAD_COLUMNS),
        ('name,address,phone\nA,"never closed,', Code.UNREADABLE_FILE),
        ("name,address,phone\nCaf\u00e9,B,".encode("latin-1"), Code.UNREADABLE_FILE),
        (b"\x89PNG\r\n\x1a\n\x00\x00", Code.UNREADABLE_FILE),
    ],
)
def test_refuses_unusable_files(content, code):
    parsed = read(content)

    assert parsed.problem.code == code
    assert parsed.rows == []


def test_row_limit_is_inclusive_and_ignores_blank_lines():
    lines = [f"Hospital {n},{n} Main St,\n\n" for n in range(1, 22)]

    assert read(HEADER + "".join(lines[:20])).valid
    refused = read(HEADER + "".join(lines))
    assert refused.problem.code == Code.TOO_MANY_ROWS
    assert "21 hospitals" in refused.problem.message
    assert refused.total == 21


@pytest.mark.parametrize(
    ("line", "code"),
    [
        (",1 Main St,555", Code.NAME_MISSING),
        ("City,  ,555", Code.ADDRESS_MISSING),
        ("City", Code.ADDRESS_MISSING),
        ("City,1 Main St, Delhi,555-1234", Code.EXTRA_VALUES),
        ("C" * 51 + ",1 Main St,", Code.VALUE_TOO_LONG),
        ("Ci\x00ty,1 Main St,", Code.HIDDEN_CHARACTERS),
        ("Ci\u200bty,1 Main St,", Code.HIDDEN_CHARACTERS),
        ("City,1 \x1b[31mMain,", Code.HIDDEN_CHARACTERS),
        ('"Ci\nty",1 Main St,', Code.HIDDEN_CHARACTERS),
        ("City,1 Main St,call us", Code.PHONE_INVALID),
        ("City,1 Main St,12", Code.PHONE_INVALID),
        ("City,1 Main St,=1+234", Code.PHONE_INVALID),
        ("City,1 Main St,555-1234\tx12", Code.PHONE_INVALID),
        ('City,1 Main St,"555-1234 x\n12"', Code.PHONE_INVALID),
    ],
)
def test_finds_bad_rows(line, code):
    assert only_problem(line).code == code


@pytest.mark.parametrize(
    "line",
    [
        "City,1 Main St,+91 (22) 555-1234",
        "City,1 Main St,555-1234 ext. 5",
        "City,1 Main St,555.1234x12",
        # Hindi, with a joiner
        "\u0936\u094d\u200d\u0930\u0940 Hospital,\u092e\u0941\u0902\u092c\u0908,",
        "O'Brien & Sons <Clinic>,1 Main St; DROP TABLE,",  # odd, but only text
    ],
)
def test_accepts_real_world_values(line):
    assert only_problem(line) is None


@pytest.mark.parametrize(
    ("pasted", "plain"),
    [
        ("+91\u00a098765\u202f43210", "+91 98765 43210"),
        ("555\u20110101", "555-0101"),
        ("\u202a +91 98765 43210\u202c", "+91 98765 43210"),
    ],
    ids=["spaces", "dash", "invisible marks"],
)
def test_pasted_phones_become_plain(pasted, plain):
    (row,) = read(HEADER + f"A,B,{pasted}").rows

    assert row.problem is None
    assert row.phone == plain


def test_semicolons_are_explained():
    assert "semicolons" in read("name;address;phone\nA;B;").problem.message


def test_lists_every_problem():
    parsed = read(HEADER + ",,\n,,nope\nCity,1 Main St,nope\nGood,2 Main St,")

    first, second, third = parsed.rows
    assert "name is missing" in first.problem.message
    assert "address is missing" in first.problem.message
    assert "phone number is not valid" in first.problem.message
    assert second.problem.code == Code.PHONE_INVALID
    assert third.problem is None


def test_duplicates_are_found_even_when_spelled_differently_in_unicode():
    parsed = read(HEADER + "Caf\u00e9,1 Main St,\nCafe\u0301,1 Main St,\nCaf\u00e9,2 Main St,")

    assert [row.problem and row.problem.code for row in parsed.rows] == [
        None,
        Code.DUPLICATE_ROW,
        None,
    ]
    assert "row 1" in parsed.rows[1].problem.message


@pytest.mark.parametrize(
    "value", ["'=1", "''+1", "=1+1", "+91 22 555", "-5", "@home", "plain", "'quoted", ""]
)
def test_formula_escaping_can_be_undone(value):
    assert unescape_formula(escape_formula(value)) == value
    assert not escape_formula(value).startswith(("=", "+", "-", "@"))


def test_error_csv_can_be_sent_back_after_fixing_it():
    bad = read(HEADER + "Good,1 Main St,\n=SUM(A1),2 Main St,nope").rows[1]
    content = write_error_csv([bad])
    (record,) = csv.DictReader(io.StringIO(content))
    assert record["name"] == "'=SUM(A1)"
    assert record["row"] == "2"
    assert "phone" in record["problem"]

    fixed = read(content.replace("nope", "+91 22 5555"), corrections=True)

    assert fixed.valid
    assert fixed.rows[0].number == 2
    assert fixed.rows[0].key == ("=SUM(A1)", "2 Main St", "+91 22 5555")


@pytest.mark.parametrize(
    "content",
    [
        HEADER + "A,B,5" + " " * 20_000 + "y",
        "name,address" + "," * 100_000 + "\nA,B" + "," * 100_000,
        HEADER + "A" + "\u0327\u0301" * 40_000 + ",B,",
        HEADER + "\n" * 200_000 + "A,B,",
    ],
    ids=["long phone", "wide header", "many accents", "blank lines"],
)
def test_crafted_files_cannot_freeze_the_service(content):
    started = time.perf_counter()
    read(content)

    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    "content",
    ["name,address,phone\nA,B,", "name,address,phone,row\nA,B,,", "name,address,row\nA,B,two"],
)
def test_corrections_need_row_numbers(content):
    assert read(content, corrections=True).problem.code == Code.BAD_COLUMNS
