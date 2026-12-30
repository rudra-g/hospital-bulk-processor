"""Every problem a user can meet, in plain English. The API and error CSV both read from here."""

from enum import StrEnum
from http import HTTPStatus

from fastapi import HTTPException
from pydantic import BaseModel


class Problem(BaseModel):
    """Every error in every response looks like this, and is always called `error`."""

    code: str
    message: str
    how_to_fix: str
    can_retry: bool


class ErrorReply(BaseModel):
    """The reply when there is no batch to report on."""

    error: Problem


class Code(StrEnum):
    # The whole file
    EMPTY_FILE = "EMPTY_FILE"
    UNREADABLE_FILE = "UNREADABLE_FILE"
    BAD_COLUMNS = "BAD_COLUMNS"
    TOO_MANY_ROWS = "TOO_MANY_ROWS"
    # One row
    EXTRA_VALUES = "EXTRA_VALUES"
    NAME_MISSING = "NAME_MISSING"
    ADDRESS_MISSING = "ADDRESS_MISSING"
    VALUE_TOO_LONG = "VALUE_TOO_LONG"
    HIDDEN_CHARACTERS = "HIDDEN_CHARACTERS"
    PHONE_INVALID = "PHONE_INVALID"
    DUPLICATE_ROW = "DUPLICATE_ROW"
    # The hospital directory
    DIRECTORY_TIMEOUT = "DIRECTORY_TIMEOUT"
    DIRECTORY_UNAVAILABLE = "DIRECTORY_UNAVAILABLE"
    DIRECTORY_BUSY = "DIRECTORY_BUSY"
    DIRECTORY_REFUSED = "DIRECTORY_REFUSED"
    DIRECTORY_BATCH_FULL = "DIRECTORY_BATCH_FULL"
    DIRECTORY_BLOCKED = "DIRECTORY_BLOCKED"
    ACTIVATION_REFUSED = "ACTIVATION_REFUSED"
    BATCH_MISMATCH = "BATCH_MISMATCH"
    OUT_OF_TIME = "OUT_OF_TIME"
    # Requests
    INVALID_REQUEST = "INVALID_REQUEST"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    BATCH_NOT_FOUND = "BATCH_NOT_FOUND"
    NO_FAILED_ROWS = "NO_FAILED_ROWS"
    CANNOT_RESUME = "CANNOT_RESUME"
    NEEDS_CORRECTIONS = "NEEDS_CORRECTIONS"
    NEEDS_NEW_UPLOAD = "NEEDS_NEW_UPLOAD"
    BAD_CORRECTIONS = "BAD_CORRECTIONS"
    CANNOT_CANCEL = "CANNOT_CANCEL"
    KEY_REUSED = "KEY_REUSED"
    TOO_MANY_UPLOADS = "TOO_MANY_UPLOADS"
    QUEUE_FULL = "QUEUE_FULL"
    TOO_MANY_UNFINISHED = "TOO_MANY_UNFINISHED"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# The HTTP status for problems that refuse a whole request. The others appear inside reports.
STATUS = {
    Code.INVALID_REQUEST: HTTPStatus.UNPROCESSABLE_CONTENT,
    Code.FILE_TOO_LARGE: HTTPStatus.CONTENT_TOO_LARGE,
    Code.BATCH_NOT_FOUND: HTTPStatus.NOT_FOUND,
    Code.NO_FAILED_ROWS: HTTPStatus.NOT_FOUND,
    Code.CANNOT_RESUME: HTTPStatus.CONFLICT,
    Code.NEEDS_CORRECTIONS: HTTPStatus.CONFLICT,
    Code.NEEDS_NEW_UPLOAD: HTTPStatus.CONFLICT,
    Code.BAD_CORRECTIONS: HTTPStatus.UNPROCESSABLE_CONTENT,
    Code.CANNOT_CANCEL: HTTPStatus.CONFLICT,
    Code.KEY_REUSED: HTTPStatus.CONFLICT,
    Code.TOO_MANY_UPLOADS: HTTPStatus.TOO_MANY_REQUESTS,
    Code.TOO_MANY_UNFINISHED: HTTPStatus.TOO_MANY_REQUESTS,
    Code.QUEUE_FULL: HTTPStatus.SERVICE_UNAVAILABLE,
    Code.DATABASE_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    Code.INTERNAL_ERROR: HTTPStatus.INTERNAL_SERVER_ERROR,
}

RESUME = "Nothing is wrong with your data. Resume the batch to try again."
CANCEL_AGAIN = "Send the cancel request again."

