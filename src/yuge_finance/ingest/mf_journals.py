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
"""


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


def _due(conn: sqlite3.Connection, office_code: str, month: str, now: datetime) -> bool:
    row = conn.execute("SELECT status, fetched_at FROM mf_journal_months WHERE office_code = ? AND month = ?",
                       (office_code, month)).fetchone()
    if row is None or row["status"] != "complete":
        return True
    return datetime.fromisoformat(row["fetched_at"]) <= now - timedelta(hours=REFRESH_HOURS)


def _status_for(exc: MoneyForwardError) -> str:
    return {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(exc.status_code or 0, "error")


def sync_journals(*, state_dir: Path = DEFAULT_STATE_DIR, client: Optional[MoneyForwardClient] = None,
                  now: Optional[datetime] = None) -> Dict:
    """Fetch every due closed month in full and replace that month's snapshot. Never raises for an API refusal."""
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    client = client or MoneyForwardClient()
    conn = _connect(Path(state_dir))
    try:
        conn.executescript(SCHEMA)
        office = client.office_code
        # The same office check as the bank sync: another office's journals are never stored.
        try:
            client.get_office()
        except MoneyForwardError as exc:
            return {"status": "office_" + _status_for(exc), "months": {}}
        result: Dict[str, Dict] = {}
        for month in closed_months(conn, office, now):
            if not _due(conn, office, month, now):
                continue
            first, last = _month_bounds(month)
            try:
                rows = client.list_journals(first, last)
            except MoneyForwardError as exc:
                status = _status_for(exc)
                with conn:
                    conn.execute("""INSERT INTO mf_journal_months VALUES (?, ?, ?, NULL, ?, ?)
                        ON CONFLICT(office_code, month) DO UPDATE SET status=excluded.status, journal_count=NULL,
                          fetched_at=excluded.fetched_at, error_code=excluded.error_code""",
                                 (office, month, status, stamp, f"http_{exc.status_code}" if exc.status_code else "invalid_response"))
                result[month] = {"status": status}
                if status in ("unauthorized", "forbidden"):
                    break  # The same refusal applies to every month; do not keep asking.
                continue
            with conn:
                # A month is replaced as a whole: a journal deleted in MF does not linger here.
                conn.execute("DELETE FROM mf_journals WHERE office_code = ? AND month = ?", (office, month))
                for r in rows:
                    raw = json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    tid = r.get("transaction_id") if isinstance(r.get("transaction_id"), str) and r.get("transaction_id") else None
                    conn.execute("INSERT INTO mf_journals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                 (office, r["id"], month, r["transaction_date"], tid, r.get("number") if type(r.get("number")) is int else None,
                                  r.get("memo") if isinstance(r.get("memo"), str) else "", raw, hashlib.sha256(raw.encode()).hexdigest(), stamp))
                conn.execute("""INSERT INTO mf_journal_months VALUES (?, ?, 'complete', ?, ?, NULL)
                    ON CONFLICT(office_code, month) DO UPDATE SET status='complete', journal_count=excluded.journal_count,
                      fetched_at=excluded.fetched_at, error_code=NULL""", (office, month, len(rows), stamp))
            result[month] = {"status": "complete", "count": len(rows)}
        statuses = {v["status"] for v in result.values()}
        overall = ("nothing_due" if not result else "complete" if statuses == {"complete"}
                   else "forbidden" if "forbidden" in statuses else "unauthorized" if "unauthorized" in statuses else "partial")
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
    months = ",".join(f"{m}:{v['status']}{':' + str(v['count']) if 'count' in v else ''}" for m, v in sorted(out["months"].items()))
    print(f"MF_JOURNALS_{out['status'].upper()} {months}".rstrip())
    return 0 if out["status"] in ("complete", "nothing_due") else 2


if __name__ == "__main__":
    sys.exit(main())
