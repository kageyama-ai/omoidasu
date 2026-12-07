#!/usr/bin/env python3
r"""omoidasu (思い出す) - local recall for Claude Code conversation logs.

Indexes your Claude Code conversation logs (~/.claude/projects/*/*.jsonl) and
memory notes (*/memory/*.md) into a local SQLite FTS5 (trigram) database, and
returns the matching utterances together with the surrounding scene, usually
within a few seconds. No AI, no API, no network: it does not use your quota.

Usage:
  python omoidasu.py <word> [word ...] [--n 8]   recall (new log lines are indexed first)
  python omoidasu.py --build                     index everything (first run; can take a while)
  python omoidasu.py <word> --extra <folder>     also index *.md files in <folder> (repeatable)
  python omoidasu.py --prune                     forget sessions whose log file was deleted

Modeled on human memory:
  encoding      : one utterance = one episode (time, who, session). User words and
                  "strong" words (promise, never, remember, 約束, 忘れ ...) are encoded stronger.
  semantic mem. : memory notes (*.md) live in the same index, stronger than episodes.
  recall        : cue match (BM25) x forgetting curve (power law over days)
                  x encoding strength x times recalled.
  context       : the utterance right before/after the hit (same session) is shown too.
  reconsolidation: recalled episodes get a little stronger (capped).
  ingestion     : no daemon, no hook. Each run reads only what was appended to the logs
                  since last time (3 s budget; the rest continues next run).

Settings (command line > environment > config file > default):
  --db / OMOIDASU_DB / "db"            default ~/.omoidasu/kioku.db
  --projects / "projects"              default ~/.claude/projects
  --memory GLOB / "memory"             default <projects>/*/memory/*.md
  --extra DIR / "extra"                extra folders (or .md files); config and CLI are added together
  --label ROLE=TEXT ... / "labels"     roles: user, user_paste, assistant, assistant_tool, memory
  --strong WORD / "strong_words"       added to the built-in strong-word list
  --config FILE / OMOIDASU_CONFIG      default ~/.omoidasu/config.json
Relative paths in the config file are relative to the config file's folder.
"""
from __future__ import annotations

import argparse
import calendar
import glob
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

__version__ = "0.2.0"

T0 = time.time()
INGEST_BUDGET = 3.0     # seconds spent on indexing per recall run
NOTE_SHARE = 0.5        # notes may use at most this share of the budget (logs get the rest)
TOTAL_BUDGET = 10.0     # stop adding context lines after this
CHUNK_VER = 2           # version of the note-chunking scheme (stored in src.pos for notes)
CHUNK = 1500            # chunk size (chars) for notes; never split inside a line
PIECE = 2000            # lines longer than this are split into pieces
REINFORCE_CAP = 1.5     # strength x recalls may grow to at most 1.5x the base strength
HEAD = 16               # chars kept from the head of a long line (ids, timestamps)
MAX_LINE = 16 << 20     # log lines longer than this (bytes) are skipped
MAX_NOTE = 2 << 20      # notes larger than this (bytes) are skipped
DEFAULT_HOME = Path("~/.omoidasu").expanduser()

# Built-in "strong" words: utterances containing them are encoded 1.5x stronger.
DEFAULT_STRONG = [
    # Japanese
    "約束", "正解", "決め", "忘れ", "やめろ", "するな", "しろ", "直せ", "作れ", "やれ",
    "絶対", "大事", "好き", "なんで", "だめ", "違う", "覚え",
    # English
    "promise", "remember", "forget", "never", "always", "must", "don't", "do not",
    "important", "wrong", "correct", "decided", "decision", "stop it", "why",
]

# Encoding strength by role.
ROLE_STRENGTH = {"user": 2.0, "user_paste": 1.0, "assistant": 1.0, "assistant_tool": 0.7, "memory": 3.0}
DEFAULT_LABELS = {
    "user": "user",
    "user_paste": "user (pasted)",
    "assistant": "assistant",
    "assistant_tool": "assistant (tool)",
    "memory": "memory",
}
LABEL_RE = re.compile(r"^(%s)=" % "|".join(DEFAULT_LABELS))

SR = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# "user" lines that are not the user's own words (agent notifications, command output ...)
NOT_USER = re.compile(r"\s*(<task-notification>|<local-command|<command-|\[Request interrupted|<bash-|<user-prompt-submit-hook>)")
# Copies are not indexed: *.bak*, editor backups.
COPY_RE = re.compile(r"\.bak|~$|\.orig$|\.swp$", re.I)
SKIP_DIRS = {"node_modules", "__pycache__", "venv", ".venv"}

