import json
import os
import time

import pytest

from yuge_finance import bi_refresh, config, db, locks, publish
from yuge_finance.locks import FileLock, LockError
from yuge_finance.normalize.schema import BookingRecord


# ---------------- fixtures ----------------
def _fake_fetch(month, conn):
    recs = [BookingRecord(booking_id=f"{month}-A", channel="じゃらんnet",
                          checkin_date=f"{month}-10", checkout_date=f"{month}-11",
                          gross_revenue=30000, status="confirmed").finalize(),
            BookingRecord(booking_id=f"{month}-C", channel="楽天トラベル",
                          checkin_date=f"{month}-12", checkout_date=f"{month}-13",
                          gross_revenue=5000, status="cancelled").finalize()]
    db.upsert(conn, "beds24_bookings", recs)
    return len(recs)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(bi_refresh, "_fetch_beds24", _fake_fetch)
    conn = db.connect(tmp_path / "ledger.sqlite")
    return tmp_path, conn


# ---------------- refresh ----------------
def test_refresh_only_updates_bi_not_journal_or_excel(isolated):
    tmp, conn = isolated
    bi_refresh.refresh(["2026-06", "2026-07"], conn=conn)
    # BIファイルが出来ている
    snap = tmp / "data" / "output" / "latest" / "bi" / "bi_snapshot.json"
    assert snap.exists()
    # 仕訳帳DBは空（refreshは仕訳を永続化しない）
    assert db.fetch(conn, "journal_entries") == []
    # Excelは生成しない
    assert list((tmp / "data" / "output").rglob("*.xlsx")) == []


def test_refresh_writes_expected_bi_files(isolated):
    tmp, conn = isolated
    bi_refresh.refresh(["2026-06", "2026-07"], conn=conn)
    bi = tmp / "data" / "output" / "latest" / "bi"
    for fn in ["bi_snapshot.json", "bi_daily_timeseries.csv", "bi_monthly_kpi.csv",
               "bi_validation_status.json", "bi_exception_summary.json",
               "bi_refresh_status.json"]:
        assert (bi / fn).exists(), fn
    snap = json.loads((bi / "bi_snapshot.json").read_text(encoding="utf-8"))
    assert snap["beds24_stay_month_revenue_excluding_cancelled"] == 30000
    assert snap["beds24_stay_month_cancelled_revenue"] == 5000
    assert snap["same_month_revenue_comparison_applicable"] is False


def test_refresh_dry_run_writes_nothing(isolated):
    tmp, conn = isolated
    bi_refresh.refresh(["2026-06"], dry_run=True, conn=conn)
    assert not (tmp / "data" / "output" / "latest").exists()


def test_api_failure_does_not_break_existing_bi(isolated, monkeypatch):
    tmp, conn = isolated
    bi_refresh.refresh(["2026-06"], conn=conn)        # 成功して生成
    snap = tmp / "data" / "output" / "latest" / "bi" / "bi_snapshot.json"
    before = snap.read_bytes()

    def boom(month, conn):
        raise RuntimeError("Beds24 API down")
    monkeypatch.setattr(bi_refresh, "_fetch_beds24", boom)
    status = bi_refresh.refresh(["2026-06"], conn=conn)
    assert status["ok"] is False and status["errors"]
    assert snap.read_bytes() == before                # 既存BIは壊れていない


# ---------------- lock ----------------
def test_lock_blocks_second_acquire(tmp_path):
    p = tmp_path / "x.lock"
    l1 = FileLock(p).acquire()
    with pytest.raises(LockError):
        FileLock(p).acquire()
    l1.release()
    FileLock(p).acquire().release()   # 解放後は取れる


def test_stale_lock_is_cleared(tmp_path):
    p = tmp_path / "x.lock"
    p.write_text("999 0\n")
    old = time.time() - 7200
    os.utime(p, (old, old))           # 2時間前
    l = FileLock(p, stale_seconds=3600).acquire()   # staleなので取得できる
    assert p.exists()
    l.release()


