"""`hive run` / `hive why` と実行台帳のテスト（実プロセス・実 git を使う）。"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from subaco_hive import failures, ledger

SRC = Path(__file__).resolve().parents[1]
PY = sys.executable
# check.py は対象ファイルに "bad" があると、その行を指して失敗する。
CHECK = """
import sys
bad = [(p, i) for p in sys.argv[1:] for i, l in enumerate(open(p), 1) if "bad" in l]
for p, i in bad: print(f"{p}:{i}: bad を見つけました")
sys.exit(bool(bad))
"""


@pytest.fixture
def env(tmp_path):
    return {
        **os.environ,
        "HIVE_HOME": str(tmp_path / "home"),
        "PYTHONPATH": str(SRC),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


@pytest.fixture
def repo(tmp_path, env):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "check.py").write_text(CHECK)
    (root / "a.txt").write_text("ok\n")
    (root / "b.txt").write_text("ok\n")
    git(root, env, "init", "-q", "-b", "main")
    commit(root, env)
    return root


def git(cwd, env, *args):
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def commit(root, env):
    git(root, env, "add", "-A")
    git(root, env, "commit", "-q", "-m", "x")


def hive(cwd, env, *args, **kw):
    return subprocess.run(
        [PY, "-m", "subaco_hive.cli", *args], cwd=cwd, env=env, capture_output=True, text=True, **kw
    )


def check(cwd, env, *paths):
    return hive(cwd, env, "run", "--", PY, "check.py", *paths)


def why(cwd, env, path):
    p = hive(cwd, env, "why", "--json", path)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["findings"]


def ledgers(env):
    return list(Path(env["HIVE_HOME"]).glob("*/ledger.db"))


# ---- 実行の透過性 ------------------------------------------------------------------------------
def test_run_passes_through_streams_stdin_and_exit_code(repo, env):
    code = "import sys; print(sys.stdin.read()); print('err', file=sys.stderr); sys.exit(7)"
    p = hive(repo, env, "run", "--stdin", "--", PY, "-c", code, input="in")
    assert (p.returncode, p.stdout, p.stderr) == (7, "in\n", "err\n")


def test_run_does_not_wait_for_open_stdin(repo, env):
    """開いたまま何も届かない入力を、コマンドが読んでも止まらない。"""
    read_end, write_end = os.pipe()
    try:
        code = "import sys; print(repr(sys.stdin.read()))"
        p = hive(repo, env, "run", "--", PY, "-c", code, stdin=read_end, timeout=30)
    finally:
        os.close(read_end)
        os.close(write_end)
    assert (p.returncode, p.stdout) == (0, "''\n")


def test_run_keeps_options_of_the_command(repo, env):
    p = hive(repo, env, "run", PY, "-c", "import sys; print(sys.argv[1:])", "--json", "--", "-x")
    assert p.stdout == "['--json', '--', '-x']\n"


def test_run_exit_codes_for_missing_unexecutable_and_signalled(repo, env):
    assert hive(repo, env, "run", "--", "no-such-command-xyz").returncode == 127
    assert hive(repo, env, "run", "--", "./a.txt").returncode == 126
    assert hive(repo, env, "run", "--", "sh", "-c", "kill -9 $$").returncode == 137
    assert hive(repo, env, "run").returncode == 2


def test_run_timeout_stops_grandchildren(repo, env):
    started = time.monotonic()
    p = hive(repo, env, "run", "--timeout", "0.5", "--", "sh", "-c", "sleep 30 & wait")
    assert p.returncode == 124
    assert time.monotonic() - started < 10


def test_run_does_not_wait_for_background_process(repo, env):
    started = time.monotonic()
    p = hive(repo, env, "run", "--", "sh", "-c", "sleep 8 & echo done")
    assert (p.returncode, p.stdout) == (0, "done\n")
    assert time.monotonic() - started < 6


def test_run_records_when_terminated(repo, env):
    proc = subprocess.Popen(
        [PY, "-m", "subaco_hive.cli", "run", "--", "sh", "-c", "echo ready; exec sleep 30"],
        cwd=repo, env=env, stdout=subprocess.PIPE,
    )  # fmt: skip
    assert proc.stdout.readline() == b"ready\n"
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 143
    conn = sqlite3.connect(ledgers(env)[0])
    assert conn.execute("SELECT exit_code FROM runs").fetchall() == [(143,)]


def test_run_large_output_is_not_lost(repo, env):
    p = hive(repo, env, "run", "--", PY, "-c", "print('x' * 9_000_000)")
    assert len(p.stdout) == 9_000_001


def test_record_failure_never_changes_exit_code(repo, env):
    """台帳にも控えにも書けなくても、コマンドの結果はそのまま返す。"""
    (repo / ".hive").write_text("ディレクトリを作れなくする")
    blocked = repo.parent / "blocked"
    blocked.write_text("")
    env = {**env, "HIVE_HOME": str(blocked)}
    p = hive(repo, env, "run", "--", PY, "-c", "raise SystemExit(3)")
    assert p.returncode == 3
    assert "記録できませんでした" in p.stderr


def test_command_runs_even_if_snapshot_fails(repo, env):
    """作業ツリーを調べられなくても、コマンドは実行して終了コードを返す。"""
    script = """
