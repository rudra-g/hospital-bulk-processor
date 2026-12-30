from datetime import timedelta
from uuid import uuid4

from app import cleanup
from app.cleanup import clean_up
from app.db import now, session
from app.sweeper import sweep
from tests.conftest import change_batch, make_csv

MOST_SQL_PARAMETERS = 65_535


def test_only_old_finished_batches_are_deleted(upload, client, workers, fake):
    old = upload(make_csv(2)).json()["batch_id"]
    recent = upload(make_csv(1)).json()["batch_id"]
    workers.hold = True
    unfinished = upload(make_csv(1), mode="async").json()["batch_id"]
    for batch_id in (old, unfinished):
        change_batch(batch_id, finished_at=now() - timedelta(days=31))

    def codes():
        return [client.get(f"/hospitals/bulk/{i}").status_code for i in (old, recent, unfinished)]

    assert clean_up(30, really_delete=False) == 1
    assert codes() == [200, 200, 200], "counting must not delete"
    assert clean_up(30, really_delete=True) == 1
    assert codes() == [404, 200, 200]
    assert len(fake.hospitals()) == 3, "the directory must be left alone"


def test_only_the_newest_rejected_files_are_kept(upload, client, monkeypatch):
    monkeypatch.setattr(cleanup, "MOST_REJECTED", 2)
    completed = upload(make_csv(1)).json()["batch_id"]
    rejected = [upload("name,address\nA,").json()["batch_id"] for _ in range(4)]

    sweep()

    codes = [client.get(f"/hospitals/bulk/{i}").status_code for i in (completed, *rejected)]
    assert codes == [200, 404, 404, 200, 200]


def test_more_batches_than_postgres_takes_parameters(postgres):
    with session() as db, db.begin():
        cleanup._delete(db, [uuid4() for _ in range(MOST_SQL_PARAMETERS + 1)])
