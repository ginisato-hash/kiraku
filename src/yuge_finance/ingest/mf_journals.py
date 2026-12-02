"""MF会計 仕訳帳（GET /api/v3/journals）の非公開取込。Issue #72 A2 登録照合・D2 未分類の根拠。TD 7264828545。

- 既存の銀行同期と同じAPIキー・短期JWT交換・事業者番号で読むだけ。仕訳POST/更新はしない。
- 銀行台帳と同じ非公開SQLite（ledger.sqlite）に、締めた月ごとの全件スナップショットとして保存する。
  月ごとに「完全取得」「権限なし」「失敗」を記録し、取得できなかった月を0件にしない。
- この処理の失敗は銀行同期を失敗させない（終了コードは結果の種類だけを表す）。ログには件数と状態だけを出し、
  取引先・摘要・金額は出さない。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from ..api.moneyforward_client import MoneyForwardClient, MoneyForwardError
from .moneyforward_bank import DEFAULT_STATE_DIR, _connect

REFRESH_HOURS = 20
MAX_MONTHS = 13
# Reads per run, re-reads of moved months included. Months still queued at the limit are recorded as not tried.
MAX_READS_PER_RUN = 3 * MAX_MONTHS
JST = ZoneInfo("Asia/Tokyo")

SCHEMA = """
CREATE TABLE IF NOT EXISTS mf_journals (
    office_code TEXT NOT NULL, id TEXT NOT NULL, month TEXT NOT NULL, transaction_date TEXT NOT NULL,
    transaction_id TEXT, number INTEGER, memo TEXT NOT NULL, raw_payload TEXT NOT NULL, payload_hash TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (office_code, id)
);
CREATE INDEX IF NOT EXISTS mf_journals_month ON mf_journals(office_code, month);
CREATE INDEX IF NOT EXISTS mf_journals_transaction ON mf_journals(office_code, transaction_id);
CREATE TABLE IF NOT EXISTS mf_journal_months (
    office_code TEXT NOT NULL, month TEXT NOT NULL, status TEXT NOT NULL, journal_count INTEGER,
    fetched_at TEXT NOT NULL, error_code TEXT,
    PRIMARY KEY (office_code, month)
);
CREATE TABLE IF NOT EXISTS mf_journal_runs (
    office_code TEXT NOT NULL, attempted_at TEXT NOT NULL, status TEXT NOT NULL, error_code TEXT,
    PRIMARY KEY (office_code, attempted_at)
);
"""
# Columns added after the first release: the last attempt is kept apart from the last successful snapshot.
ATTEMPT_COLUMNS = (("last_attempt_at", "TEXT"), ("last_attempt_status", "TEXT"))


def _month_bounds(month: str) -> tuple[str, str]:
    y, m = int(month[:4]), int(month[5:7])
    first = date(y, m, 1)
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return first.isoformat(), last.isoformat()


def closed_months(conn: sqlite3.Connection, office_code: str, now: datetime) -> List[str]:
    """From the bank ledger's first month to the last closed JST month (at most MAX_MONTHS, newest kept)."""
    first = conn.execute("SELECT MIN(date) AS d FROM transactions WHERE office_code = ?", (office_code,)).fetchone()["d"]
    if not first:
        return []
    this_month = now.astimezone(JST).strftime("%Y-%m")
    months, y, m = [], int(first[:4]), int(first[5:7])
    while f"{y:04d}-{m:02d}" < this_month:
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months[-MAX_MONTHS:]


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(mf_journal_months)")}
    for name, kind in ATTEMPT_COLUMNS:
        if name not in have:
            conn.execute(f"ALTER TABLE mf_journal_months ADD COLUMN {name} {kind}")


def _due(conn: sqlite3.Connection, office_code: str, month: str, now: datetime) -> bool:
    row = conn.execute("SELECT status, fetched_at, last_attempt_status FROM mf_journal_months WHERE office_code = ? AND month = ?",
                       (office_code, month)).fetchone()
    # TD 7266932779 ①: a row with no recorded attempt (written before the attempt columns existed) is due. It is
    # read again by the next regular run rather than taken as a fresh success, matching current_month_state.
    if row is None or row["status"] != "complete" or row["last_attempt_status"] != "complete":
        return True
    return datetime.fromisoformat(row["fetched_at"]) <= now - timedelta(hours=REFRESH_HOURS)


def _attempt(conn: sqlite3.Connection, office: str, months: List[str], status: str, stamp: str) -> None:
    """Record this run's outcome for months it could not read. The last successful snapshot (status/fetched_at)
    stays as history, but last_attempt_status says it is not current, so no consumer adopts it as complete."""
    for month in months:
        conn.execute("""INSERT INTO mf_journal_months (office_code, month, status, journal_count, fetched_at, error_code, last_attempt_at, last_attempt_status)
            VALUES (?, ?, 'never_complete', NULL, ?, NULL, ?, ?)
            ON CONFLICT(office_code, month) DO UPDATE SET last_attempt_at=excluded.last_attempt_at, last_attempt_status=excluded.last_attempt_status""",
                     (office, month, stamp, stamp, status))


