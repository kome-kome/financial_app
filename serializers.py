"""財務レコード（financial_metrics VIEW 読み取りモデル）の表示用シリアライザ。

api.py の routing から引き上げた純粋関数。company / 財務一覧画面が消費する
bs/pl/cf/val/nc/zscore のネスト dict へ整形する（残差表示・チャート用）。
ORM 行の属性を読むだけで db/HTTP に依存しないため直接テストできる。
"""
from database import INTEREST_BEARING_DEBT_CURRENT, annualized_growth_pct, is_short_period


def _interest_bearing_debt_current(r):
    """有利子負債の短期側の小計（BS グラフの「短期有利子負債」・#926）。

    合計は VIEW の `interest_bearing_debt` を読み、ここでは短期側の構成要素だけを足す（どの列が
    短期側かの唯一の源は `database.INTEREST_BEARING_DEBT_CURRENT`）。合計が NULL＝負債の側を
    観測していない行では、短期側も 0 ではなく NULL にする（#915）。
    """
    if r.interest_bearing_debt is None:
        return None
    return sum(getattr(r, c) or 0 for c in INTEREST_BEARING_DEBT_CURRENT)


def display_growth(growth, months, prev_months) -> tuple[float | None, str | None]:
    """画面に出す前年比と、その印の文 `(値, 印 | None)`（#1520）。

    今期も前期も 12 か月（不明を含む）なら VIEW の値をそのまま返し、印は付けない。どちらかが 12 か月で
    なければ年換算どうしの比に直す。1 か月未満の決算は年換算できないので値を空欄にし、印だけ返す。
    予測・業種別OLS が読む VIEW の値は変えない（表示だけ）。
    """
    odd, prev_odd = is_short_period(months), is_short_period(prev_months)
    if not (odd or prev_odd):
        return growth, None
    value = annualized_growth_pct(growth, months, prev_months)
    parts = []
    if odd:
        parts.append("1か月未満の決算" if months == 0 else f"{months}か月決算")
    if prev_odd:
        parts.append("前期1か月未満" if prev_months == 0 else f"前期{prev_months}か月")
    if value is not None:
        parts.append("年換算")
    return value, "・".join(parts)


def record_to_dict(r, month_pair=None) -> dict:
    """FinancialMetric（または同等の属性を持つ行）を表示用ネスト dict へ整形する。

    `month_pair` は `(今期の月数, 前期の月数)`（`database.annual_month_pairs`）。渡した呼び出しだけが表示用の
    売上成長率を持つ。渡さない一覧では空欄のまま＝年換算していない値を表示用と名乗らせない（#1520）。
    """
    growth, growth_note = (None, None) if month_pair is None else display_growth(r.rev_growth, *month_pair)
    return {
        "edinet_code":  r.edinet_code,
        "sec_code":     r.sec_code,
        "company_name": r.company_name,
        "industry":     r.industry,
        "is_active":     r.is_active is not False,
        "delisted_date": r.delisted_date.isoformat() if r.delisted_date else None,
        "year": r.year, "period_end": r.period_end.isoformat() if r.period_end else None,
        "bs": {
            "total_assets": r.bs_total_assets,
            "current_assets": r.bs_current_assets,
            "receivables": r.bs_receivables,
            "inventory": r.bs_inventory,
            "noncurrent_assets": r.bs_noncurrent_assets,
            "buildings": r.bs_buildings,
            "machinery": r.bs_machinery,
            "ppe_total": r.bs_ppe_total,
            "intangible_assets": r.bs_intangible_assets,
            "investments_other_assets": r.bs_investments_other_assets,
            "cash": r.bs_cash,
            "total_liabilities": r.bs_total_liabilities,
            "current_liabilities": r.bs_current_liabilities,
            "noncurrent_liabilities": r.bs_noncurrent_liabilities,
            "total_equity": r.bs_total_equity,
            "equity_parent": r.bs_equity_parent,
            "short_term_debt": r.bs_short_term_debt,
            "long_term_debt": r.bs_long_term_debt,
            # 有利子負債（D/E の分子・VIEW の値）と短期側の小計。画面は構成要素を足さずにこれを読む（#926）
            "interest_bearing_debt": r.interest_bearing_debt,
            "interest_bearing_debt_current": _interest_bearing_debt_current(r),
            "bps": r.bs_bps,
            "equity_ratio": r.equity_ratio,
        },
        "pl": {
            "revenue": r.pl_revenue,
            "cost_of_sales": r.pl_cost_of_sales,
            "gross_profit": r.pl_gross_profit,
            "sga": r.pl_sga,
            "operating_profit": r.pl_operating_profit,
            "nonoperating_income": r.pl_nonoperating_income,
            "ordinary_profit": r.pl_ordinary_profit,
            "pretax_profit": r.pl_pretax_profit,
            "extraordinary_income": r.pl_extraordinary_income,
            "extraordinary_loss": r.pl_extraordinary_loss,
            "net_income": r.pl_net_income,
            "eps": r.pl_eps,
            "ebitda": r.pl_ebitda,
            "rd_expenses": r.pl_rd_expenses,
            "depreciation": r.pl_depreciation,
            "op_margin": r.op_margin,
            "net_margin": r.net_margin,
            "rev_growth": r.rev_growth,
            "rev_growth_display": growth,
            "rev_growth_note": growth_note,
            "eps_growth": r.eps_growth,
        },
        "cf": {
            "operating_cf": r.cf_operating_cf,
            "investing_cf": r.cf_investing_cf,
            "financing_cf": r.cf_financing_cf,
            "free_cf": r.cf_free_cf,
            "capex": r.cf_capex,
            "cf_ratio": r.cf_ratio,
        },
        "val": {
            "market_cap": r.market_cap,
            "stock_price": r.stock_price,
            "per": r.per, "pbr": r.pbr,
            "div_yield": r.div_yield,
            "dps": r.dps,
            "de_ratio": r.de_ratio,
            "roe": r.roe, "roa": r.roa,
        },
        "nc": {
            "net_cash": r.net_cash,
            "nc_ratio": r.nc_ratio,
        },
        "nonfin": {
            "employees": r.employees,
            "issued_shares": r.issued_shares,
        },
        "zscore": {
            "z_revenue": r.z_revenue,
            "z_op_margin": r.z_op_margin,
            "z_roe": r.z_roe,
            "z_equity_ratio": r.z_equity_ratio,
            "z_cf_ratio": r.z_cf_ratio,
            "z_eps": r.z_eps,
            "z_de_ratio": r.z_de_ratio,
            "z_nc_ratio": r.z_nc_ratio,
        },
        "predicted_market_cap": r.predicted_market_cap,
        "gap_ratio": r.gap_ratio,
    }
