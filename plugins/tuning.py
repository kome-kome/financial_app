"""plugins/tuning.py — M-1/M-2/M-3 共有ハイパーパラメータ探索エンジン（Issue #264）。

探索空間（SearchDim のリスト）から候補パラメータをサンプリングし、各候補を
plugins.execute_plugin() でフル実行して walk-forward OOF（oof_backtest）から
目的関数スコアを抽出する。3モデルとも execute() が同じ形の oof_backtest を返す
（M-1 は #272 で対応済み）ため、モデル別の特殊処理は不要。

ローカル専用（hyperparameter_search.py CLI から使う想定・Render 非搭載・重い計算）。
"""
import logging
import random
import statistics
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

log = logging.getLogger(__name__)

OBJECTIVES = ("rank_ic", "ic_ir", "long_short")

# 上位の候補を種を変えて確かめ直す段（`search(confirm_top=, confirm_seeds=)`・#984）に取り置く時間（分）。
# 探索の本体はこのぶん早く畳み、残りの時間で確かめ直す。**見積り**（2026-10-18）: 上位 5 × 追加の種 4 個＝20 回は
# 今朝の実測で 26 分、`subsample` 1.0（#991・1 回あたり約 1.25 倍）と月次の環境の遅さを乗せて 33〜50 分。本番の候補が
# 上位 5 に居なければ 4 回足す。足りなければ段は巡の途中で止まり、そこまでの種で比べる（失敗にはしない）。
# 月次の予算（`run_monthly.BUDGET_MIN["tune:macro_gbdt"]`）はこのぶん上げてある（240 → 300 分）。
CONFIRM_RESERVE_MIN = 60.0

# 確かめ直す段の 2 段の選び方（ADR-0070・#1113）。1 段目で rank-IC の 1 位より「有意に悪い」候補を外す水準。
# 両側 0.10 で有意かつ差が正＝片側 0.05。補正前にするのは、rank-IC が少しでも劣る証拠のある候補を外し、
# rank-IC を厳しめに守るため（外れる候補が増えるほど 2 段目の同点決めが効く範囲は狭まる）。検定は定常ブートストラップの
# まま。EWC（ADR-0084）に替えても選ばれる設定は変わらず、共通期が 15 に満たないと誰も外れなくなる（ADR-0084 の追記・#1422）。
TIE_SET_ALPHA_TWO_SIDED = 0.10

# 確かめ直す段の間だけ有効な種の上書き（#984）。種で結果が動くプラグイン（`tuning_seed_base` を持つもの）は
# execute の中で `seeded(既定の種)` を使う。画面の項目にはしない＝本番の実行と最終モデルは常に既定の種。
_SEED_OVERRIDE: ContextVar[int | None] = ContextVar("tuning_seed_override", default=None)


@contextmanager
def seed_override(seed: int):
    """このブロックの中だけ、`seeded()` が返す種を `seed` にする（#984）。

    `plugins.execute_plugin` は `asyncio.to_thread` で execute を回すが、to_thread は呼び出し時の contextvars を
    写すので、ブロックの中で await した execute には届く（`database.tuning_dry_run` と同じ仕組み）。
    """
    token = _SEED_OVERRIDE.set(int(seed))
    try:
        yield
    finally:
        _SEED_OVERRIDE.reset(token)


def seeded(default: int) -> int:
    """種で結果が動くプラグインが execute の中で使う種。`seed_override` の外では `default`（#984）。"""
    v = _SEED_OVERRIDE.get()
    return default if v is None else v


@dataclass
class SearchDim:
    """探索軸1本。values は離散候補値のリスト（grid/random 共通の表現）。

    only_if: combo（{name: value, ...}）を受け取り、この軸が有効な条件を返す
    （例: M-3 の alpha_phi は alpha_ar1=True のときのみ意味を持つ）。None なら常に有効。
    """
    name: str
    values: list
    only_if: Callable[[dict], bool] | None = None


def _combo_key(combo: dict) -> tuple:
    """combo の同一性キー（`_random_combos` の重複排除と champion 投入で共有する）。

    規則の実体は `tuning_cycle.combo_key`（探索の周回が日をまたいで同じキーで数える・#1114）。
    """
    from tuning_cycle import combo_key

    return combo_key(combo)


def _grid_combos(dims: list) -> list[dict]:
    """全組合せグリッドを構築する。

    only_if を持つ軸は、条件を満たさない部分 combo では values[0]（先頭値）に固定し、
    その軸のバリエーションを展開しない（除外ではなく縮退＝無効な組合せで探索予算を
    無駄にしない）。only_if は自身より前の dims の値だけを参照できる（dims の並び順に
    依存＝条件を決める軸を、条件付き軸より先に置くこと）。
    """
    combos: list[dict] = [{}]
    for d in dims:
        next_combos: list[dict] = []
        for c in combos:
            if d.only_if is not None and not d.only_if(c):
                next_combos.append({**c, d.name: d.values[0]})
            else:
                for v in d.values:
                    next_combos.append({**c, d.name: v})
        combos = next_combos
    return combos


