# Sample files

Files to try the service with. Every hospital in them is made up. Those in the `live-` files are named `TEST`, so that they are easy to find.

**Uploading a file creates real entries in the directory that the app uses,** unless the file is rejected. By default, that is the live directory.

## Files that work

| File | What it tests |
|---|---|
| `hospitals.csv` | An ordinary file of 3 |
| `live-one-row.csv` | The smallest file |
| `live-test-3.csv` | A small first try |
| `live-test-20.csv` | The largest file allowed, with accents, Hindi and line breaks |
| `live-other-column-order.csv` | Columns in another order and in capitals, with no phone column |
| `live-longest-values.csv` | The longest name, address and phone allowed |
| `live-together-a.csv`, `-b`, `-c` | Choose all three at once. They hold 20, 12 and 6 hospitals |

## Files that work, but give a warning

The page shows the warning before anything is created. With the API, use `POST /hospitals/bulk/validate`.

| File | What it tests |
|---|---|
| `live-near-duplicates.csv` | Row 2 has the same name and address as row 1 |
| `live-overlaps-with-live-test-3.csv` | Upload `live-test-3.csv` first. Rows 1 and 3 are then found, even though row 1 is written differently |

## A file that fails in part

`live-odd-text.csv` has HTML, SQL, quotes, Tamil, Arabic, Chinese and an emoji. The live directory's firewall blocks the name with SQL in it, so that row fails and says why. The fake directory accepts them all.

## Files that are rejected

Nothing is created by these, so they are safe to try at any time.

| File in `rejected` | Why |
|---|---|
| `21-rows.csv` | One more than the limit |
| `empty.csv`, `header-only.csv` | No hospitals |
| `no-header.csv`, `wrong-column-name.csv`, `semicolons.csv` | The columns are not recognized |
| `address-comma-without-quotes.csv` | One value too many in row 2 |
| `quote-never-closed.csv`, `not-utf-8.csv`, `picture-renamed-to-csv.csv` | Cannot be read |
| `same-row-twice.csv` | Row 3 is exactly the same as row 1 |
| `hidden-characters.csv` | Characters that nobody can see |
| `bad-phones.csv` | Three values that are not phone numbers |
| `name-too-long.csv` | More than 255 characters |
| `many-problems.csv` | Several at once. All are listed together |

`with-errors.csv` is rejected too. Use it to try the error CSV: upload it with `POST /hospitals/bulk`, download its `errors.csv`, correct every row without removing any, and send that to `resume`.

## Cleaning up after a live test

Copy the batch ID from the page, then run this. In Windows PowerShell, write `curl.exe`:

    curl -X DELETE "https://hospital-directory.onrender.com/hospitals/batch/BATCH_ID"
