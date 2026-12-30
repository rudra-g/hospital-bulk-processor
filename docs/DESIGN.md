# Architecture and design choices

```mermaid
flowchart TD
    client[Browser or API user] --> caddy[Caddy: HTTPS]
    caddy --> api[Web app]
    api <-->|uploads, progress| pg[(Postgres)]
    api -->|looks for duplicates| hospital
    pg <-->|rows, results| worker[4 workers, 10 threads each]
    worker --> hospital[Hospital Directory API]
    sweeper[Sweeper] -->|frees stuck work| pg
```

| Part | What it does |
|---|---|
| **Web app** | Takes uploads, checks them and shows progress |
| **Postgres** | Stores everything. It is also the queue |
| **Workers** | Create the hospitals. If one dies, the others carry on |
| **Sweeper** | Frees the work that a dead worker was holding |
| **Caddy** | HTTPS, only on a public server |
| **Monitoring** | Prometheus, Loki, Alloy and Grafana: a dashboard, logs and alerts |

## What happens to a file

1. The web app checks the CSV. If anything is wrong, it says what to fix and creates nothing.
2. It saves the file's rows in Postgres. From then on, they are in the queue.
3. The workers take waiting rows, up to 40 at a time, and create one hospital for each.
4. When every row is done, a worker compares our rows with the directory's, fixes any difference, and activates the batch.
5. If some rows fail for good, the batch is not activated. The others are kept, and a resume retries only the failures.

## Design choices

**Postgres is the queue.** We started with Celery and Redis, but their queue could disagree with the rows in Postgres. With one queue, that cannot happen, and there are two fewer tools to run.

**Many rows at once.** Creating one hospital takes the directory 5 to 8 seconds, so nearly all of our time is waiting. On the live directory, 58 hospitals took over 5 minutes one by one, and 14 seconds in parallel.

**Threads for speed, separate processes for safety.** Threads are enough for work that mostly waits. Several processes are hardly faster than one (14 seconds against 15), but when one crashes, the website stays up and the others carry on.

**The speed adjusts itself.** The directory states a limit of 30 creates a minute, but refused only 2 of 110 when we sent 60 a minute. So we start at 60, slow down after a refusal, and speed up after a full minute without one. Its owner never gets more than 40 creates at a time from us, and no new ones for a while after a refusal. `MAX_CREATES_PER_MINUTE=30` keeps to the stated limit.

**Which file goes next.** Three rules, in this order:

1. *Finish what has begun.* A file is worth nothing until all its hospitals exist.
2. *People take turns,* one file each. We tell them apart by IP address.
3. *Small and old files first.* The lowest score wins: upload time plus 15 seconds for each hospital still to create. If someone was served since, their time counts from then.

So a small file overtakes a big one, but for less than 5 minutes. We uploaded 3 full files and 10 small ones together to our fake directory, at 60 creates a minute, and the average wait fell from 52 to 16 seconds. In return, two of the full files waited about a minute.

**No hospital twice.** A create can succeed after we gave up waiting for it. So we look for the hospital before every retry, and check the batch again after 1, 5 and 15 more minutes if there was any doubt.

**A crash loses nothing.** A worker holds a row for at most 75 seconds. After that, another one may take it, and a late answer from the first is ignored.

**Exact counts come from the logs, speeds from Prometheus.** Prometheus estimates between its samples, and misses the first event of each kind. That is fine for a speed, but not for counting visitors, failures or rescued work.

**Three ways to wait.** `auto` answers after a minute at most, `sync` when the file is done, and `async` at once. All three return the same report.

**A finished file returns `200`, even if some rows failed.** The request worked, and the report says what happened to each hospital. An error code would make some programs upload the file again.

**Possible duplicates are a warning, not an error.** Two similar hospitals can both be right, so a person decides. The warning appears when a file is checked, on the page or with `POST /hospitals/bulk/validate`. It covers only hospitals that this service created.

**At most 20 hospitals in a file.** The brief says so, and the directory enforces it.

## When something breaks

| What | What happens |
|---|---|
| A worker | Its rows are picked up again after 75 to 85 seconds |
| The web app | Files carry on, and progress is back when it returns |
| Postgres | Uploads get a `503`, and work continues when it returns |
| The whole server | It starts again and carries on by itself. After a hard reset, 100 hospitals were done 101 seconds after their upload |
| The directory, for almost 9 minutes | We retry until it works |
| The directory, for longer | The rows fail, and can be resumed |

## Known limits

- The directory is the bottleneck, at about one hospital a second. Our side can do about 150.
- Everything runs on one server with one Postgres.
- There is no login, so that it is easy to try. Anyone can see the history, and resume or cancel a file that is not active yet. Do not upload real data.
- One IP address can have 40 unfinished files, and everyone together 100. The live demo allows 10 for each address.
- A create that arrives more than 20 minutes late would stay in the directory.
- Visitors are told apart by IP address, so an office can count as one. The logs hold only a code for each address, not the address itself.
- Old files stay in our database until someone runs `app/cleanup.py`. See the [server guide](DEPLOY.md).
