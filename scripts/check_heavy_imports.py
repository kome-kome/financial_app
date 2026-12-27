"""重い依存が実際に import できるかを最初に確かめる（月次バッチの先頭ステップ）。

## なぜ要るか

2026-09-01、月次バッチの初実走で `macro_beta` が **1.4分・exit=1** で落ちた:

    ImportError: DLL load failed while importing _ifrt_proxy:
    アプリケーション制御ポリシーによってこのファイルがブロックされました。

原因は **Smart App Control**（`VerifiedAndReputablePolicyState=1`＝Enforced）が、8/21 の
jaxlib 更新で入った未評価の `_ifrt_proxy.pyd` を**初回ロードでブロック**したこと。CodeIntegrity
ログ（3118 / 3077 / 3033）はその1回だけを記録しており、以後は同じ DLL の import が通る——
未評価バイナリを1度弾いてから評価を取得する、という一過性の挙動である。

問題は**それが月1回しか走らない本番実行に当たった**こと。月次は次が1か月後なので、初回
ロードの1回きりの失敗が `macro_beta_loadings` の1か月ぶんの固着になる。

## 何を保証するか

「バッチが本気で走り出す前に、重い依存を全部 import しておく」。これで:

- 未評価 DLL の初回ロードは**この軽いステップが引き受ける**（本番ステップの手前で消化する）
- それでも落ちるなら **1分以内に失敗として現れて起票される**。180分の予算を待たない
- 環境の実体（各パッケージの版）がログの先頭に残る

**Smart App Control は切らない**。OFF の間はこの PC の全部のソフトで評判の判定が外れ、マルウェア防御が
一段下がる。1回きりのブロックに対して代償が大きすぎる（以前は「OFF にすると再インストール無しには ON に
戻せない」を理由にしていたが、Microsoft の FAQ では 2026-04 以降は戻せる・docs/GOTCHAS.md の 2026-12-05 の追記・#1371）。

pip でパッケージを更新した後は、**対話セッションで一度 import して評価を通しておく**こと
（`docs/GOTCHAS.md`）。バッチはセッション0（S4U）で走り、そこで初めて触るのが一番まずい。

## 既に読めていたファイルも遮断されうる（#782）

2026-10-02 01:00 は、10/1 まで読めていた `_mosaic_gpu_ext.pyd`（中身不変）が遮断され、対話で
import しても通らなかった（同日 03:15 までに自然に解けた）。SAC の判定は時間とともにどちらへも
動くので、上の「一度 import して評価を通す」は初回ロードにしか効かない。遮断されたのが CPU の
NUTS で使わない jaxlib 拡張（GPU/TPU 専用・#789 の `cpu/_sparse`）なら `jax_import_guard` が
代替し、ここでは `[warn ]` 行として残す（失敗にしない）。それ以外の遮断は従来どおり失敗にする。

## バッチが使う依存だけを確かめる（#789）

2026-10-03 01:00 の月次 M-1 は、SAC が `jaxlib/cpu/_sparse.pyd` を遮断して exit=1 になった。
だが M-1（`macro_risk_return`）も月次本体（当時は factor_premia / macro_dlm / macro_gbdt。M-2 は #1118 で
日中枠へ移った）も jax・numpyro・pymc を一切 import しない——使わない部品の遮断で失敗扱いになった誤報である。
そこで `--profile` で確かめる範囲を選ぶ:

- `base`: 基盤（numpy / scipy / pandas / sklearn / statsmodels）と、M-1・月次本体が読む子モジュール
  （下の「子モジュールまで読む」）。M-1 と月次本体
- `gbdt`: base ＋ M-2 / M-4 / M-6 の候補が読む部品（xgboost と sklearn の子モジュール 3 つ・下の #1371）。
  日中枠の Windows の仕事（`run_daytime` の `deps_smoke`）
- `inference`（既定）: base ＋ pymc / pytensor / arviz / jax / numpyro ＋ `jax.devices()` ＋
  PyTensor の小さな関数の compile（下の #1352）。`macro_beta_inference` を回すバッチ（月次 beta・日中枠の beta / bench）

既定を厳しい側に置くのは、指定を忘れたバッチが確認を失わないため。`_sparse` 自体は
`jax_import_guard` がスタブで代替する（`[warn ]` 行で残す）。

## 子モジュールまで読む（#1350）

scipy・sklearn・statsmodels の最上位は拡張部品（`.pyd`）をほとんど読まない（statsmodels の最上位は
1 つも読まない）。最上位だけを読むと、本番ステップが初めて読む子モジュールの部品は deps_smoke を
素通りし、「初回ロードをここで引き受ける」役目が果たせない。そこで **M-1・月次本体が読む子モジュール**
も base に載せる。本番コードが import する子モジュールは、`BASE_IMPORTS` か `NOT_IN_BASE`（`exempt:`
理由付き）のどちらかに必ず載る（`tests/test_check_heavy_imports.py` が CI で照合する）。M-1・月次が
通らない子モジュールを base に入れないのは #789 と同じ理由——使わない部品の遮断で失敗扱いにしない。

なお、読めていた部品の判定が反転する型（#782・#1348）はこれでは防げない（確認の後でも反転する）。

## 日中枠の M-2 の仕事は `gbdt` で確かめる（#1371）

2026-12-05 07:5x に SAC が numba の `_dynfunc` を止め、M-2 の予測が出せなくなった（M-2 が説明値のために読む
shap が numba を読んでいた）。そのとき、この確認は jax 以外を全部 ok と出していた——**M-2 が読む部品を
一つも見ていなかった**。shap・numba は #1372 で本番の経路から外したので、いま M-2（と M-2 を部品に使う M-4）が読む
native 部品は xgboost（`xgboost/lib/xgboost.dll`・未署名）。日中枠の候補（`plugins/model_candidates.py`）は
`NOT_IN_BASE` の sklearn の子モジュールも読む。これを `gbdt` で確かめる。

- M-2 を回すのは日中枠だけ（探索の周回・`tune:macro_gbdt`・M-2 / M-4 を使う計測）。月次（M-1・月次本体）は
  xgboost を読まないので base には足さない（#789 の誤報の型）
- `plugins/macro_gbdt.py`・`plugins/macro_ensemble.py`・`plugins/model_candidates.py` が直接 import する外部の
  部品は、`GBDT_IMPORTS` か `NOT_IN_GBDT`（`exempt:` 理由付き）のどちらかに必ず載る
  （`tests/test_check_heavy_imports.py` が CI で照合する）

## PyTensor は compile まで踏み込む（#1352）

2026-12-02 01:00 の月次 macro_beta（WSL2 で初めての本番）は、この確認が exit 0 の直後に 1.1 分で落ちた。
pymc が初期点を compile したとき、PyTensor が C 拡張（lazylinker）をビルドし、WSL の Python に共有の
libpython が無いためにリンクで失敗した。**C のコンパイルは import では起きない**（関数を compile して
初めて起きる）ので、`inference` は `jax.devices()` と同じく `pytensor.function` まで踏み込む。行には
`cxx` の値を出す（`''` なら C 無し＝Windows と同じ条件）。WSL のステップへは `batch_common.wsl_env` が
`PYTENSOR_FLAGS=cxx=` を渡す。

## 未導入と import 失敗を区別する

未導入（`ModuleNotFoundError`）は **skip** として報告するだけで失敗にしない——`jax` 系は
`requirements-inference.txt` 側で、本番 Render ランタイムには載らない。一方**導入済みなのに
import できない**のは環境の異常なので失敗にする。この2つを同一視すると、SAC のブロックが
「入っていないだけ」に見えて黙って通る。

## 版の照合（`--pins`・#1324）

WSL2 の venv（ADR-0080）は Windows の venv とは別に入れてある。`requirements*.txt` の版を上げても、WSL 側は
古い版のまま import に成功し、M-7 の計測が古い版で走る——**import できるかを見るだけでは、ずれが失敗として
現れない**。`--pins requirements-inference.txt` は、入っている版（`importlib.metadata`）を `==` の固定値と
突き合わせ、ずれ・未導入があれば失敗にする。日中枠の `deps_smoke_wsl` と `check:wsl` が使う（Windows の
`deps_smoke` と月次には付けない＝Windows の venv の運用は変えない）。

- `-r` の入れ子をたどる（書いたファイルからの相対パス）。`==` 以外の行と推移的な依存は見ない
- 名前は PEP 503 で正規化して比べる（`PyYAML` と `pyyaml`、`typing_extensions` と `typing-extensions`）
- 版は文字列の完全一致（固定値はすべて `==`。`1.0` と `1.0.0` を同じとみなす正規化はしない）
- 固定値が 1 件も取れなければ失敗にする（ファイルを取り違えたまま「ずれ 0 件」で通さない）

実行（必ず -m 形式）:
    python -m scripts.check_heavy_imports                  # inference（全部）
    python -m scripts.check_heavy_imports --profile base   # 基盤（と M-1・月次が読む子モジュール）だけ
    python -m scripts.check_heavy_imports --profile gbdt   # 基盤 ＋ M-2 / M-4 / M-6 の候補の部品（日中枠の Windows）
    python -m scripts.check_heavy_imports --pins requirements-inference.txt   # 版の照合も
"""
from __future__ import annotations

