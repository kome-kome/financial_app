"""FRED が止まっていた入力と今の入力で、M-6 / M-2 の上位10社がどれだけ入れ替わっていたかを測る（#1334・#1338・親 #1333・発端 #1331）。

2026-07 末〜11-29 はローカルに `FRED_API_KEY` が無く、FRED の 11 系列（`collector_prices.FRED_SERIES`）が
7 月末の値のまま M-6 / M-2 の入力に入っていた。取り直す前の行は控えの CSV
（`scripts/.cache/macro_fred_before_1331_20261129.csv`・`macro_data` の全列）にだけ残っている。

各月末（既定 2026-08〜11）について、モデル（`--model`）を 2 つの入力で学習・予測し、今買える社の期待リターン
（`mu_raw`）の上位10社を比べる。モデルの設定は本番と同じものを使う:

- `macro_enet`（M-6・既定）: `params_schema()` の既定（夜間の本番も既定・ADR-0070 決定 6）
- `macro_gbdt`（M-2・#1338）: 本番の設定＝探索の 1 位（`plugin_tuned_params`）。読み出しは
  `model_comparison._production_config`（探索の空間から消えた値を落とす射影込み・書き写さない）。**無ければ
  既定へ倒れずに終了コード 3**（既定の M-2 は本番の M-2 ではない＝測ったつもりで別物を測る）。表は最新の
  1 行を上書きする作りで、2026-08〜11 の当時の設定は残っていない＝過去の月末にも今の本番の設定を使い、
  `tuned_at` を結果に残す（2 つの条件で同じ設定なので、条件の差の読み方は変わらない）。どちらのモデルを
  本番の設定で回すかは `model_comparison.PRODUCTION_VARIANTS` に従う

2 つの入力:

- **now**: 今の DB の入力（FRED は取り直した値・その後の改定を含む）
- **stale**: マクロの読み込み結果のうち FRED の系列だけを控えの CSV の値に置き換えたもの。基準日の前 30 日に
  値が無い系列は、それ以前の最後の値が使われる（`_macro_from_cache`）＝当時と同じく 7 月末の値が使われ続ける

**時点の切り方**: 株価を月末までで切る。学習の行（52週先の答えがある行）・予測する断面（各社の最終週）・
マクロの読み込み範囲（株価の最終日まで）がその月末の時点になる。マクロの公表の遅れは収集の時点で
`trade_date` を公表日へずらしてある（`plugins/macro_snapshots.py` の `_MACRO_MAP` の注記）。
**財務・時価総額（規模の中立化）・「今買えるか」は今の DB の状態を使う**。月末へ戻せないが、2 つの条件で同じ
ものを使うので、条件の差（FRED の古さの効果）にはほぼ効かない。

**M-6 では順位がほとんど動かない見込み**: M-6 は線形で、マクロは同じ日付なら全社に同じ定数として足される
（`plugins/macro_enet.py` の内訳の注記「順位を動かさない」）。動く経路は (1) 学習に使う過去の行で FRED の値が
後から改定されていて係数が変わる、(2) 最終週の日付がほかの社と違う社、の 2 つだけ。全社に共通のずれ
（期待リターンの水準）は `median_mu_shift` に出す。**M-2 は木のモデル**で、マクロと財務の組み合わせで枝が
分かれるので、古いマクロで順位が動きうる（本番で実際に買っているのは M-2・`model_comparison.py` の注記）。

**対照**: 最初の月だけ now をもう 1 回回す。同じ入力で結果が動けば、条件の差を FRED の効果と読めないので
exit 2 で止める（対照が動いた実験は本題を読めない）。

**本番の表へ書かない**: 各回を `database.tuning_dry_run()` の内側で回す（`macro_enet_scores` /
`sell_quantile_scores` / `macro_gbdt_scores` の保存が何もしなくなる）。`shared_snapshot_cache()` は使わない
（その内側では条件を変えても前の条件の読み込み結果が返りうる）。差し替えた読み込み関数は回し終わるたびに元へ戻す。

実行（日中キューの `measure:stale-macro-impact`（M-6）・`measure:stale-macro-impact-m2`（M-2）。並走させない）:
    python -m scripts.measure_stale_macro_impact
    python -m scripts.measure_stale_macro_impact --model macro_gbdt
    python -m scripts.measure_stale_macro_impact --inputs-only   # 読み取りだけ（1〜2分）。重い計算の前に入力を確かめる

出力は ASCII のみ（Windows cp932 のリダイレクト対策）。結果の JSON は
`scripts/.cache/stale_macro_impact_<モデル>_<YYYYMMDD>.json`（控えの CSV の sha256・モデルの設定を含む）。
終了コード: 0 = 完了 / 2 = 対照が動いた（結論を読めない） / 3 = 入力の不備（CSV が無い・FRED の行が無い・月の指定・
本番の設定が無い）。
"""
from __future__ import annotations