# ---------------- publish ----------------
def _seed_latest(latest):
    latest.mkdir(parents=True, exist_ok=True)
    (latest / "bi_snapshot.json").write_text(json.dumps(
        {"month": "2026-06", "revenue_data_status": "速報",
         "same_month_revenue_comparison_applicable": False}), encoding="utf-8")
    (latest / "bi_daily_timeseries.csv").write_text("date\n2026-06-01\n", encoding="utf-8")
    (latest / "bi_monthly_kpi.csv").write_text("month\n2026-06\n", encoding="utf-8")
    (latest / "bi_validation_status.json").write_text('{"all_ok": true}', encoding="utf-8")
    (latest / "bi_exception_summary.json").write_text('{"total": 0}', encoding="utf-8")
    (latest / "bi_refresh_status.json").write_text(
        '{"source_months": ["2026-06","2026-07"], "beds24_last_fetch_at_jst": "x"}',
        encoding="utf-8")


def test_publish_copies_and_makes_manifest(tmp_path):
    latest = tmp_path / "latest"; dst = tmp_path / "web"
    _seed_latest(latest)
    res = publish.publish(latest_dir=latest, dst=dst)
    assert (dst / "bi_snapshot.json").exists()
    assert (dst / "manifest.json").exists()
    man = json.loads((dst / "manifest.json").read_text(encoding="utf-8"))
    assert man["revenue_data_status"] == "速報"
    assert man["same_month_revenue_comparison_applicable"] is False
    assert man["source_months"] == ["2026-06", "2026-07"]
    assert len(man["files"]) == 5 and man["checksum"]


# ---------------- 対象月自動抽出（月選択ドロップダウン用）----------------
def test_booking_touched_months_single_night():
    from yuge_finance.normalize.schema import BookingRecord
    b = BookingRecord(booking_id="x", checkin_date="2026-07-10", checkout_date="2026-07-11").finalize()
    assert bi_refresh._booking_touched_months(b) == {"2026-07"}


def test_booking_touched_months_spans_two_months():
    from yuge_finance.normalize.schema import BookingRecord
    b = BookingRecord(booking_id="x", checkin_date="2026-07-31", checkout_date="2026-08-02").finalize()
    assert bi_refresh._booking_touched_months(b) == {"2026-07", "2026-08"}


def test_scan_months_from_db_any_vs_active(tmp_path):
    from yuge_finance.normalize.schema import BookingRecord
    conn = db.connect(tmp_path / "t.sqlite")
    recs = [
        BookingRecord(booking_id="A", checkin_date="2026-07-10", checkout_date="2026-07-11",
                      status="confirmed").finalize(),
        BookingRecord(booking_id="B", checkin_date="2026-08-05", checkout_date="2026-08-06",
                      status="cancelled").finalize(),
    ]
    db.upsert(conn, "beds24_bookings", recs)
    found = bi_refresh._scan_months_from_db(conn, ["cancelled", "canceled", "black"])
    assert found["months_with_any_booking"] == ["2026-07", "2026-08"]
    assert found["months_with_active_booking"] == ["2026-07"]  # キャンセルのみの8月は除外
    conn.close()


def test_compute_default_month_prefers_current_month():
    assert bi_refresh.compute_default_month(["2026-06", "2026-07", "2026-08"], "2026-07") == "2026-07"


def test_compute_default_month_nearest_when_current_absent():
    assert bi_refresh.compute_default_month(["2026-05", "2026-09"], "2026-07") in ("2026-05", "2026-09")
    # 同点の場合は未来優先
    assert bi_refresh.compute_default_month(["2026-06", "2026-08"], "2026-07") == "2026-08"


def test_compute_default_month_empty_returns_none():
    assert bi_refresh.compute_default_month([], "2026-07") is None


