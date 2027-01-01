"""実行結果の台帳。`hive run` が書き、`hive why` が読む。

置き場所:
  - 共有の台帳: `$HIVE_HOME`（既定 `$XDG_STATE_HOME/hive`、無ければ `~/.local/state/hive`）の
    `<リポジトリ名>-<ハッシュ>/ledger.db`。git の共通ディレクトリから決めるので、
    同じリポジトリの worktree はすべて同じ台帳を使う。
  - 控え: エージェントのサンドボックスなどで共有の台帳に書けないときは、作業ツリーの
    `.hive/spool/*.json` に 1 実行 1 ファイルで置く。次に台帳へ書ける実行が取り込む。

messages.db（チーム・埋め込みの設定が要る）とは独立で、初期化もチーム名も要らない。
記録するのは失敗の内容だけでなく、そのときのファイルの内容（git の blob ハッシュ）も含む。
これで「いまの内容に対してもまだ失敗するのか」を答えられる。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import failures as failures_mod
from . import secrets

LEDGER_VERSION = 1
MAX_RUNS = 2000  # 台帳 1 つあたりの保持件数（古い順に消す）
MAX_CHANGED = 1000
TAIL_LINES = 60
TAIL_CHARS = 6000
_BUSY_TIMEOUT_MS = 5000

# 状態（why が返す）
FAILING = "failing"  # いまの内容のまま、最後の実行で失敗している
RESOLVED = "resolved"  # いまの内容で、同じコマンドが通っている
STALE = "stale"  # その後に内容が変わり、同じコマンドでは確かめていない


class LedgerError(Exception):
    """台帳を読めない・版が合わない。"""


@dataclass(frozen=True)
class Repo:
    """記録の単位。git の外では root=実行した場所、git=False。"""

    root: Path
    key: str
    git: bool


@dataclass
class Record:
    """1 回の実行。JSON（控え・--json）と台帳の行は、どちらもこの形から作る。"""

    id: str
    started_at: str
    duration_ms: int
    command: list[str]
    cwd: str  # root からの相対パス
    check: str | None
    exit_code: int
    worktree: str
    branch: str | None
    commit: str | None
    changed: dict[str, str | None]  # 未コミットの変更: パス → blob（削除は None）
    changed_truncated: bool
    failures: list[dict] = field(default_factory=list)
    output_tail: str = ""


# ---- git（読むだけ。index のロックも取らない）------------------------------------------------
def _git(cwd: Path, *args: str, stdin: str | None = None) -> str | None:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        p = subprocess.run(
            ["git", *args], cwd=cwd, env=env, input=stdin, capture_output=True,
            text=True, errors="surrogateescape", timeout=30,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def find_repo(cwd: Path | None = None) -> Repo:
    cwd = (cwd or Path.cwd()).resolve()
    out = _git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    if out and len(lines := out.splitlines()) == 2:
        root, common = Path(lines[0]).resolve(), Path(lines[1]).resolve()
        name = common.parent.name if common.name == ".git" else common.stem
        return Repo(root, _key(name, common), True)
    return Repo(cwd, _key(cwd.name, cwd), False)


def _key(name: str, path: Path) -> str:
    digest = hashlib.blake2s(os.fsencode(path), digest_size=6).hexdigest()
    return f"{re.sub(r'[^A-Za-z0-9._-]', '_', name) or 'root'}-{digest}"


def _hash_files(repo: Repo, paths: list[str]) -> dict[str, str | None]:
    """作業ツリーのファイルの blob ハッシュ。通常ファイルでなければ None。"""
    regular = [p for p in paths if "\n" not in p and (repo.root / p).is_file()]
    result: dict[str, str | None] = dict.fromkeys(paths)
    if regular:
        out = _git(repo.root, "hash-object", "--stdin-paths", stdin="\n".join(regular) + "\n")
        if out:
            result.update(zip(regular, out.split(), strict=False))
    return result


@dataclass(frozen=True)
class Snapshot:
    """コマンドを実行する直前の作業ツリー。"""

    branch: str | None
    commit: str | None
    changed: dict[str, str | None]
    truncated: bool


def snapshot(repo: Repo) -> Snapshot:
    if not repo.git:
        return Snapshot(None, None, {}, False)
    commit = (_git(repo.root, "rev-parse", "--verify", "-q", "HEAD") or "").strip() or None
    branch = (_git(repo.root, "symbolic-ref", "--short", "-q", "HEAD") or "").strip() or None
    status = _git(
        repo.root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"
    )
    if status is None:
        return Snapshot(branch, commit, {}, True)
    paths = [entry[3:] for entry in status.split("\0") if entry]
    return Snapshot(
        branch, commit, _hash_files(repo, paths[:MAX_CHANGED]), len(paths) > MAX_CHANGED
    )


# ---- 秘密の伏せ字 ------------------------------------------------------------------------------
_SECRET_NAME = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|credential)s?"
_ASSIGN_RE = re.compile(rf"(?i)({_SECRET_NAME}[\"']?\s*[=:]\s*[\"']?)([^\s\"',;]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)(\S+)")
_URL_AUTH_RE = re.compile(r"(://[^\s/:@]*:)([^\s/@]+)(@)")
_SECRET_FLAG_RE = re.compile(rf"(?i)^--?[\w-]*{_SECRET_NAME}$")
# パスやテスト名は長くても秘密ではない。区切ったすべての部分が単語なら伏せない。
_WORD_RE = re.compile(r"\d{1,8}|[a-z]+\d{0,3}|(?:[A-Z][a-z]+)+\d{0,3}|[A-Z]+\d{0,3}")


# 絶対パスは区切りごとに調べる（一時フォルダの乱数が 1 つ混ざっても、残りは読めるようにする）。
# base64 の秘密も「/」を含むので、よくある置き場所で始まるものだけをパスとみなす。
_PATH_RE = re.compile(
    r"/(?:nix|tmp|home|Users|private|var|usr|opt|etc|root|mnt|srv|workspaces?|Library|Applications)/"
)
# Nix の置き場所に付くハッシュは公開の値で、秘密ではない。
_NIX_STORE_RE = re.compile(r"(?<=^/nix/store/)[0-9a-z]{32}(?=-)")


def _wordlike(token: str) -> bool:
    return all(_WORD_RE.fullmatch(part) for part in re.split(r"[/_=+-]+", token) if part)


def _has_upper(part: str) -> bool:
    return part != part.lower()


def _entropy_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """乱数らしいと判定された範囲のうち、実際に伏せる範囲を返す。

    絶対パスでは、単語でない区切りが続くところを 1 つの秘密かもしれないものとして調べ、
    秘密らしければ、大文字を含む隣の区切り（切れ端かもしれない）も一緒に伏せる。
    """
    token = text[start:end]
    if _wordlike(token):
        return []
    if not _PATH_RE.match(token):
        return [(start, end)]
    token = _NIX_STORE_RE.sub(lambda m: "x" * len(m[0]), token)
    parts = [(m.start(), m.end(), m[0]) for m in re.finditer(r"[^/]+", token)]
    spans = []
    i = 1  # 先頭（/home など）は伏せない
    while i < len(parts):
        if _wordlike(parts[i][2]):
            i += 1
            continue
        first = last = k = i
        while k + 1 < len(parts):
            k += 1
            part = parts[k][2]
            if not _wordlike(part):
                last = k
            elif len(part) > 2 and not _has_upper(part) and not part[-1].isdigit():
                break
        i = last + 1
        wide_first, wide_last = first, last
        while wide_first > 1 and _has_upper(parts[wide_first - 1][2]):
            wide_first -= 1
        while wide_last + 1 < len(parts) and _has_upper(parts[wide_last + 1][2]):
            wide_last += 1
        wide = (parts[wide_first][0], parts[wide_last][1])
        # 乱数の部分が短いときは、隣を含めずに調べる（ふつうのフォルダ名まで伏せないため）。
        core = (parts[first][0], parts[last][1])
        probe = wide if core[1] - core[0] >= 16 else core
        if secrets.scan(token[slice(*probe)]).findings:
            spans.append((start + wide[0], start + wide[1]))
            i = wide_last + 1
    return spans


def redact(text: str) -> str:
    """保存前に秘密らしい文字列を伏せる。パスと識別子は読めるまま残す。"""
    spans: list[tuple[int, int]] = []
    for f in secrets.scan(text).findings:
        if f.confidence == "high":
            spans.append((f.start, f.end))
        else:
            spans += _entropy_spans(text, f.start, f.end)
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + secrets.REDACTION_MASK + text[end:]
    text = _URL_AUTH_RE.sub(rf"\1{secrets.REDACTION_MASK}\3", text)
    text = _BEARER_RE.sub(rf"\1{secrets.REDACTION_MASK}", text)
    return _ASSIGN_RE.sub(rf"\1{secrets.REDACTION_MASK}", text)


def redact_command(argv: list[str]) -> list[str]:
    out: list[str] = []
    for i, arg in enumerate(argv):
        after_flag = i > 0 and _SECRET_FLAG_RE.match(argv[i - 1])
        out.append(secrets.REDACTION_MASK if after_flag else redact(arg))
    return out


# ---- 記録を作る --------------------------------------------------------------------------------
def _relative(repo: Repo, cwd: Path, raw: str) -> str | None:
    """出力に書かれたパスを root からの相対パスにする。作業ツリーに実在しなければ None。"""
    for base in (cwd, repo.root):
        try:
            path = Path(os.path.normpath(base / raw))
            if path.is_file():
                return path.relative_to(repo.root).as_posix()
        except (OSError, ValueError):
            continue
    return None


def _tail(output: str) -> str:
    text = "\n".join(failures_mod.strip_ansi(output).rstrip().splitlines()[-TAIL_LINES:])
    return text[-TAIL_CHARS:]


def build_record(
    repo: Repo,
    before: Snapshot,
    *,
    command: list[str],
    cwd: Path,
    started_at: str,
    duration_ms: int,
    exit_code: int,
    output: str,
    check: str | None = None,
) -> Record:
    located: dict[tuple[str, int | None], dict] = {}
    if exit_code != 0:
        for f in failures_mod.extract(output):
            path = _relative(repo, cwd, f.path)
            if path is not None and len(located) < failures_mod.MAX_FAILURES:
                entry = {"path": path, "line": f.line, "message": redact(f.message)[:500]}
                located.setdefault((path, f.line), entry)
    return Record(
        id=uuid.uuid4().hex,
        started_at=started_at,
        duration_ms=duration_ms,
        command=redact_command(command),
        cwd=Path(os.path.relpath(cwd, repo.root)).as_posix(),
        check=check,
        exit_code=exit_code,
        worktree=str(repo.root),
        branch=before.branch,
        commit=before.commit,
        changed=before.changed,
        changed_truncated=before.truncated,
        failures=list(located.values()),
        # 伏せ字を先にかけると切れ目で秘密の一部が残らない。
        output_tail=_tail(redact(output[-TAIL_CHARS * 4 :])),
    )


# ---- 保存 --------------------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  command_key TEXT NOT NULL,   -- 同じ場所の同じコマンドを束ねる
  exit_code INTEGER NOT NULL,
  record TEXT NOT NULL         -- Record の JSON
);
CREATE INDEX IF NOT EXISTS runs_by_command ON runs(command_key, started_at);
CREATE TABLE IF NOT EXISTS run_paths(
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  path TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_paths_by_path ON run_paths(path);
CREATE INDEX IF NOT EXISTS run_paths_by_run ON run_paths(run_id);
"""