import argparse
import asyncio
import calendar
import csv
import hashlib
import json
import statistics
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BEFORE = "scripts/.cache/macro_fred_before_1331_20261129.csv"
DEFAULT_MONTHS = "2026-08,2026-09,2026-10,2026-11"
OUT_DIR = ROOT / "scripts" / ".cache"
OUT_PREFIX = "stale_macro_impact"
MODELS = ("macro_enet", "macro_gbdt")    # M-6（既定）・M-2（#1338）
DEFAULT_MODEL = "macro_enet"
TOP_K = 10

EXIT_OK = 0
EXIT_CONTROL_MOVED = 2
EXIT_INPUT = 3

TAG = "[stale-macro]"


# ── 純関数（DB を使わない） ───────────────────────────────────────────────

def fred_codes() -> tuple[str, ...]:
    """FRED の系列コード（正本は `collector_prices.FRED_SERIES`・書き写さない）。"""
    from collector_prices import FRED_SERIES
    return tuple(s["code"] for s in FRED_SERIES)


def parse_months(text: str) -> list[str]:
    """`"2026-08,2026-09"` → `["2026-08", "2026-09"]`。形が違えば ValueError。"""
    months: list[str] = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        y, sep, m = part.partition("-")
        if not sep or len(y) != 4 or len(m) != 2 or not (y.isdigit() and m.isdigit()) or not 1 <= int(m) <= 12:
            raise ValueError(f"月は YYYY-MM で指定する: {part!r}")
        if part not in months:
            months.append(part)
    if not months:
        raise ValueError("月が1つも指定されていない")
    return months


def month_end(ym: str) -> str:
    """`"2026-09"` → `"2026-09-30"`（実際の月末の日付）。"""
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{ym}-{calendar.monthrange(y, m)[1]:02d}"


def load_before_csv(path, codes) -> dict[str, dict[str, float]]:
    """控えの CSV から `codes` の系列だけを `{series_code: {trade_date: close}}` で読む（close が空の行は捨てる）。"""
    wanted = set(codes)
    out: dict[str, dict[str, float]] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            code = row.get("series_code")
            close = (row.get("close") or "").strip()
            if code not in wanted or not close:
                continue
            out.setdefault(code, {})[str(row["trade_date"])[:10]] = float(close)
    return out


def substitute_series(cache: dict, before: dict, codes, upto: str | None = None) -> dict:
    """マクロの読み込み結果 `cache` のうち、`codes` かつ `before` にある系列だけを `before` の値へ置き換えた写しを返す。

    `upto` より後の行は使わない（その時点で見えていなかった）。`before` に無い系列は今の値のまま。
    `cache` も `before` も書き換えない（now の条件と同じ読み込み結果を使い回しても汚れない）。
    """
    out = dict(cache)
    for code in codes:
        if code not in before:
            continue
        out[code] = {d: v for d, v in before[code].items() if upto is None or d <= upto}
    return out


def cut_prices(prices_by_co: dict, as_of: str) -> dict:
    """株価を `as_of`（ISO 日付）までで切る。行が残らない社は落とす。行の先頭が trade_date。"""
    out = {}
    for code, rows in prices_by_co.items():
        kept = [r for r in rows if str(r[0])[:10] <= as_of]
        if kept:
            out[code] = kept
    return out


def max_price_date(prices_by_co: dict) -> str | None:
    dates = [str(r[0])[:10] for rows in prices_by_co.values() for r in rows]
    return max(dates) if dates else None


def _spearman(a: list, b: list) -> float | None:
    if len(a) < 2:
        return None
    from scipy.stats import spearmanr
    rho = spearmanr(a, b).statistic
    return None if rho != rho else round(float(rho), 6)   # NaN（片方が一定）は None