# Common secret shapes masked before indexing conversation text and tool calls.
REDACTED = "[REDACTED]"
SECRET_RES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}|\bhf_[A-Za-z0-9]{30,}|\bnpm_[A-Za-z0-9]{36}"),
]
SECRET_KEEP_RES = [  # (pattern, kept group): keep the key name, mask the value
    re.compile(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"""(?ix)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|auth)["']?\s*[=:]\s*)
                   (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:bearer\s+)?[^\s"'&,;}]+)"""),
    re.compile(r"(?i)((?<![\w-])--?(?:password|passwd|token|access-token|secret|api-key|apikey)[ =])[^\s|;&]+"),
    re.compile(r"(://[^/\s:@]+:)[^@\s/]+(?=@)"),
]

# Terminal control sequences and bidi overrides are removed before printing.
CTRL_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?|[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩]")


# --------------------------------------------------------------------------- setup

def die(msg: str) -> None:
    print(f"omoidasu: {msg}", file=sys.stderr)
    sys.exit(2)


def warn(msg: str) -> None:
    print(f"omoidasu: {msg}", file=sys.stderr)


def check_runtime() -> None:
    if sys.version_info < (3, 10):
        die("Python 3.10 or newer is required (found %d.%d)." % sys.version_info[:2])
    if sqlite3.sqlite_version_info < (3, 34, 0):
        die(f"SQLite 3.34 or newer is required for the FTS5 trigram tokenizer "
            f"(this Python has SQLite {sqlite3.sqlite_version}). Use a newer Python build.")
    try:
        sqlite3.connect(":memory:").execute("create virtual table t using fts5(x, tokenize='trigram')")
    except sqlite3.Error as e:
        die(f"This Python's SQLite has no FTS5 trigram support ({e}). Use the python.org or a recent distro build.")


def glob_root(pattern: str) -> Path:
    """The fixed (non-wildcard) leading part of a glob pattern."""
    parts = []
    for part in Path(pattern).parts:
        if glob.has_magic(part):
            break
        parts.append(part)
    return Path(*parts) if parts else Path(".")


class Settings:
    def __init__(self, args: argparse.Namespace, labels_cli: list[str]):
        explicit = args.config or os.environ.get("OMOIDASU_CONFIG")
        cfg_path = Path(explicit or DEFAULT_HOME / "config.json").expanduser()
        cfg = {}
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                warn(f"cannot read config {cfg_path} ({e}); using defaults")
                cfg = {}
            if not isinstance(cfg, dict):
                warn(f"config {cfg_path} is not a JSON object; using defaults")
                cfg = {}
        elif explicit:
            die(f"config file not found: {cfg_path}")
        base = cfg_path.parent

        def cfg_path_of(v: str) -> str:
            p = Path(v).expanduser()
            return str(p if p.is_absolute() else base / p)

        def cfg_str(key: str) -> str | None:
            v = cfg.get(key)
            if v is None:
                return None
            if isinstance(v, str) and v.strip():
                return cfg_path_of(v)
            warn(f"config: '{key}' must be a string; using the default")
            return None

        def cfg_list(key: str, paths: bool) -> list[str]:
            v = cfg.get(key)
            if v is None:
                return []
            if isinstance(v, str):
                v = [v]
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                return [cfg_path_of(x) if paths else x for x in v if x.strip()]
            warn(f"config: '{key}' must be a string or a list of strings; ignored")
            return []

        self.db = Path(args.db or os.environ.get("OMOIDASU_DB") or cfg_str("db") or DEFAULT_HOME / "kioku.db").expanduser()
        self.projects = Path(args.projects or cfg_str("projects") or "~/.claude/projects").expanduser()
        self.all_projects = args.all_projects
        self.redactions = 0
        mem = args.memory or cfg_list("memory", True)
        if mem:  # user globs: the root is the fixed leading part of each pattern
            self.memory = [(os.path.expanduser(g), glob_root(os.path.expanduser(g))) for g in mem]
        else:
            self.memory = [(os.path.join(glob.escape(str(self.projects)), "*", "memory", "*.md"), self.projects)]
        self.extra = [Path(p).expanduser() for p in cfg_list("extra", True) + list(args.extra or [])]

        self.labels = dict(DEFAULT_LABELS)
        lab = cfg.get("labels")
        if isinstance(lab, dict):
            for k, v in lab.items():
                if k in DEFAULT_LABELS and isinstance(v, str):
                    self.labels[k] = v
                else:
                    warn(f"config: ignored label {k!r}")
        elif lab is not None:
            warn("config: 'labels' must be an object like {\"user\": \"me\"}; ignored")
        for kv in labels_cli:
            k, v = kv.split("=", 1)
            self.labels[k] = v

        words = DEFAULT_STRONG + cfg_list("strong_words", False) + list(args.strong or [])
        self.strong = re.compile("|".join(re.escape(w) for w in words if w), re.I)