def hive_home() -> Path:
    if env := os.environ.get("HIVE_HOME"):
        return Path(env).expanduser()
    if state := os.environ.get("XDG_STATE_HOME"):
        return Path(state) / "hive"
    return Path.home() / ".local" / "state" / "hive"


def ledger_path(repo: Repo) -> Path:
    return hive_home() / repo.key / "ledger.db"


def spool_dir(repo: Repo) -> Path:
    return repo.root / ".hive" / "spool"


def _connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    # WAL は使わない。読むだけでも補助ファイルを書く必要があり、
    # 書込を禁じられたサンドボックスから why が使えなくなるため。
    if readonly:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, LEDGER_VERSION):
            raise LedgerError(f"台帳の版が違います（{version}、対応は {LEDGER_VERSION}）: {path}")
        if not readonly:
            conn.execute("PRAGMA foreign_keys=ON")
            if version == 0:
                conn.executescript(f"{_SCHEMA}PRAGMA user_version={LEDGER_VERSION};")
                os.chmod(path, 0o600)
    except BaseException:
        conn.close()
        raise
    return conn


def _command_key(record: Record) -> str:
    return json.dumps([record.cwd, record.command], ensure_ascii=False)


def _insert(conn: sqlite3.Connection, record: Record) -> None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO runs(id, started_at, command_key, exit_code, record)"
        " VALUES(?,?,?,?,?)",
        (record.id, record.started_at, _command_key(record), record.exit_code, _dump(record)),
    )
    if cur.rowcount and record.exit_code != 0:
        paths = {f["path"] for f in record.failures} | set(record.changed)
        conn.executemany(
            "INSERT INTO run_paths(run_id, path) VALUES(?,?)",
            [(record.id, _storable(p)) for p in paths],
        )