import argparse
import importlib
import re
import sys
from importlib import metadata
from pathlib import Path
from typing import Callable, Optional, Sequence

import jax_import_guard

# (import 名, 何のために要るか)。**pip のパッケージ名ではなく import 名**を書く。
# 本番も使う native 拡張。どのバッチも使う。
# 子モジュールは親の直後に置く（#1350）。M-1・月次本体が読むものだけ——それ以外は下の `NOT_IN_BASE`。
BASE_IMPORTS: tuple[tuple[str, str], ...] = (
    ("numpy", "全モデルの土台"),
    ("scipy", "統計・最適化"),
    ("scipy.stats", "プラグインの自動検出で必ず読まれる（macro_dlm・utils の最上位）"),
    ("scipy.optimize", "プラグインの自動検出で必ず読まれる（macro_ensemble の最上位・nnls）"),
    ("pandas", "パネル整形"),
    ("sklearn", "M-2 / 前処理"),
    ("sklearn.linear_model", "M-1 の BIC 選択（LassoLarsIC）・ridge 回帰（RidgeCV）"),
    ("statsmodels", "OLS / Fama-MacBeth"),
    ("statsmodels.regression.linear_model", "factor_premia の OLS・Newey-West（#1348）"),
    ("statsmodels.stats.stattools",
     "Durbin-Watson / Jarque-Bera（statsmodels の拡張部品は持たず scipy だけを読む＝誤報を増やさない）"),
    # 2026-12-27 に止められたとき、この確認は全部 ok と出していた（#1602・一覧に無かった）
    ("psycopg2", "正本の DB への接続（全バッチが使う）"),
)

