"""Issue #72 D2 (TD 7073689737): the MF bank ledger as the cost view's bank source, with its account × month coverage.

Reads a restored copy of the private MF ledger (``moneyforward_storage restore``; ``ledger.sqlite``) and returns
- the bank lines MF reported in its latest fetch (``present_in_latest_fetch``), as ``BankActualTransaction`` so the
  existing classifier applies (``content`` → counterparty, ``memo`` → memo, INCOME positive / EXPENSE negative), and
- per month, each account's coverage exactly as the MF sync summary computes it from its successful fetch ranges
  (``complete`` / ``partial`` / ``not_fetched``) with the count of lines not seen in the latest fetch.

Nothing here leaves the process: the cost view publishes category totals and the coverage codes only, never
descriptions or amounts per line.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..normalize.schema import BankActualTransaction
from . import moneyforward_bank

COVERAGE_BASIS = "mf_account_month_v1"


def load(state_dir: Path, *, now: Optional[datetime] = None) -> Optional[Tuple[List[BankActualTransaction], Dict[str, List[dict]]]]:
    path = Path(state_dir) / "ledger.sqlite"
    if not path.is_file():
        return None
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        summary = moneyforward_bank.build_summary(conn, now=now)
        coverage: Dict[str, List[dict]] = {}
        for account in summary["accounts"]:
            for m in account["months"]:
                coverage.setdefault(m["month"], []).append(
                    {"key": account["key"], "coverage": m["coverage"], "unverified_count": m["unverified_count"]})
        txns: List[BankActualTransaction] = []
        for r in conn.execute("SELECT id, account_key, date, value, side, raw_payload FROM transactions "
                              "WHERE present_in_latest_fetch = 1 ORDER BY date, id"):
            payload = json.loads(r["raw_payload"])
            value = int(r["value"])
            signed = value if r["side"] == "INCOME" else -value
            txns.append(BankActualTransaction(
                bank_account_key=r["account_key"], source_file_name="moneyforward", transaction_date=r["date"],
                withdrawal_amount=float(value if signed < 0 else 0), deposit_amount=float(value if signed > 0 else 0),
                signed_amount=float(signed), counterparty_raw=payload.get("content") or "", memo_raw=payload.get("memo") or "",
                dedupe_key=f"mf:{r['id']}"))
        return txns, coverage
    finally:
        conn.close()
