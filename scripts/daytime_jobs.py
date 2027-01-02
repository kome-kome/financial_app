"""平日日中の枠で回せる仕事の一覧（`run_daytime.JOBS` の実体）。

仕事を足す・消す・実測の所要（`measured_min`）を直すのは**このファイルだけ**。キュー・暦・窓・起動は
`scripts/run_daytime.py` が持ち、ここから名前を取り込む（`run_daytime.JOBS` は従来どおり使える）。

足すときに決めること: `keep`（なぜ一覧に残すか・#1600）、`parallel_sensitive`（裏の作業で困るか。どちらも既定値は無い）、`runner`（jax の仕事は WSL）、
`measured_min`（初めは見積り。走ったら `.logs/daytime_*.log` の `END` 行の実測へ差し替える）、
xgboost を読まない仕事なら `DEPS_SMOKE_EXEMPT`（理由つき）。

結論の出た計測は一覧から外す（行だけ。計測の道具は残す）。基準と、外した仕事の表は docs/SCRIPTS_REFERENCE.md の
「一覧から外す基準」。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Mapping, Optional

from scripts import batch_common as bc

# WSL の venv の版を照合する固定値（`check_heavy_imports --pins`・#1324）。唯一の源は `batch_common.WSL_PINS`
# （月次の macro_beta も同じ値を使う・#1323）。Windows の deps_smoke には付けない。
WSL_PINS = bc.WSL_PINS

# 測り終えた仕事を一覧に残す日数（最後に回した日から）。計測を回し直した間隔は、`gate:ttm`（27 日・60 日）を除いて
# 全部 12 日以内だった（2026-09-08〜12-25 の日中枠のログ・#1600）。
KEEP_DAYS = 30


@dataclass(frozen=True)
class Job:
    """日中枠で回せる仕事1つ。`argv` は `{python}` を実行中の実行ファイルで置換する。"""
    name: str
    argv: tuple[str, ...]
    why: str
    measured_min: float          # 直近の実測所要（分）。窓に入るかの判断材料

    # **裏で作業されると困る仕事か。** 困り方は 2 つある: 所要が延びる（窓と予算を外れる・所要で
    # 採否を決める計測が汚れる）と、並走で答えが変わらないとまだ測っていない（M-2・M-3 など）。
    # macro_beta（WSL・合成 250 銘柄）は並走しても答えが変わらず、所要だけが 1.56 倍に延びた（#1388）。
    # #618 の「発散 0 → 344」は Windows・本番規模の 1 組の比較で、今の経路では再現していない。
    # 平日8時の自動枠はどちらでも同じだが、`-Now` の手動キックはここで分岐する——
    # 人が PC を触っている時間帯に叩かれるのが手動キックの前提だから。
    #
    # **既定値を置かない。** 置くと新しい仕事を足したときに黙って非敏感側へ倒れ、
    # 忘れたことが失敗として現れない（CLAUDE.md「増やしたら登録表へ1行足す」と同型）。
    parallel_sensitive: bool

    # **なぜ一覧に残すか**（#1600）。無いと、結論の出た計測が残り続ける。次のどれかの形で書く（テストが照合する）:
    #   `regular: …`          定期的に回す・修復や確認に使う
    #   `planned: #1157 …`    もう一度回す予定がある（開いている issue か文書の名前）
    #   `until: 2027-01-15（…）` 測り終えた。最後に回した日 + KEEP_DAYS。過ぎたら `run_daytime --queue` に出る
    # 期限をテストで落とさないのは、日付が来ただけで関係の無い PR の CI が落ちるため。
    keep: str

    # 依存の確認（`deps_smoke` / `deps_smoke_wsl`）は**既定で付く**（#1371）。外すのは `DEPS_SMOKE_EXEMPT` に
    # 理由を書いた仕事だけ——ここに旗を持たせると、新しい M-2 の仕事で付け忘れたときに黙って確認を失う。

    # どこで起動するか（#1316・ADR-0080）。`bc.RUNNER_WSL` は WSL2 の中の venv で起動する＝Smart App Control に
    # jaxlib を止められても回る。WSL の仕事の `argv` は `{python}` で始め、他に `{python}` を置かない（`steps_for_many`
    # が先頭を Linux 側の python へ差し替える）。Windows と Linux では数値の結果がわずかに変わりうるので、過去の
    # 結果と比べる仕事は本来は差を測ってから移す。macro_beta は Windows で jax が
    # 戻らず測れないまま、ユーザー判断で 2026-12 から移した（#1323）。差は後から合成パネルの `bench:wsl-parity` で
    # 測り、6 セル中 1 セルがゲートを越えたが WSL2 を続けると決めた（ユーザー判断 2026-12-08・ADR-0080 の追記）。
    runner: str = bc.RUNNER_NATIVE


_KEEP_UNTIL = re.compile(r"until: (\d{4}-\d{2}-\d{2})（.+）")


def keep_until(job: Job) -> Optional[date]:
    """一覧に残す期限。期限の無い仕事（`regular:` / `planned:`）は None。"""
    m = _KEEP_UNTIL.fullmatch(job.keep)
    return date.fromisoformat(m.group(1)) if m else None


def past_keep(today: date, jobs: Mapping[str, Job]) -> list[str]:
    """残す期限を過ぎた仕事の名前（期限の日までは残す）。"""
    return [k for k, j in jobs.items() if (d := keep_until(j)) is not None and d < today]


# 合成パネルの格子（`scripts.grid_macro_beta`）の旗のうち、退役した `bench:rhat-scale`（#664）と `bench:wsl-parity`（#1323）が
# 共有するもの。**書き分けない**——後者は、Windows で回した前者の記録（`.logs/bench_664_scale.jsonl`）と比べるための
# 仕事なので、片方の設定だけ動くと「同じ条件」でなくなり、しかも例外は出ない。
# **業種の層の置き方は non-centered のまま動かさない**（#1501・ADR-0002 決定16）: 過去の記録と比べる仕事なので、本番の
# `beta` が置き方を変えても付いていかない。centered で回った本番は 2027-01-02 の 1 回だけで、元へ戻した（決定18）。
# `--us-per-step` は合成 250銘柄・md 8,10 の実測（`.logs/bench_609_gate.jsonl`・draws 400 で 233.2秒 /
# 1,226,400歩）。見積りは並べ替えと締切判定にだけ使い、実測で較正される。
RHAT_GRID_ARGV: tuple[str, ...] = (
    "{python}", "-m", "scripts.grid_macro_beta", "--mode", "synth",
    "--seed", "0", "1", "2", "--panel-seed", "0",
    "--chains", "2", "--tune", "800", "--draws", "800",
    "--depths", "8,10", "--target-accepts", "0.95",
    "--nuts-sampler", "numpyro", "--init", "adapt_diag",
    "--us-per-step", "190.2",
    "--resume", "--view", "scale",
)


def grid_argv(overrides: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """`RHAT_GRID_ARGV` の**値だけ**を差し替えた argv（#1355・#1389）。

    格子の旗は複数値を取れ、後ろに同じ旗を足すと argparse は後勝ちで読む——動くが、argv に同じ旗が
    2 回並び、どちらが効いたかを読む人が取り違える。差し替えにしておけば、変えた旗以外が
    `RHAT_GRID_ARGV` と同じことをテストが値で縛れる。**無い旗を渡したら ValueError**（黙って足さない）。
    """
    argv = list(RHAT_GRID_ARGV)
    for flag, values in overrides.items():
        if flag not in argv:
            raise ValueError("RHAT_GRID_ARGV に無い旗は差し替えられない: " + flag)
        at = argv.index(flag)
        end = next((i for i in range(at + 1, len(argv)) if argv[i].startswith("--")), len(argv))
        argv[at + 1:end] = list(values)
    return tuple(argv)

# 下の「**積むのは人**」は「暦（SCHEDULE）が自動では積まない」の意味。計画の承認を得た
# `/next-issue` のセッションが `--enqueue` してよい（前提が整うまで積まない・積む前に `--queue` を見る。
# docs/FUTURE_TASKS.md「人の作業が要る Issue の扱い」）。
JOBS: dict[str, Job] = {
    "beta": Job(
        name="macro_beta",
        keep="regular: 月次（run_monthly_beta）が窓に収まらなかったときに、日中枠で回し直す",
        argv=("{python}", "macro_beta_inference.py",
              "--draws", "800", "--tune", "800", "--target-accept", "0.95",
              "--chains", "2", "--r-hat-threshold", "1.05",
              "--nuts-sampler", "numpyro", "--init", "adapt_diag",
              "--max-tree-depth", "8,10"),
        why="M-1 の入力 macro_beta_loadings（PyMC/NUTS 階層マクロ・ベータ）。"
            "**引数は scripts/run_monthly_beta.py と同一**（片方だけ動かすと、"
            "同じ名前の別物を測ることになる）。`--force` は渡さない＝通常のゲート判定。",
        # 2026-12-02 の月次（WSL2 の初回の本番・3,849銘柄・ゲート通過・発散 0）の END。日中枠ではまだ WSL で回していない。
        # Windows の実測は 379.7分（2026-09-11 日中枠・並走なし）。9/7 は並走ありで 419.2分・隔離。
        measured_min=400.9,
        parallel_sensitive=True,  # 窓いっぱいに走るので、所要が延びると予算を外れる。本番規模で答えが変わらないかは未測定（#1388）
        # 月次（run_monthly_beta）と同じく WSL2 で回す（ユーザー判断 2026-11-30・#1323・ADR-0080）。Windows では
        # jaxlib が SAC に止められ続けた（2026-11-23〜）。12 月から比較の土台が変わる（12 月が新しい基準）。Windows との
        # 数値の差は合成パネルの `bench:wsl-parity` で測った（ADR-0080 の 2026-12-08 の追記）。
        runner=bc.RUNNER_WSL,
    ),
    "tune:macro_gbdt": Job(
        name="tune:macro_gbdt",
        keep="regular: 毎月の探索の周回（CYCLE_ARGV）と月次の照合が、この引数を読む",
        argv=("{python}", "hyperparameter_search.py", "--model", "macro_gbdt",
              "--strategy", "random", "--n-iter", "150", "--confirm-top", "5", "--confirm-seeds", "5",
              "--objective", "rank_ic", "--persist", "--persist-scores", "--seed", "0"),
        why="M-2 の探索。9/1 の月次では 176.3分で150件を完走したが品質ゲートで persist を"
            "スキップした（#590）。**2026-09-08 の日中枠で 179.4分・151件を完走し persist まで"
            "到達した**——ADR-0047 の同一パネル比較で champion 0.1442 に対し新 0.2268。"
            "`plugin_tuned_params` が50日固着していた穴（#504 の producer 監視が捉えた分）は"
            "これで埋まった。**固定の候補集合（random・150 件・確かめ直す段）の唯一の源はこの argv**"
            "（#1118 で月次から M-2 を外した。探索の周回の `CYCLE_ARGV` もここから作る）。",
        # 2026-11-04 の日中枠の実測（並走なし・#1112）。150/150 件と確かめ直す段（5 候補 × 種 5 個）を回し切った
        # （本体約 305分＝1 件約 2.0分・締切には張り付いていない）。#1118 で 273.8（2026-11-01 の月次・締切に張り付いた値）
        # から差し替えた。2件目が付くか（`JOB_HEADROOM`）はどちらの値でも同じ。
        measured_min=341.5,
        # 探索は CV を回して rank-IC の大小で候補を選ぶ。数値のわずかな揺れが順位を
        # 入れ替えれば、**永続化される重みが変わる**（所要ではなく結論が変わる）。
        parallel_sensitive=True,
    ),
    # ── 昇格ゲートの実測 ──────────────────────────────────────────────
    # **入力は毎回ローカル DB から作り直す（#674）**＝`--allow-full-pull --refresh-cache` を付ける（テストが照合する）。
    # キャッシュは世代の印を持たず、待っている間に退避されると即死し、残っていれば古いまま黙って返る。
    # TTM 行（#424 子2）を学習パネルへ入れるかの昇格ゲート（子3・ADR-0051 決定9）。既定は
    # 通期のみのままで、切り替えるのはこのゲートを通ってから。
    "gate:ttm": Job(
        name="gate_ttm",
        keep="until: 2027-01-15（2026-12-16 に測った・ADR-0051）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-rows",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="学習パネルの行の基準（通期のみ / 通期＋TTM）を共通 (ym,ec) 域で比べる"
            "（#424 子3・ADR-0051 決定9）。対象は M-2 / M-6・4検定・alpha 0.0125。"
            "TTM 行が0件、または断面の特徴量が1行も変わらないときは非0で止まる"
            "（黙って同じものを比べると「差なし」だけが残る）。",
        # 2026-10-17 の実測（土曜に -Now -Force で消化・並走なし・M-2 は 5 個の種）。#955 の後の見積り 21.0 から
        # 差し替えた（9/20 の種1個の実測は CV 5.5分）。`financial_metrics_with_ttm` の取り直しは 84.6MB。
        # 同じ日に 2 回測った（15:27 は修正前の TTM 行で 30.8分・18:06 は夜間の作り直しの後で 31.7分）。後者を採った。
        # 2026-12-16 の日中枠の実測（並走なし・PC 行のほかの処理 3%）で差し替えた。#1455 で TTM 行が断面へ
        # 13,198 行入るようになり、`financial_metrics_with_ttm` の取り直しも 107.9MB へ増えた（#1444）。
        measured_min=47.5,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 空欄のある TTM 行を通期の行へ戻す形（#1530）。2026-12-23 に測り、判定は keep（#1531）。**何も変えずに積み直さない**
    # （再び測る条件は ADR-0051 の 2026-12-23 の追記）。
    "gate:ttm-fallback": Job(
        name="gate_ttm_fallback",
        keep="until: 2027-01-22（2026-12-23 に測った・ADR-0051）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-rows-fallback",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/ttm-fallback.md",
              "--prereg-sha", "1c0c8d090a9f2089ec3a1ec5fbc208572957849ddb432568a9bf1be488e1ec3a"),
        why="M-2 / M-6 の学習パネルで、通期の行だけ（annual＝本番）と、財務特徴量が全部そろった TTM 行だけを足して空欄のある"
            "月は通期の行を使う形（ttm_fallback）を共通域で比べる（#1530・ADR-0051）。判定は事前登録の規則（EWC・4検定・"
            "alpha 0.0125）。TTM 行が届かない・通期側の行が失われたときは非0で止まり、凍結値が合わなければ exit 2。",
        # 2026-12-23 の日中枠の実測（並走なし・PC 行のほかの処理 4%）。`gate:ttm` から借りた見積り 47.5 から差し替えた。
        measured_min=53.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 株式移転の新会社の最初の通期の前年比を前身から埋めるか（#1465）。2026-12-18 から本番は埋める（linked）。
    "gate:fin-succession": Job(
        name="gate_fin_succession",
        keep="until: 2027-01-17（2026-12-18 に測った・#1465）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-succession",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、株式移転の台帳（succession_ledger）の新会社の最初の通期の空欄の前年比を前身の最後の"
            "通期から埋める（本番・linked・#1465）か、空欄のまま捨てる（split）かを共通域で比べる。戻った新会社は raw で読む。"
            "前年比を1つも埋められないときは非0で止まる。4検定・alpha 0.0125。",
        # 見積り。2 条件で今の本番のパネルを組む形が同じ `gate:value-asof` の実測（2026-12-15・52.3 分）を借りた。
        measured_min=52.3,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 12 か月でない決算の扱い（#1478）。採用なら VIEW の SQL を直す PR へ進む。
    "gate:fin-period": Job(
        name="gate_fin_period",
        keep="until: 2027-01-20（2026-12-21 に測った・#1478）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-period",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、12 か月でない決算の成長率を年換算し ROE 系の Zスコアを空欄にする（adjusted）と、"
            "今の VIEW のまま（as_is）を共通域で比べる（#1478）。12 か月でない決算を持つ社は raw と群ごとの内訳で読む。"
            "1行も直せないときは非0で止まる。4検定・alpha 0.0125。",
        # 2026-12-21 の実測（exit=0・PC の重なりなし・#1478）。見積りの 78.9 は `gate:fin-succession` の
        # PC と重なった回（2026-12-18・WARN 付き）から借りていて、重なりの無い実走は約 2/3 だった。
        measured_min=51.2,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 銀行・保険・売上の無い医薬品の構造的な空欄を、遡る 12 か月のほかの社の中央値で埋めるか（#1466）。本番は埋めない（blank）。
    # `gate:fin-succession` と同じ形。
    "gate:fin-structural": Job(
        name="gate_fin_structural",
        keep="until: 2027-01-20（2026-12-21 に測った・#1466）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-structural",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、銀行・保険・売上の無い医薬品の構造的な空欄を遡る 12 か月のほかの社の中央値で埋める（median）と、"
            "今の本番（blank）を共通域で比べる（#1466）。広がった社は raw と群ごとの内訳で読む。"
            "1つも埋められないときは非0で止まる。4検定・alpha 0.0125。",
        # 2026-12-21 の実測（exit=0・PC の重なりなし・#1466）。見積りの 78.9 の出どころは `gate:fin-period` と同じ。
        measured_min=52.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 のマクロ 53 列を、学習の答えから月平均を引くだけで置き換えられるか（#1421）。判定の規則は事前登録
    # （docs/prereg/macro-demean.md）に凍結した。積む条件（同 §5・過去の行の書き戻し〔#1429〕と割安の指標の採否〔#1420〕が
    # 決まった後）はどちらも済み、2026-12-16 に測り終えた。
    "gate:macro-demean": Job(
        name="gate_macro_demean",
        keep="until: 2027-01-15（2026-12-16 に測った・ADR-0050）",
        argv=("{python}", "-m", "scripts.momentum_gate", "--macro-demean",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/macro-demean.md",
              "--prereg-sha", "adccd67f0901b02b86234c8e03881685de00fda72467d85878f783346edbd827"),
        why="M-6 の本番（財務＋マクロ・素の答え＝macro_raw）と、財務だけ（fin_raw＝対照）と、財務だけで学習の答えから月ごとの"
            "全社平均を引いた形（fin_demean＝候補）を共通域で比べる（#1421）。判定は事前登録の規則（EWC・対照が落ちることを"
            "確かめてから、候補の低下が 0.01 以内で有意な悪化が無いかを見る。予測が全社で同じ期は 0 として数える）。凍結値が合わなければ exit 2。",
        # 2026-12-16 の日中枠の実測（並走なし・PC 行のほかの処理 3%）。見積りの 20.0 から差し替えた。判定は keep
        # （ADR-0050 の 2026-12-16 の追記）。
        measured_min=16.1,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-2 / M-6 が小型株を高く置く偏り（#957）を、予測から log 時価総額の効果を月ごとに除いた順位で
    # 測る道具（#970）。**積むのは人**。#957 は 2026-10-18 の結果で M-6 だけ本番（`macro_enet._SIZE_NEUTRAL`）へ
    # 入れた（#995）＝本番は M-2 が raw、M-6 が size_neutral。
    "gate:size-neutral": Job(
        name="gate_size_neutral",
        keep="planned: #1010 が始まる前に、OOF の CSV を作り直す",
        argv=("{python}", "-m", "scripts.momentum_gate", "--size-neutral",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="予測そのまま（raw・分母・M-2 の本番）と、月ごとに予測を log 時価総額へ OLS で回帰した残差"
            "（size_neutral・M-6 の本番）を共通 (ym,ec) 域で比べる（#970・#957・#995）。対象は M-2 / M-6・4検定・"
            "alpha 0.0125。CV は1回。時価総額の無い行は両条件から落とし、規模の十分位ごとの bias を並べて出す。",
        # 2026-10-18 の実測（日曜に -Now -Force で消化・並走なし）。#983 の後の 0 で埋めたパネル（3,338 社・
        # 171,997 行）で、全月の CV は M-2 445.6秒（種 5 個込み）・M-6 204.6秒。見積り 16.3（埋める前の
        # 1,820 社のパネルでの 10/17 の実測）から差し替えた。2026-10-30 の日中枠の実測 22.4 分（並走なし・exit=0・
        # M族の前提として回し直した回・#1001）へ差し替えた。
        measured_min=22.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 事前登録の前向き監視（§6.3・#1061・親 #1011）。凍結値は stage A と同じく追記節の値（テストが照合する）。
    # **積むのは人**: 各回の w_m + 3 の週に入ってから（初回は 2026-11-16 の週。それより前は全回「未到来」）。
    "measure:index-event-monitor": Job(
        name="measure_index_event_monitor",
        keep="planned: #1011 2 回目は 2027-02-15 以降",
        argv=("{python}", "-m", "scripts.measure_index_event", "monitor",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300",
              "--cohort", "topix-2026-10"),
        why="2026 群（TOPIX の移行措置 683 社・8 回の低減）の前向き監視（#1061・#1011）。w_m + 2 の週の終値が"
            "そろった回だけ、圧力窓 CAR の累積 Z_k を O'Brien-Fleming の境界と比べる（未到来の回は検定に入れない）。"
            "初回の実行でマッチ対を .index_lists/derived/ へ凍結し、2 回目以降は読み直す。",
        # 実測（2026-11-17 の初回・マッチ対の凍結を含む・exit 0）。
        measured_min=0.4,
        # 初回はマッチ対を凍結する。読み込みの途中に夜間の書き込みが入ると、同じ入力から違う対が出る。
        parallel_sensitive=True,
    ),
    # 同じ監視の新規採用 35 社（記述だけ・事前登録 R9）。初回に対を凍結するので同じく単独で回す。
    # **積まない**: 2026-11-17 の初回で主の仕様（C1・2026-03-31）のマッチが 0 社＝記述不能（事前登録の追記節
    # 「前向き監視の結果（m = 1）」）。0 社の対が凍結されたので、積み直しても同じ理由で exit 2 になる。
    # measured_min は exit 0 の実測が無いので見積りのまま。
    "measure:index-event-monitor-add": Job(
        name="measure_index_event_monitor_add",
        keep="until: 2026-12-17（2026-11-17 に記述不能と決まり、もう積まない・#1011）",
        argv=("{python}", "-m", "scripts.measure_index_event", "monitor",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300",
              "--cohort", "topix-2026-10-add"),
        why="2026 の TOPIX 新規採用 35 社の記述（#1061・事前登録 R9）。先回りの窓（選定基準日 2026-08-31 から）と"
            "圧力窓の CAR を出す。検定はしない。",
        # 見積り（移行措置の監視と同じ読み込み）。実走ログで差し替える。
        measured_min=10.0,
        parallel_sensitive=True,
    ),
    # M-6 と本番の設定の M-2 を上位10社で公平に比べる（#1155）。12 月の探索の周回の反映後に単独で積む。
    "measure:selection-optimism": Job(
        name="selection_optimism",
        # **外す前に**、measure_buy_lead_m2・simple_baseline_gate・sell_rule_gate が読む凍結値（`SOURCE_JOB`）の置き場所を移す。
        keep="until: 2027-01-06（2026-12-07 に測った・#1155）",
        argv=("{python}", "-m", "scripts.measure_selection_optimism",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/selection-optimism.md",
              "--prereg-sha", "edf170dbde03ad5e2a3bdc501651c2ca4e80cb3a5647f89da2bd151f1f582603"),
        why="本番の探索と同じ 150 候補を 1 つのパネルで回し、各 test 期で 12 か月前までに答えが出そろった期の成績だけで"
            "本番と同じ規則（決勝候補 5 件×5 種・2 段の選び方）で設定を選び直した M-2 と、本番の設定の M-2（楽観込み）を、"
            "M-6 と上位10社超過の対比較で比べる（#1155）。2 本・alpha 0.025。凍結値が合わなければ exit 2、150 件を"
            "回し切れない・本番の設定が出せなければ exit 3。結果は scripts/.cache/selection_optimism.json。",
        # 実測: 2026-12-07 の日中枠で 415.3 分（exit 0・150 件は 1 件平均約 2.3 分・和集合 13 件の種 4 巡は畳まずに完走）。
        # 見積りの 420 分から差し替えた。窓を 1 件で使い切るので 2 件目は付かない。
        measured_min=415.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 合算（M-6 と M-2 の上位 10 社の和集合）と M-2 単独を、時間順に選んだ M-2 の運用再現で比べる（#1380）。
    "measure:buy-lead-m2": Job(
        name="buy_lead_m2",
        keep="until: 2027-01-08（2026-12-09 に測った・#1380）",
        argv=("{python}", "-m", "scripts.measure_buy_lead_m2",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/buy-lead-m2.md",
              "--prereg-sha", "d40eade0486ea4ffa13825385d274f26d321f9211e14f62bb3fe1b02dbd87012"),
        why="12/7 の measure:selection-optimism（#1155）が各 test 期に選んだ M-2 の設定だけを回し直して時間順に選んだ M-2 を"
            "作り、合算（C）と M-2 単独（B）を開始月をずらした 3 経路の OOF 運用再現（売りは S2）で比べる（#1380）。"
            "経路 +0 か月で 12/7 の期別の上位10社超過と照合する。凍結値・12/7 の記録が合わない・照合が通らなければ exit 2、"
            "経路を回せなければ exit 3。結果は scripts/.cache/buy_lead_m2.json。",
        # 実測: 2026-12-09 の日中枠で 119.3 分（exit 2・照合が通らず判定しなかった・M-4 3 経路 各約 12.7 分を含む・
        # #1380・ADR-0082）。見積りの 130 分から差し替えた。
        measured_min=119.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # M-6・M-2 が、割安の 3 指標の順位を足すだけの並べ方（単純な基準線）を上回るかを測る（#1417・ADR-0083）。
    "measure:simple-baseline": Job(
        name="simple_baseline",
        keep="until: 2027-01-12（2026-12-13 に測った・#1417）",
        argv=("{python}", "-m", "scripts.simple_baseline_gate",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/simple-baseline.md",
              "--prereg-sha", "e90e1c174dc6315264bc673ea210f471d97bbf61717ff656453f18e6f8fcf5a4"),
        why="配当利回り・PBR・益利回りの順位の平均だけで並べた単純な基準線と、M-6・時間順に選んだ M-2（12/7 の "
            "measure:selection-optimism が選んだ設定を回し直す）を、同じ社・同じ期の rank-IC（EWC 検定・片側 0.10・"
            "ADR-0084）と上位10社超過で比べる（#1417）。参考に 3 経路の運用再現も出す。本番の買い方は変えない。凍結値・"
            "12/7 の記録が合わない・照合が通らなければ exit 2、経路や設定を回せなければ exit 3。"
            "結果は scripts/.cache/simple_baseline.json。",
        # 実測: 2026-12-13 の夜に 120.0 分（exit 0・判定 none_confirmed・#1417・ADR-0087）。見積りも 120 分だった。
        measured_min=120.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 「今も買い候補の社は売らない」2 案を、今の売りの規則（保有全体の S2 の下位 1/5）と運用再現で比べる（#1419）。
    "measure:sell-rule": Job(
        name="sell_rule",
        keep="until: 2027-01-13（2026-12-14 に測った・#1419）",
        argv=("{python}", "-m", "scripts.sell_rule_gate",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/sell-scale.md",
              "--prereg-sha", "5052cbefdcb80eafb22ea0c1db40208f87b04d9e7fbab53ac965b3467a7c8d09"),
        why="買いの上位 10 社ずつと売りの S2 の物差しの食い違い（買い候補の社に売却の札が付く）を、どちらかのモデルの上位 10・"
            "20 社を売らない案で減らせるか、成績を落とさずに済むかを、時間順に選んだ M-2（12/7 の measure:selection-optimism "
            "が選んだ設定を回し直す）の 3 経路の運用再現で測る（#1419）。画面も仮想運用も変えない。凍結値・12/7 の記録が"
            "合わない・照合が通らなければ exit 2、経路や設定を回せなければ exit 3。結果は scripts/.cache/sell_rule_gate.json。",
        # 実測: 2026-12-14 の未明に 116.9 分（exit 0・判定 U10・#1419）。見積りの 120 分から差し替えた。
        measured_min=116.9,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 本番予測の月次の写しを写した後の答えで採点する（#1157）。13 週の中間点検は 2027-01-25 以降、52 週は毎年 10 月下旬。
    "measure:live-oos": Job(
        name="live_oos",
        keep="planned: #1157 初回は 2027-01-25 以降",
        argv=("{python}", "-m", "scripts.measure_live_oos",
              "--prereg", "docs/prereg/live-oos.md",
              "--prereg-sha", "ef83a01bdb8d72110a82f3d5d20e13c52a8ba909cbf2f8690217728ed1d1ba9c"),
        why="prediction_snapshots の写しを、写した日以前の最後の週次足を起点にした 52 週（13 週）先の答えで採点し、"
            "M-6 と M-2（写した時点の本番の設定）の上位10社超過を対にして比べる（#1157）。判定は写した日が 2027-01-01 以降の"
            "共通の成熟した写しの最初の 36 本だけ（#1360）・alpha 0.05・EWC 検定（成分 2・ADR-0084）。DB へは書かない。凍結値が合わなければ exit 2、写しか"
            "週次株価が空なら exit 3。結果は scripts/.cache/live_oos.json。",
        # 見積り: 写しの読み込み（月約 1.6 万行）と週次株価（キャッシュ経由）＋採点 4 版。学習は無い。
        # **次の実走で差し替える。**
        measured_min=5.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 買いの 2 本（M-6・M-2）を単純な基準線と年 1 回比べる点検（#1430・ADR-0086）。積むのは毎年 12 月（最初は 2028-12）。
    "measure:incumbent-check": Job(
        name="incumbent_check",
        keep="planned: #1383 毎年 12 月・初回は 2028-12",
        argv=("{python}", "-m", "scripts.incumbent_check",
              "--prereg", "docs/prereg/incumbent-check.md",
              "--prereg-sha", "45285db7c30b4929304cda30ec81c22ccfa9fc9ecd93b27a4c68352a5fca4a3f"),
        why="prediction_snapshots の写しを 52 週先の答えで採点し、M-6・M-2 が単純な基準線（写しの源 simple_baseline）を"
            "2 年続けて下回っていないかを点検する（#1430・ADR-0086）。12 月の写しの答えが出そろった年だけを判定し、"
            "点検の記録へ足す行を出す。DB へも文書へも書かない。凍結値が合わなければ exit 2、写しか週次株価が空なら "
            "exit 3。結果は scripts/.cache/incumbent_check.json。",
        # 見積り: measure:live-oos と同じ読み込み（写しの全行と週次株価）で、採点は 1 版だけ。**次の実走で差し替える。**
        measured_min=5.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # OOF 運用再現（#1045・親 #1040・ADR-0069 の参考）。判定には使わない。
    "measure:oof-replay": Job(
        name="oof_portfolio_replay",
        keep="planned: #1589 記録の値を測り直すかを決める",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache"),
        why="画面の上位 K 社を買い、保有の中の下位 k 社を売って入れ替える運用を OOF 予測だけで再現し、年率・"
            "最大下落・入替率・コスト後・全社平均と TOPIX に対する超過を出す（#1045・#1040・#1224）。過去の経路は"
            " 1 本しかないので参考。結果は scripts/.cache/oof_portfolio_replay.json。",
        # 2026-11-16 日中枠の実測（並走なし・exit=0・#1224 の TOPIX に対する超過を足した後）。M-4 は 709.9 秒。
        # 2026-10-28 は 8.2 分・2026-11-06 は 14.1 分（#1123 で M-2 の本番の設定の行を足した後）。
        measured_min=14.8,
        # 読み込みの途中に夜間の書き込みが入ると同じ入力にならず、保有の顔ぶれそのものが変わる。
        parallel_sensitive=True,
    ),
    # 同じ運用再現を開始月を 0・1・2 か月ずらした 3 本の経路で回す（#1167・親 #1156・参考）。
    "measure:oof-replay-paths": Job(
        name="oof_portfolio_replay_paths",
        keep="planned: #1589 記録の値を測り直すかを決める",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--start-shifts", "0,1,2", "--out", "scripts/.cache/oof_portfolio_replay_paths.json"),
        why="OOF 運用再現を、M-4 の基底の最初の学習期間を 0・1・2 か月延ばして test 月の格子をずらした 3 本の経路で回し、"
            "経路の間の年率の超過のばらつき（開始月の運の大きさ）・区間の超過と入替の利得の 95%CI を出す（#1167・#1156）。"
            "同じ歴史の別の切り方で独立な標本ではない＝参考。結果は scripts/.cache/oof_portfolio_replay_paths.json。",
        # 2026-11-11 日中枠の実測（並走なし・exit=0）。M-4 は経路ごとに 706.7・773.2・784.5 秒。見積りは 45 分だった。
        measured_min=45.4,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # 同じ運用再現を売買代金の帯ごとのコスト付きで 1 回回す（#1224・参考）。2026-11-11 の「回さない」（ADR-0069）を
    # ユーザー判断で覆した（2026-11-14）。目的はコスト後の年率より、保有が売買代金の小さい帯へ寄っているかの内訳。
    "measure:oof-replay-bands": Job(
        name="oof_portfolio_replay_bands",
        keep="planned: #1589 記録の値を測り直すかを決める",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--cost-bands-bps", "30,15,8", "--out", "scripts/.cache/oof_portfolio_replay_bands.json"),
        why="OOF 運用再現を、各期の直近 52 週の売買代金の三分位ごとの片道コスト（小さい帯から 30・15・8bp＝想定で実測では"
            "ない）付きで回し、保有の延べ数が各帯に何割入っていたかと、帯ごとの「区間リターン − 全社平均」の平均を出す"
            "（#1224）。超過が売買の薄い社に寄っているかを見る参考で、判定には使わない（ADR-0069 の決定 5）。帯の引数は"
            "既定のキーを変えないので、`measure:oof-replay` の結果と共通のキーが一致する。結果は"
            " scripts/.cache/oof_portfolio_replay_bands.json。",
        # 2026-11-16 日中枠の実測（並走なし・exit=0・`measure:oof-replay` の直後）。M-4 は 699.9 秒。見積りは 16.0 分だった。
        measured_min=14.5,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # 買い方の規則の計測（#1227・事前登録 docs/prereg/portfolio-construction.md・道具は #1223・#1238）。**積むのは #1227**。
    # 凍結値は文書の追記節と同じ（tests が照合する）。合わなければ道具が重い計算の前に exit 2。
    "measure:oof-replay-portfolio": Job(
        name="oof_portfolio_replay_portfolio",
        keep="planned: #1589 ADR-0078 の値の出どころ。測り直すなら要る",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--portfolio", "--start-shifts", "0,1,2", "--sell-source", "s2_quantile_low",
              "--prereg", "docs/prereg/portfolio-construction.md",
              "--prereg-sha", "e21ab3584f12be989c75d9cead9e7919b162deb76dd4da9b1c01b010bdd48000",
              "--out", "scripts/.cache/oof_portfolio_replay_portfolio.json"),
        why="事前登録した 7 つの保有の組み方（M-6 と M-2* の上位 10 社ずつの合算・業種の上限 4／3 社・単独）を、売りの並びを"
            "本番と同じ S2 にした OOF 運用再現で 3 経路回し、事前登録 §4 の判定（業種の上限・M-6 単独を採るか、今のままか）を"
            "機械的に出す（#1227）。参考で、決めるのは保有の組み方だけ（ADR-0069）。結果は"
            " scripts/.cache/oof_portfolio_replay_portfolio.json。",
        # 実測: 2026-11-19 の日中枠 95.5 分（3 経路の M-4 と M-2*・S2 の 19 fold × 3・exit 0）。11/17 の 96.6 分から差し替えた。
        measured_min=95.5,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # **積むのは人**（親 #1333）。控えの CSV は #1331 の取り直しの前に書き出した 1 本だけで作り直せない——無ければ
    # DB を読む前に exit 3（重い計算の前に `--inputs-only` で確かめられる）。
    "measure:stale-macro-impact": Job(
        name="measure_stale_macro_impact",
        keep="until: 2027-01-03（2026-12-04 に測った・#1333）",
        argv=("{python}", "-m", "scripts.measure_stale_macro_impact",
              "--before", "scripts/.cache/macro_fred_before_1331_20261129.csv",
              "--months", "2026-08,2026-09,2026-10,2026-11"),
        why="FRED が 2026-07 末で止まっていた入力（控えの CSV）と今の入力で、各月末の M-6 の上位10社がどれだけ"
            "入れ替わっていたかを測る（#1334・親 #1333・発端 #1331）。M-6 は線形でマクロが全社共通の定数として"
            "入るので順位はほぼ動かない見込み（動くのは過去の値の改定による係数と、最終週の日付が違う社）。"
            "本番の表へは書かない。結果は scripts/.cache/stale_macro_impact_macro_enet_<日付>.json。",
        # 実測: 2026-12-04 の日中枠 73.1 分（4 か月 × 2 条件＋対照 1 回＝ 9 回・exit 0）。見積りの 45 分から差し替えた。
        measured_min=73.1,
        # 他の計測と同じ理由: 読み込みの途中に夜間の書き込みが入ると、2 つの条件が同じ入力にならない
        parallel_sensitive=True,
    ),
    # M-2 の版（#1338・積むのは親 #1333）。本番の設定（探索の 1 位・plugin_tuned_params）で回し、無ければ既定へ
    # 倒れずに exit 3。M-6 と別の仕事にする＝所要を別々に差し替えられ、片方の失敗がもう片方を巻き込まない。
    "measure:stale-macro-impact-m2": Job(
        name="measure_stale_macro_impact_m2",
        keep="until: 2027-01-03（2026-12-04 に測った・#1333）",
        argv=("{python}", "-m", "scripts.measure_stale_macro_impact", "--model", "macro_gbdt",
              "--before", "scripts/.cache/macro_fred_before_1331_20261129.csv",
              "--months", "2026-08,2026-09,2026-10,2026-11"),
        why="`measure:stale-macro-impact` の M-2 版（#1338・親 #1333）。本番で実際に買っているのは M-2 で、木のモデル"
            "なのでマクロと財務の組み合わせで枝が分かれ、古いマクロで順位が動きうる。本番の設定（探索の 1 位）で回し、"
            "無ければ止める。本番の表へは書かない。結果は scripts/.cache/stale_macro_impact_macro_gbdt_<日付>.json。",
        # 実測: 2026-12-04 の日中枠 48.7 分（9 回・本番の設定 tuned_at=2026-11-05・exit 0）。見積りの 60 分から差し替えた。
        measured_min=48.7,
        parallel_sensitive=True,   # `measure:stale-macro-impact` と同じ理由
    ),


    # ── 最新業績の供給（#424 の子タスク1・ADR-0051）────────────────────────
    # #503 で GHA cron を止めて以降、H1 と会社予想は**どこからも収集されていない**
    # （呼び出し元が `collect-interim.yml` / `collect-disclosures.yml` の手動トリガだけ）。
    # 実測 2026-09-07: H1 は period_end MAX 2025-09-30（11.2ヶ月）・会社予想は
    # disc_date MAX 2026-04-17（4.7ヶ月）。**月次本体の空きは 67分しかなく入らない**
    # （GHA 実測 2h31m）ので、日中枠（予算445分）で回す。
    #
    # **2026-09-08 の初実走（ローカル 62.0分）は新規0件だった**——候補 9657件の内訳が
    # 既収集 5736 + Q2以外 3905 + ZIP 失敗 16 で、収穫が1件も無い。当時は「3月期の H1 は
    # 11月提出なので、それより前に積んでも取るものが無い」と読んだが**誤りだった**。真因は
    # #647 で、新様式の半期報告書は DEI の当期種別を `HY` と名乗るのに `Q2` だけを H1 と
    # みなし、3905件を捨てていた。修正後の 2026-09-16 の実走は saved=3967・failed=0 で、
    # H1 の `year=2026` は 298 → 3875行、`max(period_end)` は 2026-07-31 まで進んだ。
    # **積むのは暦（`SCHEDULE`・毎月16日以降）で、手では積まない**（#681）。
    #
    # ZIP 失敗 16件は #630 で決着した。**CSV 形式を持たない書類**（`csvFlag='0'`＝外国会社等の
    # HTML のみ提出）で、EDINET は `type=5` に HTTP 200 + JSON を返すため `BadZipFile` に化けていた。
    # 待っても現れない恒久的失敗なので候補選別の手前で外す（9/16 の実走で `CSV 無しで除外 17件`）。
    "interim": Job(
        name="collect_interim",
        keep="regular: 暦（run_daytime.SCHEDULE）が毎月積む",
        argv=("{python}", "collector.py", "--interim", "--years", "2"),
        why="半期(H1)財務の差分収集（EDINET 半期報告書・旧四半期Q2）。`skip_existing=True` で"
            "収集済み doc_id は再取得しない＝冪等。`--years 2` は 2025-10 以降の欠落を埋める幅で、"
            "GHA の既定 6 年は初回バックフィル用の値。",
        # 2026-09-16 ローカル実測（#647 修正後の初実走・3971件を取得して 3967件を保存）。
        # 9/8 の 62.0分は同じ件数を取得して捨てていた回で、所要はほぼ変わらない。
        measured_min=64.6,
        # 収集は EDINET の応答待ちが所要の大半で、CPU の取り合いは所要を延ばすだけ。
        # 取得した XBRL の中身は裏で何が動いていても同じ＝結論は変わらない。
        parallel_sensitive=False,
    ),
    "disclosures": Job(
        name="collect_disclosures",
        keep="regular: 暦（run_daytime.SCHEDULE）が毎月積む",
        argv=("{python}", "collector.py", "--disclosures"),
        why="会社予想（決算短信サマリー）の差分収集（J-Quants /fins/summary）。"
            "`statement_disclosure` の最終 disc_date から今日までを日付単位で埋める。"
            "ADR-0051 の案C（サプライズ特徴量）を将来採るなら入力になる。",
        # 2026-09-07 の見積り: 最終 disc_date 2026-04-17 から 143暦日 ×
        # `JQUANTS_RATE_SLEEP`(20秒) = 47.7分が**上限**（非営業日は HTTP 400 で即返り
        # sleep も払わないので実際は短い）。60 は余裕込み。**実走で差し替える。**
        # 2026-09-08 実測 14.1分（43日・4052件）。上の見積りは最終 disc_date が
        # 4.7ヶ月前だった初回ぶんで、以後は毎回この程度に収まる。
        measured_min=14.1,
        # 積むのは暦（`SCHEDULE`・毎月16日以降）。買う前の確認（`buy_checks.py`・#1540）が画面に出す。
        # 無料プランは2年より古い日を返さないので、止めた期間はあとから埋められない（#681）。
        parallel_sensitive=False,   # interim と同じ理由（J-Quants の応答待ちが所要の大半）
    ),
    "tune:macro_dlm": Job(
        name="tune:macro_dlm",
        keep="regular: 月次の M-3 の探索と同じ引数。月次で回り切らなかったときに使う（続けるかは #1374）",
        argv=("{python}", "hyperparameter_search.py", "--model", "macro_dlm",
              "--strategy", "grid",
              "--objective", "rank_ic", "--persist", "--persist-scores", "--seed", "0"),
        why="M-3 の探索。実測 1.04〜1.26分/件 × 294件 ＝ 306〜369分。9/1 の月次では"
            "250分の予算で 199/294 まで進んで打ち切られ、当時は完走しないと何も残らなかった"
            "（#638・ADR-0054 で締切の手前から畳んで永続化するようになった）。",
        # 2026-12-10 の日中枠（単独・294/294 完走・打ち切りなし）の END 341.9分。2026-12-01 の月次
        # （`run_monthly.py` の同じ引数のステップ）では 398.4分。
        # 分割の補正（#1357）の前の表で作った 12 月分を回し直すために積んだ（#1361・ユーザー判断 2026-12-08）。
        measured_min=341.9,
        parallel_sensitive=True,   # tune:macro_gbdt と同じ理由（順位が入れ替わると重みが変わる）
    ),

    # 最新の通期より後の分割（#1357）の前後の OOF（#1361）。道具は `scripts/measure_split_bias_oof.py`。
    "oof:split-post-period": Job(
        name="oof_split_post_period",
        keep="until: 2027-01-07（2026-12-08 に測った・#1361）",
        argv=("{python}", "-m", "scripts.measure_split_bias_oof",
              "--axis", "post-period", "--models", "macro_gbdt,macro_enet"),
        why="#1357（最新の通期より後の分割を F に入れた）の前後で、M-6・既定の M-2・本番の設定の M-2 の OOF"
            "（rank-IC・上位10社超過）を同じ期で並べ、前と後のそれぞれで M-6 − M-2 の対比較の判定が入れ替わるかを"
            "見る（#1361・ADR-0069/0070 の判断の材料が補正前の表だった）。「後」は今の係数表のまま、「前」は"
            "post_period=False の台帳で作り直し、終わったら開始時の表へ戻して 1 行ずつ照合する（違えば exit 3）。"
            "対照が動いていなければ exit 2。結果は scripts/.cache/measure_split_post_period_oof.json。",
        # 2026-12-08 の日中枠の END（16.4分・モデル比較は「後」482.1秒・「前」492.4秒）。見積りは 20 分だった。
        measured_min=16.4,
        # 測った値そのものが成果物（並走で揺れると判断ごと誤る・#618）。読み込みの途中に夜間の書き込みが
        # 入ると入力が変わるのも、他の計測と同じ。
        parallel_sensitive=True,
    ),


    # ── macro_beta の Windows と WSL2 の差（#1323・ADR-0080 の 2026-12-02 の追記）──
    # 退役した `bench:rhat-scale`（#664）を 2026-09-21 に **Windows で**回した記録のうち、合格した 250・500 銘柄 × seed 3つの
    # 6 セルを、同じ設定で WSL2 で回す。入力は合成パネル（DB を触らない）なので OS をまたいで同じ配列になる。
    # **出力先は分ける**（`--resume` の照合に OS は入らない＝同じファイルだと「済み」と見なして 1 セルも回らない）。
    # 1000・2000 銘柄は Windows でも不合格で、環境の差を読めない。判定の条件は測る前に ADR-0080 へ固定した。
    "bench:wsl-parity": Job(
        name="bench_wsl_parity",
        keep="until: 2027-01-07（2026-12-08 に測った・#1323）",
        argv=RHAT_GRID_ARGV + ("--n-stock", "250", "500",
                               "--out", ".logs/bench_1323_wsl.jsonl"),
        why="macro_beta を WSL2 で回すと収束が悪くならないかを、Windows の記録（#664）と同じ合成パネルで測る（#1323）。"
            "表は `python -m scripts.bench_macro_beta_report --view scale --inputs <JSONL>` を Windows の "
            "`.logs/bench_664_scale.jsonl` と WSL2 の `.logs/bench_1323_wsl.jsonl` で1枚ずつ出す"
            "（**1回の --inputs に両方を渡さない**＝表は OS を区別せず混ぜる）。",
        # 2026-12-08 の WSL2 の END（71.8分）。1 セル目（250 銘柄・seed 0）は利用者の PC の操作と重なって 606.9 秒
        # （同じ歩数の他の 250 銘柄 2 セルは 391〜404 秒）＝約 3.5 分ぶん長い。Windows の同じ 6 セルは 54.0 分
        # （`.logs/daytime_20260921.log`）。済んだセルは `--resume` が飛ばすので、回し直すなら `--out` を変える。
        measured_min=71.8,
        parallel_sensitive=True,   # 所要も比べる計測。並走は所要を延ばす（#1388）
        runner=bc.RUNNER_WSL,
    ),

    # ── 同じ seed で同じ値が出るか（#1389・親 #1388）──────────────────────────────
    # `bench:wsl-parity` の 1 セル目（250 銘柄・seed 0）は利用者の PC の操作と重なった。PC の操作が MCMC の結果
    # そのものを変えるか（#618 の仮説）を、同じ設定・同じ seed を静かな枠で回し直して確かめる。seed 1 は
    # 操作の後に走ったセルで、対照（操作と重ならなかったのに値が変わるなら、原因は PC の操作ではない）。
    # **出力先は分ける**（照合キーが `bench:wsl-parity` と同じ＝同じファイルだと 1 セルも回らず成功で終わる）。
    "bench:determinism": Job(
        name="bench_determinism",
        keep="until: 2027-01-10（2026-12-11 に測った・#1389）",
        argv=grid_argv({"--seed": ("0", "1")}) + ("--n-stock", "250",
                                                  "--out", ".logs/bench_determinism_wsl.jsonl"),
        why="同じ設定・同じ seed の合成パネルを静かな枠で回し直し、`.logs/bench_1323_wsl.jsonl` の同じ 2 セルと"
            "値が一致するかを見る（#1389・#1388。PC の操作が MCMC の結果を変えるか）。",
        # 見積り。2026-12-08 の 250 銘柄の 2 セル（seed 1・2・操作と重ならなかった回）の 6.8・7.0 分。初回の END で差し替える。
        measured_min=14.0,
        parallel_sensitive=True,   # 並走の有無そのものを確かめる仕事
        runner=bc.RUNNER_WSL,
    ),

    # ── mu_universe の混ざり（#1355・ADR-0002 の #1355 節）──────────────────────────
    # 収束ゲートで閾値に最も近いのは `alpha` ではなく `mu_universe`（12 個）。#609 の 3 案は `alpha` 向けで効かない
    # ので、計算の量を増やす 2 案を `bench:wsl-parity` と同じ 6 セルで測る。**変えるのは 1 つの旗だけ**（どちらが
    # 効いたかを分けるため）。比べる元は `.logs/bench_1323_wsl.jsonl`（回し直さない）。判定の規則は測る前に
    # ADR-0002 の #1355 節へ固定した。本番の `beta` と月次の引数は、規則を通った案が週末の本番規模の試し実行
    # も通るまで変えない。
    "bench:mix-chains4": Job(
        name="bench_mix_chains4",
        keep="until: 2027-01-13（2026-12-14 に測った・#1355）",
        argv=grid_argv({"--chains": ("4",)}) + ("--n-stock", "250", "500",
                                                "--out", ".logs/bench_1355_chains4.jsonl"),
        why="鎖を 2 本から 4 本にすると `mu_universe` の r_hat の p99 が下がるかを、合成パネルの 6 セルで測る（#1355）。"
            "表は `python -m scripts.bench_macro_beta_report --view scale --inputs .logs/bench_1355_chains4.jsonl`。",
        # 2026-12-14 の END（並走なし）。比べる元の 6 セルは 71.8 分。6 コアを鎖 4 本で分けるので、500 銘柄の 1 セルが
        # 約 15 分から約 45 分へ延びた。判定は不合格（発散 76・ADR-0002 の #1355 節）。
        measured_min=170.2,
        parallel_sensitive=True,
        runner=bc.RUNNER_WSL,
    ),
    "bench:mix-draws1600": Job(
        name="bench_mix_draws1600",
        keep="until: 2027-01-13（2026-12-14 に測った・#1355）",
        argv=grid_argv({"--draws": ("1600",)}) + ("--n-stock", "250", "500",
                                                  "--out", ".logs/bench_1355_draws1600.jsonl"),
        why="抽出を 800 回から 1,600 回にすると `mu_universe` の r_hat の p99 が下がるかを、合成パネルの 6 セルで測る"
            "（#1355）。表は `python -m scripts.bench_macro_beta_report --view scale "
            "--inputs .logs/bench_1355_draws1600.jsonl`。",
        # 2026-12-14 の END（日中枠・並走なし）。比べる元の 6 セルは 71.8 分。判定は合格（ADR-0002 の #1355 節）。
        measured_min=117.0,
        parallel_sensitive=True,
        runner=bc.RUNNER_WSL,
    ),


    # ── 誤った値の入った過去の財務行を書類の取り直しで上書きする（#870・#858）──────
    # #852 の parse 修正は既存の行を直さない（NULL 補完の経路は既存値を上書きしない）。対象は
    # doc_id を持つ全行（年度行＋H1 行・数万件）で、1件1〜2秒なら十数〜20時間＝1回の窓に入らない。
    # 締切の手前で畳み、app_settings の進捗から翌日に続きを回す＝**終わるまで日数ぶん積む**。
    # **積むのは人**（試運転の差分を読んでから。全件の 1 回目は 2026-10-10 に終わった・#858）。
    "refetch:financials": Job(
        name="refetch_financials",
        keep="regular: 誤った値の入った財務行を書類から直す修復に使う",
        argv=("{python}", "-m", "scripts.refetch_financials", "--apply"),
        why="誤った値の入った過去の financial_records を、doc_id から書類を取り直して上書きする"
            "（#870・#858）。既定の試運転ではなく --apply で書く。進捗は app_settings に残り、"
            "次の実行は続きから始まる。",
        # 見積り（未実測）。**窓を使い切る仕事なので END の分数で差し替えない**——締切で畳む回の
        # END は「締切がどこに来たか」を測るだけで、仕事の所要を名乗っていない（bench:rhat-scale と
        # 同じ扱い・ADR-0002 の #664 節）。全件に要る日数は、実走ログの「処理 N 行・残り M 行」から
        # 見積り直す。440 は 2件目を付けない値（`JOB_BUDGET_MIN / 2` を超える）でもある。
        measured_min=440.0,
        # 書く値は EDINET の書類だけで決まる＝裏で何が動いていても同じ。所要の大半は応答待ち。
        parallel_sensitive=False,
    ),

    # ── M-7 時系列 Transformer（比較用・#1317・ADR-0079）──────────────────────────
    # **定期の作り直しは月次バッチ**（`run_monthly.M7_STEP`・毎月1日・WSL2・#1342）。ここは人が手で作り直すときに
    # 積む経路で、暦（`SCHEDULE`）には置かない（並走に敏感な仕事は暦に置かない・ADR-0056）。月次の予算は
    # 下の `measured_min` との余裕を `tests/test_run_monthly.py` が照合し、引数の一致は `tests/test_run_daytime.py` が縛る。
    "model:macro_transformer": Job(
        name="model_macro_transformer",
        keep="regular: 月次の M-7 の作り直しと同じ引数。手で作り直すときに使う",
        argv=("{python}", "-m", "scripts.refresh_producer", "--model", "macro_transformer"),
        why="M-7 を既定の設定で回し、分析画面の保存済み μ̂（macro_transformer_scores）を作り直す（#1317）。"
            "比較用で、朝の推奨・売り判定には使わない。保存は nightly_scores.VERIFIERS で確かめる。",
        # 実測: 2026-12-04 の 18.3 分（-Now -Force で日中枠の外から起動・WSL2・並走なし・exit 0）。見積りの 240 分から差し替えた。
        measured_min=18.3,
        # 学習は数値のわずかな揺れで μ̂ の順位が入れ替わりうる（所要ではなく保存する値が変わる）
        parallel_sensitive=True,
        # Windows では jaxlib が SAC に止められ続けた（2026-11-23〜）ので WSL2 で回す（#1316・ADR-0080）。
        # 実データの結果がまだ無い＝Linux へ移しても比べる相手が変わらない。
        runner=bc.RUNNER_WSL,
    ),
    # M-1〜M-7 の成績表（#1581・ADR-0092）。**#1573 の決着の後に、1 回だけ、単独で積む**（docs/prereg/model-scoreboard.md §5）。
    "measure:model-scoreboard": Job(
        name="model_scoreboard",
        keep="planned: #1581 1 回だけ回す",
        argv=("{python}", "-m", "scripts.model_scoreboard",
              "--prereg", "docs/prereg/model-scoreboard.md",
              "--prereg-sha", "344d900c36de92aa10c60258b432ae1d366b40ab7ce8590b70f97a48813e4d59"),
        why="M-1・M-4・M-5（学習の止め方を直した版）・M-7 を、単純な基準線・M-6 と同じ社・同じ期の rank-IC と上位10社超過で"
            "並べ、復帰の審査へ進めてよいモデルがあるかを見る（#1581・ADR-0092）。モデルの状態も買い方も変えない。凍結値が"
            "合わなければ exit 2、モデルの失敗・期や行の欠けは exit 3（判定しない）。結果は scripts/.cache/model_scoreboard.json。",
        # 見積り（未実走）: M-4 が約 12 分・M-7 が約 15 分（2026-11-30 の実測）、M-2 2 本と M-5 2 本は未測定。余裕を見て 90 分。
        measured_min=90.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（数値の揺れが判定そのものを変える）
        runner=bc.RUNNER_WSL,      # M-7 が jax を使う（#1316・ADR-0080）
    ),
    # 事前登録の計測（#1316）。**単独で積む**。凍結値は docs/prereg/m7-transformer.md の追記節と同じ（テストが照合）。
    "measure:m7-transformer": Job(
        name="m7_transformer",
        keep="planned: docs/MODEL_REENTRY.md M-7 の再挑戦の条件（答えの出た期が 4 期増えたとき）で回す",
        argv=("{python}", "-m", "scripts.measure_transformer",
              "--prereg", "docs/prereg/m7-transformer.md",
              "--prereg-sha", "66585b6dbaf653242995e0c79b19fb136d4b8ae981cb49538eca2b3ce831a421"),
        why="M-7 を M-6・M-2（スキーマ既定）と同じパネル・同じ fold で比べ（run_comparison の significance_matrix・"
            "3 組 Bonferroni）、系列なしの M-7 との差で値動きの系列の上乗せを測る（#1316）。凍結値が合わなければ exit 2、"
            "モデルの失敗や期数・行数の食い違いは exit 3（判定しない）。結果は scripts/.cache/m7_transformer.json。",
        # 実測 55.3 分（2026-11-30・WSL2・`END m7_transformer: exit=0 (55.3分)`）。内訳は比較 21.4 分・
        # 系列なし 1.9 分・種 43 の M-7 14.9 分・種 44 の M-7 16.8 分（m7_transformer.json の timings）。
        # 見積りは 330 分だった（M-7 1 回を 35〜100 分と置いていた）。
        measured_min=55.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（数値の揺れが判定そのものを変える）
        runner=bc.RUNNER_WSL,      # model:macro_transformer と同じ理由（#1316・ADR-0080）
    ),
    # WSL の経路そのものの確認（#1316・ADR-0080）。日中枠はセッション0（S4U）で走るので、対話の画面から WSL が
    # 動いても、タスクから動くとは限らない。WSL や venv を作り直した後に、これだけを積んで `-Now` で叩く。
    "check:wsl": Job(
        name="check_wsl",
        keep="regular: WSL や venv を作り直した後の確認に使う",
        argv=("{python}", "-m", "scripts.check_heavy_imports", "--pins", WSL_PINS),
        why="WSL2 の venv で重い依存（jax / numpyro 等）が読めるか・版が固定値どおりかを、日中枠のタスク（セッション0）から確かめる"
            "（#1316）。WSL・venv を作り直した後に単独で積み、`run_daytime.ps1 -Now` で叩く。",
        # 2026-11-27 対話セッションの実測 0.2 分（deps_smoke_wsl と同じ中身）。
        measured_min=0.5,
        # import できるかを見るだけ＝裏で何が動いていても答えは変わらない（-Now を -Force なしで叩ける）。
        parallel_sensitive=False,
        runner=bc.RUNNER_WSL,
    ),
}

# 依存の確認を付けない仕事 → 理由（`exempt:` で始める・空理由は不可・#1371）。**載っていない仕事には付く**
# （Windows は `--profile gbdt`、WSL は inference ＋版の照合）。旗を仕事ごとに立てる形だと、新しい M-2 の仕事で
# 立て忘れたときに黙って確認を失う。逆に、ここへの載せ忘れで起きるのは「xgboost が止められた日に、使わない
# 仕事の日でも確認が失敗する」だけで、計算は変わらない。迷う仕事は載せない（確かめる側に倒す）。
_XGB_FREE = "exempt: M-2 / M-4 / M-6 の候補を回さない（xgboost も sklearn の候補の部品も読まない）"
DEPS_SMOKE_EXEMPT: dict[str, str] = {
    "check:wsl": "exempt: 中身が WSL の依存の確認そのもの（deps_smoke_wsl と同じ）",
    "interim": _XGB_FREE + "。半期の財務の収集（collector.py）",
    "disclosures": _XGB_FREE + "。会社予想の収集（collector.py）",
    "refetch:financials": _XGB_FREE + "。財務の取り直し（EDINET）",
    "tune:macro_dlm": _XGB_FREE + "。M-3（状態空間）の探索",
    "measure:index-event-monitor": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
    "measure:index-event-monitor-add": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
}