# 本番コードが import するが base では読まない子モジュール → 理由（`exempt:` で始める・空理由は不可）。
# M-1・月次本体が通らない部品を base で読むと、その遮断で deps_smoke が失敗扱いになる（#789 の誤報）。
NOT_IN_BASE: dict[str, str] = {
    "sklearn.ensemble": "exempt: ExtraTrees は日中枠の M-2 / M-6 の候補（plugins/model_candidates.py）だけ＝gbdt で読む",
    "sklearn.decomposition": "exempt: PCA は日中枠の M-2 / M-6 の候補（plugins/model_candidates.py）だけ＝gbdt で読む",
    "sklearn.model_selection":
        "exempt: TimeSeriesSplit は日中枠の M-2 / M-6 の候補（plugins/model_candidates.py）だけ＝gbdt で読む",
    "sklearn.exceptions": "exempt: 警告クラスの定義だけで拡張部品を持たない（使うのも M-2 / M-6 の候補だけ）",
    "statsmodels.tsa.arima.model":
        "exempt: 時系列の拡張部品を読む。使うのは画面の API の gap_analysis だけで、遮断されても半減期なしに倒れる（#1348）",
}

# 日中枠で M-2 / M-4 / M-6 の候補を回す仕事だけが読む部品（#1371）。月次（M-1・月次本体）は読まないので base に
# 入れない（#789）。子モジュールは `NOT_IN_BASE` のうち拡張部品を持つもの。
GBDT_IMPORTS: tuple[tuple[str, str], ...] = (
    ("sklearn.model_selection", "M-2 / M-6 の候補の TimeSeriesSplit（plugins/model_candidates.py）"),
    ("sklearn.ensemble", "M-2 / M-6 の候補の ExtraTrees"),
    ("sklearn.decomposition", "M-2 / M-6 の候補の PCA"),
    ("xgboost", "M-2 の学習器（M-4 も M-2 を部品に使う）。**未署名の xgboost.dll を SAC が止めうる**（#1371）"),
)