S: Settings  # set in main()


def secure(db: Path, created_dir: bool) -> None:
    """POSIX: the index holds your conversations -> folder 0700, files 0600. Elsewhere: no-op."""
    if os.name != "posix":
        return
    if created_dir or db.parent == DEFAULT_HOME:
        try:
            os.chmod(db.parent, 0o700)
        except OSError as e:
            warn(f"could not restrict {db.parent}: {e}")
    for suf in ("", "-wal", "-shm", "-journal"):
        p = Path(str(db) + suf)
        try:
            if p.exists():
                os.chmod(p, 0o600)
        except OSError as e:
            warn(f"could not restrict {p}: {e}")


ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def bigram_tokens(body: str) -> str:
    # SQLite LIKE folds only ASCII and stops at NUL. Hex keeps punctuation literal.
    text = body.partition("\0")[0].translate(ASCII_FOLD)
    pairs = {text[i:i + 2] for i in range(len(text) - 1)}
    return " ".join(pair.encode().hex() for pair in pairs)


def ensure_bigram_index(c):
    exists = "select 1 from sqlite_master where name='ep_bigram'"
    if c.execute(exists).fetchone():
        return
    with c:
        c.execute("begin immediate")
        if c.execute(exists).fetchone():  # another opener finished first
            return
        c.execute("""create virtual table ep_bigram using fts5(
            tokens, content='', tokenize='ascii', detail=none, columnsize=0)""")
        entries = c.execute("select id, body from ep")
        c.executemany("insert into ep_bigram(rowid,tokens) values(?,?)",
                      ((i, bigram_tokens(body)) for i, body in entries))


def connect(db: Path) -> sqlite3.Connection:
    created = not db.parent.exists()
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.umask(0o077)  # files SQLite creates later (-wal, -shm) are private too
    c = sqlite3.connect(str(db), timeout=5)
    c.execute("pragma journal_mode=wal")
    c.executescript("""
    create table if not exists ep(id integer primary key, ts text, who text, sess text, seq integer,
        kind text, strength real, recalls integer default 0, last_recall real, body text, uid text unique);
    create index if not exists ep_sess on ep(sess, seq);
    create virtual table if not exists ep_fts using fts5(body, content='ep', content_rowid='id', tokenize='trigram');
    create table if not exists src(path text primary key, pos integer, mtime real);
    """)
    secure(db, created)
    ensure_bigram_index(c)
    return c


# --------------------------------------------------------------------------- encoding

def strength_of(who: str, text: str, kind: str) -> float:
    s = ROLE_STRENGTH["memory"] if kind == "semantic" else ROLE_STRENGTH.get(who, 1.0)
    if S.strong.search(text):
        s *= 1.5
    return s


def redact(s: str) -> str:
    for r in SECRET_RES:
        s, count = r.subn(REDACTED, s)
        S.redactions += count

    def mask_value(m):
        value = m.group(0)[len(m.group(1)):]
        if REDACTED not in value:
            S.redactions += 1
        return m.group(1) + REDACTED

    for r in SECRET_KEEP_RES:
        s = r.sub(mask_value, s)
    return s


def act_of(b: dict) -> str:
    """One line describing a tool call: what the assistant *did*, not only what it said. Secrets are masked."""
    name = b.get("name") if isinstance(b.get("name"), str) else ""
    i = b.get("input") if isinstance(b.get("input"), dict) else {}

    def f(k: str, n: int = 300) -> str:
        return redact(str(i.get(k, "")))[:n]
    if name in ("Bash", "PowerShell"):
        return f"[{name}] {f('description')}: {f('command')}"
    if name in ("Edit", "Write", "Read", "NotebookEdit"):
        return f"[{name}] {f('file_path')}"
    if name in ("Grep", "Glob"):
        return f"[{name}] {f('pattern')} {f('path')}"
    if name in ("Agent", "Task"):
        return f"[{name}] {f('description')}: {f('prompt')}"
    if name.startswith("mcp__"):
        return f"[{name.split('__')[-1]}] " + redact(json.dumps(i, ensure_ascii=False))[:200]
    return f"[{name}]" if name else ""


