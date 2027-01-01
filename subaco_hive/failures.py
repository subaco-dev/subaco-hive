"""コマンド出力から「どのファイルの何行目で何が起きたか」を取り出す（純粋関数のみ・IO なし）。

対応する形式:
  - `path:line[:col]: 内容`          … pytest / ruff(concise) / mypy / gcc / go vet など
  - `path(line,col): 内容`           … tsc
  - `File "path", line N`            … Python のトレースバック
  - `--> path:line:col`              … rustc / ruff(full)。内容は直前の見出し行から取る
  - `panicked at path:line:col:`     … Rust の panic。内容は次の行から取る
  - `rspec ./path:line # 内容`       … RSpec の失敗一覧。期待値との差や例外は上の詳細から補う
  - `FAILED path::test - 内容`       … pytest の要約（行番号なし）

ここで返すパスは出力に書かれていたままの文字列で、実在の確認は呼出側が行う。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_PY_FRAME_RE = re.compile(r'^\s*File "(?P<path>[^"]+)", line (?P<line>\d+)(?:, in (?P<msg>.+))?')
_ARROW_RE = re.compile(r"^\s*-->\s+(?P<path>[^\s:][^:]*):(?P<line>\d+)(?::\d+)?\s*$")
_PANIC_RE = re.compile(r"panicked at (?P<path>[^\s:'\"][^:'\"]*):(?P<line>\d+)(?::\d+)?:?\s*$")
_RSPEC_RE = re.compile(r"^rspec (?P<path>\S+?):(?P<line>\d+)(?:\s+#\s*(?P<msg>.*))?$")
_PYTEST_SUMMARY_RE = re.compile(
    r"^(?:FAILED|ERROR) (?P<path>[^\s:]+)(?:::(?P<test>.+?))?(?: - (?P<msg>.*))?$"
)
_TSC_RE = re.compile(r"^(?P<path>[^\s(][^(]*)\((?P<line>\d+),\d+\):\s*(?P<msg>.*)$")
_COLON_RE = re.compile(
    r"^\s*(?:#\s+)?(?P<path>[^\s:][^:]*):(?P<line>\d+)(?::\d+)?(?::\s*(?P<msg>.*))?$"
)

# RSpec の詳細: `  1) 説明` → `Failure/Error: コード` → 空行 → 理由 → `# ./path:line:in ...`
_RSPEC_HEAD_RE = re.compile(r"^\s+\d+\) (?P<title>.+)$")
_RSPEC_ERROR_RE = re.compile(r"^\s+(?:\d+(?:\.\d+)+\) )?Failure/Error:")
_RSPEC_FRAME_RE = re.compile(r"^\s+# \S[^:]*:\d+")
_RSPEC_REASON_LINES = 6

# 失敗ではない行（警告・補足）は拾わない。
_NOISE_RE = re.compile(r"^(?:warning|note|info|hint)\b|\b\w*Warning:", re.IGNORECASE)

MAX_FAILURES = 100


@dataclass(frozen=True)
class Failure:
    """失敗箇所 1 件。line は形式によっては分からない。"""

    path: str
    line: int | None
    message: str


def strip_ansi(text: str) -> str:
    """色などの端末制御列を取り除く。"""
    return _ANSI_RE.sub("", text)


def _heading_before(lines: list[str], index: int) -> str:
    """`-->` の直前にある見出し行（例: `error[E0425]: ...`）を返す。"""
    for i in range(index - 1, max(index - 4, -1), -1):
        if lines[i].strip():
            return lines[i].strip()
    return ""


def _pytest_reason(lines: list[str], index: int) -> str:
    """pytest の `path:line: 例外名` の直前にある `E   ` のかたまりの先頭行を返す。"""
    i = index - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    reason = ""
    while i >= 0 and lines[i].startswith("E "):
        reason = lines[i][1:].strip()
        i -= 1
    return reason


def _rspec_reasons(lines: list[str]) -> tuple[dict[str, str], dict[int, str]]:
    """RSpec の詳細から理由を取り出し、{説明: 理由} と {最初の呼び出し行の番号: 理由} を返す。

    同じ説明の例が複数あるときは、どれの理由か決められないので {説明: 理由} に入れない。
    """
    titles = Counter(m["title"].strip() for m in map(_RSPEC_HEAD_RE.match, lines) if m)
    by_title: dict[str, str] = {}
    by_frame: dict[int, str] = {}
    title = None
    for start, line in enumerate(lines):
        if m := _RSPEC_HEAD_RE.match(line):
            title = m["title"].strip()
        if not _RSPEC_ERROR_RE.match(line):
            continue
        i = start + 1
        while i < len(lines) and lines[i].strip():  # 複数行にわたるコードを飛ばす
            i += 1
        reason: list[str] = []
        while i < len(lines) and not _RSPEC_FRAME_RE.match(lines[i]):
            text = lines[i].strip()
            if text == "Diff:" or _RSPEC_HEAD_RE.match(lines[i]) or _RSPEC_ERROR_RE.match(lines[i]):
                break
            if text and not text.startswith("(compared using"):
                reason.append(text)
            i += 1
        text = " ".join(reason[:_RSPEC_REASON_LINES])
        if not text:
            continue
        if titles[title] == 1:
            by_title.setdefault(title, text)
        while i < len(lines) and not _RSPEC_FRAME_RE.match(lines[i]):  # Diff の続きを飛ばす
            if _RSPEC_HEAD_RE.match(lines[i]) or _RSPEC_ERROR_RE.match(lines[i]):
                break
            i += 1
        else:
            if i < len(lines):
                by_frame[i] = text
    return by_title, by_frame


def _is_frame(failure: Failure) -> bool:
    """失敗そのものではなく、そこへ至る呼び出しの途中を指す行か。"""
    return not failure.message or failure.message.startswith("in ")


def _parse_line(lines: list[str], i: int) -> Failure | None:
    line = lines[i]
    if m := _PY_FRAME_RE.match(line):
        return Failure(m["path"], int(m["line"]), f"in {m['msg']}" if m["msg"] else "")
    if m := _ARROW_RE.match(line):
        return Failure(m["path"], int(m["line"]), _heading_before(lines, i))
    if m := _PANIC_RE.search(line):
        following = lines[i + 1].strip() if i + 1 < len(lines) else ""
        return Failure(m["path"], int(m["line"]), following)
    if m := _RSPEC_RE.match(line):
        return Failure(m["path"], int(m["line"]), m["msg"] or "")
    if m := _PYTEST_SUMMARY_RE.match(line):
        return Failure(m["path"], None, " - ".join(x for x in (m["test"], m["msg"]) if x))
    if m := _TSC_RE.match(line):
        return Failure(m["path"], int(m["line"]), m["msg"])
    if m := _COLON_RE.match(line):
        return Failure(m["path"], int(m["line"]), _pytest_reason(lines, i) or m["msg"] or "")
    return None


def extract(output: str) -> list[Failure]:
    """出力から失敗箇所を返す。同じ箇所は 1 件にまとめ、内容のある方を残す。

    原因の書かれた箇所を先に、呼び出しの途中の行を後に並べる（それぞれの中は出現順）。
    """
    lines = strip_ansi(output).splitlines()
    by_title, by_frame = _rspec_reasons(lines)
    found: dict[tuple[str, int | None], Failure] = {}
    for i in range(len(lines)):
        failure = _parse_line(lines, i)
        if failure is None:
            continue
        if i in by_frame:
            failure = replace(failure, message=by_frame[i])
        elif _RSPEC_RE.match(lines[i]):
            if reason := by_title.get(failure.message):
                failure = replace(failure, message=f"{failure.message} - {reason}")
        elif _NOISE_RE.search(failure.message):  # RSpec の失敗と分かっている行には当てない
            continue
        key = (failure.path, failure.line)
        if key not in found or (_is_frame(found[key]) and not _is_frame(failure)):
            found[key] = failure
    return sorted(found.values(), key=_is_frame)
