"""画面の JavaScript の関数を切り出して Node.js で動かす（テストの共通部品・#1542・#1544）。

並べ替えの答えや画面に出る文を、Python で書き直して確かめても意味がない——画面だけが変わったときに気づけない。
本物の関数をそのまま動かす。Node.js は CI の機械にあり、手元に無ければ飛ばす。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS_DIR = Path(__file__).resolve().parent.parent / "static" / "js"


def source(file: str, *names: str) -> str:
    """`static/js/<file>` から、関数か定数を名前で切り出してつなぐ。"""
    js = (JS_DIR / file).read_text(encoding="utf-8")
    parts = []
    for name in names:
        m = (re.search(rf"^(?:async )?function {name}\(.*?^\}}", js, flags=re.S | re.M)
             or re.search(rf"^const {name} = .*?;", js, flags=re.S | re.M))
        assert m, f"{file} に {name} が無い"
        parts.append(m.group(0))
    return "\n".join(parts)


def run(script: str):
    """JavaScript を動かし、`console.log` した JSON を返す。"""
    node = shutil.which("node")
    if node is None:
        # 飛ばしたまま緑にすると、画面の答えを誰も確かめていないことに気づけない
        assert not os.environ.get("CI"), "CI の機械に node が無い（画面の関数の答えを確かめられない）"
        pytest.skip("この PC に node が無い（CI で動かす）")
    done = subprocess.run([node, "-"], input=script, capture_output=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)
