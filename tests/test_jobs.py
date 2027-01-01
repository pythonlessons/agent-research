"""The life of a job: the monthly cap, cancel, restart, charges, retention and failed reads."""

import contextlib
import sqlite3
import stat
import threading
from decimal import Decimal

import pytest
from api_support import REPLY_COST, Gate, Moment, api_config, wait_until
from conftest import ENV
from fake_provider import MODEL, error_reply, reply, search_result, text

from agent_research import loop, runner, service
from agent_research.models import JobStatus, Progress
from agent_research.store import DataDirInUseError, Store, timestamp

# The reply cost plus the headroom of the model.
CRASH_COST = "0.503"


def paused():
    return reply(text("step"), stop_reason="pause_turn")


def code(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def test_open_jobs_reserve_their_max_usd(make_api, job_data):
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), config=api_config(alpha={"monthly_usd_cap": 5}))
    first = api.submit(job_data | {"max_usd": "3"}, key="a")
    gate.wait_until_entered()
    assert code(api.post(job_data | {"max_usd": "3"}, key="b")) == (402, "monthly_cap")
    assert api.service._store.find("alpha", "b") is None
    gate.released.set()
    api.finished(first)
    # A finished job counts with its real cost. The next two values are on each side of the cap.
    assert code(api.post(job_data | {"max_usd": "4.997001"}, key="b")) == (402, "monthly_cap")
    api.finished(api.submit(job_data | {"max_usd": "4.997"}, key="b"))


def test_cap_refuses_before_any_provider_call(make_api, job_data):
    api = make_api(reply(text("done")), config=api_config(alpha={"monthly_usd_cap": 1}))
    assert code(api.post(job_data)) == (402, "monthly_cap")
    assert api.provider.requests == []


def test_queued_job_counts_against_the_cap_and_each_caller_has_its_own(make_api, job_data):
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), reply(text("done")), config=api_config(workers=1, alpha={"monthly_usd_cap": 10}))
    api.submit(job_data, key="a")
    api.submit(job_data, key="b")
    assert code(api.post(job_data, key="c")) == (402, "monthly_cap")
    api.submit(job_data, key="c", name="beta")


def test_two_concurrent_submits_cannot_both_pass_the_cap(make_api, job_data, monkeypatch):
    # Each submit waits after it read the spend, until the other one read it too. One write transaction makes that impossible,
    # so the first one stops waiting alone, and the second one then reads the reservation of the first.
    both = threading.Barrier(2, timeout=0.5)
    real = Store._spend

    def spend(store, db, caller, month_start):
        value = real(store, db, caller, month_start)
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait()
        return value

    monkeypatch.setattr(Store, "_spend", spend)
    api = make_api(Gate(reply(text("done"))), config=api_config(alpha={"monthly_usd_cap": 5}))
    responses = []
    threads = [threading.Thread(target=lambda key=key: responses.append(api.post(job_data, key=key))) for key in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert sorted(response.status_code for response in responses) == [202, 402]


def test_finished_job_of_an_earlier_month_does_not_count(make_api, job_data):
    now = Moment(2027, 1, 31, 23, 59, 59)
    api = make_api(reply(text("done")), reply(text("done")), config=api_config(alpha={"monthly_usd_cap": 5}), now=now)
    api.finished(api.submit(job_data, key="a"))
    assert code(api.post(job_data, key="b")) == (402, "monthly_cap")
    now.value = now.value.replace(month=2, day=1, hour=0, minute=0, second=0)
    api.finished(api.submit(job_data, key="b"))


def test_job_counts_in_the_month_in_which_it_ended(make_api, job_data):
    now = Moment(2027, 1, 31, 23, 59, 59)
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), config=api_config(alpha={"monthly_usd_cap": 5}), now=now)
    first = api.submit(job_data | {"max_usd": "3"}, key="a")
    gate.wait_until_entered()
    now.value = now.value.replace(month=2, day=1, hour=0, minute=0, second=1)
    gate.released.set()
    api.finished(first)
    # The February spend holds the cost of this job, although the job started in January.
    assert code(api.post(job_data | {"max_usd": "4.997001"}, key="b")) == (402, "monthly_cap")
    api.finished(api.submit(job_data | {"max_usd": "4.997"}, key="b"))


def test_open_job_of_an_earlier_month_still_counts(make_api, job_data):
    now = Moment(2027, 1, 31)
    api = make_api(Gate(reply(text("done"))), config=api_config(alpha={"monthly_usd_cap": 5}), now=now)
    api.submit(job_data, key="a")
    now.value = now.value.replace(month=2, day=2)
    assert code(api.post(job_data, key="b")) == (402, "monthly_cap")