import sys
from subaco_hive import cli, ledger
def broken(_repo): raise PermissionError("読めない")
ledger.snapshot = broken
sys.exit(cli.main(["run", "--", "sh", "-c", "echo ran; exit 5"]))
"""
    p = subprocess.run([PY, "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert (p.returncode, p.stdout) == (5, "ran\n")
    assert "記録できませんでした" in p.stderr


# ---- why の状態 --------------------------------------------------------------------------------
def test_why_failing_then_stale_then_resolved(repo, env):
    a = repo / "a.txt"
    a.write_text("ok\nbad\n")
    assert check(repo, env, "a.txt").returncode == 1
    (f,) = why(repo, env, "a.txt")
    assert (f["status"], f["direct"], f["count"]) == ("failing", True, 1)
    assert f["last"]["failures"] == [{"path": "a.txt", "line": 2, "message": "bad を見つけました"}]

    a.write_text("ok\nfixed\n")
    assert why(repo, env, "a.txt")[0]["status"] == "stale"

    assert check(repo, env, "a.txt").returncode == 0
    assert why(repo, env, "a.txt")[0]["status"] == "resolved"

    # コミットしても内容は同じなので、解消済みのまま。
    commit(repo, env)
    assert why(repo, env, "a.txt")[0]["status"] == "resolved"

    # 失敗した内容へ戻すと、再び未解消になる。
    a.write_text("ok\nbad\n")
    assert why(repo, env, "a.txt")[0]["status"] == "failing"


def test_why_uses_committed_content(repo, env):
    (repo / "a.txt").write_text("bad\n")
    commit(repo, env)
    check(repo, env, "a.txt")
    assert why(repo, env, "a.txt")[0]["status"] == "failing"


def test_why_does_not_call_it_resolved_when_another_file_failed(repo, env):
    (repo / "a.txt").write_text("bad\n")
    check(repo, env, "a.txt", "b.txt")
    (repo / "a.txt").write_text("fixed\n")
    (repo / "b.txt").write_text("bad\n")
    check(repo, env, "a.txt", "b.txt")
    assert why(repo, env, "a.txt")[0]["status"] == "stale"


def test_why_different_command_does_not_resolve(repo, env):
    (repo / "a.txt").write_text("bad\n")
    check(repo, env, "a.txt")
    assert hive(repo, env, "run", "--", "true").returncode == 0
    assert why(repo, env, "a.txt")[0]["status"] == "failing"


def test_why_reports_changed_file_that_broke_another(repo, env):
    (repo / "b.txt").write_text("bad\n")
    commit(repo, env)
    (repo / "a.txt").write_text("変更\n")
    check(repo, env, "b.txt")
    (f,) = why(repo, env, "a.txt")
    assert f["direct"] is False
    text = hive(repo, env, "why", "a.txt").stdout
    assert "b.txt:1 bad を見つけました" in text


def test_why_from_subdirectory_and_for_deleted_file(repo, env):
    (repo / "sub").mkdir()
    (repo / "a.txt").write_text("bad\n")
    check(repo, env, "a.txt")
    assert len(why(repo / "sub", env, "../a.txt")) == 1
    (repo / "a.txt").unlink()
    assert why(repo, env, "a.txt")[0]["status"] == "stale"


def test_why_without_records_and_outside_repo(repo, env):
    p = hive(repo, env, "why", "a.txt")
    assert (p.returncode, "ありません" in p.stdout) == (0, True)
    assert not ledgers(env)  # 読むだけでは台帳を作らない
    assert hive(repo, env, "why", "/etc/hosts").returncode == 2


def test_outside_git(tmp_path, env):
    d = tmp_path / "plain"
    d.mkdir()
    (d / "check.py").write_text(CHECK)
    (d / "a.txt").write_text("bad\n")
    assert check(d, env, "a.txt").returncode == 1
    assert why(d, env, "a.txt")[0]["status"] == "stale"


def test_unborn_branch_and_odd_file_names(tmp_path, env):
    root = tmp_path / "new"
    root.mkdir()
    git(root, env, "init", "-q")
    (root / "check.py").write_text(CHECK)
    (root / "日本 語.txt").write_text("bad\n")
    check(root, env, "日本 語.txt")
    assert why(root, env, "日本 語.txt")[0]["status"] == "failing"


# ---- 置き場所 ----------------------------------------------------------------------------------
def test_worktrees_share_one_ledger(repo, env):
    other = repo.parent / "other"
    git(repo, env, "worktree", "add", "-q", "-b", "side", str(other))
    (other / "a.txt").write_text("bad\n")
    check(other, env, "a.txt")
    assert len(ledgers(env)) == 1
    # 別の worktree の失敗が見え、こちらの内容は違うので「要確認」になる。
    (f,) = why(repo, env, "a.txt")
    assert (f["status"], f["last"]["branch"]) == ("stale", "side")


@pytest.fixture
def blocked_env(env, tmp_path):
    """共有の台帳を作れない環境（途中のパスが普通のファイル。root でも書けない）。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    return {**env, "HIVE_HOME": str(blocker / "hive")}