def compare_top(now_items: list[dict], stale_items: list[dict], k: int = TOP_K) -> dict:
    """2 つの並び（期待リターンの降順・今買える社）の上位 k 社を比べる。

    - `n_swapped`: 上位 k 社のうち、片方にしかいない社の数（stale＝当時の上位のうち、now では外れた社数）
    - `spearman_top`: 両方の上位 k 社を合わせた社について、2 つの全体順位の Spearman 相関
    - `spearman_all`: 両方にいる全社の順位の Spearman 相関
    - `median_mu_shift`: 両方にいる全社の `mu_raw`（stale − now）の中央値＝全社に共通のずれ
    """
    now_rank = {it["edinet_code"]: i for i, it in enumerate(now_items)}
    stale_rank = {it["edinet_code"]: i for i, it in enumerate(stale_items)}
    now_mu = {it["edinet_code"]: it.get("mu_raw") for it in now_items}
    stale_mu = {it["edinet_code"]: it.get("mu_raw") for it in stale_items}
    sec = {it["edinet_code"]: it.get("sec_code") for it in (*now_items, *stale_items)}

    now_top = [it["edinet_code"] for it in now_items[:k]]
    stale_top = [it["edinet_code"] for it in stale_items[:k]]
    only_stale = [c for c in stale_top if c not in set(now_top)]
    only_now = [c for c in now_top if c not in set(stale_top)]
    union = now_top + [c for c in stale_top if c not in set(now_top)]
    sp_top = _spearman([now_rank.get(c, len(now_items)) for c in union],
                       [stale_rank.get(c, len(stale_items)) for c in union])

    common = [c for c in now_rank if c in stale_rank]
    sp_all = _spearman([now_rank[c] for c in common], [stale_rank[c] for c in common])
    shifts = [stale_mu[c] - now_mu[c] for c in common
              if stale_mu.get(c) is not None and now_mu.get(c) is not None]

    def _detail(c):
        return {"edinet_code": c, "sec_code": sec.get(c),
                "rank_now": now_rank.get(c), "rank_stale": stale_rank.get(c),
                "mu_now": now_mu.get(c), "mu_stale": stale_mu.get(c)}

    return {
        "k": k,
        "n_swapped": len(only_now),
        "spearman_top": sp_top,
        "spearman_all": sp_all,
        "median_mu_shift": round(statistics.median(shifts), 6) if shifts else None,
        "n_now": len(now_items),
        "n_stale": len(stale_items),
        "n_common": len(common),
        "only_in_stale_top": [_detail(c) for c in only_stale],   # 当時は上位だったが、今の入力では外れる社
        "only_in_now_top": [_detail(c) for c in only_now],       # 今の入力なら上位に入っていた社
    }


def out_path(model: str, now: datetime | None = None) -> Path:
    """結果の JSON の置き場所。モデル名を入れる（M-6 と M-2 を同じ日に回しても上書きしない）。"""
    return OUT_DIR / f"{OUT_PREFIX}_{model}_{(now or datetime.now()):%Y%m%d}.json"


def control_moved(cmp: dict) -> bool:
    """同じ入力で 2 回回した比較が動いたか（上位の入れ替わり・全体の順位・水準のどれか）。"""
    return (cmp["n_swapped"] != 0
            or cmp["n_now"] != cmp["n_stale"]
            or (cmp["spearman_all"] is not None and cmp["spearman_all"] < 1.0)
            or (cmp["median_mu_shift"] not in (None, 0.0)))


# ── モデルを回す部分 ─────────────────────────────────────────────────────

class ConfigMissing(RuntimeError):
    """本番の設定で回すモデルなのに、本番の設定が読めない（既定へ倒れずに止める）。"""


def resolve_params(plugin, db) -> tuple[dict, dict]:
    """そのモデルを本番と同じ設定で回すための raw params と、結果に残す付記を返す。

    `model_comparison.PRODUCTION_VARIANTS` に入るモデル（M-2）は探索の 1 位（`_production_config`）。
    入らないモデル（M-6）は `params_schema()` の既定＝空の params（本番も既定）。本番の設定が無ければ
    `ConfigMissing`（既定の M-2 は本番の M-2 ではない）。
    """
    from model_comparison import PRODUCTION_VARIANTS, _production_config
    if plugin.name not in PRODUCTION_VARIANTS:
        return {}, {"config": "default", "note": "params_schema() default (production also uses the default)"}
    params, note = _production_config(db, plugin, plugin.name, {})
    if params is None:
        raise ConfigMissing(str(note.get("reason") or "no_production_config"))
    return dict(params), {
        "config": "production",
        "source": "plugin_tuned_params",
        "params": dict(params),
        "tuned_at": None if note.get("tuned_at") is None else str(note.get("tuned_at")),
        "panel_changed": note.get("panel_changed"),
        "stale_params": note.get("stale_params"),
    }