# M-2 / M-4 / 候補のファイルが直接 import するが gbdt では読まない外部の部品 → 理由（`exempt:` で始める）。
NOT_IN_GBDT: dict[str, str] = {
    "sklearn.exceptions": "exempt: 警告クラスの定義だけで拡張部品を持たない",
    "lightgbm": "exempt: requirements-optional の比較候補。日中枠の仕事は回さない（scripts/candidate_bakeoff.py を手で回すときだけ）",
    "catboost": "exempt: requirements-optional の比較候補。日中枠の仕事は回さない（scripts/candidate_bakeoff.py を手で回すときだけ）",
}

# `macro_beta_inference` だけが使う推論系。M-1（macro_risk_return）はこれが作った
# `macro_beta_loadings` を DB から読むだけで、ここは import しない（#789）。
INFERENCE_IMPORTS: tuple[tuple[str, str], ...] = (
    ("pymc", "M-1 macro_beta の階層ベイズ（pytensor / arviz もここで解決される）"),
    ("pytensor", "pymc の計算グラフ"),
    ("arviz", "事後診断（r_hat / ESS）"),
    ("jax", "numpyro NUTS の実行基盤。**SAC がブロックしたのはここが読む jaxlib の DLL**"),
    ("numpyro", "NUTS サンプラ本体"),
)

# プロファイル → 確かめる import。`inference` は `jax.devices()` まで踏み込む。
PROFILES: dict[str, tuple[tuple[str, str], ...]] = {
    "base": BASE_IMPORTS,
    "gbdt": BASE_IMPORTS + GBDT_IMPORTS,
    "inference": BASE_IMPORTS + INFERENCE_IMPORTS,
}
DEFAULT_PROFILE = "inference"

# requirements の 1 行から「名前 == 版」を取る。extras（`name[x]`）と環境マーカー（`; ...`）は外す。
_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([^\s;]+)")
# `-r other.txt` / `--requirement=other.txt`（入れ子）。
_INCLUDE_RE = re.compile(r"^(?:-r|--requirement)(?:\s+|\s*=\s*)(\S+)$")
# pip と同じく、行頭か空白の後の `#` から行末までをコメントとみなす。
_COMMENT_RE = re.compile(r"(^|\s)#.*$")


def probe(name: str) -> tuple[str, str]:
    """(状態, 詳細) を返す。状態は "ok" / "skip" / "error"。

    `ModuleNotFoundError` は `ImportError` の**サブクラス**なので先に捕まえる。順序を逆にすると
    「未導入」と「DLL がブロックされた」が同じ枝に落ち、後者が skip に化ける。
    """
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError:
        return "skip", "未導入"
    except BaseException as exc:      # noqa: BLE001 — DLL ブロックは ImportError 以外でも来うる
        return "error", f"{type(exc).__name__}: {str(exc)[:200]}"
    # 子モジュール（`scipy.stats` 等）は `__version__` を持たないので親パッケージの版を出す（#1350）。
    top = sys.modules.get(name.partition(".")[0], module)
    return "ok", str(getattr(top, "__version__", "版不明"))


def warm_jax() -> tuple[str, str] | None:
    """jax のデバイス初期化まで踏み込む（**import だけでは読まれない DLL がある**）。

    `jax.devices()` は XLA バックエンドを実際に立ち上げるので、未評価バイナリのロードを
    より深いところまで先に済ませられる。jax が未導入なら何もしない。
    """
    try:
        import jax
    except ModuleNotFoundError:
        return None
    except BaseException as exc:      # noqa: BLE001
        return "error", f"{type(exc).__name__}: {str(exc)[:200]}"
    try:
        return "ok", f"devices={[str(d) for d in jax.devices()]}"
    except BaseException as exc:      # noqa: BLE001
        return "error", f"{type(exc).__name__}: {str(exc)[:200]}"