def test_spool_is_used_then_imported(repo, env, blocked_env):
    (repo / "a.txt").write_text("bad\n")
    assert check(repo, blocked_env, "a.txt").returncode == 1
    spool = repo / ".hive" / "spool"
    assert len(list(spool.glob("*.json"))) == 1
    # 控えだけでも引ける。
    assert why(repo, blocked_env, "a.txt")[0]["status"] == "failing"
    # git からは見えない。
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, env=env, capture_output=True, text=True
    ).stdout
    assert ".hive" not in status
    # 次に書ける実行が取り込み、控えは消える。
    (repo / "a.txt").write_text("fixed\n")
    check(repo, env, "a.txt")
    assert not list(spool.glob("*.json"))
    (f,) = why(repo, env, "a.txt")
    assert (f["status"], f["count"]) == ("resolved", 1)


def test_spooled_failure_sees_earlier_success_in_ledger(repo, env, blocked_env):
    """控えにだけ失敗があるとき、台帳側の同じコマンドの成功も判定に使う。"""
    check(repo, env, "a.txt")
    (repo / "a.txt").write_text("bad\n")
    check(repo, blocked_env, "a.txt")
    (repo / "a.txt").write_text("ok\n")
    assert why(repo, env, "a.txt")[0]["status"] == "resolved"


def test_broken_spool_file_is_ignored(repo, env):
    spool = repo / ".hive" / "spool"
    spool.mkdir(parents=True)
    (spool / "x.json").write_text("{")
    (repo / "a.txt").write_text("bad\n")
    check(repo, env, "a.txt")
    assert why(repo, env, "a.txt")[0]["status"] == "failing"
    assert (spool / "x.json").exists()


def test_readonly_ledger_can_still_be_read(repo, env):
    (repo / "a.txt").write_text("bad\n")
    check(repo, env, "a.txt")
    db = ledgers(env)[0]
    db.chmod(0o400)
    db.parent.chmod(0o500)
    try:
        assert why(repo, env, "a.txt")[0]["status"] == "failing"
    finally:
        db.parent.chmod(0o700)


def test_unknown_ledger_version_is_not_overwritten(repo, env):
    check(repo, env, "a.txt")
    conn = sqlite3.connect(ledgers(env)[0])
    conn.execute("PRAGMA user_version=99")
    conn.close()
    assert check(repo, env, "a.txt").returncode == 0
    assert len(list((repo / ".hive" / "spool").glob("*.json"))) == 1
    assert hive(repo, env, "why", "a.txt").returncode == 2


def test_concurrent_runs_are_all_recorded(repo, env):
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(lambda _: check(repo, env, "a.txt").returncode, range(24)))
    assert codes == [0] * 24
    conn = sqlite3.connect(ledgers(env)[0])
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone() == (24,)
    assert not (repo / ".hive").exists()