@contextmanager
def installed_loaders(module, data: tuple, macro_override=None):
    """`module`（plugins.macro_enet / plugins.macro_gbdt）の `load_data` / `preload_macro` を差し替え、抜けたら元へ戻す。

    `data` は `(prices_by_co, fin_by_co, companies)`。`macro_override` は本物の `preload_macro` の結果を受け取り、
    差し替えた写しを返す関数（None なら今の入力のまま）。
    """
    real_load, real_preload = module.load_data, module.preload_macro

    def fake_load(_db, with_volume=True):
        return data

    def fake_preload(db, prices_by_co, macro_names=None):
        cache = real_preload(db, prices_by_co, macro_names)
        return macro_override(cache) if macro_override else cache

    module.load_data, module.preload_macro = fake_load, fake_preload
    try:
        yield
    finally:
        module.load_data, module.preload_macro = real_load, real_preload


def run_condition(plugin, db, data: tuple, macro_override=None, params: dict | None = None) -> list[dict]:
    """モデルを 1 回、本番の表へ書かずに回し、今買える社を期待リターンの降順で返す。

    `params` は raw params（`resolve_params` の戻り値）。全月・両条件・対照で同じものを渡す。
    """
    from database import tuning_dry_run
    from plugins import execute_plugin
    module = sys.modules[type(plugin).__module__]
    with installed_loaders(module, data, macro_override), tuning_dry_run():
        res = asyncio.run(execute_plugin(plugin, dict(params or {}), db))
    return [{"edinet_code": it["edinet_code"], "sec_code": it.get("sec_code"),
             "company_name": it.get("company_name"), "mu_raw": it.get("mu_raw")}
            for it in res.get("results") or []]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve(path_text: str) -> Path:
    p = Path(path_text)
    return p if p.is_absolute() else ROOT / p


def _fmt(x) -> str:
    if x is None:
        return "-"
    return f"{x:+.4f}" if isinstance(x, float) else str(x)