# code: (message, how to fix it, can the same request succeed later?)
CATALOGUE: dict[Code, tuple[str, str, bool]] = {
    Code.EMPTY_FILE: ("The file has no hospitals in it.", "Add at least one row.", False),
    Code.UNREADABLE_FILE: (
        "The file could not be read as a CSV. {reason}",
        "In Excel, choose Save As and pick 'CSV UTF-8 (Comma delimited)'.",
        False,
    ),
    Code.BAD_COLUMNS: (
        "{reason}",
        "Make the first line exactly: name,address,phone",
        False,
    ),
    Code.TOO_MANY_ROWS: (
        "The file has {count} hospitals, but the limit is {limit}.",
        "Split it into files of {limit} or fewer.",
        False,
    ),
    Code.EXTRA_VALUES: (
        "This row has more values than there are columns.",
        "Put quotes around any value that contains a comma.",
        False,
    ),
    Code.NAME_MISSING: ("The name is missing.", "Add a name.", False),
    Code.ADDRESS_MISSING: ("The address is missing.", "Add an address.", False),
    Code.VALUE_TOO_LONG: (
        "The {field} has {length} characters, but the limit is {limit}.",
        "Shorten the {field}.",
        False,
    ),
    Code.HIDDEN_CHARACTERS: (
        "The {field} contains hidden characters that cannot be stored.",
        "Delete the {field} and type it again.",
        False,
    ),
    Code.PHONE_INVALID: (
        "The phone number is not valid.",
        "Use digits, spaces and + - ( ) . / # only, and x for an extension. Or leave it blank.",
        False,
    ),
    Code.DUPLICATE_ROW: ("This row is the same as row {other}.", "Remove or change it.", False),
    Code.DIRECTORY_TIMEOUT: ("The hospital directory did not respond in time.", RESUME, True),
    Code.DIRECTORY_UNAVAILABLE: ("The hospital directory was not available.", RESUME, True),
    Code.DIRECTORY_BUSY: ("The hospital directory was too busy.", RESUME, True),
    Code.DIRECTORY_REFUSED: (
        "The hospital directory did not accept this hospital.",
        "Check the name, address and phone, then resume with a corrected file.",
        False,
    ),
    Code.DIRECTORY_BATCH_FULL: (
        "The hospital directory allows no more hospitals in this batch.",
        RESUME,
        True,
    ),
    Code.DIRECTORY_BLOCKED: (
        "The hospital directory's firewall blocked this hospital.",
        "It does this to text that looks like code, such as SQL. Reword the name and address, then "
        "resume with a corrected file.",
        False,
    ),
    Code.ACTIVATION_REFUSED: (
        "Every hospital was created, but the directory refused to activate the batch.",
        "Resume the batch to try again, or cancel it and start over.",
        True,
    ),
    Code.BATCH_MISMATCH: (
        "The hospitals in the directory do not match your file, so the batch was not activated.",
        "Resume the batch to try again, or cancel it and start over.",
        True,
    ),
    Code.OUT_OF_TIME: ("The batch ran out of time before this finished.", RESUME, True),
    Code.INVALID_REQUEST: ("{reason}", "See /docs for what this endpoint accepts.", False),
    Code.FILE_TOO_LARGE: (
        "The file is larger than {limit} KB.",
        "Upload a smaller file.",
        False,
    ),
    Code.BATCH_NOT_FOUND: ("There is no batch with this ID.", "Check the batch ID.", False),
    Code.NO_FAILED_ROWS: ("This batch has no failed rows.", "There is nothing to fix.", False),
    Code.CANNOT_RESUME: (
        "This batch is {status}, so it cannot be resumed.",
        "Only a batch that has stopped with failures can be resumed.",
        False,
    ),
    Code.NEEDS_CORRECTIONS: (
        "This file was rejected, so it needs corrections before it can be resumed.",
        "Fix the rows in the error CSV and send it with the resume request.",
        False,
    ),
    Code.NEEDS_NEW_UPLOAD: (
        "This file was rejected as a whole, so it cannot be resumed.",
        "Fix the file and upload it again.",
        False,
    ),
    Code.BAD_CORRECTIONS: (
        "The corrected file could not be used. {reason}",
        "Edit the error CSV for this batch, and keep its 'row' column unchanged.",
        False,
    ),
    Code.CANNOT_CANCEL: (
        "This batch is {status}, so it cannot be cancelled.",
        "A batch cannot be cancelled once it is active or cancelled, or if its file was rejected.",
        False,
    ),
    Code.KEY_REUSED: (
        "This Idempotency-Key was already used with a different file.",
        "Use a new key for each new file.",
        False,
    ),
    Code.TOO_MANY_UPLOADS: (
        "You have sent too many requests in the last minute.",
        "Wait a minute and try again.",
        True,
    ),
    Code.TOO_MANY_UNFINISHED: (
        "You already have {limit} files in progress, which is the most for one person.",
        "Wait until some have finished, then try again. Nothing was saved.",
        True,
    ),
    Code.QUEUE_FULL: (
        "Too many batches are being processed right now.",
        "Wait a moment and try again. Nothing was saved.",
        True,
    ),
    Code.DATABASE_UNAVAILABLE: (
        "The service cannot reach its database.",
        "Wait a moment and try again.",
        True,
    ),
    Code.INTERNAL_ERROR: (
        "Something went wrong on our side.",
        "Try again. If it keeps happening, tell us when it happened.",
        True,
    ),
}


def problem(code: Code, **details: object) -> Problem:
    message, how_to_fix, can_retry = CATALOGUE[code]
    return Problem(
        code=code,
        message=message.format(**details),
        how_to_fix=how_to_fix.format(**details),
        can_retry=can_retry,
    )


class ApiError(HTTPException):
    """A request we refuse. FastAPI lets HTTPException through from anywhere, even mid-upload."""

    def __init__(self, code: Code, retry_after: int | None = None, **details: object) -> None:
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        self.problem = problem(code, **details)
        super().__init__(STATUS[code], self.problem.message, headers)
