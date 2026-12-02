"""MF仕訳帳の非公開取込（TD 7264828545）。合成データのみ。"""
from datetime import datetime, timezone
import sqlite3

from yuge_finance.api.moneyforward_client import MoneyForwardError
from yuge_finance.ingest import mf_journals
from yuge_finance.ingest.moneyforward_bank import _connect

NOW = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)  # 10:00 JST, November still open


class FakeClient:
    office_code = "1234-5678"

    def __init__(self, months=None, refuse=None):
        self.months = months or {}
        self.refuse = refuse
        self.calls = []

    def get_office(self):
        return {"code": self.office_code}

    def list_journals(self, start, end):
        self.calls.append((start, end))
        if self.refuse:
            raise MoneyForwardError("refused", status_code=self.refuse)
        return self.months.get(start[:7], [])


def seed(state_dir, first="2026-08-19"):
    conn = _connect(state_dir)
    with conn:
        conn.execute("INSERT INTO transactions VALUES ('1234-5678','t1','kirayaka',?,100,'EXPENSE','none','{}','h','s','s','r',1)", (first,))
    conn.close()


def j(identity, day, tid=None, memo=""):
    return {"id": identity, "transaction_date": day, "transaction_id": tid, "memo": memo, "number": 1, "branches": []}


def rows(state_dir, sql, *args):
    conn = sqlite3.connect(state_dir / "ledger.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def test_closed_months_only_complete_snapshot_and_daily_refresh(tmp_path):
    seed(tmp_path)
    client = FakeClient({"2026-10": [j("a", "2026-10-03", "T1"), j("b", "2026-10-31", memo="GOS:JNL-0123456789abcd")]})
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert [c[0] for c in client.calls] == ["2026-08-01", "2026-09-01", "2026-10-01"], "November is not closed"
    assert out["status"] == "complete" and out["months"]["2026-10"] == {"status": "complete", "count": 2}
    assert out["months"]["2026-09"] == {"status": "complete", "count": 0}, "a fetched empty month is a fetched month"
    assert rows(tmp_path, "SELECT transaction_id FROM mf_journals WHERE id='a'") == [{"transaction_id": "T1"}]
    again = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert again["status"] == "nothing_due" and len(client.calls) == 3
    # A journal removed in MF does not linger after the month is read again.
    client.months["2026-10"] = [j("a", "2026-10-03", "T1")]
    later = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=later)
    assert rows(tmp_path, "SELECT id FROM mf_journals WHERE month='2026-10'") == [{"id": "a"}]


def test_refusal_is_recorded_not_zero_and_never_raises(tmp_path):
    seed(tmp_path)
    client = FakeClient(refuse=403)
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert out["status"] == "forbidden" and len(client.calls) == 1, "one refusal stops asking"
    assert rows(tmp_path, "SELECT month, status, journal_count, error_code, last_attempt_status FROM mf_journal_months ORDER BY month") == [
        {"month": "2026-08", "status": "never_complete", "journal_count": None, "error_code": "http_403", "last_attempt_status": "forbidden"},
        {"month": "2026-09", "status": "never_complete", "journal_count": None, "error_code": None, "last_attempt_status": "not_attempted_after_forbidden"},
        {"month": "2026-10", "status": "never_complete", "journal_count": None, "error_code": None, "last_attempt_status": "not_attempted_after_forbidden"}]
    assert rows(tmp_path, "SELECT count(*) AS n FROM mf_journals") == [{"n": 0}]