def _inputs_report(db, prices_by_co, before, codes, months, macro_names, model) -> None:
    """FRED の各系列について、控えと今の DB の最終日と、各月末までで値が食い違う点の数を出す（読み取りだけ）。"""
    import plugins.macro_snapshots as ms
    now_cache = ms.preload_macro(db, cut_prices(prices_by_co, month_end(months[-1])), macro_names)
    print(f"{TAG} series used by {model}: "
          f"{','.join(c for c in codes if c in now_cache) or '-'}")
    hdr = f"{'code':14} {'used':4} {'csv_last':10} {'db_last':10} " + " ".join(f"diff@{ym:7}" for ym in months)
    print(hdr)
    for code in codes:
        old, new = before.get(code, {}), now_cache.get(code, {})
        diffs = []
        for ym in months:
            upto = month_end(ym)
            dates = {d for d in (*old, *new) if d <= upto}
            diffs.append(sum(1 for d in dates if old.get(d) != new.get(d)))
        print(f"{code:14} {'yes' if code in now_cache else 'no':4} {max(old) if old else '-':10} "
              f"{max(new) if new else '-':10} " + " ".join(f"{n:12d}" for n in diffs))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="FRED が止まっていた入力と今の入力で M-6 / M-2 の上位10社を比べる（#1334・#1338）")
    ap.add_argument("--model", choices=MODELS, default=DEFAULT_MODEL,
                    help=f"比べるモデル（既定 {DEFAULT_MODEL}＝M-6。macro_gbdt＝M-2 は本番の設定で回す）")
    ap.add_argument("--before", default=DEFAULT_BEFORE, help=f"控えの CSV（既定 {DEFAULT_BEFORE}）")
    ap.add_argument("--months", default=DEFAULT_MONTHS, help=f"比べる月末（YYYY-MM をカンマ区切り・既定 {DEFAULT_MONTHS}）")
    ap.add_argument("--top-k", type=int, default=TOP_K, help=f"上位何社を比べるか（既定 {TOP_K}）")
    ap.add_argument("--inputs-only", action="store_true",
                    help="モデルを回さず、本番の設定が読めるかと、控えと今の DB の FRED の食い違いだけを出す（読み取りだけ）")
    args = ap.parse_args(argv)

    try:
        months = parse_months(args.months)
    except ValueError as e:
        print(f"{TAG} bad --months: {e}", flush=True)
        return EXIT_INPUT
    before_path = _resolve(args.before)
    if not before_path.is_file():
        # 控えは #1331 の取り直しの前に書き出した 1 本だけで、作り直せない（DB には残っていない）
        print(f"{TAG} control CSV not found: {before_path} (the only copy written before the #1331 refetch)",
              flush=True)
        return EXIT_INPUT
    codes = fred_codes()
    before = load_before_csv(before_path, codes)
    if not before:
        print(f"{TAG} no FRED rows in {before_path}", flush=True)
        return EXIT_INPUT
    sha = _sha256(before_path)
    n_points = sum(len(v) for v in before.values())
    print(f"{TAG} control CSV sha256={sha} series={len(before)} points={n_points}", flush=True)

    import plugins.macro_snapshots as ms
    from database import SessionLocal
    from plugins import get_plugin
    from plugins.utils import coerce_params

    plugin = get_plugin(args.model)
    db = SessionLocal()
    try:
        # 本番の設定は株価を読む前に確かめる（無ければ重い読み込みの前に止める）
        try:
            raw_params, config = resolve_params(plugin, db)
        except ConfigMissing as e:
            print(f"{TAG} production config of {args.model} not found ({e}); "
                  "refusing to fall back to the default (it is not the production model)", flush=True)
            return EXIT_INPUT
        print(f"{TAG} model={args.model} config={config['config']} tuned_at={config.get('tuned_at') or '-'} "
              f"panel_changed={config.get('panel_changed')}", flush=True)
        params = coerce_params(plugin.params_schema(), raw_params)
        prices_by_co, fin_by_co, companies = ms.load_data(
            db, with_volume="px_volz" in (params.get("price_features") or []))
        print(f"{TAG} loaded prices={len(prices_by_co)} fin={len(fin_by_co)} last={max_price_date(prices_by_co)}",
              flush=True)
        if args.inputs_only:
            macro_names = list(params["macro_features"]) if params.get("use_macro") else []
            _inputs_report(db, prices_by_co, before, codes, months, macro_names, args.model)
            return EXIT_OK
        meta = {"model": args.model, "config": config, "sha": sha, "n_points": n_points,
                "before_path": before_path, "months": months}

        out_months, control = [], None
        for i, ym in enumerate(months):
            as_of = month_end(ym)
            cut = cut_prices(prices_by_co, as_of)
            data = (cut, fin_by_co, companies)
            upto = max_price_date(cut)
            print(f"{TAG} {ym}: as_of={as_of} last_bar={upto} companies={len(cut)} -- now", flush=True)
            now = run_condition(plugin, db, data, params=raw_params)
            if i == 0:
                print(f"{TAG} {ym}: control (now again)", flush=True)
                control = compare_top(now, run_condition(plugin, db, data, params=raw_params), k=args.top_k)
                control["month"] = ym
                if control_moved(control):
                    print(f"{TAG} CONTROL MOVED: n_swapped={control['n_swapped']} "
                          f"spearman_all={_fmt(control['spearman_all'])} "
                          f"median_mu_shift={_fmt(control['median_mu_shift'])} -> cannot read the effect",
                          flush=True)
                    _write(meta, [], control, moved=True)
                    return EXIT_CONTROL_MOVED
            print(f"{TAG} {ym}: stale", flush=True)
            stale = run_condition(plugin, db, data, params=raw_params,
                                  macro_override=lambda c, upto=upto: substitute_series(c, before, codes, upto))
            cmp = compare_top(now, stale, k=args.top_k)
            cmp.update({"month": ym, "as_of": as_of, "last_bar": upto})
            out_months.append(cmp)
            print(f"{TAG} {ym}: swapped={cmp['n_swapped']}/{cmp['k']} spearman_top={_fmt(cmp['spearman_top'])} "
                  f"spearman_all={_fmt(cmp['spearman_all'])} median_mu_shift={_fmt(cmp['median_mu_shift'])} "
                  f"n={cmp['n_common']}", flush=True)
            for d in cmp["only_in_stale_top"]:
                print(f"    stale-only {d['sec_code']}: rank now={d['rank_now']} stale={d['rank_stale']} "
                      f"mu now={_fmt(d['mu_now'])} stale={_fmt(d['mu_stale'])}", flush=True)
            for d in cmp["only_in_now_top"]:
                print(f"    now-only   {d['sec_code']}: rank now={d['rank_now']} stale={d['rank_stale']} "
                      f"mu now={_fmt(d['mu_now'])} stale={_fmt(d['mu_stale'])}", flush=True)
        path = _write(meta, out_months, control, moved=False)
        print(f"{TAG} wrote {path}", flush=True)
        return EXIT_OK
    finally:
        db.close()


def _write(meta: dict, out_months, control, moved) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = out_path(meta["model"])
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "plugin": meta["model"],
        "config": meta["config"],
        "control_csv": {"path": str(meta["before_path"]), "sha256": meta["sha"], "n_points": meta["n_points"]},
        "months": meta["months"],
        "control": control,
        "control_moved": moved,
        "results": out_months,
        "note": "financials, market caps and tradability use the current DB for both conditions",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return path


if __name__ == "__main__":
    sys.exit(main())
