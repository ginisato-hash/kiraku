"""Issue #72 D2 (TD 7073689737): the MF ledger as the cost view's bank source; 確定 needs account × month coverage.

Synthetic ledger only (no MF call, no real lines).
"""
import json
from datetime import datetime, timezone

from yuge_finance.accounting.cost_view import actual_costs
from yuge_finance.ingest import mf_ledger, moneyforward_bank

NOW = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
PAY = {"cost_status": "computed", "cost": 900_000, "cost_source": "MF給与"}


def ledger(tmp_path, runs, lines):
    conn = moneyforward_bank._connect(tmp_path)
    for i, (start, end) in enumerate(runs):
        conn.execute("INSERT INTO sync_runs VALUES (?,?,?,?,?,?,?)", (f"r{i}", "2026-12-01T00:00:00Z", "2026-12-01T00:01:00Z", start, end, "success", None))
    for i, (key, day, value, side, content, present) in enumerate(lines):
        raw = json.dumps({"content": content, "memo": None})
        conn.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("o", f"t{i}", key, day, value, side, "none", raw, f"h{i}", "x", "x", "r0", present))
    conn.commit(); conn.close()
    return mf_ledger.load(tmp_path, now=NOW)


def classify(t):
    return {"cost_model_category": {"TESTGAS": "gas", "TESTIN": "revenue_cash_in"}.get(t.counterparty_raw, "unknown"),
            "requires_review": t.counterparty_raw not in ("TESTGAS", "TESTIN")}


LINES = [("kirayaka", "2026-10-10", 30000, "EXPENSE", "TESTGAS", 1), ("yamagata", "2026-10-12", 50000, "INCOME", "TESTIN", 1),
         ("yamagata", "2026-11-03", 40000, "EXPENSE", "TESTGAS", 1)]


def test_ledger_lines_become_bank_lines_and_coverage_is_per_account_month(tmp_path):
    txns, coverage = ledger(tmp_path, [("2026-10-01", "2026-12-04")], LINES)
    assert [(t.bank_account_key, t.transaction_date, t.signed_amount, t.counterparty_raw) for t in txns] == [
        ("kirayaka", "2026-10-10", -30000.0, "TESTGAS"), ("yamagata", "2026-10-12", 50000.0, "TESTIN"), ("yamagata", "2026-11-03", -40000.0, "TESTGAS")]
    assert coverage["2026-10"] == [{"key": "kirayaka", "coverage": "complete", "unverified_count": 0},
                                   {"key": "yamagata", "coverage": "complete", "unverified_count": 0}]


def test_complete_needs_a_closed_month_both_accounts_covered_nothing_unverified(tmp_path):
    txns, coverage = ledger(tmp_path, [("2026-10-01", "2026-12-04")], LINES)
    a = actual_costs(txns, classify, {"2026-10": PAY, "2026-11": PAY, "2026-12": PAY}, coverage=coverage, closed_before="2026-12")
    oct_, dec = a["2026-10"], a["2026-12"]
    assert oct_["complete"] is True and oct_["bank_through"] == "2026-10-31"
    assert oct_["coverage"] == {"basis": "mf_account_month_v1", "accounts": coverage["2026-10"]}
    assert oct_["categories"] == {"gas": 30000} and oct_["total_known"] == 930000
    assert dec["complete"] is False and dec["bank_through"] is None, "the running month is never complete"