def _storable(path: str) -> str:
    """UTF-8 でないファイル名も保存できる形にする。"""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def _dump(record: Record) -> str:
    # ensure_ascii なら UTF-8 でないファイル名もそのまま往復できる。
    return json.dumps(asdict(record), ensure_ascii=True)


def _load(text: str) -> Record:
    return Record(**json.loads(text))


def _read_spool(repo: Repo) -> list[tuple[Path, Record]]:
    found = []
    for path in sorted(spool_dir(repo).glob("*.json")):
        try:
            found.append((path, _load(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError, TypeError):
            continue  # 壊れた控えは読み飛ばす（消さない）
    return found


def _write_spool(repo: Repo, record: Record) -> None:
    directory = spool_dir(repo)
    directory.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")  # 控えを git の変更に見せない
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_dump(record))
    os.replace(tmp, directory / f"{record.id}.json")


def save(repo: Repo, record: Record) -> str:
    """記録を保存し、置いた場所（"shared" / "spool"）を返す。"""
    try:
        conn = _connect(ledger_path(repo), readonly=False)
        try:
            pending = _read_spool(repo)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for _, spooled in pending:
                    _insert(conn, spooled)
                _insert(conn, record)
                conn.execute(
                    "DELETE FROM runs WHERE id IN"
                    " (SELECT id FROM runs ORDER BY started_at DESC LIMIT -1 OFFSET ?)",
                    (MAX_RUNS,),
                )
        finally:
            conn.close()
    except (OSError, sqlite3.Error, LedgerError):
        _write_spool(repo, record)
        return "spool"
    for path, _ in pending:
        path.unlink(missing_ok=True)
    return "shared"


# ---- 問い合わせ --------------------------------------------------------------------------------
@dataclass(frozen=True)
class Finding:
    """あるファイルについて、1 つのコマンドの最後の失敗と、いまの内容での状態。"""

    status: str
    direct: bool  # True=失敗箇所がこのファイル / False=このファイルを変更した状態で失敗
    count: int
    last: Record


def _load_runs(repo: Repo, path: str) -> dict[str, list[Record]]:
    """path が関わる失敗のあるコマンドについて、全実行を新しい順に返す。"""
    spooled = [r for _, r in _read_spool(repo)]
    keys = {
        _command_key(r)
        for r in spooled
        if r.exit_code != 0 and (path in r.changed or any(f["path"] == path for f in r.failures))
    }
    runs = {}
    db = ledger_path(repo)
    if db.exists():
        conn = _connect(db, readonly=True)
        try:
            rows = conn.execute(
                "SELECT record FROM runs WHERE command_key IN (SELECT value FROM json_each(?)"
                " UNION SELECT r.command_key FROM run_paths p JOIN runs r ON r.id = p.run_id"
                " WHERE p.path = ?)",
                (json.dumps(sorted(keys)), _storable(path)),
            ).fetchall()
        finally:
            conn.close()
        runs = {r.id: r for r in (_load(row[0]) for row in rows)}
    runs.update({r.id: r for r in spooled})
    by_command: dict[str, list[Record]] = {}
    for r in sorted(runs.values(), key=lambda r: r.started_at, reverse=True):
        by_command.setdefault(_command_key(r), []).append(r)
    return by_command


def _blobs_at(repo: Repo, path: str, runs: list[Record]) -> dict[str, str | None]:
    """各実行の時点での path の blob。分からなければ None。"""
    commits = sorted(
        {r.commit for r in runs if r.commit and path not in r.changed and not r.changed_truncated}
    )
    in_commit: dict[str, str] = {}
    if commits and "\n" not in path:
        out = _git(
            repo.root, "cat-file", "--batch-check=%(objectname) %(objecttype)",
            stdin="".join(f"{c}:{path}\n" for c in commits),
        )  # fmt: skip
        for commit, line in zip(commits, (out or "").splitlines(), strict=False):
            if line.endswith(" blob"):
                in_commit[commit] = line.split()[0]
    return {
        r.id: r.changed[path] if path in r.changed
        else None if r.changed_truncated else in_commit.get(r.commit or "")
        for r in runs
    }  # fmt: skip


def why(repo: Repo, path: str) -> list[Finding]:
    """path に関わる過去の失敗を、コマンドごとに 1 件へまとめて返す。未解消を先に並べる。"""
    current = _hash_files(repo, [path])[path] if repo.git else None
    findings = []
    for runs in _load_runs(repo, path).values():
        direct = [r for r in runs if any(f["path"] == path for f in r.failures)]
        related = [r for r in runs if r.exit_code != 0 and path in r.changed]
        hits = direct or related
        if not hits:
            continue
        blobs = _blobs_at(repo, path, runs)
        # いまの内容に対する最後の「判定できる」実行。別の箇所だけで失敗した実行は、
        # このファイルが通ったのか届かなかったのか分からないので使わない。
        status = STALE
        hit_ids = {r.id for r in hits}
        for r in runs:
            if current and blobs[r.id] == current and (r.exit_code == 0 or r.id in hit_ids):
                status = RESOLVED if r.exit_code == 0 else FAILING
                break
        findings.append(Finding(status, bool(direct), len(hits), hits[0]))
    order = {FAILING: 0, STALE: 1, RESOLVED: 2}
    findings.sort(key=lambda f: f.last.started_at, reverse=True)
    findings.sort(key=lambda f: (order[f.status], not f.direct))
    return findings


def relative_path(repo: Repo, raw: str, cwd: Path | None = None) -> str:
    """利用者が指定したパスを root からの相対パスにする（消えたファイルでもよい）。"""
    absolute = Path(os.path.normpath((cwd or Path.cwd()).resolve() / raw))
    try:
        return absolute.relative_to(repo.root).as_posix()
    except ValueError:
        raise LedgerError(f"このリポジトリの外のパスです: {raw}") from None
