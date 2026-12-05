"""Issue #72 D2: 給与振込の照合記録（氏名なし）。合成データのみ。"""
import json
from types import SimpleNamespace as T

import pytest

from yuge_finance import moneyforward_storage as storage

from yuge_finance.accounting import payroll_reconciliation as pr
from yuge_finance.accounting.cost_view import actual_costs


def tx(key, amount, date="2026-10-15", account="yamagata", who="TESTPERSON"):
    return T(dedupe_key=key, signed_amount=amount, transaction_date=date, bank_account_key=account, counterparty_raw=who)


REC = {"pay_date": "2026-10-15", "bank_account_key": "yamagata", "count": 2, "total": 300,
       "bank_transaction_ids": ["mf:a", "mf:b"]}
TX = [tx("mf:a", -100), tx("mf:b", -200), tx("mf:c", -400)]


def unknown(t):
    return {"cost_model_category": "unknown", "requires_review": True}


def test_exact_record_applies_only_to_its_lines():
    assert pr.reconciled_ids(TX, [REC]) == {"mf:a", "mf:b"}


def test_any_mismatch_applies_nothing():
    for bad in ({"total": 301}, {"count": 3}, {"pay_date": "2026-10-14"}, {"bank_account_key": "kirayaka"},
                {"bank_transaction_ids": ["mf:a", "mf:missing"]}, {"bank_transaction_ids": ["mf:a", "mf:a"], "total": 200}):
        assert pr.reconciled_ids(TX, [{**REC, **bad}]) == set(), bad
    assert pr.reconciled_ids([tx("mf:a", 100), tx("mf:b", -200)], [{**REC, "total": 100}]) == set(), "a deposit is not a payroll transfer"


def test_reconciled_lines_leave_unclassified_and_are_deduplicated_against_mf_payroll():
    classify = pr.with_reconciled_payroll(unknown, pr.reconciled_ids(TX, [REC]))
    payroll = {"2026-10": {"cost_status": "computed", "cost": 1000, "cost_source": "MF給与"}}
    oct_ = actual_costs(TX, classify, payroll, legacy_last_date=True)["2026-10"]
    assert oct_["unclassified_count"] == 1 and oct_["unclassified"] == 400
    assert oct_["excluded_payroll_paid"] == 300 and oct_["labor"]["amount"] == 1000


def test_records_are_read_only_from_the_restored_state_dir(tmp_path):
    assert pr.load(None) == [] and pr.load(tmp_path) == []
    (tmp_path / pr.FILE_NAME).write_text(json.dumps({"reconciliations": [REC]}), encoding="utf-8")
    assert pr.load(tmp_path) == [REC]


def test_storage_restores_the_record_beside_the_ledger_or_reports_absent(tmp_path):
    from test_moneyforward_storage import MemoryR2
    client = MemoryR2()
    assert storage.restore_payroll_reconciliation(tmp_path, client=client) is False
    client.objects[storage.PAYROLL_RECONCILIATION_KEY] = json.dumps({"reconciliations": [REC]}).encode()
    assert storage.restore_payroll_reconciliation(tmp_path, client=client) is True
    assert pr.load(tmp_path) == [REC] and (tmp_path / pr.FILE_NAME).stat().st_mode & 0o777 == 0o600
    with pytest.raises(storage.MoneyForwardStorageError):
        storage.restore_payroll_reconciliation(tmp_path, client=client)
    client.objects[storage.PAYROLL_RECONCILIATION_KEY] = b'{"x": 1}'
    with pytest.raises(storage.MoneyForwardStorageError):
        storage.restore_payroll_reconciliation(tmp_path / "other", client=client)
    assert storage.PrivateR2Client._object_suffix(storage.PAYROLL_RECONCILIATION_KEY).endswith(storage.PAYROLL_RECONCILIATION_KEY)


def test_reconciled_month_without_its_payroll_total_is_excluded_but_labour_not_obtained():
    """11月の照合記録あり・11月の給与月合計は未取得（stageは10月のみ）：重複除外はするが人件費0にしない。"""
    nov = [tx("mf:n", -644, date="2026-11-13"), tx("mf:o", -50, date="2026-11-20")]
    rec = {"pay_date": "2026-11-13", "bank_account_key": "yamagata", "count": 1, "total": 644,
           "bank_transaction_ids": ["mf:n"]}
    classify = pr.with_reconciled_payroll(unknown, pr.reconciled_ids(TX + nov, [REC, rec]))
    payroll = {"2026-10": {"cost_status": "computed", "cost": 1000, "cost_source": "MF給与"}}
    a = actual_costs(TX + nov, classify, payroll, legacy_last_date=True)
    assert a["2026-11"]["excluded_payroll_paid"] == 644 and a["2026-11"]["unclassified"] == 50
    assert a["2026-11"]["labor"]["amount"] is None and a["2026-11"]["complete"] is False
    assert a["2026-10"]["labor"]["amount"] == 1000 and a["2026-10"]["excluded_payroll_paid"] == 300
