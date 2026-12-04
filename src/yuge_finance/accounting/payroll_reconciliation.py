"""Issue #72 D2 (TD #7284466131): bank payroll transfers reconciled one-to-one with a confirmed MF給与 pay run.

The records live only in the private R2 bucket (``payroll-reconciliation/records.json``), copied next to the restored
ledger by ``moneyforward_storage restore-payroll-reconciliation``; they never enter the repository. They hold no names or per-person amounts: only the MF bank line ids,
their count and total. A reconciliation applies only when every id is an outflow on the stated account and pay date
and the count and total agree exactly; otherwise none of its lines are touched and they stay unclassified.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Set

PAYROLL_CATEGORY = "payroll_or_staff_payment"


FILE_NAME = "payroll_reconciliations.json"


def load(state_dir: Optional[Path]) -> list:
    """The restored records, or none when there is no restored ledger or no record file."""
    path = Path(state_dir) / FILE_NAME if state_dir else None
    if path is None or not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("reconciliations") or []


def reconciled_ids(txns: Iterable, records: list) -> Set[str]:
    by_key: Dict[str, object] = {t.dedupe_key: t for t in txns if getattr(t, "dedupe_key", "")}
    out: Set[str] = set()
    for r in records:
        ids = list(r.get("bank_transaction_ids") or [])
        lines = [by_key.get(i) for i in ids]
        if (len(set(ids)) != len(ids) or len(ids) != r.get("count") or any(t is None for t in lines)
                or any(t.signed_amount >= 0 or t.transaction_date != r.get("pay_date")
                       or t.bank_account_key != r.get("bank_account_key") for t in lines)
                or round(sum(-t.signed_amount for t in lines)) != r.get("total")):
            continue
        out.update(ids)
    return out


def with_reconciled_payroll(classify: Callable[[object], dict], ids: Set[str]) -> Callable[[object], dict]:
    """A reconciled line is a payroll payment (deduplicated against MF給与 in the cost view); others classify as before."""
    def wrapped(t) -> dict:
        if getattr(t, "dedupe_key", "") in ids:
            return {**classify(t), "cost_model_category": PAYROLL_CATEGORY, "requires_review": False,
                    "rule_id": "payroll_reconciliation"}
        return classify(t)
    return wrapped
