"""月次コンテキスト組み立て（喜らく単体）。

DBの取込済みデータから 仕訳→試算表→3表→ロールフォワード→KPI→検証 を再構築する。
開始残高(2026-05-31)を起点に、ロールフォワード開始月以降を累積してBSを算出する。
build-ledger / export-excel / close-month / refresh-beds24-bi から共通利用する。

労務(labor_forecast)・損益分岐(breakeven_model)・債務(debt)の計算は、いずれも
DBの既存データを読むだけの純計算（仕訳生成・PL/BS/CF確定・Excel更新を伴わない）。
"""
from __future__ import annotations

import calendar
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from dataclasses import fields
from pathlib import Path
from typing import Dict, List

from . import config, db
from .accounting import (beds24_revenue_logic, breakeven_model, breakeven_v2, debt_journal, journal_engine,
                         kpi, labor_model, pace_model, pl_bs_cf, reconciliation,
                         revenue_recon, room_type_metrics, trial_balance)
from .ingest import opening_balance
from .normalize import validators
from .normalize.schema import JournalEntry
from .reports import bank_cashflow_report



def _payroll_labor_actual(month: str):
    """L 第2段: YUGE_LABOR_ACTUAL_DIR/labor_actual_YYYY-MM.json（mf_payroll_csv の月合計、氏名なし）があれば実績人件費。

    無い月は None（段階モデルの仮定のまま）。未取得を 0 にしない。
    """
    import json
    import os
    from pathlib import Path
    d = os.environ.get("YUGE_LABOR_ACTUAL_DIR")
    if not d:
        return None
    f = Path(d) / f"labor_actual_{month}.json"
    if not f.is_file():
        return None
    summary = json.loads(f.read_text(encoding="utf-8"))
    if summary.get("work_month") != month:
        return None
    return breakeven_v2.labor_actual_from_payroll(summary)

def _cost_view(conn, month: str) -> Dict:
    """D2: 銀行出金（費目候補）とMF給与実績から月別の費用実績、完了月平均の基準予測（当月〜3か月先）。"""
    from .accounting import bank_classifier, cost_view, payroll_reconciliation
    from .ingest import bank_actuals, mf_ledger
    # D2 (TD 7073689737): the restored private MF ledger, when the job provides it, is the bank source and carries
    # the account × month coverage; otherwise the local bank CSV import (no coverage, never shown as 確定).
    mf_dir = os.environ.get("YUGE_MF_STATE_DIR")
    loaded = None
    if mf_dir:
        try:
            loaded = mf_ledger.load(Path(mf_dir))
        except Exception:
            loaded = None
    txns, coverage = loaded if loaded is not None else (bank_actuals.load_all(conn), None)
    rules = bank_classifier.load_rules()
    # D2 (TD 7284466131): bank transfers reconciled one-to-one with a confirmed MF給与 pay run are payroll payments.
    reconciled = payroll_reconciliation.reconciled_ids(txns, payroll_reconciliation.load(Path(mf_dir) if loaded is not None else None))
    classify = payroll_reconciliation.with_reconciled_payroll(lambda t: bank_classifier.classify_bank_transaction(t, rules), reconciled)
    # The payroll is looked up for every month the cost view can show: months with bank lines, the selected month,
    # and every month the coverage speaks for (a covered month with no line still has its MF給与 actual).
    months = sorted({t.transaction_date[:7] for t in txns if t.transaction_date} | {month} | set(coverage or {}))
    payroll = {m: _payroll_labor_actual(m) for m in months}
    this_month = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m")
    actuals = cost_view.actual_costs(txns, classify, payroll,
                                     coverage=coverage, closed_before=this_month)
    y, mo = int(month[:4]), int(month[5:7])
    ahead = [f"{y + (mo - 1 + i) // 12:04d}-{(mo - 1 + i) % 12 + 1:02d}" for i in range(4)]
    return {"actuals": actuals, "forecast": cost_view.baseline_forecast(actuals, ahead),
            "rules": "実績=銀行出金の費目候補（借入返済・回収を除く、未分類は別）＋MF給与確定実績（給与系の銀行出金は重複として除外）。"
                     "予測=完了月の直近最大3か月平均。請求書の未払いは支払時の銀行出金で計上されるため加えない。"}