def test_refresh_builds_month_snapshots_and_manifest_fields(isolated, monkeypatch):
    from yuge_finance.normalize.schema import BookingRecord

    def fake_fetch_spanning(month, conn):
        recs = [BookingRecord(booking_id=f"{month}-A", checkin_date=f"{month}-10",
                              checkout_date=f"{month}-11", status="confirmed",
                              gross_revenue=10000).finalize()]
        db.upsert(conn, "beds24_bookings", recs)
        return len(recs)

    monkeypatch.setattr(bi_refresh, "_fetch_beds24", fake_fetch_spanning)
    tmp, conn = isolated
    status = bi_refresh.refresh(["2026-06", "2026-07"], conn=conn)

    assert set(status["available_months"]) == {"2026-06", "2026-07"}
    assert status["default_month"] in ("2026-06", "2026-07")
    assert status["months_with_any_booking"] == ["2026-06", "2026-07"]
    assert status["months_with_active_booking"] == ["2026-06", "2026-07"]

    manifest_path = tmp / "data" / "output" / "latest" / "bi" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest["available_months"]) == {"2026-06", "2026-07"}
    assert manifest["default_month"] in ("2026-06", "2026-07")
    assert set(manifest["month_snapshots"].keys()) == {"2026-06", "2026-07"}
    assert manifest["month_snapshots"]["2026-06"]["snapshot"] == "latest/months/2026-06/bi_snapshot.json"

    for m in ("2026-06", "2026-07"):
        snap_path = tmp / "data" / "output" / "latest" / "bi" / "months" / m / "bi_snapshot.json"
        assert snap_path.exists()
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        assert snap["target_month"] == m


def test_auto_months_with_bookings_discovers_and_builds_snapshots(isolated, monkeypatch):
    from yuge_finance.normalize.schema import BookingRecord

    calls = []

    def fake_fetch_only_july(month, conn):
        calls.append(month)
        if month != "2026-07":
            return 0
        recs = [BookingRecord(booking_id="J-A", checkin_date="2026-07-31",
                              checkout_date="2026-08-02", status="confirmed",
                              gross_revenue=5000).finalize()]
        db.upsert(conn, "beds24_bookings", recs)
        return len(recs)

    monkeypatch.setattr(bi_refresh, "_fetch_beds24", fake_fetch_only_july)
    # 探索窓は「現在月」基準のため、実時計に依存しないよう固定する(2026-07の予約が窓内に入る)。
    monkeypatch.setattr(bi_refresh, "current_month", lambda: "2026-07")
    tmp, conn = isolated
    status = bi_refresh.refresh([], conn=conn, auto_months_with_bookings=True)

    # 2026-07-31〜08-02の予約は両月にまたがる
    assert set(status["months_with_any_booking"]) >= {"2026-07", "2026-08"}
    assert set(status["available_months"]) >= {"2026-07", "2026-08"}
    for m in ("2026-07", "2026-08"):
        snap_path = tmp / "data" / "output" / "latest" / "bi" / "months" / m / "bi_snapshot.json"
        assert snap_path.exists(), m


def test_legacy_refresh_still_works_without_auto_flag(isolated):
    """既存の refresh-beds24-bi --month current --months 2 相当は従来通り動く。"""
    tmp, conn = isolated
    status = bi_refresh.refresh(["2026-06", "2026-07"], conn=conn)
    assert status["ok"] is True
    snap = tmp / "data" / "output" / "latest" / "bi" / "bi_snapshot.json"
    assert snap.exists()
    assert db.fetch(conn, "journal_entries") == []


# ---------------- 銀行口座実績レイヤー（BI専用。15分速報更新では取込を行わない）----------------
def test_bi_refresh_source_does_not_ingest_bank_csv():
    """15分速報更新(bi_refresh.py)は銀行CSV取込(ingest-bank-csv/bank_actuals.run)を呼ばない。"""
    src = (config.ROOT / "src" / "yuge_finance" / "bi_refresh.py").read_text(encoding="utf-8")
    assert "bank_actuals" not in src
    assert "ingest-bank-csv" not in src