def warm_pytensor() -> tuple[str, str] | None:
    """PyTensor の関数を1つ compile して実行する（**import だけでは C のコンパイルが起きない**・#1352）。

    pymc は初期点を `FAST_COMPILE` で compile し、その中で VM が C の lazylinker を読む。`cxx` が g++ を
    指していれば、そこで初めて C 拡張をビルドしてリンクする——2026-12-02 の月次はこの段（`ld` の失敗）で
    落ちたが、import だけを見る deps_smoke は exit 0 だった。同じ mode で小さな関数を compile すれば、
    落ちるならここで落ち、通るならビルドはここで消化される。pytensor が未導入なら何もしない。
    """
    try:
        import pytensor
        import pytensor.tensor as pt
    except ModuleNotFoundError:
        return None
    except BaseException as exc:      # noqa: BLE001
        return "error", f"{type(exc).__name__}: {str(exc)[:200]}"
    where = f"cxx={pytensor.config.cxx!r}"
    try:
        x = pt.dvector("x")
        fn = pytensor.function([x], (2.0 * x).sum(), mode="FAST_COMPILE")
        got = float(fn([1.0, 2.0]))
    except BaseException as exc:      # noqa: BLE001 — CompileError は ImportError ではない
        # CompileError の本文は g++ の長い1行の後に ld の行が続く。原因は末尾の数行なので、それを1行に畳む。
        lines = [ln.strip() for ln in str(exc).splitlines() if ln.strip()]
        return "error", f"{where} {type(exc).__name__}: {' | '.join(lines[-3:])[-400:]}"
    if got != 6.0:
        return "error", f"{where} 2*(1+2) が {got} になった"
    return "ok", where


