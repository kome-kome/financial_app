"""実物のログから写した行（推測で書き直さない）。

収束ゲートに落ちて隔離された月次バッチ（マクロ・ベータ）の 2 回ぶん。骨格の行と、読み手が使う子の行だけを残し、
間の行（推論の経過）は省いた。行の中身は変えていない。ファイル名は元のログのまま。
"""

# 2027-01-02: 線を超えた変数が 1 つ。ほかの処理との重なりの印も付き、そのせいで落ちたと読まれた（#1632）
QUARANTINED_ONE = ("monthly_beta_20270102.log", """\
[2027-01-01T16:00:20+00:00] 月次バッチ（macro_beta）開始（正本=ローカル・#503）
[2027-01-01T16:00:20+00:00] START deps_smoke: WSL2 の venv で重い依存（pymc / jax / numpyro 等）が import できるか（PyTensor は compile まで・#1352）と、版が固定値どおりかを確かめる（#1316・#1324）。WSL・Ubuntu・venv のどれかが無い、版がずれている・壊れていれば、900分の予算を待たずにここで落ちる。2026-09-01 の月次は Windows で SAC が未評価の jaxlib DLL を弾いて `macro_beta` が exit=1 で落ち、1か月ぶんの `macro_beta_loadings` が固着した
[2027-01-01T16:00:41+00:00] END   deps_smoke: exit=0 (0.4分) | 重い依存はすべて import できた（未評価 DLL の初回ロードはここで消化済み）。版も固定値どおり
[2027-01-01T16:00:41+00:00] START macro_beta: M-1 の入力 macro_beta_loadings（PyMC/NUTS 階層マクロ・ベータ）。本番規模の実測 360分で月次本体の窓に入らないためここへ切り出した（#579）。収束ゲートに落ちた run は status=quarantined で保全され、exit は非0になる（#609）。2026-12 から WSL2 で回す（#1323・ADR-0080）
WARNING:macro_beta_inference:収束ゲートの余裕が薄い: alpha の r_hat p99=1.0701（threshold 1.0500 まで -0.0201）
ERROR:macro_beta_inference:persist を隔離: r_hat の p99 が threshold（<=1.0500）を超えた変数 {'alpha': 1.0701}（n_divergences=0）。run_id=mb_20270101T230322Z を status=quarantined で保存した（producer は読まない）。結果は残っているので精査でき、再実行するなら --force で live として書ける。
[2027-01-01T23:03:47+00:00] END   macro_beta: exit=1 (423.1分) | [egress] summary job=monthly-beta-local total=13.1MB rows=244156 calls=27 top=financial_metrics:6.5MB,macro_data:3.5MB,stock_price_weekly:2.0MB
[2027-01-01T23:03:47+00:00] WARN  macro_beta: ほかの処理が 1 コア分を超えた（3/85 区間・最大 1.77コア・その区間の上位 chrome.exe 0.57・claude.exe 0.44・Memory Compression 0.17）。PC の利用やほかの処理と重なったので、所要や結果が変わったかもしれない
  OK     deps_smoke (exit=0)
  FAILED macro_beta (exit=1)  [PC の利用やほかの処理と重なった]
[2027-01-01T23:03:53+00:00] 月次バッチ（macro_beta）終了
""")

# 2026-09-07: 線を超えた変数が 3 つ
QUARANTINED_THREE = ("monthly_beta_20260907.log", """\
[2026-09-06T18:53:11+00:00] 月次バッチ（macro_beta）開始（正本=ローカル・#503）
[2026-09-06T18:53:12+00:00] START deps_smoke: 重い依存（pymc / jax / numpyro 等）が実際に import できるかを確かめる。2026-09-01 の月次では Smart App Control が 8/21 の jaxlib 更新で入った未評価の `_ifrt_proxy.pyd` を初回ロードでブロックし、`macro_beta` が exit=1 で落ちて 1か月ぶんの `macro_beta_loadings` が固着した。**未評価 DLL の初回ロードをここが引き受ける**
[2026-09-06T18:53:56+00:00] END   deps_smoke: exit=0 (0.7分) | 重い依存はすべて import できた（未評価 DLL の初回ロードはここで消化済み）
[2026-09-06T18:53:56+00:00] START macro_beta: M-1 の入力 macro_beta_loadings（PyMC/NUTS 階層マクロ・ベータ）。本番規模の実測 360分で月次本体の窓に入らないためここへ切り出した（#579）。収束ゲートに落ちた run は status=quarantined で保全され、exit は非0になる（#609）
ERROR:macro_beta_inference:persist を隔離: r_hat の p99 が threshold（<=1.0500）を超えた変数 {'alpha': 1.1843, 'mu_universe': 1.0837, 'beta': 1.079}（n_divergences=344）。run_id=mb_20260907T015257Z を status=quarantined で保存した（producer は読まない）。結果は残っているので精査でき、再実行するなら --force で live として書ける。
[2026-09-07T01:53:11+00:00] END   macro_beta: exit=1 (419.2分) | [egress] summary job=monthly-beta-local total=12.5MB rows=232532 calls=19 top=financial_metrics:6.4MB,macro_data:3.4MB,stock_price_weekly:2.0MB
  OK     deps_smoke (exit=0)
  FAILED macro_beta (exit=1)
[2026-09-07T01:53:14+00:00] 月次バッチ（macro_beta）終了
""")