def text_of(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if not isinstance(c, list):
        return ""
    return "\n".join(b["text"] for b in c
                     if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


def add(c, ts, who, sess, seq, kind, body, uid=None) -> bool:
    body = SR.sub("", body).strip()
    if len(body) < 2:
        return False
    if kind != "semantic":
        body = body[:4000]  # notes are already chunked
    uid = uid or f"{kind}:{sess}:{ts}:{hashlib.md5(body.encode()).hexdigest()}"
    cur = c.execute("insert or ignore into ep(ts,who,sess,seq,kind,strength,body,uid) values(?,?,?,?,?,?,?,?)",
                    (ts, who, sess, seq, kind, strength_of(who, body, kind), body, uid))
    if not cur.rowcount:
        return False  # already remembered (e.g. copied into a resumed session)
    c.execute("insert into ep_fts(rowid, body) values(?,?)", (cur.lastrowid, body))
    c.execute("insert into ep_bigram(rowid,tokens) values(?,?)", (cur.lastrowid, bigram_tokens(body)))
    return True


def ingest_line(c, raw: bytes, sess: str, seq: int) -> int:
    """Index one log line; returns the new sequence number. Unexpected shapes are skipped."""
    if b'"type":"user"' not in raw and b'"type":"assistant"' not in raw:
        return seq
    if b'"type":"user"' in raw[:400] and b'"tool_result"' in raw:
        return seq  # tool output (images, long logs), not the user's words
    d = json.loads(raw)
    if not isinstance(d, dict) or d.get("type") not in ("user", "assistant"):
        return seq
    if d.get("isMeta") or d.get("isCompactSummary"):
        return seq
    m = d.get("message")
    if not isinstance(m, dict):
        return seq
    ts = d.get("timestamp")
    ts = ts[:16].replace("T", " ") if isinstance(ts, str) else ""  # UTC
    uuid = d.get("uuid") if isinstance(d.get("uuid"), str) else None
    if d["type"] == "assistant" and isinstance(m.get("content"), list):
        for k, b in enumerate(m["content"]):
            if isinstance(b, dict) and b.get("type") == "tool_use":
                a = act_of(b)
                if a and add(c, ts, "assistant_tool", sess, seq + 1, "episode", a, f"{uuid}:{k}" if uuid else None):
                    seq += 1
    t = SR.sub("", text_of(m)).strip()
    if not t or NOT_USER.match(t):
        return seq
    who = "user" if d["type"] == "user" else "assistant"
    if who == "user" and "<pasted_content" in t:
        who = "user_paste"
    if add(c, ts, who, sess, seq + 1, "episode", redact(t), uuid):
        seq += 1
    return seq


def ingest_jsonl(c, path: Path, deadline: float) -> bool:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        return True
    row = c.execute("select pos from src where path=?", (key,)).fetchone()
    pos = row[0] if row else 0
    if pos >= st.st_size:
        return True
    sess = path.stem  # full session id (shown shortened)
    seq = c.execute("select coalesce(max(seq),0) from ep where sess=?", (sess,)).fetchone()[0]
    finished = True
    try:
        with open(path, "rb") as f:
            f.seek(pos)
            while True:
                if time.time() > deadline:
                    finished = False
                    break
                raw = f.readline(MAX_LINE + 1)
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    if len(raw) <= MAX_LINE:
                        break  # line still being written: next run
                    pos += len(raw)  # oversized line: skip to its end
                    while time.time() <= deadline:
                        chunk = f.readline(1 << 20)
                        pos += len(chunk)
                        if not chunk or chunk.endswith(b"\n"):
                            break
                    continue
                pos += len(raw)
                try:
                    seq = ingest_line(c, raw, sess, seq)
                except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                    continue  # malformed line: skip it, keep going
    except OSError:
        pass
    c.execute("insert or replace into src values(?,?,?)", (key, pos, st.st_mtime))
    return finished


def chunks_of(body: str) -> list[str]:
    """Split on line boundaries into ~CHUNK-char chunks; lines longer than PIECE are split."""
    out, cur, n = [], [], 0
    for line in body.split("\n"):
        pieces = [line[k:k + PIECE] for k in range(0, len(line), PIECE)] or [""]
        for pc in pieces:
            if cur and n + len(pc) > CHUNK:
                out.append("\n".join(cur))
                cur, n = [], 0
            cur.append(pc)
            n += len(pc) + 1
    if cur:
        out.append("\n".join(cur))
    return [x for x in out if x.strip()]


def drop_rows(c, sess: str, kind: str) -> int:
    rows = c.execute("select id, body from ep where sess=? and kind=?", (sess, kind)).fetchall()
    for i, b in rows:
        c.execute("insert into ep_bigram(ep_bigram,rowid,tokens) values('delete',?,?)", (i, bigram_tokens(b)))
        c.execute("insert into ep_fts(ep_fts, rowid, body) values('delete',?,?)", (i, b))
        c.execute("delete from ep where id=?", (i,))
    return len(rows)


def is_link(p: Path) -> bool:
    return p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p))