def test_unreadable_spend_lets_no_job_in(make_api, job_data):
    api = make_api(reply(text("done")), reply(text("done")))
    api.finished(api.submit(job_data, key="a"))
    with sqlite3.connect(api.data_dir / "jobs.db") as db:
        db.execute("UPDATE jobs SET charged_usd = 'not a number'")
    assert code(api.post(job_data, key="b")) == (500, "internal_error")
    assert api.service._store.find("alpha", "b") is None
    assert len(api.provider.requests) == 1


def test_cancel_of_a_queued_job_means_that_it_never_starts(make_api, job_data):
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), config=api_config(workers=1))
    first = api.submit(job_data, key="a")
    second = api.submit(job_data, key="b")
    gate.wait_until_entered()
    response = api.cancel(second)
    assert response.status_code == 200
    view = response.json()
    assert (view["status"], view["started_at"], view["cost_usd"], view["result"]) == ("cancelled", None, "0", None)
    assert view["error"] == {"code": "cancelled", "message": "The job was cancelled."}
    assert view["finished_at"]
    assert api.cancel(second).json() == view
    gate.released.set()
    api.finished(first)
    api.service._runner.close()
    assert len(api.provider.requests) == 1
    assert api.job(second) == view


def test_cancel_stops_a_running_job_before_its_next_request(make_api, job_data):
    gate = Gate(paused())
    api = make_api(gate, reply(text("done")))
    job_id = api.submit(job_data)
    gate.wait_until_entered()
    assert api.cancel(job_id).json()["status"] == "running"
    assert api.cancel(job_id).status_code == 200
    gate.released.set()
    view = api.finished(job_id)
    assert (view["status"], view["cost_usd"], view["error"]["code"]) == ("cancelled", REPLY_COST, "cancelled")
    assert len(api.provider.requests) == 1
    assert api.cancel(job_id).json() == view


def test_cancel_of_a_finished_job_changes_nothing(make_api, job_data):
    api = make_api(reply(text("done")))
    job_id = api.submit(job_data)
    view = api.finished(job_id)
    assert api.cancel(job_id).json() == view


def test_cancel_frees_the_reservation_of_a_queued_job(make_api, job_data):
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), config=api_config(workers=1, alpha={"monthly_usd_cap": 10}))
    api.submit(job_data, key="a")
    second = api.submit(job_data, key="b")
    api.cancel(second)
    api.submit(job_data, key="c")


def test_stopped_service_keeps_queued_jobs_for_the_next_start(make_api, job_data):
    gate = Gate(reply(text("first")))
    first_api = make_api(gate, reply(text("not this one")), config=api_config(workers=1))
    first = first_api.submit(job_data, key="a")
    second = first_api.submit(job_data, key="b")
    gate.wait_until_entered()
    first_api.service.stop_intake()
    assert code(first_api.post(job_data, key="c")) == (503, "shutting_down")
    assert first_api.post(job_data, key="a").status_code == 200
    gate.released.set()
    first_api.finished(first)
    first_api.close()
    assert len(first_api.provider.requests) == 1
    api = make_api(reply(text("second")))
    assert api.finished(second)["result"]["output"] == "second"
    assert api.job(first)["result"]["output"] == "first"


@pytest.mark.parametrize("change", [{"models": []}, {"profiles": []}, None])
def test_queued_job_of_a_revoked_caller_does_not_run(make_api, job_data, change):
    gate = Gate(reply(text("done")))
    first_api = make_api(gate, config=api_config(workers=1))
    first_api.submit(job_data, key="a")
    second = first_api.submit(job_data, key="b")
    gate.wait_until_entered()
    first_api.service.stop_intake()
    gate.released.set()
    first_api.close()
    config = api_config(alpha=change or {})
    if change is None:
        config = config.model_copy(update={"callers": {"beta": config.callers["beta"]}})
    api = make_api(reply(text("done")), config=config)
    row = wait_until(lambda: (found := api.service._store.get("alpha", second))["finished_at"] and found)
    assert (row["status"], row["error_code"], row["charged_usd"]) == ("failed", "not_allowed", "0")
    assert api.provider.requests == []


def test_finish_of_a_queued_job_changes_nothing(make_api, job_data):
    api = make_api(Gate(reply(text("done"))), config=api_config(workers=1))
    api.submit(job_data, key="a")
    queued = api.submit(job_data, key="b")
    before = api.job(queued)
    api.service._store.finish(queued, JobStatus.SUCCEEDED, "2027-01-01T00:00:00.000000Z", cost=Decimal(1))
    assert api.job(queued) == before
    assert before["status"] == "queued"


