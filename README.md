# Hospital Bulk Processor

**Try it: https://paribus-takehome-rudraraj.duckdns.org** ([every endpoint](https://paribus-takehome-rudraraj.duckdns.org/docs)). It creates hospitals in the real directory, and takes up to 10 files at a time from each person.

Upload CSV files of hospitals. This service creates every hospital through the Paribus Hospital Directory API, activates each file as one batch, and tells you in plain English what happened.

| Measured with the real directory | One call after another | This service, live |
|---|---|---|
| 20 hospitals, 1 file | 107 seconds | **7 seconds** of processing |
| 200 hospitals, 10 files at once | about 18 minutes (estimated) | **3 minutes 9 seconds** |

The brief needs one file at a time. In real life many people upload at once, so this is built for that: people take turns, and small waiting files go before big ones. If a call fails or a part crashes, the work carries on by itself, without creating hospitals twice.

**Tested with a power cut:** we hard-reset the live server 10 seconds into uploading 100 hospitals. It came back by itself and finished all five files within 101 seconds of the upload. Every hospital existed exactly once.

![Three files being processed at the same time](docs/page.png)

If a file has mistakes, nothing is created, and each row says what to fix:

![A rejected file, with what to fix in each row](docs/errors.png)

## Run it

You need Docker with Compose. To try it with a fake hospital directory:

    docker compose -f docker-compose.yml -f compose.fake.yml up --build

To use the real one, stop the fake one first. This **creates hospitals in the live directory**:

    docker compose up --build

| Address | What it is |
|---|---|
| http://localhost:8000 | Upload files and watch them. Try `samples/hospitals.csv`, then `samples/with-errors.csv` |
| http://localhost:8000/docs | Every endpoint, explained, ready to try |
| http://localhost:3000 | Monitoring. Log in as `admin` / `admin` |

Or use the API (in Windows PowerShell, write `curl.exe`):

    curl -F file=@samples/hospitals.csv http://localhost:8000/hospitals/bulk

To change a setting, copy `.env.example` to `.env`, edit it, and run the same `docker compose up` command again.

## How it works

1. The web app checks the file and saves its rows in Postgres.
2. Workers take the rows from Postgres and create the hospitals, up to 40 at a time.
3. When all hospitals of a file exist, a worker activates them together.

The reasons behind this are in [architecture and design choices](docs/DESIGN.md).

## How the brief is covered

| Requirement | Where |
|---|---|
| Bulk upload, batch ID, activation, full results | `POST /hospitals/bulk` |
| **Bonus:** performance | Many hospitals at once, at the speed the directory accepts. Small files go first, and people take turns |
| **Bonus:** progress tracking | `GET /hospitals/bulk/{batch_id}`, and the page |
| **Bonus:** resume | `POST /hospitals/bulk/{batch_id}/resume` retries only what failed |
| **Bonus:** CSV validation | `POST /hospitals/bulk/validate` |
| **Bonus:** testing | `tests`, and `tests_stack`, which kills real containers |
| **Bonus:** Docker | `Dockerfile` and `docker-compose.yml` |

The directory states a limit of 30 creates a minute, but accepts about 60, so we start there. To keep to 30, set `MAX_CREATES_PER_MINUTE=30`.

## Find your way around

| Part | Files in `app` |
|---|---|
| Web app | `main.py` starts it, `api.py` has the endpoints, `static` is the page, `csv_file.py` checks files, `duplicates.py` finds existing hospitals, `report.py` builds the reply, `limits.py` stops floods |
| Workers | `worker.py` is the loop, `jobs.py` does one job, `directory.py` calls the Hospital Directory API |
| Sweeper | `sweeper.py` |
| Rules they all share | `batches.py` decides what happens next and whose file goes first, `pace.py` how fast |
| By hand | `cleanup.py` deletes old batches. The sweeper also uses it, to limit rejected files |
| Basics | `db.py`, `config.py`, `errors.py`, `logs.py`, `metrics.py` |

Also here: [running it on a server](docs/DEPLOY.md) and [sample files](samples/README.md).

## Monitoring

Grafana shows what is running, how fast, what failed and why, any problem right now, and how many people opened the page or used the API. Paste a batch ID there to follow one file.

**See it live: https://status.paribus-takehome-rudraraj.duckdns.org** (view only: user `paribus`, password `paribus`)

![The monitoring dashboard](docs/dashboard.png)

## Test it

You need [uv](https://docs.astral.sh/uv/) and Docker.

    uv run pytest               # about 1 minute
    uv run pytest tests_stack   # about 9 minutes, breaks real containers. Stop yours first