def normalize_name(name: str) -> str:
    """PEP 503 の正規化（`-`・`_`・`.` の連なりを `-` に、小文字に）。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pins(path, _seen: Optional[set] = None) -> dict[str, tuple[str, str]]:
    """requirements の `==` の固定値を `{正規化した名前: (書かれた名前, 版)}` で返す（#1324）。

    `-r` は書いたファイルからの相対パスで解いてたどる（同じファイルを2回読まない＝循環しても止まる）。
    後に書いた行が勝つ（`requirements-inference.txt` が `-r requirements.txt` の後で版を上書きしても、その版で比べる）。
    `==` 以外の行（範囲指定・`-e`・`--index-url` 等）は照合の対象にしない。
    """
    p = Path(path).resolve()
    seen = set() if _seen is None else _seen
    if p in seen:
        return {}
    seen.add(p)
    pins: dict[str, tuple[str, str]] = {}
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = _COMMENT_RE.sub("", raw).strip()
        if not line:
            continue
        inc = _INCLUDE_RE.match(line)
        if inc:
            pins.update(parse_pins(p.parent / inc.group(1), seen))
            continue
        m = _PIN_RE.match(line)
        if m:
            pins[normalize_name(m.group(1))] = (m.group(1), m.group(2))
    return pins


def installed_version(name: str) -> Optional[str]:
    """入っている版。未導入なら None（`importlib.metadata` は名前の `-`/`_` の違いを吸収する）。"""
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def check_pins(pins: dict[str, tuple[str, str]],
               version_of: Optional[Callable[[str], Optional[str]]] = None) -> list[str]:
    """固定値と入っている版が食い違うものを `名前: 固定値 X / 実際 Y` の形で返す（空なら一致）。"""
    version_of = version_of or installed_version
    problems: list[str] = []
    for _, (name, want) in sorted(pins.items()):
        got = version_of(name)
        if got is None:
            problems.append(f"{name}: 固定値 {want} / 未導入")
        elif got != want:
            problems.append(f"{name}: 固定値 {want} / 実際 {got}")
    return problems


def pin_failures(path) -> list[str]:
    """`--pins` の結果を出し、失敗の行を返す。固定値が取れない・ファイルが無いのも失敗にする。"""
    try:
        pins = parse_pins(path)
    except OSError as exc:
        print(f"[error] {'pins':12s} {path}: 読めない（{type(exc).__name__}: {exc}）")
        return [f"pins: {path} を読めない"]
    if not pins:
        print(f"[error] {'pins':12s} {path}: `==` の固定値が 1 件も無い（ファイルの取り違え？）")
        return [f"pins: {path} に固定値が無い"]
    problems = check_pins(pins)
    state = "error" if problems else "ok"
    print(f"[{state:5s}] {'pins':12s} {path}: {len(pins)} 件を照合・ずれ {len(problems)} 件")
    for line in problems:
        print(f"[error]   {line}")
    return [f"pins: {line}" for line in problems]


def main(argv: Optional[Sequence[str]] = None) -> int:
    """`argv=None` は引数なし扱い（pytest から呼んだとき pytest の sys.argv を読まない）。"""
    parser = argparse.ArgumentParser(description="重い依存が import できるかを確かめる")
    parser.add_argument("--profile", choices=sorted(PROFILES), default=DEFAULT_PROFILE,
                        help="base＝基盤だけ（M-1・月次本体）／gbdt＝基盤と M-2 / M-4 / M-6 の候補の部品"
                             "（日中枠の Windows）／inference＝推論系と jax.devices() まで"
                             f"（既定 {DEFAULT_PROFILE}）")
    parser.add_argument("--pins", metavar="REQUIREMENTS",
                        help="入っている版を requirements の `==` の固定値と照合する（`-r` の入れ子もたどる）。"
                             "ずれ・未導入があれば失敗。WSL の venv の確認（deps_smoke_wsl / check:wsl）が使う（#1324）")
    args = parser.parse_args([] if argv is None else list(argv))

    # 本番の推論（`macro_beta_inference`）と同じ条件で確かめる。ガード無しで測ると、本番では
    # 通る遮断をここだけが失敗として報告する。
    jax_import_guard.install()
    print(f"[profile] {args.profile}")
    failures: list[str] = []
    width = max(12, *(len(name) for name, _ in PROFILES[args.profile]))   # 子モジュール名に合わせて揃える
    for name, why in PROFILES[args.profile]:
        state, detail = probe(name)
        print(f"[{state:5s}] {name:{width}s} {detail}  <- {why}")
        if state == "error":
            failures.append(f"{name}: {detail}")

    warms = (("jax.devices", warm_jax), ("pytensor.function", warm_pytensor)) \
        if args.profile == "inference" else ()
    for label, warm in warms:
        warmed = warm()
        if warmed is None:
            continue
        state, detail = warmed
        print(f"[{state:5s}] {label:{width}s} {detail}")
        if state == "error":
            failures.append(f"{label}: {detail}")
    # PyTensor の compile の失敗は SAC とは別の型（#1352）。案内を取り違えないよう分けて数える。
    pytensor_failed = any(line.startswith("pytensor.function:") for line in failures)
    import_failed = any(not line.startswith("pytensor.function:") for line in failures)

    # 代替は失敗に数えないが、黙らせもしない。**判定の反転は CodeIntegrity ログ（約4時間で
    # 上書き）に残らず、このログが唯一の時系列になる**（#782）。
    for name in jax_import_guard.substituted():
        print(f"[warn ] {name}  Smart App Control が遮断 → 代替"
              "（CPU の NUTS では使わない部品・#782・#789）")

    pin_problems = pin_failures(args.pins) if args.pins else []

    if failures:
        print("")
        print("重い依存を import できない。**この先のステップは同じ理由で落ちる**:")
        for line in failures:
            print(f"  - {line}")
    if import_failed:
        print("")
        print("Windows で 'アプリケーション制御ポリシーによってこのファイルがブロックされました' "
              "と出ている場合は Smart App Control が DLL を弾いている。"
              "未評価の DLL なら対話セッションで一度 import して評価を通す。"
              "既に読めていた DLL の判定が反転した場合は対話でも通らず、時間を置くと戻る"
              "ことがある（#782・docs/GOTCHAS.md）。"
              "Smart App Control は OFF にしない（OFF の間は全部のソフトで評判の判定が外れる。"
              "2026-04 以降は ON へ戻せるが、1回の遮断に払う代償ではない・ADR-0080）。")
    if pytensor_failed:
        # SAC の話とは別の型（#1352）。`cxx` が g++ を指していて C 拡張のビルド・リンクで落ちている。
        print("")
        print("PyTensor の compile で落ちた。WSL で `cxx='/usr/bin/g++'` なら、共有の libpython が無い"
              "（静的な libpython3.13.a）ために C 拡張のリンクが落ちている。バッチは `batch_common.wsl_env` が "
              "`PYTENSOR_FLAGS=cxx=` を渡す——手で回すなら同じ値を前に付ける（docs/GOTCHAS.md「ローカルバッチの"
              "実行環境」・#1352）。")
    if pin_problems:
        # import は通っても版が違えば、計測は固定値と別の版で走る（#1324）。SAC の話とは分けて出す。
        print("")
        print("版が固定値とずれている（または未導入）:")
        for line in pin_problems:
            print(f"  - {line}")
        print("WSL の venv なら、リポジトリ直下で "
              f"`~/finapp-venv/bin/python -m pip install -r {args.pins}` で入れ直す"
              "（docs/GOTCHAS.md「ローカルバッチの実行環境」・#1324）。")
    if failures or pin_problems:
        return 1

    print("")
    print("重い依存はすべて import できた（未評価 DLL の初回ロードはここで消化済み）"
          + ("。版も固定値どおり" if args.pins else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