def test_refresh_reflects_already_ingested_bank_actuals_without_touching_journal(isolated):
    from yuge_finance.normalize.schema import BankActualTransaction
    tmp, conn = isolated
    txn = BankActualTransaction(
        bank_account_key="X", transaction_date="2026-06-01", row_number=1,
        counterparty_raw="ZHｾﾞｲﾘｼﾎｳｼﾕｳ", memo_raw="ZHｾﾞｲﾘｼﾎｳｼﾕｳ",
        withdrawal_amount=39600, balance_after=1000000,
    ).finalize()
    db.upsert(conn, "bank_actual_transactions", [txn])

    bi_refresh.refresh(["2026-06"], conn=conn)

    snap = json.loads(
        (tmp / "data" / "output" / "latest" / "bi" / "bi_snapshot.json").read_text(encoding="utf-8"))
    assert snap["bank_actual_latest_balance"] == 1000000.0
    assert snap["bank_csv_import_status"] == "imported"
    # 15分更新は仕訳・銀行実績データ両方とも書き換えない（読み取り専用）
    assert db.fetch(conn, "journal_entries") == []
    assert len(db.fetch(conn, "bank_actual_transactions")) == 1

    bank_bi = tmp / "data" / "output" / "latest" / "bi"
    assert (bank_bi / "bank_cashflow_summary.json").exists()
    assert (bank_bi / "fixed_variable_model_update_candidates.json").exists()


def test_publish_aborts_on_broken_json(tmp_path):
    latest = tmp_path / "latest"; dst = tmp_path / "web"
    _seed_latest(latest)
    publish.publish(latest_dir=latest, dst=dst)        # 正常公開
    good = (dst / "bi_snapshot.json").read_bytes()
    (latest / "bi_snapshot.json").write_text("{ broken json", encoding="utf-8")
    with pytest.raises(publish.PublishError):
        publish.publish(latest_dir=latest, dst=dst)
    assert (dst / "bi_snapshot.json").read_bytes() == good  # 既存公開を壊さない