def test_job_cancelled_before_its_turn_is_no_crash(make_api, job_data, caplog):
    gate = Gate(reply(text("done")))
    api = make_api(gate, reply(text("done")), config=api_config(workers=1))
    api.submit(job_data, key="a")
    cancelled = api.submit(job_data, key="b")
    last = api.submit(job_data, key="c")
    gate.wait_until_entered()
    api.cancel(cancelled)
    gate.released.set()
    # One worker takes the jobs in order, so the turn of the cancelled job is over when the last job ends.
    api.finished(last)
    api.service._runner.close()
    assert "crashed" not in caplog.text


def test_price_change_before_the_run_changes_the_crash_charge(make_api, job_data, monkeypatch):
    gate = Gate(reply(text("done")))
    first_api = make_api(gate, config=api_config(workers=1))
    first_api.submit(job_data, key="a")
    queued = first_api.submit(job_data, key="b")
    gate.wait_until_entered()
    first_api.service.stop_intake()
    gate.released.set()
    first_api.close()

    def broken(blocks, schema):
        raise RuntimeError("words")

    monkeypatch.setattr(loop, "_read_output", broken)
    config = api_config(workers=1)
    price = config.prices[MODEL].model_copy(update={"headroom_usd": Decimal("0.70")})
    api = make_api(reply(text("done")), config=config.model_copy(update={"prices": {MODEL: price}}))
    assert api.finished(queued)["cost_usd"] == "0.703"


def test_job_that_the_server_cannot_prepare_costs_nothing(make_api, job_data, caplog):
    gate = Gate(reply(text("done")))
    env = dict(ENV)
    api = make_api(gate, env=env, config=api_config(workers=1))
    api.submit(job_data, key="a")
    second = api.submit(job_data, key="b")
    gate.wait_until_entered()
    env.clear()
    gate.released.set()
    view = api.finished(second)
    assert (view["status"], view["cost_usd"], view["error"]["code"]) == ("failed", "0", "service_unavailable")
    assert "RESEARCH_API_KEY" not in view["error"]["message"]
    assert len(api.provider.requests) == 1
    # The worker stops after the refusal.
    api.service._runner.close()
    assert "crashed" not in caplog.text


def test_failed_job_is_charged_its_real_cost(make_api, job_data):
    api = make_api(reply(text("no"), stop_reason="refusal"))
    view = api.finished(api.submit(job_data))
    assert (view["status"], view["cost_usd"], view["error"]["code"]) == ("failed", REPLY_COST, "refusal")
    assert api.cancel(view["id"]).json() == view


def test_crash_in_the_job_loop_charges_the_cost_and_the_headroom(make_api, job_data, monkeypatch):
    def broken(blocks, schema):
        raise RuntimeError("words")

    monkeypatch.setattr(loop, "_read_output", broken)
    api = make_api(reply(text("done")))
    view = api.finished(api.submit(job_data))
    assert (view["status"], view["cost_usd"], view["error"]["code"]) == ("failed", CRASH_COST, "internal_error")
    assert view["progress"]["cost_usd"] == REPLY_COST


def test_crash_outside_the_job_loop_charges_the_saved_cost_and_the_headroom(make_api, job_data, monkeypatch):
    real = runner.run_job

    def broken(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("words")

    monkeypatch.setattr(runner, "run_job", broken)
    api = make_api(reply(text("done")))
    view = api.finished(api.submit(job_data))
    assert (view["status"], view["cost_usd"], view["result"]) == ("failed", CRASH_COST, None)
    assert view["error"] == {"code": "internal_error", "message": "Unexpected RuntimeError."}


def test_failed_request_before_any_reply_keeps_a_charge_of_zero(make_api, job_data):
    api = make_api(error_reply(401, "authentication_error"))
    view = api.finished(api.submit(job_data))
    assert (view["status"], view["cost_usd"]) == ("failed", "0")


def test_restart_marks_running_jobs_interrupted_and_runs_only_the_queued_ones(make_api, job_data):
    """The stored state of a process that stopped inside two jobs. `test_server.py` kills a real process."""
    gate = Gate(reply(text("done")))
    first_api = make_api(gate, config=api_config(workers=1))
    first_api.submit(job_data, key="a")
    running = [first_api.submit(job_data, key=key) for key in ("b", "c")]
    queued = [first_api.submit(job_data, key=key) for key in ("d", "e")]
    gate.wait_until_entered()
    first_api.service.stop_intake()
    gate.released.set()
    first_api.close()
    store = Store(first_api.data_dir)
    for job_id in running:
        assert store.claim(job_id, "2027-01-01T00:00:00.000000Z")
        store.save_progress(job_id, Progress(1, 0, 0, Decimal(REPLY_COST)))
    store.close()
    api = make_api(reply(text("second")), reply(text("third")), config=api_config(workers=1))
    views = [api.job(job_id) for job_id in running]
    for view in views:
        assert (view["status"], view["cost_usd"], view["result"]) == ("interrupted", CRASH_COST, None)
        assert view["progress"] == {"requests": 1, "searches": 0, "fetches": 0, "cost_usd": REPLY_COST}
        assert view["error"] == {"code": "interrupted", "message": "The service stopped while the job ran."}
        assert view["finished_at"]
    assert [api.finished(job_id)["result"]["output"] for job_id in queued] == ["second", "third"]
    api.service._runner.close()
    assert len(api.provider.requests) == 2
    assert [api.cancel(job_id).json() for job_id in running] == views
    # Job "a" and the two queued jobs are charged their reply cost, and the interrupted jobs their cost and headroom.
    with api.service._store._connect() as db:
        spend = api.service._store._spend(db, "alpha", "2027-01-01T00:00:00.000000Z")
    assert spend == 3 * Decimal(REPLY_COST) + 2 * Decimal(CRASH_COST)


def test_second_process_cannot_use_the_data_directory(make_api, tmp_path):
    api = make_api()
    with pytest.raises(DataDirInUseError):
        Store(api.data_dir)
    api.close()
    Store(api.data_dir).close()


def test_data_directory_and_database_are_owner_only(make_api):
    data_dir = make_api().data_dir
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in data_dir.iterdir()} == {0o600}