def test_cli_prints_codes_and_counts_only(tmp_path, monkeypatch, capsys):
    seed(tmp_path)
    monkeypatch.setattr(mf_journals, "MoneyForwardClient", lambda: FakeClient({"2026-10": [j("a", "2026-10-03", memo="取引先名 秘密")]}))
    monkeypatch.setattr(mf_journals, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW), "fromisoformat": datetime.fromisoformat}))
    assert mf_journals.main(["--state-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("MF_JOURNALS_COMPLETE ") and "秘密" not in out and "2026-10:complete:1" in out


def _age(state_dir, month, hours):
    conn = sqlite3.connect(state_dir / "ledger.sqlite")
    with conn:
        stamp = (NOW - __import__("datetime").timedelta(hours=hours)).isoformat(timespec="seconds")
        conn.execute("UPDATE mf_journal_months SET fetched_at = ? WHERE month = ?", (stamp, month))
    conn.close()


def _months(state_dir):
    return {r["month"]: (r["status"], r["last_attempt_status"]) for r in rows(state_dir, "SELECT month, status, last_attempt_status FROM mf_journal_months")}


def test_a_journal_moved_into_a_cached_month_is_read_there_in_the_same_run(tmp_path):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [], "2026-10": [j("x", "2026-10-05", "T1")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    # MF re-dates x into September. September's snapshot is fresh (cached); October is due.
    client.months = {"2026-09": [j("x", "2026-09-30", "T1")], "2026-10": []}
    _age(tmp_path, "2026-10", 30)
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert out["status"] == "complete" and set(out["months"]) == {"2026-09", "2026-10"}
    assert rows(tmp_path, "SELECT id, month FROM mf_journals") == [{"id": "x", "month": "2026-09"}], "never lost, never twice"
    assert _months(tmp_path) == {"2026-09": ("complete", "complete"), "2026-10": ("complete", "complete")}


def test_a_journal_moved_out_of_a_cached_month_does_not_break_the_insert(tmp_path):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [j("x", "2026-09-30", "T1")], "2026-10": []})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    client.months = {"2026-09": [], "2026-10": [j("x", "2026-10-01", "T1")]}
    _age(tmp_path, "2026-10", 30)  # only October is due; September (which still holds x) is cached
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert out["months"]["2026-10"]["moved_from"] == ["2026-09"]
    assert rows(tmp_path, "SELECT id, month FROM mf_journals") == [{"id": "x", "month": "2026-10"}]
    assert _months(tmp_path)["2026-09"] == ("complete", "complete"), "the source month was read again in the same run"


def test_after_a_refusal_an_old_complete_snapshot_is_history_not_current(tmp_path):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [j("a", "2026-09-03")], "2026-10": [j("b", "2026-10-03")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    conn = mf_journals._connect(tmp_path)
    assert mf_journals.current_month_state(conn, "1234-5678", "2026-10", NOW)["usable"] is True
    conn.close()
    later = NOW + __import__("datetime").timedelta(hours=25)
    # The office check itself fails: no month is current any more, though the old rows stay as history.
    bad = FakeClient(); bad.get_office = lambda: (_ for _ in ()).throw(MoneyForwardError("x", status_code=403))
    out = mf_journals.sync_journals(state_dir=tmp_path, client=bad, now=later)
    assert out["status"] == "office_forbidden"
    conn = mf_journals._connect(tmp_path)
    assert all(not mf_journals.current_month_state(conn, "1234-5678", m, later)["usable"] for m in ("2026-09", "2026-10"))
    conn.close()
    # A 429 on the first month stops the run; the untried month is recorded as not tried, not as complete.
    limited = FakeClient(refuse=429)
    out = mf_journals.sync_journals(state_dir=tmp_path, client=limited, now=later)
    assert len(limited.calls) == 1 and out["months"]["2026-10"]["status"] == "not_attempted_after_rate_limited"
    assert _months(tmp_path)["2026-10"] == ("complete", "not_attempted_after_rate_limited")
    conn = mf_journals._connect(tmp_path)
    assert not mf_journals.current_month_state(conn, "1234-5678", "2026-10", later)["usable"]
    conn.close()


# TD 7266932779 ①②③ (finance #31 follow-up).

def test_a_row_without_a_recorded_attempt_is_due_not_a_fresh_success(tmp_path):
    seed(tmp_path, first="2026-10-02")
    client = FakeClient({"2026-10": [j("a", "2026-10-03")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    conn = sqlite3.connect(tmp_path / "ledger.sqlite")
    with conn:  # what #30 wrote before the attempt columns existed: complete and fresh, no attempt recorded
        conn.execute("UPDATE mf_journal_months SET last_attempt_status = NULL, last_attempt_at = NULL")
    conn.close()
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert len(client.calls) == 2 and out["status"] == "complete", "read again by the next run, not skipped as cached"
    conn = mf_journals._connect(tmp_path)
    assert mf_journals.current_month_state(conn, "1234-5678", "2026-10", NOW)["usable"] is True
    conn.close()


def test_months_left_at_the_read_limit_make_the_run_partial(tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setattr(mf_journals, "MAX_READS_PER_RUN", 2)
    client = FakeClient({"2026-08": [], "2026-09": [], "2026-10": []})
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert len(client.calls) == 2 and out["status"] == "partial"
    assert out["months"]["2026-10"] == {"status": "not_attempted_run_limit"}
    assert _months(tmp_path)["2026-10"] == ("never_complete", "not_attempted_run_limit")


def test_a_month_completed_then_made_stale_is_not_reported_complete(tmp_path, monkeypatch):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [j("a", "2026-09-03")], "2026-10": [j("x", "2026-10-05"), j("y", "2026-10-06")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    # October loses y (possibly re-dated into a cached month); September must be re-read, but the limit stops at one read.
    client.months["2026-10"] = [j("x", "2026-10-05")]
    _age(tmp_path, "2026-10", 30)
    monkeypatch.setattr(mf_journals, "MAX_READS_PER_RUN", 1)
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert out["status"] == "partial" and out["months"]["2026-09"]["status"] == "not_attempted_run_limit"
    assert _months(tmp_path)["2026-09"] == ("stale", "not_attempted_run_limit")
    conn = mf_journals._connect(tmp_path)
    assert not mf_journals.current_month_state(conn, "1234-5678", "2026-09", NOW)["usable"]
    conn.close()


def test_a_month_already_queued_later_is_made_stale_before_a_rate_limit(tmp_path):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [j("a", "2026-09-03"), j("b", "2026-09-04")], "2026-10": [j("x", "2026-10-05")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    _age(tmp_path, "2026-09", 30)
    _age(tmp_path, "2026-10", 30)
    client.months["2026-09"] = [j("a", "2026-09-03")]  # b left September; October (queued next) may now hold it

    calls = {"n": 0}
    real = client.list_journals

    def limited(start, end):
        calls["n"] += 1
        if calls["n"] > 1:
            raise MoneyForwardError("limit", status_code=429)
        return real(start, end)
    client.list_journals = limited
    out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    assert out["status"] == "rate_limited"
    assert _months(tmp_path)["2026-10"][0] == "stale", "not left as a complete snapshot"
    conn = mf_journals._connect(tmp_path)
    assert not mf_journals.current_month_state(conn, "1234-5678", "2026-10", NOW)["usable"]
    conn.close()


def test_a_refused_key_withdraws_fresh_cached_months_too(tmp_path):
    seed(tmp_path, first="2026-09-02")
    client = FakeClient({"2026-09": [j("a", "2026-09-03")], "2026-10": [j("x", "2026-10-05")]})
    mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
    _age(tmp_path, "2026-10", 30)  # September stays a fresh cache, not due
    for code, status in ((401, "unauthorized"), (403, "forbidden")):
        _age(tmp_path, "2026-10", 30)
        client.refuse = code
        out = mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)
        assert out["status"] == status
        assert _months(tmp_path)["2026-09"] == ("complete", f"not_attempted_after_{status}")
        conn = mf_journals._connect(tmp_path)
        assert not mf_journals.current_month_state(conn, "1234-5678", "2026-09", NOW)["usable"], "history only"
        conn.close()
        client.refuse = None
        mf_journals.sync_journals(state_dir=tmp_path, client=client, now=NOW)  # recovers on the next good run
        assert _months(tmp_path)["2026-09"] == ("complete", "complete")