def _random_combos(dims: list, n_iter: int, rng: random.Random) -> list[dict]:
    """重複なしランダムサンプリング。only_if の扱いは `_grid_combos` と同じ（縮退）。"""
    seen: set = set()
    out: list[dict] = []
    max_attempts = max(n_iter * 20, 200)
    attempts = 0
    while len(out) < n_iter and attempts < max_attempts:
        attempts += 1
        combo: dict = {}
        for d in dims:
            if d.only_if is not None and not d.only_if(combo):
                combo[d.name] = d.values[0]
            else:
                combo[d.name] = rng.choice(d.values)
        key = _combo_key(combo)
        if key in seen:
            continue
        seen.add(key)
        out.append(combo)
    return out


def candidate_pool(dims: list, strategy: str, n_iter: int, seed: int) -> list[dict]:
    """`search()` が測る候補の並び（champion を足す前）。

    データに依存せず `dims`・`strategy`・`n_iter`・`seed` だけで決まる——探索の周回（#1114）は、これを
    **固定の候補集合**として数日に分けて測る（`hyperparameter_search.run_cycle`）。
    """
    if strategy == "grid":
        return _grid_combos(dims)
    return _random_combos(dims, n_iter, random.Random(seed))


def _project_champion(plugin: Any, champion_params: dict, dims: list) -> dict | None:
    """本番稼働中の params を、今回の `dims` が張る combo の形へ投影する（Issue #590）。

    combo は軸名だけを持つ辞書（`search()` が `{**base_params, **combo}` で組み立てる）なので、
    champion の全 params から軸名分を抜き出す。

    **まず `coerce_params` を通す**——保存された params には「その時点の探索空間」しか入って
    おらず、後から足された軸のキーは無い（実測: `macro_gbdt` の 2026-07-19 の行には
    `use_monotone_constraints` / `use_sector_features` が無い）。本番の
    `GET /api/plugins/{name}/tuned` → `execute_plugin` も同じ経路で default を補うので、
    **補完後の姿が「いま本番で動いている設定」**である。ここを素通りさせると、軸を1本足した
    だけで champion 再測定が黙って止まる（#590 が直したのと同じ「失敗として現れない」形）。

    **値域外なら None を返す**（`dims` を意図的に狭めた後＝ADR-0045 のモメンタム既定・#583）。
    投入すると退役させたはずの設定が毎月「前回勝ったから」で復活し続ける。**軸の追加は
    default で補い、値域の縮小では投入しない**——前者は本番の姿の再現、後者は退役の尊重。
    """
    from plugins.utils import coerce_params

    try:
        champion_params = coerce_params(plugin.params_schema(), champion_params)
    except ValueError as e:
        log.warning("champion が現在のパラメータ契約を満たさないため再測定しません: %s", e)
        return None

    combo: dict = {}
    for d in dims:
        # 条件を満たさない軸は values[0] へ縮退させる（`_grid_combos` と同じ規則）。揃えないと
        # 無効な軸の値違いだけで combos と一致せず、同じ結果を出す候補を1件余分に評価する。
        if d.only_if is not None and not d.only_if(combo):
            combo[d.name] = d.values[0]
            continue
        if d.name not in champion_params:
            # schema にすら無い軸＝探索空間と契約が食い違っている（default で補えない）。
            log.warning("champion に軸 '%s' が無く default も引けないため再測定しません", d.name)
            return None
        v = champion_params[d.name]
        if v not in d.values:
            log.warning("champion の %s=%r が現在の値域 %r の外なので再測定しません", d.name, v, d.values)
            return None
        combo[d.name] = v
    return combo


def project_tuned_params(plugin, params: dict) -> tuple[dict, list[str]]:
    """保存済みの調整値を**現在の探索空間へ射影**する（#604）。

    `plugin_tuned_params` は「そのとき探索した空間」の記録なので、**軸を外すと古い値が
    残り続ける**。画面はこれを「🔧 自動調整済み」としてフォームへプリフィルするため、
    探索をやめた設定が推奨値として出続ける——実際 M-1 は 2026-09-04 に
    `use_momentum`/`momentum_window` を軸から外したが、保存値は
    `use_momentum=True, momentum_window=18`（2026-09-02 の探索）のままで、
    次の月次探索（毎月3日・#579 で2日から移動）まで画面に出続ける状態だった。

    射影の規則:
      - `base_params` にあるキー … **その値で上書き**（探索が固定した測定条件そのもの）
      - dims にある軸           … 保存値をそのまま使う（探索で選ばれた値）
      - どちらにも無いキー       … 落とす（`coerce_params` が `params_schema` の既定を補完）

    第2要素は「保存値と違う扱いになったキー」。画面はこれを注記に使う。**黙って値を
    変えると、今度は「調整済みと言いながら別の値」という逆の混乱になる。**

    `tuning_search_space()` を持たないプラグインは射影せずそのまま返す。

    置き場所はここ（#1115 で `routers/analysis.py` から移した）。モデル比較（`model_comparison`）が
    「本番の設定」の行を作るのに同じ射影を使い、`routers` を import すると循環するため。
    """
    space_fn = getattr(plugin, "tuning_search_space", None)
    if space_fn is None:
        return dict(params), []
    try:
        base, dims = space_fn()
    except Exception:                                  # 探索空間が壊れていても表示は殺さない
        log.warning("tuning_search_space() の取得に失敗（射影せず生値を返す）", exc_info=True)
        return dict(params), []

    dim_names = {d.name for d in dims}
    out: dict = {}
    changed: list[str] = []
    for k, v in (params or {}).items():
        if k in base:
            out[k] = base[k]
            if base[k] != v:
                changed.append(k)
        elif k in dim_names:
            out[k] = v
        else:
            changed.append(k)                          # 空間から消えた＝落として既定へ
    for k, v in base.items():                          # 保存値に無い固定値も足す
        out.setdefault(k, v)
    return out, sorted(changed)