def inside(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def safe_files(paths, root: Path, seen: set) -> list[Path]:
    """Real files under root only: links that point outside root are not followed; duplicates dropped."""
    try:
        root_r = root.resolve()
    except OSError:
        return []
    out = []
    for p in paths:
        p = Path(p)
        try:
            if p.is_symlink():
                continue
            r = p.resolve()
            if not inside(r, root_r) or not r.is_file():
                continue
        except OSError:
            continue
        k = os.path.normcase(str(r))
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def walk_md(root: Path, deadline: float) -> tuple[list[str], bool]:
    found = []
    for d, dirs, files in os.walk(root, followlinks=False):
        if time.time() > deadline:
            return found, False
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".") and not is_link(Path(d) / x)]
        found += [os.path.join(d, f) for f in files if f.lower().endswith(".md")]
    return found, True


def note_files(deadline: float) -> tuple[list[Path], bool]:
    seen, out, complete = set(), [], True
    for pattern, root in S.memory:
        out += safe_files(glob.glob(pattern, recursive=True), root, seen)
    for d in S.extra:
        if d.is_file() and not is_link(d):
            if d.suffix.lower() == ".md":
                out += safe_files([d], d.parent, seen)
            else:
                warn(f"--extra takes folders or .md files: {d}")
        elif d.is_dir():
            found, ok = walk_md(d, deadline)
            complete = complete and ok
            out += safe_files(found, d, seen)
        else:
            warn(f"--extra not found: {d}")
    return [p for p in out if not COPY_RE.search(p.name)], complete


def ingest_notes(c, deadline: float) -> bool:
    # Notes whose file is gone are forgotten.
    for (sess,) in c.execute("select distinct sess from ep where kind='semantic'").fetchall():
        if not Path(sess).is_file():
            drop_rows(c, sess, "semantic")
            c.execute("delete from src where path=?", (sess,))
    files, done = note_files(deadline)
    for p in files:
        if time.time() > deadline:
            return False
        key = str(p)
        try:
            st = p.stat()
        except OSError:
            continue
        row = c.execute("select mtime, pos from src where path=?", (key,)).fetchone()
        if row and row[0] >= st.st_mtime and row[1] == CHUNK_VER:
            continue
        drop_rows(c, key, "semantic")
        c.execute("insert or replace into src values(?,?,?)", (key, CHUNK_VER, st.st_mtime))
        if st.st_size > MAX_NOTE:
            warn(f"skipped (larger than {MAX_NOTE >> 20} MB): {p}")
            continue
        try:
            body = p.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        ts = time.strftime("%Y-%m-%d %H:%M", time.gmtime(st.st_mtime))
        for k, ch in enumerate(chunks_of(body)):
            add(c, ts, "memory", key, k, "semantic", p.name + "\n" + ch,
                f"semantic:{key}:{k}:{hashlib.md5(ch.encode()).hexdigest()}")
    return done


def log_files() -> list[Path]:
    logs = safe_files(glob.glob(os.path.join(glob.escape(str(S.projects)), "*", "*.jsonl")), S.projects, set())

    def mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(logs, key=mtime, reverse=True)


def ingest(c, budget: float) -> bool:
    start = time.time()
    deadline = start + budget
    done = ingest_notes(c, start + budget * NOTE_SHARE)
    c.commit()
    for p in log_files():  # newest conversation first
        if time.time() > deadline:
            return False
        done = ingest_jsonl(c, p, deadline) and done
        c.commit()
    return done