def test_partial_fetch_or_an_unverified_line_keeps_the_month_open(tmp_path):
    # The fetch began on 10-05: October is only partly covered for both accounts.
    txns, coverage = ledger(tmp_path / "a", [("2026-10-05", "2026-12-04")], LINES)
    a = actual_costs(txns, classify, {"2026-10": PAY}, coverage=coverage, closed_before="2026-12")
    assert a["2026-10"]["complete"] is False and {x["coverage"] for x in a["2026-10"]["coverage"]["accounts"]} == {"partial"}
    # A line no longer in MF's latest fetch is unverified: the month stays open.
    txns, coverage = ledger(tmp_path / "b", [("2026-10-01", "2026-12-04")], LINES + [("kirayaka", "2026-10-20", 1000, "EXPENSE", "TESTGAS", 0)])
    a = actual_costs(txns, classify, {"2026-10": PAY}, coverage=coverage, closed_before="2026-12")
    assert a["2026-10"]["complete"] is False
    assert all(t.transaction_date != "2026-10-20" for t in txns), "an unverified line is not costed"


def test_without_coverage_the_legacy_csv_path_is_unchanged():
    from types import SimpleNamespace as T
    a = actual_costs([T(transaction_date="2026-10-31", counterparty_raw="TESTGAS", signed_amount=-1000)], classify, {"2026-10": PAY})
    assert "coverage" not in a["2026-10"]


def test_no_ledger_restored_means_no_source(tmp_path):
    assert mf_ledger.load(tmp_path / "missing") is None


def test_coverage_must_be_exactly_the_two_accounts_once_each():
    """TD 7260038959 (2): a duplicated or unknown account is not coverage."""
    from yuge_finance.accounting.cost_view import _coverage_proven
    ok = {"coverage": "complete", "unverified_count": 0}
    assert _coverage_proven([{"key": "kirayaka", **ok}, {"key": "yamagata", **ok}])
    assert not _coverage_proven([{"key": "kirayaka", **ok}, {"key": "kirayaka", **ok}])
    assert not _coverage_proven([{"key": "kirayaka", **ok}, {"key": "other", **ok}])
    assert not _coverage_proven([{"key": "kirayaka", **ok}, {"key": "yamagata", **ok}, {"key": "yamagata", **ok}])


def test_a_covered_month_with_no_lines_is_a_row_with_labour_not_zero(tmp_path):
    """TD 7260038959 (3): fetched with no expense line is an actual month; labour stays not obtained, never 0."""
    txns, coverage = ledger(tmp_path, [("2026-09-01", "2026-12-04")], LINES)
    a = actual_costs(txns, classify, {"2026-10": PAY}, coverage=coverage, closed_before="2026-12")
    sep = a["2026-09"]
    assert sep["categories"] == {} and sep["labor"] == {"amount": None, "source": None, "basis": "not_obtained"}
    assert sep["complete"] is False and sep["coverage"]["accounts"][0]["coverage"] == "complete"
    # With MF給与 for it, the empty covered closed month is complete at labour only.
    b = actual_costs(txns, classify, {"2026-09": PAY, "2026-10": PAY}, coverage=coverage, closed_before="2026-12")
    assert b["2026-09"]["complete"] is True and b["2026-09"]["total_known"] == 900_000


def test_the_cost_view_looks_up_payroll_for_months_only_the_coverage_names(tmp_path, monkeypatch):
    """TD 7260268696: a covered month with no bank line still gets its MF給与 actual (work_month)."""
    from yuge_finance import monthly
    ledger(tmp_path / "mf", [("2026-09-01", "2026-12-04")], LINES)   # September: covered, no line
    labor = tmp_path / "labor"; labor.mkdir()
    (labor / "labor_actual_2026-09.json").write_text(json.dumps({"work_month": "2026-09", "verification_status": "verified",
        "period_alignment": "calendar_month", "labor_cost_jpy": 800000}), encoding="utf-8")
    monkeypatch.setenv("YUGE_MF_STATE_DIR", str(tmp_path / "mf"))
    monkeypatch.setenv("YUGE_LABOR_ACTUAL_DIR", str(labor))
    sep = monthly._cost_view(None, "2026-11")["actuals"]["2026-09"]
    assert sep["labor"]["basis"] == "mf_payroll_actual" and sep["labor"]["amount"] == 800000
    assert "締め対象月" in sep["labor"]["source"]