def panel_changed(tuned_fp: str | None, current_fp: str | None) -> bool | None:
    """保存時のパネルと現在のパネルが違うか。True=違う / False=同じ / None=判定不能。

    **`stale_params` へ混ぜない。** 「探索空間から軸が消えた」と「パネルが動いた」は別の
    事実で、同じ顔にすると読む人が原因を選べない（`batch_freshness.status_of` が missing と
    stale を分けているのと同じ）。

    どちらかが欠けていれば None ＝**「同じ」と積極的に言えたときだけ False** を返す。
    指紋を持たない古い行と、指紋を読めなかった回を、「一致した」と同じ扱いにしない
    （`check_batch_freshness.recovered()` が ok を積極的に言えた対象だけ返すのと同じ向き）。
    """
    if not tuned_fp or not current_fp:
        return None
    return tuned_fp != current_fp


def _assemble(
    base_params: dict,
    leaderboard: list[dict],
    champion_combo: dict | None,
    *,
    objective: str,
    strategy: str,
    n_iter: int,
    seed: int,
    n_planned: int,
    truncated: bool,
) -> dict | None:
    """ここまでの leaderboard から `search()` の戻り値の形を組み立てる（Issue #638）。

    有効なスコアが1件も無ければ None（＝まだ何も言えない）。**途中経過の通知と最終戻り値で
    同じ関数を使う**——別々に組むと、途中で書いた行と完走で書いた行の意味が静かにずれる。

    `config` の数え方は2本立てで、**`n_combos` は実際に評価した件数・`n_combos_planned` は
    計画した件数**。畳んだかどうかは `truncated` を見なくても `n_combos < n_combos_planned`
    から導ける（完走した回は両者が一致するので、既存行の `n_combos` の解釈は変わらない）。
    """
    scored = sorted((e for e in leaderboard if e["score"] is not None),
                    key=lambda e: e["score"], reverse=True)
    if not scored:
        return None
    best = scored[0]

    champion_score = None
    if champion_combo is not None:
        key = _combo_key(champion_combo)
        # 失敗候補は scored から落ちるので leaderboard 全体から探す（None のまま返る＝
        # 「投入したが測れなかった」と「投入しなかった」を score では区別しない。区別が要る
        # ときは champion_injected を見る）。
        champion_score = next(
            (e["score"] for e in leaderboard if _combo_key(e["params"]) == key), None
        )

    return {
        "best_params": {**base_params, **best["params"]},
        "best_score":  best["score"],
        "best_oof":    best.get("oof") or {},
        "objective":   objective,
        "leaderboard": scored,
        "config": {
            "strategy": strategy, "n_iter": n_iter, "seed": seed,
            "n_combos": len(leaderboard),
            "n_combos_planned": n_planned,
            "n_failed": len(leaderboard) - len(scored),
            "truncated": truncated,
        },
        "champion_injected": champion_combo is not None,
        "champion_score": champion_score,
        # 失敗した候補を含む評価済みの params（評価した順・#1114）。探索の周回が「どこまで測ったか」を数える
        "evaluated": [dict(e["params"]) for e in leaderboard],
    }


def _period_series(oof: dict) -> tuple[dict | None, dict | None]:
    """oof_backtest から（rank-IC の期別, 運用の K の上位K社超過の期別）を取り出す。無ければ None（ADR-0070）。"""
    from plugins.macro_snapshots import OPERATIONAL_TOP_K

    def _clean(d) -> dict | None:
        d = {p: float(v) for p, v in (d or {}).items() if v is not None}
        return d or None

    top = (oof.get("top_k_excess_return_by_period") or {}).get(str(OPERATIONAL_TOP_K))
    return _clean(oof.get("rank_ic_by_period")), _clean(top)


def _seed_average(per_seed: list[dict]) -> dict:
    """種ごとの {期: 値} を、**全種にある期だけで**種平均する（ある種で欠けた期は比べない）。"""
    common = set.intersection(*(set(d) for d in per_seed))
    return {p: statistics.mean(d[p] for d in per_seed) for p in common}