def prune(c) -> None:
    """Forget sessions whose log file no longer exists, then re-read the remaining logs."""
    paths = [p for (p,) in c.execute("select path from src where path like '%.jsonl'").fetchall()]
    alive = {Path(p).stem for p in paths if Path(p).is_file()}
    n, files = 0, 0
    for p in paths:
        if Path(p).is_file():
            continue
        files += 1
        if Path(p).stem not in alive:
            n += drop_rows(c, Path(p).stem, "episode")
        c.execute("delete from src where path=?", (p,))
    # Copies of the dropped messages in other (resumed) logs were skipped as duplicates; read logs again.
    c.execute("update src set pos=0 where path like '%.jsonl'")
    c.commit()
    print(f"pruned {n} entries from {files} missing log files; re-reading the remaining logs", flush=True)


# --------------------------------------------------------------------------- recall

def utc_epoch(ts: str) -> float | None:
    try:
        return calendar.timegm(time.strptime(ts, "%Y-%m-%d %H:%M"))
    except (ValueError, OverflowError):
        return None


def age_days(ts: str) -> float:
    e = utc_epoch(ts)
    return 30.0 if e is None else max(0.0, (time.time() - e) / 86400)


def effective_strength(who, body, kind, st, rc) -> float:
    """strength x recalls, capped at REINFORCE_CAP x the base strength (so frequent hits don't take over)."""
    base = strength_of(who, body, kind)
    return base * min(st / base * (1 + math.log1p(rc)), REINFORCE_CAP)


def like(w: str) -> str:
    return "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def current_sessions(c) -> set[str]:
    if S.all_projects:
        return set()
    cwd = Path.cwd()
    root = S.projects.resolve()
    # Claude Code uses a sanitized absolute working directory as the project name.
    # Prefer the nearest indexed project when invoked from a subdirectory.
    folders = [root / re.sub(r"[^A-Za-z0-9]", "-", str(p)) for p in (cwd, *cwd.parents)]
    by_folder = {}
    for (path,) in c.execute("select path from src where path like '%.jsonl'"):
        log = Path(path)
        by_folder.setdefault(log.parent, set()).add(log.stem)
    return next((by_folder[p] for p in folders if p in by_folder), set())


