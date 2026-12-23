from abc import ABC, abstractmethod
from typing import Any


class DependencyError(Exception):
    """plugin の depends_on の producer が未実行（produced_output=False）のときに送出する。

    呼び出し側（plugins.ensure_dependencies 経由の runner / 専用エンドポイント）が
    HTTP ステータスへマップする（gap-analysis→404・汎用 runner→400）。
    """
    def __init__(self, plugin_name: str, unsatisfied: list[str], message: str):
        self.plugin_name = plugin_name
        self.unsatisfied = unsatisfied   # 未充足の producer plugin 名
        super().__init__(message)


class AnalysisPlugin(ABC):
    name: str
    label: str
    description: str = ""
    depends_on: list[str] = []  # 先に実行が必要なプラグイン名
    heavy: bool = False         # True: 重い計算。Render 軽量モードではブロックしローカル実行を促す
    # UIサイドバーの目的別グルーピング（よく使う順。先頭＝/analysis の既定タブ）。
    # category = サイドバーのグループ見出し（番号を振らない・CONTEXT.md「画面の表記」）。
    # ui_order = 並び順（百の位=カテゴリ帯, 十の位=カテゴリ内順）。
    # カテゴリの表示順は所属エントリの ui_order 昇順で決まる。未設定は末尾。
    category: str = ""
    ui_order: int = 999
    # True: サイドバーへ出さない＝**退役したモデルの置き場**（ADR-0044）。`heavy` とは別軸で、
    # heavy が「Render 軽量モードでブロックする（＝実行環境の制約）」なのに対し、hidden は
    # 「選択肢として勧めない（＝評価の結論）」を表す。レジストリ登録・`get_plugin` /
    # `execute_plugin` / `POST /api/plugins/{name}/run` / `model_comparison` の比較行は**残る**
    # ので、いつでも再評価・復帰できる。削除ではなく hidden にするのは、比較ファミリーの
    # 一員としての役割（ADR-0021「並置して実データで決める」）が退役後も残るため。
    # フィルタは消費側（`routers/analysis.py` の `/api/plugins`）が行う。
    hidden: bool = False
    # 画面から実行したときに**置き換わる保存済みの表**（実行前の確認ダイアログに出す）。
    # heavy は宣言必須で、書かない分析は `()` を明示する（`None` は「宣言し忘れ」と区別するため。
    # `tests/test_plugin_progress.py::TestHeavyDeclaresWrites` が照合する）。heavy を画面から
    # 回すと夜間・月次バッチが書いた結果を黙って上書きするので、押す前に何が変わるかを見せる。
    writes: tuple[str, ...] | None = None
    # `writes` の表が変わると**利用者から見て何が変わるか**（画面の「結果を保存する」の横と確認
    # ダイアログに出す・ADR-0072）。表名だけでは影響先が読めない。`writes` を持つなら必須
    # （`tests/test_screen_run_persist.py` が照合する）。次にどのバッチが書き直すかも書く。
    # 買い候補や売り候補の並びを担うモデルは、その一覧の名前を書く（役割と言葉の一致も同テストが見る・#1541）。
    writes_impact: str = ""

    @abstractmethod
    def params_schema(self) -> dict:
        """UIフォーム定義を返す。各フィールドの type: select/multiselect/slider/number"""
        ...

    @abstractmethod
    def execute(self, params: dict, db: Any) -> dict:
        """分析を実行して結果を返す。

        **同期（def）で実装すること**。イベントループ上では plugins.execute_plugin が
        asyncio.to_thread でワーカースレッドへオフロードするため、CPU-bound な実装でも
        ループを塞がない（heartbeat watchdog の誤停止防止・Issue #357）。`async def` で
        実装すると to_thread が未 await のコルーチンを返して壊れるため禁止
        （ABC の abstractmethod は sync/async を強制できない＝規約で守る）。
        """
        ...

    def produced_output(self, db: Any) -> bool:
        """この plugin が出力を DB へ永続化し終えているか（depends_on の充足判定に使う）。

        他 plugin から depends_on で指される producer が override する。デフォルトは
        True（前提条件を持たない＝常に充足扱い）。例: sector_ols は regression_results に
        書き込み済みかを返し、gap_analysis（depends_on=["sector_ols"]）の前提として使われる。
        """
        return True

    def to_meta(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "depends_on": self.depends_on,
            "heavy": self.heavy,
            "category": self.category,
            "ui_order": self.ui_order,
            "hidden": self.hidden,
            "writes": None if self.writes is None else list(self.writes),
            "writes_impact": self.writes_impact,
            "params_schema": self.params_schema(),
        }