def stored_bytes(data_dir) -> bytes:
    return b"".join(path.read_bytes() for path in data_dir.iterdir())


def finished_marker_job(api, job_data) -> str:
    marked = job_data | {"input": "marker-input words", "instructions": "marker-rules", "scope": "marker-scope"}
    job_id = api.submit(marked)
    api.finished(job_id)
    return job_id


def marker_reply():
    return reply(search_result("s1", "https://example.com/marker-page"), text("marker-output words"))


MARKERS = (b"marker-input", b"marker-rules", b"marker-scope", b"marker-page", b"marker-output")


def test_purge_removes_old_content_and_keeps_the_account(make_api, job_data):
    now = Moment(2027, 1, 1)
    api = make_api(marker_reply(), now=now)
    job_id = finished_marker_job(api, job_data)
    before = api.job(job_id)
    assert all(marker in stored_bytes(api.data_dir) for marker in MARKERS)
    now.value = now.value.replace(day=31)
    api.service.purge()
    assert api.job(job_id) == before
    now.value = now.value.replace(second=1)
    api.service.purge()
    after = api.job(job_id)
    assert after == before | {"result": None, "scope": None}
    assert (after["status"], after["cost_usd"]) == ("succeeded", "0.003")
    assert [marker for marker in MARKERS if marker in stored_bytes(api.data_dir)] == []
    marked = job_data | {"input": "marker-input words", "instructions": "marker-rules", "scope": "marker-scope"}
    assert api.post(marked).json() == {"id": job_id, "status": "succeeded"}


def test_start_purges_and_the_retention_time_is_configurable(make_api, job_data):
    now = Moment(2027, 1, 1)
    first_api = make_api(marker_reply(), now=now)
    job_id = finished_marker_job(first_api, job_data)
    first_api.close()
    now.value = now.value.replace(day=3)
    api = make_api(config=api_config(retention_days=1), now=now)
    assert api.job(job_id)["result"] is None


def test_running_service_purges_again(make_api, job_data, monkeypatch):
    monkeypatch.setattr(service, "PURGE_INTERVAL_SECONDS", 0.01)
    now = Moment(2027, 1, 1)
    api = make_api(marker_reply(), now=now)
    job_id = finished_marker_job(api, job_data)
    now.value = now.value.replace(month=3)
    wait_until(lambda: api.job(job_id)["result"] is None)


def test_purge_keeps_open_jobs(make_api, job_data):
    now = Moment(2027, 1, 1)
    api = make_api(Gate(reply(text("done"))), config=api_config(workers=1), now=now)
    api.submit(job_data, key="a")
    queued = api.submit(job_data | {"scope": "kept"}, key="b")
    now.value = now.value.replace(month=6)
    api.service.purge()
    assert api.job(queued)["scope"] == "kept"
    assert api.service._store.get("alpha", queued)["request"]


def test_saved_times_sort_as_times():
    early, late = Moment(2027, 1, 2, 3, 4, 5), Moment(2027, 1, 2, 3, 4, 5, 1)
    assert timestamp(early.value) == "2027-01-02T03:04:05.000000Z"
    assert timestamp(early.value) < timestamp(late.value)


def test_job_over_its_own_cap_ends_as_budget_exceeded(make_api, job_data):
    api = make_api(reply(text("done")))
    view = api.finished(api.submit(job_data | {"max_usd": "0.49"}))
    assert (view["status"], view["result"]["status"], view["cost_usd"]) == ("budget_exceeded", "budget_exceeded", "0")
    assert view["error"]["code"] == "budget_exceeded"
    assert api.cancel(view["id"]).json() == view