def _prior_period_entries(conn, month: str) -> List[JournalEntry]:
    """ロールフォワード開始月〜対象月の前月 までの確定仕訳をDBから取得。"""
    start = str(config.kiraku().get("period", {}).get("rollforward_start", "2026-06"))
    names = {f.name for f in fields(JournalEntry)}
    rows = db.fetch(conn, "journal_entries",
                    'month >= ? AND month < ?', (start, month))
    return [JournalEntry(**{k: v for k, v in r.items() if k in names}) for r in rows]


def _net(entries: List[JournalEntry], account: str, normal: str) -> float:
    d = sum(e.debit_amount for e in entries if e.debit_account == account)
    c = sum(e.credit_amount for e in entries if e.credit_account == account)
    return (d - c) if normal == "debit" else (c - d)


def assemble(month: str, conn, workbook_path: Path = None, today_jst=None) -> Dict:
    """today_jst: 「本日」の基準日を明示指定する場合のみ渡す（日付跨ぎ検証用）。
    未指定時は実行時のJST今日を都度計算する（インポート時・デフォルト引数での固定は禁止）。
    """
    bookings = db.load_objects(conn, "beds24_bookings", month, "checkin_date")
    bank = db.load_objects(conn, "bank_transactions", month, "transaction_date")
    cash = db.load_objects(conn, "cash_transactions", month, "transaction_date")
    manual = db.load_objects(conn, "manual_adjustments", month, "journal_date")
    opening_records = db.load_objects(conn, "opening_balances")
    schedule = db.load_objects(conn, "loan_schedule", month, "payment_date")
    for r in bookings:
        r.finalize()
    for r in bank:
        r.finalize()

    je = journal_engine.build(month, bookings, bank, cash, manual)
    confirmed = je["confirmed"]
    exceptions = je["exceptions"]

    # --- 当月 試算表 / PL / CF（期間ベース）---
    tb = trial_balance.build(confirmed)
    tb_tot = trial_balance.totals(tb)
    pl = pl_bs_cf.build_pl(tb)
    cf = pl_bs_cf.build_cf(tb, pl["net_income"])

    # --- 累積 試算表 / BS（開始残高 + ロールフォワード）---
    opening = opening_balance.opening_dict(conn)
    opening_critical = opening_balance.critical_checks(opening_records) if opening_records else []
    prior = _prior_period_entries(conn, month)
    cum_entries = prior + confirmed
    tb_cum = trial_balance.build(cum_entries, opening=opening)
    pl_cum = pl_bs_cf.build_pl(tb_cum)
    bs = pl_bs_cf.build_bs(tb_cum, pl_cum["net_income"])

    # --- ロールフォワード（当月期首 = 開始残高 + 前月までの累積変動）---
    cash_open = (opening.get("現預金", {}).get("debit", 0)
                 - opening.get("現預金", {}).get("credit", 0)
                 + _net(prior, "現預金", "debit"))
    loan_open = (opening.get("借入金", {}).get("credit", 0)
                 - opening.get("借入金", {}).get("debit", 0)
                 + _net(prior, "借入金", "credit"))
    cash_rf = reconciliation.cash_rollforward(month, cash, cash_open)
    loan_rf = reconciliation.loan_rollforward(month, confirmed, loan_open)

    # --- 売上サマリ（宿泊月速報A / 入金月実績B / 精算ラグ注記C。同月差分比較はしない）---
    rev_recon = revenue_recon.compute(month, bookings, confirmed, bank, cash)
    beds24_rev = rev_recon["beds24_stay_month_revenue_excluding_cancelled"]

    # --- 損益分岐KPI（旧・速報。Beds24宿泊月売上ベース）---
    breakeven = kpi.build(month, confirmed, beds24_rev, bookings)
    rev_recon["break_even_achievement_rate_sokuho"] = breakeven.get("損益分岐達成率")

    # --- Phase C: 人件費予測モデル（Beds24日別稼働ベース。給与確定仕訳ではない）---
    labor = labor_model.build(month, bookings, beds24_revenue=beds24_rev)

    # --- Phase B: 月次債務返済（返済予定表と銀行明細が一致した場合のみ確定）---
    debt = debt_journal.build(month, schedule, bank)
    debt_opening_total = debt_journal.debt_balance_from_records(opening_records)
    debt_closing_total = round(debt_opening_total - debt["monthly_debt_principal_payment"], 2)

    # --- Phase D v2: 固定費・変動費モデルによる損益分岐点（現体制運営前提）---
    # cash/accounting operating BEP + finance-inclusive BEP（支払利息・元本返済込み）+ MC成功報酬。
    breakeven_new = breakeven_model.build(
        month, beds24_revenue=beds24_rev, adr=rev_recon.get("adr", 0),
        labor_total_base_case=labor["labor_total_base_case"],
        room_nights=labor.get("labor_room_nights"),
        monthly_debt_principal_payment=debt["monthly_debt_principal_payment"],
        monthly_debt_interest_payment=debt["monthly_debt_interest_payment"],
        debt_service_status=debt["debt_service_status"])

    # --- 予約ペース判定（達成率とは別軸。月内進捗率に対するBeds24 OTB売上のペース）---
    pace = pace_model.build(
        month, cash_operating_breakeven_revenue=breakeven_new["cash_operating_breakeven_revenue"],
        beds24_month_on_the_books_revenue=beds24_rev,
        adr=rev_recon.get("adr", 0))

    # --- 会計士YTD（参照）+ システムYTD（開始月〜当月）---
    pl_ytd_acct = opening_balance.accountant_pl_ytd()
    cf_ytd_acct = opening_balance.accountant_cf_ytd()
    kpi_summary_acct = opening_balance.accountant_kpi_summary()

    ok_j, jd, jc = validators.journal_balanced(confirmed)

    # --- 銀行口座実績レイヤー（BI/分析専用。仕訳・PL/BS/CFには一切反映しない）---
    bank_actual_bi = bank_cashflow_report.compute_bi_fields(conn)
    cost_view = _cost_view(conn, month)

    # --- 本日のグローバルサマリー（BI専用。月選択に依らず全予約対象。月またぎ予約を
    #     按分するため月フィルタ無しで全件読む）---
    all_bookings = db.load_objects(conn, "beds24_bookings")
    for r in all_bookings:
        r.finalize()
    revenue_exclude = config.kiraku().get("revenue", {}).get(
        "exclude_statuses", ["cancelled", "canceled", "black"])
    effective_today_jst = today_jst if today_jst is not None else beds24_revenue_logic.jst_today()
    today_global_summary = beds24_revenue_logic.calculate_today_global_summary(
        all_bookings, effective_today_jst, revenue_exclude)
    today_global_summary["today_jst"] = effective_today_jst.isoformat()

    # --- 部屋タイプ別KPI（ADR/日別稼働率/売上構成。月またぎ按分のため月フィルタ無し全件を使う）---
    room_type_config = room_type_metrics.load_room_type_config()
    room_type_kpi = room_type_metrics.calculate_room_type_metrics(
        all_bookings, month, room_type_config, revenue_exclude)

    # --- 宿泊日KPI（泊日按分の同一系列でBEP達成・ペースも再計算。旧チェックイン月系列は変更しない）---
    stay_rev = room_type_kpi["stay_date_room_revenue_raw"]
    stay_model = breakeven_model.build(
        month, beds24_revenue=stay_rev, adr=room_type_kpi["adr_gross"],
        labor_total_base_case=labor["labor_total_base_case"],
        room_nights=room_type_kpi["sold_room_nights"],
        monthly_debt_principal_payment=debt["monthly_debt_principal_payment"],
        monthly_debt_interest_payment=debt["monthly_debt_interest_payment"],
        debt_service_status=debt["debt_service_status"])
    stay_pace = pace_model.build(
        month, cash_operating_breakeven_revenue=stay_model["cash_operating_breakeven_revenue"],
        beds24_month_on_the_books_revenue=stay_rev, adr=room_type_kpi["adr_gross"])
    mc_item = breakeven_model._cfg().get("fixed_cost_items", {}).get("mc_fixed_fee", {})
    mc_fixed_in_cash = float(mc_item.get("monthly_amount", 0)) if mc_item.get("include_in_cash_bep") else 0.0
    room_type_kpi["stay_date_kpi"] = room_type_metrics.stay_date_kpi(
        room_type_kpi, stay_model, stay_pace, mc_fixed_in_cash)

    # --- 損益分岐 v2（MC契約込み・泊日在庫・段階人件費。全整数客室泊を評価）---
    bm_cfg = breakeven_model._cfg()
    days = range(1, calendar.monthrange(*(int(x) for x in month.split("-")))[1] + 1)
    capacities = [sum(room_type_metrics.capacity_on(spec, f"{month}-{d:02d}") for key, spec in room_type_config.items() if key != "unknown")
                  for d in days]
    fixed_non_mc = breakeven_model.fixed_cost_totals(bm_cfg, 0.0)["cash_fixed_cost_before_labor"] - mc_fixed_in_cash
    sold = room_type_kpi["sold_room_nights"]
    room_type_kpi["stay_date_kpi"]["breakeven_v2"] = breakeven_v2.build(
        capacities, (stay_rev / sold) if sold else None, breakeven_model.variable_cost_rates(bm_cfg)["variable_cost_rate_total"],
        fixed_non_mc, labor_model._cfg(), {"revenue": stay_rev, "sold_room_nights": sold},
        labor_actual_input=_payroll_labor_actual(month))

    # --- 本日のグローバルサマリーdetailsに部屋タイプを付与（既存のroom_type_metrics分類
    #     ロジックを再利用。daily_global_summary側のdetailsは同じlistオブジェクトを
    #     参照しているため、ここで1回書き換えれば両方に反映される）---
    bookings_by_id = {b.booking_id: b for b in all_bookings}
    for details_key in ("today_new_booking_details_global", "yesterday_new_booking_details_global",
                        "today_checkin_details_global"):
        for detail in today_global_summary.get(details_key, []):
            booking = bookings_by_id.get(detail["booking_id"])
            room_type_key = (room_type_metrics.classify_room_type(booking, room_type_config)
                             if booking else "unknown")
            room_type_label = room_type_config.get(room_type_key, {}).get("label", room_type_key)
            detail["room_type"] = room_type_label
            detail["room_type_key"] = room_type_key

    return {
        "month": month,
        "bookings": bookings, "bank_txns": bank, "cash_txns": cash, "manual": manual,
        "journal": je, "confirmed": confirmed, "exceptions": exceptions,
        "tb": tb, "tb_totals": tb_tot, "tb_cumulative": tb_cum,
        "pl": pl, "pl_cumulative": pl_cum, "bs": bs, "cf": cf,
        "breakeven": breakeven,
        "revenue_recon": rev_recon,
        "opening": opening, "opening_records": opening_records,
        "opening_critical": opening_critical,
        "accountant_pl_ytd": pl_ytd_acct, "accountant_cf_ytd": cf_ytd_acct,
        "accountant_kpi_summary": kpi_summary_acct,
        "cash_rollforward": cash_rf, "loan_rollforward": loan_rf,
        "labor_forecast": labor,
        "breakeven_model": breakeven_new,
        "pace_model": pace,
        "debt": {
            "debt_opening_balance_total": debt_opening_total,
            "debt_closing_balance_total": debt_closing_total,
            "monthly_debt_principal_payment": debt["monthly_debt_principal_payment"],
            "monthly_debt_interest_payment": debt["monthly_debt_interest_payment"],
            "monthly_debt_total_payment": debt["monthly_debt_total_payment"],
            "debt_service_status": debt["debt_service_status"],
            "debt_schedule_missing_count": debt["debt_schedule_missing_count"],
            "debt_schedule_exception_amount": debt["debt_schedule_exception_amount"],
        },
        "debt_detail": debt,
        "debit_total": jd, "credit_total": jc,
        "image_issues": 0, "workbook_path": workbook_path,
        "bank_actual_bi": bank_actual_bi,
        "cost_view": cost_view,
        "today_global_summary": today_global_summary,
        "room_type_metrics": room_type_kpi,
    }