def _two_stage_select(cands: list[dict]) -> dict:
    """2 段の選び方（ADR-0070・#1113）。純関数。

    `cands`: `[{"ic": {期: rank-IC}, "top": {期: 上位K社超過}}, ...]`（種平均済み）。**並びは優先順**で、同値のときは
    先の候補を採る。

    - 期をそろえる: 全候補の rank-IC と上位K社超過のどちらにもある期（共通期）だけで比べる。期の欠けた候補が
      欠けた期で得をしない（11/01 の 1 位候補は 2021-02 を欠いた 18 期で測られていた）
    - 1 段目: 共通期の rank-IC 平均が最大の候補（rank-IC の 1 位）より有意に悪い候補を外す（`TIE_SET_ALPHA_TWO_SIDED`）。
      残りが同点の集合
    - 2 段目: 同点の集合の中で上位K社超過の平均が最大の候補を採る。同値は rank-IC の 1 位、次に並びの先

    返り値: `{"ok": False, "reason": str}`（系列が無い候補がある・共通期が 2 未満）か、
    `{"ok": True, "chosen", "leader", "tie_set", "n_common", "ic_mean", "top_mean", "split_half"}`（添字は `cands` の位置）。
    `split_half` は選んだ候補が rank-IC の 1 位と違うときだけ、上位K社超過の差（選んだ − 1 位）を共通期の前半と後半で出す
    （戻す規則の材料・ADR-0070 決定 3）。
    """
    from model_stats import paired_ic_significance

    if not cands:
        return {"ok": False, "reason": "比べる候補が無い"}
    if any(not c.get("ic") or not c.get("top") for c in cands):
        return {"ok": False, "reason": "rank-IC か上位K社超過の期別系列が無い候補がある"}
    common = sorted(set.intersection(*(set(c["ic"]) & set(c["top"]) for c in cands)))
    if len(common) < 2:
        return {"ok": False, "reason": f"共通期が {len(common)} 期しか無い（2 期以上が要る）"}

    ic_mean = [statistics.mean(c["ic"][p] for p in common) for c in cands]
    top_mean = [statistics.mean(c["top"][p] for p in common) for c in cands]
    leader = max(range(len(cands)), key=lambda i: (ic_mean[i], -i))
    lead_ic = {p: cands[leader]["ic"][p] for p in common}
    tie_set = []
    for i, c in enumerate(cands):
        if i != leader:
            st = paired_ic_significance(lead_ic, {p: c["ic"][p] for p in common},
                                        alpha=TIE_SET_ALPHA_TWO_SIDED)
            if st is not None and st["significant"] and st["mean"] > 0:
                continue                      # rank-IC の 1 位より有意に悪い
        tie_set.append(i)

    chosen = leader
    for i in tie_set:
        if top_mean[i] > top_mean[chosen]:
            chosen = i

    split_half = None
    if chosen != leader:
        half = len(common) // 2
        first, second = common[:half], common[half:]

        def _diff(ps):
            return statistics.mean(cands[chosen]["top"][p] - cands[leader]["top"][p] for p in ps)

        split_half = {"first": round(_diff(first), 6), "second": round(_diff(second), 6),
                      "n_first": len(first), "n_second": len(second)}
    return {"ok": True, "chosen": chosen, "leader": leader, "tie_set": tie_set, "n_common": len(common),
            "ic_mean": ic_mean, "top_mean": top_mean, "split_half": split_half}


def _score(oof: dict, objective: str) -> float | None:
    """oof_backtest 辞書から目的関数スコアを抽出する。算出不能なら None（探索から除外）。"""
    if objective == "rank_ic":
        return (oof.get("rank_ic") or {}).get("mean")
    if objective == "ic_ir":
        ric = oof.get("rank_ic") or {}
        mean, std = ric.get("mean"), ric.get("std")
        if mean is None or not std:
            return None
        return mean / std
    if objective == "long_short":
        return oof.get("long_short_spread")
    raise ValueError(f"未知の objective: {objective!r}（{OBJECTIVES} のいずれかを指定してください）")