def recall(c, words: list[str], n: int) -> list[tuple]:
    # Long words (3+ chars): walk the FTS index newest-first and score the newest 1500 hits (stops early).
    # Notes are few, so they are searched in full (old but strong memories are not lost).
    # Two-character cues walk the bigram index newest-first, with a separate pass for notes.
    long_w = [w for w in words if len(w) >= 3]
    short_w = [w for w in words if len(w) < 3]
    base = ("select ep.id, ep.ts, ep.who, ep.sess, ep.seq, ep.kind, ep.strength, ep.recalls, ep.body, {bm} "
            "from {frm} where {cond}")
    lk = "ep.body like ? escape '\\'"
    rows = []
    if long_w:
        q = " AND ".join('"' + w.replace('"', '""') + '"' for w in long_w)
        extra = "".join(" and " + lk for _ in short_w)
        args = [q] + [like(w) for w in short_w]
        frm = "ep_fts join ep on ep.id = ep_fts.rowid"
        rows += c.execute(base.format(bm="bm25(ep_fts)", frm=frm, cond="ep_fts match ?" + extra)
                          + " order by ep_fts.rowid desc limit 1500", args).fetchall()
        rows += c.execute(base.format(bm="bm25(ep_fts)", frm=frm, cond="ep_fts match ? and ep.kind='semantic'" + extra)
                          + " order by bm25(ep_fts) limit 400", args).fetchall()
    elif any(len(w) == 2 for w in short_w):
        pairs = [bigram_tokens(w) for w in short_w if len(w) == 2]
        singles = [w for w in short_w if len(w) == 1]
        frm = "ep_bigram join ep on ep.id = ep_bigram.rowid"
        cond = "ep_bigram match ?" + "".join(" and " + lk for _ in singles)
        args = [" AND ".join(pairs)] + [like(w) for w in singles]
        # Use the same candidate budget as trigram recall. One extra hit detects
        # overflow without counting every posting or scoring every match.
        limit = 1500
        rows = c.execute(base.format(bm="-1.0", frm=frm, cond=cond)
                         + " order by ep_bigram.rowid desc limit ?", [*args, limit + 1]).fetchall()
        if len(rows) > limit:
            rows.pop()
            # Notes keep their full history even for common cues. Search them
            # directly to avoid walking all matching episode postings again.
            note_cond = "ep.kind='semantic'" + "".join(" and " + lk for _ in short_w)
            notes = c.execute(base.format(bm="-1.0", frm="ep", cond=note_cond),
                              [like(w) for w in short_w])
            candidates = {row[0]: row for row in rows}
            candidates.update((row[0], row) for row in notes)
            rows = [candidates[i] for i in sorted(candidates, reverse=True)]
    else:
        top = c.execute("select coalesce(max(id),0) from ep").fetchone()[0]
        cond = " and ".join(lk for _ in short_w)
        args = [top - 300000] + [like(w) for w in short_w]
        rows += c.execute(base.format(bm="-1.0", frm="ep", cond="ep.id > ? and " + cond)
                          + " order by ep.id desc limit 600", args).fetchall()
        rows += c.execute(base.format(bm="-1.0", frm="ep", cond="ep.kind='semantic' and " + cond), args[1:]).fetchall()
    seen, scored = set(), []
    local = current_sessions(c)
    decay = {}
    lw = [w.lower() for w in short_w]
    for r in rows:
        i, ts, who, sess, seq, kind, st, rc, body, bm = r
        key = body[:300]  # the same text said again at another time
        is_local = kind == "episode" and sess in local
        # A local copy can compete with the first copy on score.
        if key in seen and not is_local:
            continue
        seen.add(key)
        if long_w:
            cue = -bm if bm < 0 else 1.0
        else:  # short words: score by occurrences (note title line excluded)
            text = (body.split("\n", 1)[-1] if kind == "semantic" else body).lower()
            cue = sum(math.log1p(text.count(w)) for w in lw) or 0.1
        if kind == "episode" and ts not in decay:
            decay[ts] = (1 + age_days(ts)) ** -0.5
        forget = decay[ts] if kind == "episode" else 1.0
        bonus = 1.05 if is_local else 1.0
        scored.append((cue * forget * effective_strength(who, body, kind, st, rc) * bonus, r))
    scored.sort(key=lambda x: -x[0])
    # At most 2 hits per (session, day, kind), so today's repetitions don't bury older memories.
    out, per = [], {}
    seen.clear()
    for _, r in scored:
        key = r[8][:300]
        if key in seen:
            continue
        seen.add(key)
        k = (r[3], r[1][:10], r[5])
        if per.get(k, 0) >= 2:
            continue
        per[k] = per.get(k, 0) + 1
        out.append(r)
        if len(out) >= n:
            break
    return out


def reinforce(c, hits, now: float) -> None:
    for r in hits:
        i, ts, who, sess, seq, kind, st, rc, body, bm = r
        cap = strength_of(who, body, kind) * REINFORCE_CAP
        c.execute("update ep set recalls = recalls + 1, last_recall = ?, strength = min(max(strength, ?), strength * 1.05) "
                  "where id = ?", (now, cap, i))


def clean(s: str) -> str:
    return CTRL_RE.sub(" ", s)


def first_pos(text: str, words: list[str]) -> int:
    t = text.lower()
    ks = [t.find(w.lower()) for w in words]
    ks = [k for k in ks if k >= 0]
    return min(ks) if ks else -1


def line_hits(body: str, words: list[str], most: int = 4, width: int = 60) -> list[str]:
    """Notes: show the lines that contain the words (lines with all words first), cut around the word."""
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    hit = [(sum(w.lower() in ln.lower() for w in words), k, ln) for k, ln in enumerate(lines)]
    hit = [h for h in hit if h[0]]
    hit.sort(key=lambda h: (-h[0], h[1]))
    out = []
    for _, _, ln in hit[:most]:
        if len(ln) <= width * 2:
            out.append(ln)
            continue
        k = first_pos(ln, words)
        s = max(HEAD, k - 20)  # keep the head of the line (ids, dates), then show from just before the word
        out.append(ln[:HEAD] + ("…" if s > HEAD else "") + ln[s:k + width * 2] + ("…" if len(ln) > k + width * 2 else ""))
    return out


def snippet(body: str, words: list[str], width: int = 110) -> str:
    b = body.replace("\n", " ")
    s = max(0, first_pos(b, words) - 30)
    return ("…" if s else "") + b[s:s + width] + ("…" if len(b) > s + width else "")