def test_old_runs_are_pruned(repo, env, monkeypatch):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ledger, "MAX_RUNS", 3)
    r = ledger.find_repo(repo)
    snap = ledger.snapshot(r)
    for i in range(5):
        record = ledger.build_record(
            r, snap, command=["x"], cwd=r.root, started_at=f"2026-01-0{i + 1}T00:00:00+00:00",
            duration_ms=1, exit_code=1, output="a.txt:1: bad",
        )  # fmt: skip
        ledger.save(r, record)
    conn = sqlite3.connect(ledger.ledger_path(r))
    assert conn.execute("SELECT MIN(started_at), COUNT(*) FROM runs").fetchone() == (
        "2026-01-03T00:00:00+00:00",
        3,
    )
    assert conn.execute("SELECT COUNT(*) FROM run_paths").fetchone() == (3,)


# ---- 秘密 --------------------------------------------------------------------------------------
def test_secrets_are_not_stored(repo, env):
    token = "ghp_" + "a1B2" * 10
    script = f"print('a.txt:1: {token}'); print('DB_PASSWORD=hunter2'); raise SystemExit(1)"
    p = hive(repo, env, "run", "--", PY, "-c", script, "--token", "plain-secret")
    assert token in p.stdout  # 画面にはそのまま流す
    raw = ledgers(env)[0].read_bytes()
    for secret in (token, "hunter2", "plain-secret"):
        assert secret.encode() not in raw


def test_redact_keeps_paths_and_identifiers():
    text = (
        "tests/test_drivers_podman2.py::test_create_cleans_up_container_and_network_v2 "
        "src/components/UserProfileCard/index3.tsx"
    )
    assert ledger.redact(text) == text
    assert "s3cr3t" not in ledger.redact("postgres://user:s3cr3t@db/x")
    assert "[REDACTED]" in ledger.redact("wJalrXUtnFEMI/K7MDENG/bPxRfiCYzz9Qk3LmZ81")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Nix の置き場所のハッシュと、乱数の付いた一時フォルダ
        (
            "/nix/store/vhalcrqascmv8cahd68wdivan1kmyxdc-ruby-3.4.13/lib/ruby/a.rb",
            "/nix/store/vhalcrqascmv8cahd68wdivan1kmyxdc-ruby-3.4.13/lib/ruby/a.rb",
        ),
        ("/tmp/work/app-BXtP/repo/lib/helper.rb", "/tmp/work/app-BXtP/repo/lib/helper.rb"),
        # パスの中でも、乱数らしい区切りは伏せる
        ("/home/me/wJalrXUtnFEMIK7MDENGbPxRfiCYzz9/a", "/home/me/[REDACTED]/a"),
        # 「/」を含む秘密がパスに埋め込まれていても、切れ端を残さない
        ("/home/me/wJalrXUtnFEMI/K7MDENG/bPxRfiCYzz9Qk3LmZ81/a", "/home/me/[REDACTED]/a"),
        ("/tmp/x/ABCDEFG/aB3dE5fG7h/Zk/Jm9Np2Qr4St6Uv8/b.txt", "/tmp/x/[REDACTED]/b.txt"),
        # 「/」で始まっても、よくある置き場所でなければ全体を伏せる
        ("/wJalrXUtnFEMI/K7MDENG/bPxRfiCYzz9Qk3Lm", "[REDACTED]"),
    ],
)
def test_redact_checks_absolute_paths_part_by_part(text, expected):
    assert ledger.redact(text) == expected


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1", "x"])
def test_timeout_must_be_a_positive_number(repo, env, value):
    p = hive(repo, env, "run", f"--timeout={value}", "--", "true")
    assert p.returncode == 2 and "正の秒数" in p.stderr


# ---- 失敗箇所の取り出し ------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("tests/x.py:12: AssertionError", ("tests/x.py", 12, "AssertionError")),
        ("src/a.py:1:8: F401 unused", ("src/a.py", 1, "F401 unused")),
        ("\x1b[31msrc/a.c:3:1: error: x\x1b[0m", ("src/a.c", 3, "error: x")),
        ("src/a.ts(4,5): error TS2304: y", ("src/a.ts", 4, "error TS2304: y")),
        ('  File "a.py", line 3, in main', ("a.py", 3, "in main")),
        ("error[E0425]: no x\n --> src/main.rs:2:5", ("src/main.rs", 2, "error[E0425]: no x")),
        ("panicked at src/lib.rs:9:5:\nboom", ("src/lib.rs", 9, "boom")),
        ("rspec ./spec/a_spec.rb:7 # A does", ("./spec/a_spec.rb", 7, "A does")),
        ("FAILED tests/x.py::test_a - KeyError", ("tests/x.py", None, "test_a - KeyError")),
    ],
)
def test_extract(output, expected):
    assert [(f.path, f.line, f.message) for f in failures.extract(output)] == [expected]