def test_manifest_marks_partial_refresh_by_month_without_error_text(isolated, monkeypatch):
    """一部の月だけ取得失敗した場合、manifestにrefresh_ok=Falseと失敗月だけを出す（本文は出さない）。"""
    from yuge_finance.normalize.schema import BookingRecord

    def fetch(month, conn):
        if month == "2026-07":
            raise RuntimeError("secret-ish upstream detail")
        recs = [BookingRecord(booking_id=f"{month}-A", checkin_date=f"{month}-10",
                              checkout_date=f"{month}-11", status="confirmed",
                              gross_revenue=10000).finalize()]
        db.upsert(conn, "beds24_bookings", recs)
        return len(recs)

    monkeypatch.setattr(bi_refresh, "_fetch_beds24", fetch)
    tmp, conn = isolated
    bi_refresh.refresh(["2026-06", "2026-07"], conn=conn)
    raw = (tmp / "data" / "output" / "latest" / "bi" / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(raw)
    assert manifest["refresh_ok"] is False
    assert manifest["failed_months"] == ["2026-07"]
    assert "secret-ish" not in raw


def test_today_summary_keeps_the_aggregation_date_across_midnight(isolated, monkeypatch):
    """Guest OS review 7042247322: aggregated for 11-20 at 23:59, written at 00:01 on 11-21 → still dated 11-20."""
    from datetime import datetime, timedelta, timezone
    tmp, conn = isolated
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(bi_refresh, "jst_now", lambda: datetime(2026, 11, 21, 0, 1, tzinfo=jst))
    bi_refresh.refresh(["2026-11"], conn=conn, today_jst_override="2026-11-20")
    manifest = json.loads((tmp / "data" / "output" / "latest" / "bi" / "manifest.json").read_text(encoding="utf-8"))
    summary = manifest["today_global_summary"]
    assert summary["date_jst"] == "2026-11-20", "the date the figures were aggregated for, not the write date"
    assert summary["calculated_at_jst"].startswith("2026-11-21T00:01"), "the refresh start time"


def test_today_summary_without_an_aggregation_date_is_withheld(isolated, monkeypatch):
    tmp, conn = isolated
    from yuge_finance import monthly
    real = monthly.assemble

    def no_date(*a, **kw):
        ctx = real(*a, **kw)
        ctx.get("today_global_summary", {}).pop("today_jst", None)
        return ctx
    monkeypatch.setattr(monthly, "assemble", no_date)
    bi_refresh.refresh(["2026-11"], conn=conn, today_jst_override="2026-11-20")
    summary = json.loads((tmp / "data" / "output" / "latest" / "bi" / "manifest.json").read_text(encoding="utf-8"))["today_global_summary"]
    assert summary["date_jst"] is None
    assert all(v is None for k, v in summary.items() if k != "calculated_at_jst"), "no date, no figures — never relabelled as today"


# ---------------- 会計対象月（予約月と独立。Issue #72 D2, TD 7418196984）----------------
def _fetch_oct_dec_only(month, conn):
    """2026-10/12だけ予約がある。11月は取得成功・予約0件（合成）。"""
    if month not in ("2026-10", "2026-12"):
        return 0
    recs = [BookingRecord(booking_id=f"{month}-A", checkin_date=f"{month}-10", checkout_date=f"{month}-11",
                          status="confirmed", gross_revenue=20000).finalize()]
    db.upsert(conn, "beds24_bookings", recs)
    return len(recs)


def test_accounting_month_without_bookings_is_built_with_its_bank_cost(isolated, monkeypatch):
    from yuge_finance.normalize.schema import BankActualTransaction
    monkeypatch.delenv("YUGE_MF_STATE_DIR", raising=False)
    monkeypatch.setattr(bi_refresh, "_fetch_beds24", _fetch_oct_dec_only)
    monkeypatch.setattr(bi_refresh, "current_month", lambda: "2026-12")
    tmp, conn = isolated
    db.upsert(conn, "bank_actual_transactions", [BankActualTransaction(
        bank_account_key="X", transaction_date="2026-11-20", row_number=1, counterparty_raw="ZHｾﾞｲﾘｼﾎｳｼﾕｳ",
        memo_raw="ZHｾﾞｲﾘｼﾎｳｼﾕｳ", withdrawal_amount=39600, balance_after=1000000).finalize()])

    status = bi_refresh.refresh([], conn=conn, auto_months_with_bookings=True)

    assert "2026-11" not in status["months_with_any_booking"]
    assert status["accounting_months"] == ["2026-10", "2026-11"]
    assert "2026-11" in status["available_months"] and "2026-11" not in status["errors"]
    assert status["default_month"] == "2026-12", "an accounting-only month never becomes the default"
    out = tmp / "data" / "output" / "latest" / "bi"
    snap = json.loads((out / "months" / "2026-11" / "bi_snapshot.json").read_text(encoding="utf-8"))
    assert snap["target_month"] == "2026-11"
    assert snap["cost_view"]["actuals"]["2026-11"]["total_known"] + snap["cost_view"]["actuals"]["2026-11"]["unclassified"] == 39600
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert "2026-11" in manifest["month_snapshots"] and manifest["accounting_months"] == ["2026-10", "2026-11"]


def test_accounting_month_whose_booking_fetch_failed_is_failed_not_zero(isolated, monkeypatch):
    def fetch(month, conn):
        if month == "2026-11":
            raise RuntimeError("upstream")
        return _fetch_oct_dec_only(month, conn)

    monkeypatch.setattr(bi_refresh, "_fetch_beds24", fetch)
    monkeypatch.setattr(bi_refresh, "current_month", lambda: "2026-12")
    tmp, conn = isolated
    _fetch_oct_dec_only("2026-10", conn)  # 既存データ

    status = bi_refresh.refresh([], conn=conn, auto_months_with_bookings=True)

    assert "2026-11" not in status["available_months"]
    out = tmp / "data" / "output" / "latest" / "bi"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["refresh_ok"] is False and manifest["failed_months"] == ["2026-11"]
    assert not (out / "months" / "2026-11").exists()