async def search(
    plugin: Any,
    base_params: dict,
    dims: list,
    db: Any,
    objective: str = "rank_ic",
    strategy: str = "random",
    n_iter: int = 50,
    seed: int = 0,
    champion_params: dict | None = None,
    deadline: datetime | None = None,
    on_progress: Callable[[dict], None] | None = None,
    confirm_top: int = 0,
    confirm_seeds: int = 0,
    candidates: list[dict] | None = None,
) -> dict:
    """探索空間を評価し {best_params, best_score, objective, leaderboard, config, evaluated, ...} を返す。

    各候補は execute_plugin（内部で coerce_params による契約検証→ensure_dependencies→
    execute の順に実行・plugins/__init__.py の単一入口）をフル実行し、その oof_backtest
    から objective のスコアを抽出する。M-2/M-3 の producer 永続化
    （replace_macro_gbdt_scores/replace_macro_dlm_scores）は database.tuning_dry_run() で
    抑止する（候補ごとに本番テーブルを上書きしないため。最終選定後の本採用実行は
    このコンテキスト外で呼ぶこと）。1候補の失敗（契約違反の ValueError・実行時例外等）は
    その候補をスコアなしとして leaderboard に記録し、探索全体は継続する。

    呼び出し元は CLI（hyperparameter_search.py）・GitHub Actions のみ（Issue #293で
    GUIからの手動トリガーは廃止・#292の月次自動実行へ一本化）。

    探索ループ全体を macro_snapshots.shared_snapshot_cache() で包む（Issue #298）。
    M-1/M-2 の execute() が呼ぶ load_data/preload_macro/build_snapshots は探索軸に
    依存しない重い処理（DB全件ロード・特徴量スナップショット構築）のため、構造パラメータ
    （fin_features/macro_features/use_momentum/min_coverage 等）が同一の候補間では
    結果を使い回す。このコンテキストは search() を抜けると解除され、通常の API 実行
    （/api/plugins/{name}/run）には影響しない。

    同じコンテキストで、M-3（macro_dlm）の load_prices/load_macro_levels（DB全件ロード）と
    M-1（macro_risk_return）の BIC選択結果（selected_names）に紐づく Walk-Forward CV 結果も
    キャッシュされる（Issue #304）。両者とも `macro_snapshots.shared_cache_get_or_compute()`
    経由で既存の `shared_snapshot_cache()` の名前空間を再利用するため、search() 側の
    変更はこの docstring 更新のみで完結する（with 文自体は #298 のまま）。

    同時に database.tuning_objective_only() でも包む（Issue #299）。ここで読むのは
    oof_backtest のみのため、各プラグインの execute() は oof_backtest 算出後の
    全社スコアリング（M-1: _fit_final/_score_companies、M-2: raw_items構築+SHAP計算、
    M-3: 全社分のβ経路整形）を省略できる。best params での本採用実行
    （hyperparameter_search.py::run_search の persist_scores=True 時の execute_plugin 呼び出し）
    はこの with ブロックの外側で呼ばれるため、このコンテキストは無効＝フルスコアリングされる。

    `champion_params`（Issue #590）: 本番稼働中の params。渡すと候補プールの先頭へ投入し、
    **今回のパネル上で測り直した値**を `champion_score` として返す。これが要るのは、
    永続化済みの `objective_value` が「そのとき存在したパネルでの値」であり、パネルは毎晩
    伸びるので月をまたいだ単純比較が成立しないため（実測: `macro_gbdt` の 0.5068 は
    10 fold・`macro_dlm` の 0.0221 は 55 fold で、fold が少ない候補ほど高く出ていた＝
    ADR-0045 の「母集団が縮む側は必ず有利に見える」と同型）。投入できない場合
    （軸が無い・値域外）は `_project_champion` が None を返し、`champion_score` も None になる。

    `deadline`（Issue #638）: **この時刻までに抜ける**。残り候補が入らないと見たら探索を畳み、
    `config["truncated"]=True` を立てて返る。None なら従来どおり全候補を回す。呼び出し元は
    永続化と最終 execute のぶんを**引いた**時刻を渡すこと（`hyperparameter_search.FINAL_RESERVE_MIN`）。
    見積りは**観測した所要の最大値**を使う——候補ごとの所要にはばらつきがあり、平均で見ると
    最後の1件で超える。**1件目だけは締切を見ずに必ず評価する**（見ると、締切を既に過ぎて
    入ってきた回で有効なスコアが0件になり `ValueError` へ落ちる。1件目は champion なので
    最低限「現状維持」の行は書ける）。

    `on_progress`（Issue #638）: 候補を1件評価するたびに、その時点の戻り値と同じ形の辞書を
    渡す。呼び出し元はこれを使って暫定ベストを逐次永続化できる（外から強制終了されても
    パラメータだけは残る）。有効なスコアが1件も無い間は呼ばれない。

    `confirm_top` / `confirm_seeds`（#984）: 探索の後で、既定の種の score の上位 `confirm_top` 候補（＋本番の
    候補が居なければ足す）を種 `confirm_seeds` 個（既定の種を含む）で回し直し、**種の平均**で選び直す
    （`_confirm_by_seeds`）。M-2 は種だけで OOF rank-IC が 0.009〜0.019 動き、1 回の種で選ぶと上位どうしの差
    （2026-10-01 は 1 位と 2 位で 0.0003）が種の揺れに埋もれる。種で結果が動くと宣言したプラグイン
    （`tuning_seed_base`）だけが使える。有効にすると探索の本体は `deadline` より `CONFIRM_RESERVE_MIN` 早く畳む。

    `candidates`（#1114）: 測る候補の並びを外から渡す（`strategy` / `n_iter` / `seed` からは作らない・それらは
    `config` の記録にだけ残る）。探索の周回が、固定の候補集合（`candidate_pool`）のうち今日の束と決勝候補だけを
    測るのに使う。同じ候補は 1 回だけ測り、champion を先頭へ置く規則は変わらない。

    戻り値の `evaluated` は評価した全候補の params（失敗した候補を含む・評価した順）。`leaderboard` は有効な
    スコアの行だけなので、「どこまで測ったか」を数えるにはこちらを使う（探索の周回が契約違反の候補で止まらないため）。
    """
    if objective not in OBJECTIVES:
        raise ValueError(f"objective は {OBJECTIVES} のいずれかを指定してください: {objective!r}")
    confirm = bool(confirm_top or confirm_seeds)
    if confirm:
        if confirm_top < 1 or confirm_seeds < 2:
            raise ValueError("確かめ直す段は confirm_top >= 1 と confirm_seeds >= 2 を両方指定する"
                             f"（受け取った値: top={confirm_top} seeds={confirm_seeds}）")
        if not isinstance(getattr(plugin, "tuning_seed_base", None), int):
            raise ValueError(f"プラグイン '{getattr(plugin, 'name', plugin)}' は種で結果が動くと宣言していない"
                             "（tuning_seed_base が無い）ので、種を変えて確かめ直す意味が無い（#984）")
    # 探索の本体の締切。確かめ直す段のぶんを取り置く（段そのものは `deadline` まで使える）
    loop_deadline = (deadline - timedelta(minutes=CONFIRM_RESERVE_MIN)
                     if (confirm and deadline is not None) else deadline)

    from database import tuning_dry_run, tuning_objective_only
    from plugins import execute_plugin
    from plugins.macro_snapshots import shared_snapshot_cache

    if candidates is not None:
        seen_keys: set = set()
        combos = []
        for c in candidates:
            k = _combo_key(c)
            if k not in seen_keys:
                seen_keys.add(k)
                combos.append(dict(c))
    else:
        combos = candidate_pool(dims, strategy, n_iter, seed)
    if not combos:
        raise ValueError("探索空間が空です（dims または only_if 条件を確認してください）")

    # champion を候補プールの**先頭へ置く**（既に含まれていれば移動・Issue #638）。プールに
    # 居ることで best >= champion が構造的に成立し、劣化した値で本番を上書きすることが
    # 「比較」ではなく「探索の性質」として防がれる——**先頭でなければ途中で止めたときに
    # その性質が成立しない**。grid では champion が候補列の中間に埋まるので、そこで畳むと
    # 「まだ champion を測っていない」区間ができ、本番より悪い params を書きうる。
    champion_combo = _project_champion(plugin, champion_params, dims) if champion_params else None
    if champion_combo is not None:
        ckey = _combo_key(champion_combo)
        combos = [champion_combo, *(c for c in combos if _combo_key(c) != ckey)]
        log.info("champion を候補の先頭へ置きました: %s", champion_combo)

    n_planned = len(combos)
    leaderboard: list[dict] = []
    worst_sec = 0.0          # 観測した1候補あたり所要の最大値（次の1件の見積り）
    truncated = False

    def _snapshot() -> dict | None:
        return _assemble(base_params, leaderboard, champion_combo,
                         objective=objective, strategy=strategy, n_iter=n_iter, seed=seed,
                         n_planned=n_planned, truncated=truncated)

    with shared_snapshot_cache(), tuning_objective_only():
        for i, combo in enumerate(combos):
            if loop_deadline is not None and i > 0:
                est = timedelta(seconds=worst_sec)
                if datetime.now(timezone.utc) + est > loop_deadline:
                    truncated = True
                    log.warning(
                        "予算の手前で探索を畳みます（#638）: %d/%d 件まで評価済み・"
                        "締切=%s・次の1件の見積り=%.1f分（観測した最大値）",
                        i, n_planned, loop_deadline.isoformat(), worst_sec / 60.0,
                    )
                    break
            t0 = datetime.now(timezone.utc)
            raw = {**base_params, **combo}
            try:
                with tuning_dry_run():
                    result = await execute_plugin(plugin, raw, db)
            except Exception as e:
                elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
                leaderboard.append({"params": combo, "score": None, "error": str(e),
                                    "elapsed_sec": round(elapsed, 1)})
                log.info("[%d/%d] 失敗（契約違反 or 実行時例外）: %s params=%s",
                          i + 1, n_planned, e, combo)
            else:
                elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
                oof = result.get("oof_backtest") or {}
                score = _score(oof, objective)
                # 所要は確かめ直す段（#984）が候補ごとの見積りに使う
                leaderboard.append({"params": combo, "score": score, "oof": oof,
                                    "elapsed_sec": round(elapsed, 1)})
                log.info("[%d/%d] score=%s params=%s", i + 1, n_planned, score, combo)
            # **失敗した候補の所要も数える**。契約違反で即返る候補ばかり見ていると見積りが
            # 0 に張り付き、重い候補が1件でも残っていれば締切を踏み越える。
            worst_sec = max(worst_sec, (datetime.now(timezone.utc) - t0).total_seconds())
            if on_progress is not None:
                partial = _snapshot()
                if partial is not None:
                    on_progress(partial)

        final = _snapshot()
        if final is None:
            raise ValueError("有効なスコアが1件も得られませんでした（全候補が失敗/契約違反/スコア算出不能）")
        if confirm:
            # 探索と同じキャッシュ・objective_only の内側で回す（断面を作り直さない）
            await _confirm_by_seeds(
                final, leaderboard, champion_combo, plugin=plugin, base_params=base_params, db=db,
                objective=objective, top=confirm_top, n_seeds=confirm_seeds, deadline=deadline,
                execute_plugin=execute_plugin, tuning_dry_run=tuning_dry_run,
            )
    return final