def show(c, hits, words: list[str]) -> None:
    def lab(who: str) -> str:
        return clean(S.labels.get(who, who))
    for r in hits:
        i, ts, who, sess, seq, kind, st, rc, body, bm = r
        if kind == "episode":
            e = utc_epoch(ts)  # logs are in UTC; show local time
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e)) if e is not None else ts
            print(clean(f"[{when}] ") + f"{lab(who)}({clean(sess[:8])}): {clean(snippet(body, words))}")
            if time.time() - T0 < TOTAL_BUDGET - 0.5:
                nbs = c.execute("select who, body from ep where sess=? and seq<? and who!='assistant_tool' "
                                "order by seq desc limit 1", (sess, seq)).fetchall()
                nbs += c.execute("select who, body from ep where sess=? and seq>? and who!='assistant_tool' "
                                 "order by seq limit 1", (sess, seq)).fetchall()
                for nw, nb in nbs:
                    print(f"    └ {lab(nw)}: {clean(snippet(nb, words, 70))}")
        else:
            text = body.split("\n", 1)[-1]
            ls = line_hits(text, words) or [snippet(text, words)]
            print(f"[{lab('memory')} {clean(Path(sess).name)}] {clean(ls[0])}")
            for ln in ls[1:]:
                print(f"    ・{clean(ln)}")


# --------------------------------------------------------------------------- main

def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="omoidasu", description="Recall from Claude Code logs and memory notes (local, no API).")
    ap.add_argument("words", nargs="*", help="cue words (all must match)")
    ap.add_argument("--n", type=int, default=8, help="number of hits (default 8)")
    ap.add_argument("--build", action="store_true", help="index everything now (first run)")
    ap.add_argument("--all-projects", action="store_true", help="disable the current project's ranking bonus")
    ap.add_argument("--prune", action="store_true", help="forget sessions whose log file was deleted, then re-read logs")
    ap.add_argument("--db", help="database path (env OMOIDASU_DB; default ~/.omoidasu/kioku.db)")
    ap.add_argument("--projects", help="Claude Code projects folder (default ~/.claude/projects)")
    ap.add_argument("--memory", action="append", metavar="GLOB", help="glob of memory notes (repeatable; default <projects>/*/memory/*.md)")
    ap.add_argument("--extra", action="append", metavar="DIR", help="extra folder or .md file to index (repeatable)")
    ap.add_argument("--label", action="extend", nargs="+", metavar="ROLE=TEXT",
                    help="display names, e.g. --label user=わたし assistant=Claude")
    ap.add_argument("--strong", action="append", metavar="WORD", help="extra strong word (repeatable)")
    ap.add_argument("--config", help="config JSON (env OMOIDASU_CONFIG; default ~/.omoidasu/config.json)")
    ap.add_argument("--version", action="version", version=f"omoidasu {__version__}")
    return ap


def main(argv=None) -> None:
    global S
    check_runtime()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    ap = make_parser()
    args = ap.parse_intermixed_args(argv)
    # --label takes several ROLE=TEXT values; anything else after it is a cue word.
    labels = [x for x in args.label or [] if LABEL_RE.match(x)]
    words = [w.strip() for w in list(args.words) + [x for x in args.label or [] if not LABEL_RE.match(x)]]
    if any(not w for w in words):
        warn("empty cue word")
        ap.print_usage(sys.stderr)
        sys.exit(2)
    if args.n < 1:
        die("--n must be 1 or more")
    S = Settings(args, labels)
    if not (args.build or args.prune or words):
        ap.print_help()
        sys.exit(2)
    c = connect(S.db)
    if args.prune:
        prune(c)
    if args.build or args.prune:
        while not ingest(c, 600):
            print("... continuing", flush=True)
        print("indexed", c.execute("select count(*) from ep").fetchone()[0], "entries in", f"{time.time() - T0:.1f}s")
        if args.build:
            print(f"redacted {S.redactions} secret occurrences during ingestion")
        if not words:
            return
    done = ingest(c, INGEST_BUDGET)
    hits = recall(c, words, args.n)
    reinforce(c, hits, time.time())
    show(c, hits, words)
    c.commit()
    tail = "" if done else " (index not fully caught up; continues next run)"
    print(f"--- {len(hits)} hits {time.time() - T0:.1f}s{tail}")


if __name__ == "__main__":
    main()
