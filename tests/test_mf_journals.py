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
    assert rows(tmp_path, "SELECT month, status, journal_count, error_code FROM mf_journal_months") == [
        {"month": "2026-08", "status": "forbidden", "journal_count": None, "error_code": "http_403"}]
    assert rows(tmp_path, "SELECT count(*) AS n FROM mf_journals") == [{"n": 0}]


def test_cli_prints_codes_and_counts_only(tmp_path, monkeypatch, capsys):
    seed(tmp_path)
    monkeypatch.setattr(mf_journals, "MoneyForwardClient", lambda: FakeClient({"2026-10": [j("a", "2026-10-03", memo="取引先名 秘密")]}))
    monkeypatch.setattr(mf_journals, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW), "fromisoformat": datetime.fromisoformat}))
    assert mf_journals.main(["--state-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("MF_JOURNALS_COMPLETE ") and "秘密" not in out and "2026-10:complete:1" in out