async def _confirm_by_seeds(
    final: dict,
    leaderboard: list[dict],
    champion_combo: dict | None,
    *,
    plugin: Any,
    base_params: dict,
    db: Any,
    objective: str,
    top: int,
    n_seeds: int,
    deadline: datetime | None,
    execute_plugin: Callable,
    tuning_dry_run: Callable,
) -> None:
    """上位の候補を種を変えて回し直し、種の平均で選び直す（#984）。`final` をその場で書き換える。

    - 対象: 既定の種の score の上位 `top` 候補（同じ params は 1 つ）＋本番の候補（champion）が居なければ足す。
      champion を必ず入れるのは、ADR-0047 の「本番より悪い候補は選ばない」（探索のプールに champion を置くと
      best >= champion が成り立つ）を、種の平均で選び直した後も保つため
    - 回し方: **種の順**（全候補を種 base+1、次に全候補を種 base+2 …）。各巡の前に、その巡が `deadline` に入るかを
      候補ごとの所要（探索での所要と、それまでの巡の最大）の合計で見積もり、入らなければ止める——どの候補も同じ数の
      種で比べるため。1 巡も回れなければ既定の種だけで比べる＝探索の選択と同じになる
    - 選び方: **2 段の選び方**（`_two_stage_select`・ADR-0070）。各種の OOF から rank-IC と上位K社超過（運用の K）の
      期別系列を取り、候補ごとに種平均して共通期でそろえ、rank-IC の 1 位より有意に悪い候補を外した残り（同点の集合）の
      中で上位K社超過の平均が最も高い候補を採る。系列が取れないとき（共通期が 2 未満を含む）は、回った種の平均の
      rank-IC が最も高い候補へ倒す（ADR-0070 の前の選び方）。ある種で失敗した候補（score が None）は比べる対象から外す
    - 書き換えるもの: `best_params` / `best_score`（**選んだ候補の種平均 rank-IC**＝物差しは変えない）/ `best_oof`
      （既定の種の OOF）/ `champion_score`（champion の種の平均）。候補の leaderboard の行に `seed_scores`（{種: score}）と
      `seed_mean`、2 段で選べた回は `common_rank_ic_mean` / `top_k_mean` / `in_tie_set` を足し、`config["confirm"]` に
      段の要約（`selection` ほか）を置く。この段が測る種ごとの期別系列は行に入れない（`leaderboard_json` を肥大させない）。
      既定の種の期別系列は、探索の本体が各行に入れる `oof`（`oof_backtest` の辞書そのもの）として `leaderboard_json` に入る
    """
    from plugins.macro_snapshots import OPERATIONAL_TOP_K

    base_seed = int(plugin.tuning_seed_base)
    scored = sorted((e for e in leaderboard if e["score"] is not None),
                    key=lambda e: e["score"], reverse=True)
    picked: list[dict] = []
    seen: set = set()
    for e in scored:
        k = _combo_key(e["params"])
        if k in seen:
            continue
        picked.append(e)
        seen.add(k)
        if len(picked) == top:
            break
    champion_added = False
    if champion_combo is not None:
        ck = _combo_key(champion_combo)
        if ck not in seen:
            ce = next((e for e in scored if _combo_key(e["params"]) == ck), None)
            if ce is not None:
                picked.append(ce)
                seen.add(ck)
                champion_added = True

    for e in picked:
        e["seed_scores"] = {str(base_seed): e["score"]}
    # 種ごとの期別系列（rank-IC, 上位K社超過）。2 段の選び方だけが使う（行には入れない）
    seed_series: list[list[tuple]] = [[_period_series(e.get("oof") or {})] for e in picked]
    est = [max(float(e.get("elapsed_sec") or 0.0), 1.0) for e in picked]
    rounds = 0
    truncated = False
    for k in range(1, n_seeds):
        s = base_seed + k
        need = sum(est)
        if deadline is not None and datetime.now(timezone.utc) + timedelta(seconds=need) > deadline:
            truncated = True
            log.warning("確かめ直す段を種 %d の手前で止めます（#984）: %d/%d 個の種まで・締切=%s・"
                        "次の巡の見積り=%.1f分", s, 1 + rounds, n_seeds, deadline.isoformat(), need / 60.0)
            break
        for j, e in enumerate(picked):
            t0 = datetime.now(timezone.utc)
            try:
                with seed_override(s), tuning_dry_run():
                    res = await execute_plugin(plugin, {**base_params, **e["params"]}, db)
                sc = _score(res.get("oof_backtest") or {}, objective)
                seed_series[j].append(_period_series(res.get("oof_backtest") or {}))
            except Exception as ex:          # 1 回の失敗で段全体は止めない（その候補だけ比べる対象から外す）
                sc = None
                log.info("[confirm seed=%d] 失敗: %s params=%s", s, ex, e["params"])
            est[j] = max(est[j], (datetime.now(timezone.utc) - t0).total_seconds())
            e["seed_scores"][str(s)] = sc
            log.info("[confirm seed=%d %d/%d] score=%s params=%s", s, j + 1, len(picked), sc, e["params"])
        rounds += 1

    for e in picked:
        vals = list(e["seed_scores"].values())
        e["seed_mean"] = (statistics.mean(vals) if vals and all(v is not None for v in vals) else None)
    eligible_idx = [j for j, e in enumerate(picked) if e["seed_mean"] is not None]
    eligible = [picked[j] for j in eligible_idx]
    chosen = max(eligible, key=lambda e: e["seed_mean"]) if eligible else picked[0]
    seed_base_best = scored[0]

    # 2 段の選び方（ADR-0070）。並びは種平均の rank-IC の降順＝同値のときの優先順
    two = {"ok": False, "reason": "比べる候補が 1 件以下"}
    order = sorted(range(len(eligible)), key=lambda i: -eligible[i]["seed_mean"])
    if len(eligible) >= 2:
        cands = []
        for i in order:
            runs = seed_series[eligible_idx[i]]
            ics, tops = [r[0] for r in runs], [r[1] for r in runs]
            cands.append({"ic": _seed_average(ics) if all(ics) else None,
                          "top": _seed_average(tops) if all(tops) else None})
        two = _two_stage_select(cands)
    leader = chosen
    if two["ok"]:
        ranked = [eligible[i] for i in order]
        chosen, leader = ranked[two["chosen"]], ranked[two["leader"]]
        for k, e in enumerate(ranked):
            e["common_rank_ic_mean"] = round(two["ic_mean"][k], 6)
            e["top_k_mean"] = round(two["top_mean"][k], 6)
            e["in_tie_set"] = k in two["tie_set"]
        log.info("2 段の選び方（ADR-0070）: 共通 %d 期・rank-IC の 1 位=%s・同点の集合 %d/%d 件・上位%d社超過で選んだ候補=%s",
                 two["n_common"], leader["params"], len(two["tie_set"]), len(ranked), OPERATIONAL_TOP_K,
                 chosen["params"])
    elif len(eligible) >= 2:
        log.warning("2 段の選び方を使えず、種平均の rank-IC だけで選びます（ADR-0070）: %s", two["reason"])

    final["best_params"] = {**base_params, **chosen["params"]}
    final["best_score"] = chosen["seed_mean"] if chosen.get("seed_mean") is not None else chosen["score"]
    final["best_oof"] = chosen.get("oof") or {}
    if champion_combo is not None:
        ck = _combo_key(champion_combo)
        ce = next((e for e in picked if _combo_key(e["params"]) == ck), None)
        if ce is not None and ce.get("seed_mean") is not None:
            final["champion_score"] = ce["seed_mean"]
    final["config"]["confirm"] = {
        "top": top,
        "seeds_planned": n_seeds,
        "seeds_completed": 1 + rounds,
        "seeds": [base_seed + k for k in range(1 + rounds)],
        "truncated": truncated,
        "n_candidates": len(picked),
        "champion_added": champion_added,
        "changed": _combo_key(chosen["params"]) != _combo_key(seed_base_best["params"]),
        "seed_base_best_params": seed_base_best["params"],
        "seed_base_best_score": seed_base_best["score"],
        "selected_seed_base_score": chosen["score"],
        # 2 段の選び方（ADR-0070）。`selection` が "rank_ic_only" なら以下の比較値は None（理由は selection_reason）
        "selection": "two_stage" if two["ok"] else "rank_ic_only",
        "selection_reason": None if two["ok"] else two["reason"],
        "top_k": OPERATIONAL_TOP_K,
        "n_common_periods": two.get("n_common"),
        "rank_ic_leader_params": leader["params"],
        "rank_ic_leader_common_mean": leader.get("common_rank_ic_mean"),
        "tie_set_size": len(two["tie_set"]) if two["ok"] else None,
        "chosen_top_k_mean": chosen.get("top_k_mean"),
        "leader_top_k_mean": leader.get("top_k_mean"),
        "changed_by_stage2": _combo_key(chosen["params"]) != _combo_key(leader["params"]),
        "split_half": two.get("split_half"),
    }
    log.info("確かめ直す段（#984）: %d 候補 × 種 %d 個で選び直しました（選び方=%s）。選んだ候補: %s（rank-IC の種平均 %s・"
             "種 %d では %s）。種 %d だけで選んだときの 1 位: %s（%s）。入れ替わり=%s",
             len(picked), 1 + rounds, final["config"]["confirm"]["selection"], chosen["params"],
             chosen.get("seed_mean"), base_seed, chosen["score"],
             base_seed, seed_base_best["params"], seed_base_best["score"],
             final["config"]["confirm"]["changed"])
    for e in picked:
        log.info("  [confirm] mean=%s common_ic=%s top%d=%s tie=%s seeds=%s params=%s", e.get("seed_mean"),
                 e.get("common_rank_ic_mean"), OPERATIONAL_TOP_K, e.get("top_k_mean"), e.get("in_tie_set"),
                 e["seed_scores"], e["params"])