def current_month_state(conn: sqlite3.Connection, office_code: str, month: str, now: datetime) -> Optional[dict]:
    """For consumers (A2/D2): a month is usable only when its last attempt succeeded and the snapshot is fresh."""
    row = conn.execute("SELECT * FROM mf_journal_months WHERE office_code = ? AND month = ?", (office_code, month)).fetchone()
    if row is None:
        return None
    usable = (row["status"] == "complete" and row["last_attempt_status"] == "complete"
              and datetime.fromisoformat(row["fetched_at"]) > now - timedelta(hours=REFRESH_HOURS + 6))
    return {"month": month, "usable": usable, "status": row["status"], "last_attempt_status": row["last_attempt_status"],
            "fetched_at": row["fetched_at"], "count": row["journal_count"]}


def _status_for(exc: MoneyForwardError) -> str:
    return {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(exc.status_code or 0, "error")


def sync_journals(*, state_dir: Path = DEFAULT_STATE_DIR, client: Optional[MoneyForwardClient] = None,
                  now: Optional[datetime] = None) -> Dict:
    """Fetch every due closed month in full and replace that month's snapshot. Never raises for an API refusal.

    - A journal whose date MF moved to another month is removed from its old month in the same transaction,
      and the old month is marked stale (re-read next time), so the id is never in two months nor lost.
    - An office check failure, a refusal or a rate limit is recorded as this run's attempt for every month it
      could not read; the earlier successful snapshot is kept only as history, never as current.
    - A 401/403/429 stops further reads in this run (no burst of failing calls); the next run retries.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    client = client or MoneyForwardClient()
    conn = _connect(Path(state_dir))
    try:
        _ensure_schema(conn)
        office = client.office_code
        months = closed_months(conn, office, now)
        try:
            client.get_office()
        except MoneyForwardError as exc:
            status = "office_" + _status_for(exc)
            with conn:
                _attempt(conn, office, months, status, stamp)
                conn.execute("INSERT OR REPLACE INTO mf_journal_runs VALUES (?, ?, ?, ?)", (office, stamp, status, f"http_{exc.status_code}" if exc.status_code else None))
            return {"status": status, "months": {m: {"status": status} for m in months}}
        result: Dict[str, Dict] = {}
        due = [m for m in months if _due(conn, office, m, now)]
        i = -1
        while i + 1 < len(due) and i + 1 < MAX_READS_PER_RUN:
            i += 1
            month = due[i]
            first, last = _month_bounds(month)
            try:
                rows = client.list_journals(first, last)
            except MoneyForwardError as exc:
                status = _status_for(exc)
                with conn:
                    conn.execute("""INSERT INTO mf_journal_months (office_code, month, status, journal_count, fetched_at, error_code, last_attempt_at, last_attempt_status)
                        VALUES (?, ?, 'never_complete', NULL, ?, ?, ?, ?)
                        ON CONFLICT(office_code, month) DO UPDATE SET error_code=excluded.error_code,
                          last_attempt_at=excluded.last_attempt_at, last_attempt_status=excluded.last_attempt_status""",
                                 (office, month, stamp, f"http_{exc.status_code}" if exc.status_code else "invalid_response", stamp, status))
                    result[month] = {"status": status}
                    if status in ("unauthorized", "forbidden", "rate_limited"):
                        # The same refusal or limit applies to the rest: record them as not tried, stop asking.
                        rest = list(dict.fromkeys(due[i + 1:]))
                        if status in ("unauthorized", "forbidden"):
                            # TD 7266932779 ③: a refused key also withdraws months cached earlier and not read in this
                            # run; their snapshot stays as history only.
                            rest += [m for m in months if m != month and m not in rest
                                     and result.get(m, {}).get("status") != "complete"]
                        _attempt(conn, office, rest, f"not_attempted_after_{status}", stamp)
                        result.update({m: {"status": f"not_attempted_after_{status}"} for m in rest})
                if status in ("unauthorized", "forbidden", "rate_limited"):
                    break
                continue
            with conn:
                ids = [r["id"] for r in rows]
                moved = set()
                for k in range(0, len(ids), 500):
                    chunk = ids[k:k + 500]
                    for r in conn.execute(f"SELECT DISTINCT month FROM mf_journals WHERE office_code = ? AND month <> ? AND id IN ({','.join('?' * len(chunk))})",
                                          (office, month, *chunk)):
                        moved.add(r["month"])
                    conn.execute(f"DELETE FROM mf_journals WHERE office_code = ? AND month <> ? AND id IN ({','.join('?' * len(chunk))})", (office, month, *chunk))
                for other in moved:
                    # The other month lost a journal that MF now dates here: it is no longer a complete snapshot,
                    # and it is read again in this run.
                    conn.execute("""UPDATE mf_journal_months SET status='stale', last_attempt_status='stale_moved_journal', last_attempt_at=?
                        WHERE office_code = ? AND month = ?""", (stamp, office, other))
                    if other not in due[i + 1:]:
                        due.append(other)
                # Journals that left this month may now be dated in a month read earlier (cached): every other month
                # is re-read in this same run before anything is called complete again.
                previous = {r["id"] for r in conn.execute("SELECT id FROM mf_journals WHERE office_code = ? AND month = ?", (office, month))}
                if previous - set(ids):
                    # TD 7266932779 ③: months already queued later are marked stale too, so a later 429/limit that
                    # leaves them unread can never leave them looking current.
                    for other in months:
                        if other == month:
                            continue
                        conn.execute("""UPDATE mf_journal_months SET status='stale', last_attempt_status='stale_possible_move', last_attempt_at=?
                            WHERE office_code = ? AND month = ? AND status = 'complete'""", (stamp, office, other))
                        if other not in due[i + 1:]:
                            due.append(other)
                # A month is replaced as a whole: a journal deleted in MF does not linger here.
                conn.execute("DELETE FROM mf_journals WHERE office_code = ? AND month = ?", (office, month))
                for r in rows:
                    raw = json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    tid = r.get("transaction_id") if isinstance(r.get("transaction_id"), str) and r.get("transaction_id") else None
                    conn.execute("INSERT INTO mf_journals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                 (office, r["id"], month, r["transaction_date"], tid, r.get("number") if type(r.get("number")) is int else None,
                                  r.get("memo") if isinstance(r.get("memo"), str) else "", raw, hashlib.sha256(raw.encode()).hexdigest(), stamp))
                conn.execute("""INSERT INTO mf_journal_months (office_code, month, status, journal_count, fetched_at, error_code, last_attempt_at, last_attempt_status)
                    VALUES (?, ?, 'complete', ?, ?, NULL, ?, 'complete')
                    ON CONFLICT(office_code, month) DO UPDATE SET status='complete', journal_count=excluded.journal_count,
                      fetched_at=excluded.fetched_at, error_code=NULL, last_attempt_at=excluded.last_attempt_at, last_attempt_status='complete'""",
                             (office, month, len(rows), stamp, stamp))
            result[month] = {"status": "complete", "count": len(rows), **({"moved_from": sorted(moved)} if moved else {})}
        # TD 7266932779 ②: the run's outcome comes from the database, not from the months it happened to finish.
        # Months still queued when the read limit was reached are recorded as not tried; every month that is not
        # complete with a complete last attempt is listed with its final state, and the run is not complete.
        stopped = any(v["status"] in ("unauthorized", "forbidden", "rate_limited") for v in result.values())
        left = [m for m in dict.fromkeys(due[i + 1:]) if not stopped]
        with conn:
            if left:
                _attempt(conn, office, left, "not_attempted_run_limit", stamp)
            unresolved = {}
            for m in months:
                row = conn.execute("SELECT status, last_attempt_status FROM mf_journal_months WHERE office_code = ? AND month = ?",
                                   (office, m)).fetchone()
                if row is None or row["status"] != "complete" or row["last_attempt_status"] != "complete":
                    unresolved[m] = (row["last_attempt_status"] or row["status"]) if row is not None else "never_attempted"
        for m, st in unresolved.items():
            result[m] = {**{k: v for k, v in result.get(m, {}).items() if k == "moved_from"}, "status": st}
        statuses = {v["status"] for v in result.values()}
        overall = ("nothing_due" if not result else "complete" if not unresolved and statuses == {"complete"}
                   else "forbidden" if "forbidden" in statuses else "unauthorized" if "unauthorized" in statuses
                   else "rate_limited" if "rate_limited" in statuses else "partial")
        with conn:
            conn.execute("INSERT OR REPLACE INTO mf_journal_runs VALUES (?, ?, ?, NULL)", (office, stamp, overall))
        return {"status": overall, "months": result}
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="MF仕訳帳の非公開取込（読取専用）")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    args = parser.parse_args(argv)
    try:
        out = sync_journals(state_dir=args.state_dir)
    except (MoneyForwardError, sqlite3.Error, OSError, ValueError):
        print("MF_JOURNALS_FAILED")
        return 3
    # Codes and counts only.
    months = ",".join(f"{m}:{v['status']}{':' + str(v['count']) if 'count' in v else ''}{':moved' if v.get('moved_from') else ''}"
                      for m, v in sorted(out["months"].items()))
    print(f"MF_JOURNALS_{out['status'].upper()} {months}".rstrip())
    return 0 if out["status"] in ("complete", "nothing_due") else 2


if __name__ == "__main__":
    sys.exit(main())
