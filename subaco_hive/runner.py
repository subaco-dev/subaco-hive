"""コマンドを実行し、出力を流しながら控えを取る。記録のことは知らない。

終了コードはシェルの慣習に合わせる: 見つからない=127、実行できない=126、
シグナル n で終了=128+n、時間切れ=124。
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

# 控えとして保持する出力の上限（末尾側を残す）。
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
_KILL_GRACE_SEC = 3.0
_DRAIN_IDLE_SEC = 1.0


@dataclass(frozen=True)
class Result:
    exit_code: int
    duration_ms: int
    output: str


class _Tail:
    """2 本のスレッドから書かれる、末尾だけを残すバッファ。"""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._size = 0
        self._lock = threading.Lock()
        self.last_write = time.monotonic()

    def add(self, chunk: bytes) -> None:
        with self._lock:
            self._chunks.append(chunk)
            self._size += len(chunk)
            self.last_write = time.monotonic()
            while self._size - len(self._chunks[0]) >= MAX_CAPTURE_BYTES:
                self._size -= len(self._chunks.pop(0))

    def text(self) -> str:
        with self._lock:
            return b"".join(self._chunks).decode("utf-8", errors="replace")


def _pump(src, dst, tail: _Tail) -> None:
    while chunk := os.read(src.fileno(), 65536):
        tail.add(chunk)
        if dst is None:
            continue
        try:
            dst.write(chunk)
            dst.flush()
        except (OSError, ValueError):
            dst = None  # 出力先が閉じても（`| head` など）コマンドは最後まで走らせる


def _signal_child(proc: subprocess.Popen, signum: int, own_group: bool) -> None:
    try:
        if own_group:
            os.killpg(proc.pid, signum)
        else:
            proc.send_signal(signum)
    except (ProcessLookupError, PermissionError):
        pass


def run(
    argv: list[str], *, echo: bool = True, timeout: float | None = None, stdin: bool = False
) -> Result:
    """argv を実行する。echo=True なら標準出力と標準エラーを区別したまま流す。

    標準入力は既定で空にする。エージェントのシェルなど、開いたまま何も届かない入力を
    コマンドが読むと、いつまでも終わらないため。stdin=True のときだけ自分の入力を渡す。
    """
    started = time.monotonic()

    def finish(code: int, output: str) -> Result:
        return Result(code, int((time.monotonic() - started) * 1000), output)

    # 時間切れのとき孫プロセスまで止められるよう、その場合だけ別グループにする。
    own_group = timeout is not None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=None if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=own_group,
        )
    except OSError as exc:
        message = f"hive: {argv[0]} を実行できません: {exc.strerror}\n"
        if echo:
            sys.stderr.write(message)
        return finish(127 if isinstance(exc, FileNotFoundError) else 126, message)

    tail = _Tail()
    threads = [
        threading.Thread(target=_pump, args=(src, dst, tail), daemon=True)
        for src, dst in (
            (proc.stdout, sys.stdout.buffer if echo else None),
            (proc.stderr, sys.stderr.buffer if echo else None),
        )
    ]

    # 中断されても結果を記録できるよう、シグナルは子へ渡して自分は待つ。
    # 端末の Ctrl-C は同じグループの子にも直接届くので、その場合は渡さない。
    def forward(signum, _frame):
        if own_group or signum != signal.SIGINT:
            _signal_child(proc, signum, own_group)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {s: signal.signal(s, forward) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        for t in threads:
            t.start()
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _signal_child(proc, signal.SIGTERM, own_group)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_KILL_GRACE_SEC)
            _signal_child(proc, signal.SIGKILL, own_group)
            proc.wait()
            code = 124
        # 残りの出力を読み切る。裏に残した常駐プロセスが出力先を握っている場合は、
        # 書込が止まって一定時間で打ち切る（待ち続けない）。
        tail.last_write = time.monotonic()
        while any(t.is_alive() for t in threads):
            if time.monotonic() - tail.last_write > _DRAIN_IDLE_SEC:
                break
            for t in threads:
                t.join(timeout=0.05)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)

    output = tail.text()
    if code == 124 and timeout is not None:
        output += f"\nhive: {timeout:g} 秒で打ち切りました\n"
    return finish(128 - code if code < 0 else code, output)