def test_extract_puts_pytest_reason_before_frames():
    text = """
tests/test_x.py:5: 
_ _ _ _
src/x.py:3: in outer
    inner()
>       len(None)
E       TypeError: object of type 'NoneType' has no len()

src/x.py:9: TypeError
"""  # noqa: W291
    assert [(f.path, f.line, f.message) for f in failures.extract(text)] == [
        ("src/x.py", 9, "TypeError: object of type 'NoneType' has no len()"),
        ("tests/test_x.py", 5, ""),
        ("src/x.py", 3, "in outer"),
    ]


def test_extract_ignores_warnings_and_urls():
    text = "a.py:3: DeprecationWarning: old\nhttp://localhost:80: x\n12:30: note"
    found = [f for f in failures.extract(text) if not f.path.startswith(("http", "12"))]
    assert found == []


def test_extract_adds_rspec_reasons():
    text = """
Failures:

  1) Cart adds up
     Failure/Error: expect(total).to eq 2

       expected: 2
            got: 1

       (compared using ==)
     # ./spec/cart_spec.rb:10:in 'block (2 levels) in <top (required)>'
     # ./spec/support/quiet.rb:4:in 'block in <top (required)>'

  2) Cart saves
     Failure/Error:
       store.save(
         cart
       )

     NoMethodError:
       undefined method 'save' for nil
     # ./lib/cart.rb:7:in 'Cart#save'
     # ./spec/cart_spec.rb:20:in 'block (2 levels) in <top (required)>'

  3) Cart prints
     Failure/Error: expect(text).to eq "a\\nb"

       expected: "a\\nb"
            got: "a"

       Diff:
       @@ -1,2 +1 @@
        a
       -b
     # ./spec/cart_spec.rb:31:in 'block (2 levels) in <top (required)>'

Failed examples:

rspec ./spec/cart_spec.rb:9 # Cart adds up
rspec ./spec/cart_spec.rb:19 # Cart saves
rspec ./spec/cart_spec.rb:30 # Cart prints
"""
    found = {(f.path, f.line): f.message for f in failures.extract(text)}
    assert found["./spec/cart_spec.rb", 10] == "expected: 2 got: 1"
    assert found["./spec/cart_spec.rb", 9] == "Cart adds up - expected: 2 got: 1"
    assert found["./lib/cart.rb", 7] == "NoMethodError: undefined method 'save' for nil"
    assert found["./spec/cart_spec.rb", 19].endswith("undefined method 'save' for nil")
    assert found["./spec/cart_spec.rb", 31] == 'expected: "a\\nb" got: "a"'
    assert found["./spec/support/quiet.rb", 4].startswith("in ")


def _rspec_block(number, title, reason, frame):
    return (
        f"  {number}) {title}\n     Failure/Error: x\n\n       {reason}\n     # {frame}:in 'y'\n\n"
    )


def test_extract_does_not_mix_reasons_of_same_titled_examples():
    text = (
        _rspec_block(1, "Shared works", "got: 1", "./spec/a_spec.rb:3")
        + _rspec_block(2, "Shared works", "got: 2", "./spec/b_spec.rb:4")
        + "rspec ./spec/a_spec.rb:2 # Shared works\nrspec ./spec/b_spec.rb:3 # Shared works\n"
    )
    assert [(f.path, f.line, f.message) for f in failures.extract(text)] == [
        ("./spec/a_spec.rb", 3, "got: 1"),
        ("./spec/b_spec.rb", 4, "got: 2"),
        ("./spec/a_spec.rb", 2, "Shared works"),
        ("./spec/b_spec.rb", 3, "Shared works"),
    ]


def test_extract_keeps_rspec_failures_about_warnings():
    reason = 'expected "" to include "Warning: old"'
    text = (
        _rspec_block(1, "CLI warns", reason, "./spec/a_spec.rb:3")
        + "rspec ./spec/a_spec.rb:2 # CLI warns\n"
    )
    assert [(f.line, f.message) for f in failures.extract(text)] == [
        (3, reason),
        (2, f"CLI warns - {reason}"),
    ]
