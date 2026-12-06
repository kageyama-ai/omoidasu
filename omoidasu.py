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
  --extra DIR / "extra"                extra folders of *.md (added together)
  --label ROLE=TEXT / "labels"         roles: user, user_paste, assistant, assistant_tool, memory
  --strong WORD / "strong_words"       added to the built-in strong-word list
  --config FILE / OMOIDASU_CONFIG      default ~/.omoidasu/config.json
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

__version__ = "0.1.0"

T0 = time.time()
INGEST_BUDGET = 3.0     # seconds spent on indexing per recall run
TOTAL_BUDGET = 10.0     # stop adding context lines after this
CHUNK_VER = 2           # version of the note-chunking scheme (stored in src.pos for notes)
CHUNK = 1500            # chunk size (chars) for notes; never split inside a line
PIECE = 2000            # lines longer than this are split into pieces
REINFORCE_CAP = 1.5     # strength x recalls may grow to at most 1.5x the base strength
HEAD = 16               # chars kept from the head of a long line (ids, timestamps)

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

SR = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# "user" lines that are not the user's own words (agent notifications, command output ...)
NOT_USER = re.compile(r"\s*(<task-notification>|<local-command|<command-|\[Request interrupted|<bash-|<user-prompt-submit-hook>)")
# Copies are not indexed: *.bak*, editor backups.
COPY_RE = re.compile(r"\.bak|~$|\.orig$|\.swp$", re.I)
SKIP_DIRS = {"node_modules", "__pycache__", "venv", ".venv"}


# --------------------------------------------------------------------------- setup

def die(msg: str) -> None:
    print(f"omoidasu: {msg}", file=sys.stderr)
    sys.exit(2)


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


class Settings:
    def __init__(self, args: argparse.Namespace):
        cfg_path = Path(args.config or os.environ.get("OMOIDASU_CONFIG") or "~/.omoidasu/config.json").expanduser()
        cfg = {}
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                die(f"cannot read config {cfg_path}: {e}")
        elif args.config:
            die(f"config file not found: {cfg_path}")

        self.db = Path(args.db or os.environ.get("OMOIDASU_DB") or cfg.get("db") or "~/.omoidasu/kioku.db").expanduser()
        self.projects = Path(args.projects or cfg.get("projects") or "~/.claude/projects").expanduser()
        mem = args.memory or cfg.get("memory") or [str(self.projects / "*" / "memory" / "*.md")]
        self.memory_globs = [mem] if isinstance(mem, str) else list(mem)
        self.extra = [Path(p).expanduser() for p in list(cfg.get("extra") or []) + list(args.extra or [])]

        self.labels = dict(DEFAULT_LABELS)
        self.labels.update(cfg.get("labels") or {})
        for kv in args.label or []:
            if "=" not in kv:
                die(f"--label expects ROLE=TEXT (got {kv!r})")
            k, v = kv.split("=", 1)
            if k not in DEFAULT_LABELS:
                die(f"unknown role {k!r}; roles are: {', '.join(DEFAULT_LABELS)}")
            self.labels[k] = v

        words = DEFAULT_STRONG + list(cfg.get("strong_words") or []) + list(args.strong or [])
        self.strong = re.compile("|".join(re.escape(w) for w in words if w), re.I)


S: Settings  # set in main()


def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(db), timeout=5)
    c.execute("pragma journal_mode=wal")
    c.executescript("""
    create table if not exists ep(id integer primary key, ts text, who text, sess text, seq integer,
        kind text, strength real, recalls integer default 0, last_recall real, body text, uid text unique);
    create index if not exists ep_sess on ep(sess, seq);
    create virtual table if not exists ep_fts using fts5(body, content='ep', content_rowid='id', tokenize='trigram');
    create table if not exists src(path text primary key, pos integer, mtime real);
    """)
    return c


# --------------------------------------------------------------------------- encoding

def strength_of(who: str, text: str, kind: str) -> float:
    s = ROLE_STRENGTH["memory"] if kind == "semantic" else ROLE_STRENGTH.get(who, 1.0)
    if S.strong.search(text):
        s *= 1.5
    return s


def act_of(b: dict) -> str:
    """One line describing a tool call: what the assistant *did*, not only what it said."""
    name, i = b.get("name", ""), b.get("input") or {}
    if name in ("Bash", "PowerShell"):
        return f"[{name}] {i.get('description', '')}: {str(i.get('command', ''))[:300]}"
    if name in ("Edit", "Write", "Read", "NotebookEdit"):
        return f"[{name}] {i.get('file_path', '')}"
    if name in ("Grep", "Glob"):
        return f"[{name}] {i.get('pattern', '')} {i.get('path', '')}"
    if name in ("Agent", "Task"):
        return f"[{name}] {i.get('description', '')}: {str(i.get('prompt', ''))[:300]}"
    if name.startswith("mcp__"):
        return f"[{name.split('__')[-1]}] " + json.dumps(i, ensure_ascii=False)[:200]
    return f"[{name}]" if name else ""


def text_of(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")


def add(c, ts, who, sess, seq, kind, body, uid=None) -> bool:
    body = SR.sub("", body).strip()
    if len(body) < 2:
        return False
    if kind != "semantic":
        body = body[:4000]  # notes are already chunked
    uid = uid or f"{kind}:{ts}:{hashlib.md5(body.encode()).hexdigest()}"
    cur = c.execute("insert or ignore into ep(ts,who,sess,seq,kind,strength,body,uid) values(?,?,?,?,?,?,?,?)",
                    (ts, who, sess, seq, kind, strength_of(who, body, kind), body, uid))
    if not cur.rowcount:
        return False  # already remembered (e.g. copied into a resumed session)
    c.execute("insert into ep_fts(rowid, body) values(?,?)", (cur.lastrowid, body))
    return True


def ingest_jsonl(c, path: Path, deadline: float) -> bool:
    key = str(path)
    st = path.stat()
    row = c.execute("select pos from src where path=?", (key,)).fetchone()
    pos = row[0] if row else 0
    if pos >= st.st_size:
        return True
    sess = path.stem[:8]
    seq = c.execute("select coalesce(max(seq),0) from ep where sess=?", (sess,)).fetchone()[0]
    with open(path, "rb") as f:
        f.seek(pos)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # line still being written: next run
            pos += len(raw)
            if b'"type":"user"' not in raw and b'"type":"assistant"' not in raw:
                continue
            if b'"type":"user"' in raw[:400] and b'"tool_result"' in raw:
                continue  # tool output (images, long logs), not the user's words
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("isMeta") or d.get("isCompactSummary") or d.get("type") not in ("user", "assistant"):
                continue
            m = d.get("message") or {}
            ts = (d.get("timestamp") or "")[:16].replace("T", " ")  # UTC
            if d["type"] == "assistant":
                for k, b in enumerate(m.get("content") or []):
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        a = act_of(b)
                        if a and add(c, ts, "assistant_tool", sess, seq + 1, "episode", a, f"{d.get('uuid')}:{k}"):
                            seq += 1
            t = SR.sub("", text_of(m)).strip()
            if not t or NOT_USER.match(t):
                continue
            who = "user" if d["type"] == "user" else "assistant"
            if who == "user" and "<pasted_content" in t:
                who = "user_paste"
            if add(c, ts, who, sess, seq + 1, "episode", t, d.get("uuid")):
                seq += 1
            if time.time() > deadline:
                c.execute("insert or replace into src values(?,?,?)", (key, pos, st.st_mtime))
                return False
    c.execute("insert or replace into src values(?,?,?)", (key, pos, st.st_mtime))
    return True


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


def drop_semantic(c, sess: str) -> None:
    for i, b in c.execute("select id, body from ep where sess=? and kind='semantic'", (sess,)).fetchall():
        c.execute("insert into ep_fts(ep_fts, rowid, body) values('delete',?,?)", (i, b))
        c.execute("delete from ep where id=?", (i,))


def unique_files(paths) -> list[Path]:
    """Resolve symlinks/junctions and drop duplicates (a linked project folder is read once)."""
    seen, out = set(), []
    for p in paths:
        try:
            r = Path(p).resolve()
        except OSError:
            continue
        k = os.path.normcase(str(r))
        if k not in seen and r.is_file():
            seen.add(k)
            out.append(r)
    return out


def note_files() -> list[Path]:
    found = []
    for g in S.memory_globs:
        found += glob.glob(os.path.expanduser(g), recursive=True)
    for d in S.extra:
        if d.is_file():
            found.append(d)
        elif d.is_dir():
            for p in d.rglob("*.md"):
                rel = p.relative_to(d).parts[:-1]
                if not any(x in SKIP_DIRS or x.startswith(".") for x in rel):
                    found.append(p)
        else:
            print(f"omoidasu: --extra not found: {d}", file=sys.stderr)
    return [p for p in unique_files(found) if not COPY_RE.search(p.name)]


def ingest_notes(c, deadline: float) -> bool:
    # Notes whose file is gone are forgotten.
    for (sess,) in c.execute("select distinct sess from ep where kind='semantic'").fetchall():
        if not Path(sess).is_file():
            drop_semantic(c, sess)
            c.execute("delete from src where path=?", (sess,))
    for p in note_files():
        if time.time() > deadline:
            return False
        key = str(p)
        mt = p.stat().st_mtime
        row = c.execute("select mtime, pos from src where path=?", (key,)).fetchone()
        if row and row[0] >= mt and row[1] == CHUNK_VER:
            continue
        drop_semantic(c, key)
        try:
            body = p.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        ts = time.strftime("%Y-%m-%d %H:%M", time.gmtime(mt))
        for k, ch in enumerate(chunks_of(body)):
            add(c, ts, "memory", key, k, "semantic", p.name + "\n" + ch,
                f"semantic:{key}:{k}:{hashlib.md5(ch.encode()).hexdigest()}")
        c.execute("insert or replace into src values(?,?,?)", (key, CHUNK_VER, mt))
    return True


def ingest(c, budget: float) -> bool:
    deadline = time.time() + budget
    done = ingest_notes(c, deadline)
    c.commit()
    logs = unique_files(glob.glob(str(S.projects / "*" / "*.jsonl")))
    logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in logs:  # newest conversation first
        if time.time() > deadline:
            return False
        done = ingest_jsonl(c, p, deadline) and done
        c.commit()
    return done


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


def recall(c, words: list[str], n: int) -> list[tuple]:
    # Long words (3+ chars): walk the FTS index newest-first and score the newest 1500 hits (stops early).
    # Notes are few, so they are searched in full (old but strong memories are not lost).
    # Only short words (1-2 chars): trigram cannot index them; scan the newest 300k rows with LIKE.
    long_w = [w for w in words if len(w) >= 3]
    short_w = [w for w in words if len(w) < 3]
    base = ("select ep.id, ep.ts, ep.who, ep.sess, ep.seq, ep.kind, ep.strength, ep.recalls, ep.body, {bm} "
            "from {frm} where {cond}")
    rows = []
    if long_w:
        q = " AND ".join('"' + w.replace('"', '""') + '"' for w in long_w)
        extra = "".join(" and ep.body like ?" for _ in short_w)
        args = [q] + [f"%{w}%" for w in short_w]
        frm = "ep_fts join ep on ep.id = ep_fts.rowid"
        rows += c.execute(base.format(bm="bm25(ep_fts)", frm=frm, cond="ep_fts match ?" + extra)
                          + " order by ep_fts.rowid desc limit 1500", args).fetchall()
        rows += c.execute(base.format(bm="bm25(ep_fts)", frm=frm, cond="ep_fts match ? and ep.kind='semantic'" + extra)
                          + " order by bm25(ep_fts) limit 400", args).fetchall()
    else:
        top = c.execute("select coalesce(max(id),0) from ep").fetchone()[0]
        like = " and ".join("ep.body like ?" for _ in short_w)
        args = [top - 300000] + [f"%{w}%" for w in short_w]
        rows += c.execute(base.format(bm="-1.0", frm="ep", cond="ep.id > ? and " + like)
                          + " order by ep.id desc limit 600", args).fetchall()
        rows += c.execute(base.format(bm="-1.0", frm="ep", cond="ep.kind='semantic' and " + like), args[1:]).fetchall()
    seen, scored = set(), []
    lw = [w.lower() for w in short_w]
    for r in rows:
        i, ts, who, sess, seq, kind, st, rc, body, bm = r
        key = body[:300]  # the same text said again at another time
        if key in seen:
            continue
        seen.add(key)
        if long_w:
            cue = -bm if bm < 0 else 1.0
        else:  # short words: score by occurrences (note title line excluded)
            text = (body.split("\n", 1)[-1] if kind == "semantic" else body).lower()
            cue = sum(math.log1p(text.count(w)) for w in lw) or 0.1
        forget = (1 + age_days(ts)) ** -0.5 if kind == "episode" else 1.0
        scored.append((cue * forget * effective_strength(who, body, kind, st, rc), r))
    scored.sort(key=lambda x: -x[0])
    # At most 2 hits per (session, day, kind), so today's repetitions don't bury older memories.
    out, per = [], {}
    for _, r in scored:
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
    for r in hits:
        i, ts, who, sess, seq, kind, st, rc, body, bm = r
        if kind == "episode":
            e = utc_epoch(ts)  # logs are in UTC; show local time
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e)) if e is not None else ts
            print(f"[{when}] {S.labels.get(who, who)}({sess}): {snippet(body, words)}")
            if time.time() - T0 < TOTAL_BUDGET - 0.5:
                nbs = c.execute("select who, body from ep where sess=? and seq<? and who!='assistant_tool' "
                                "order by seq desc limit 1", (sess, seq)).fetchall()
                nbs += c.execute("select who, body from ep where sess=? and seq>? and who!='assistant_tool' "
                                 "order by seq limit 1", (sess, seq)).fetchall()
                for nw, nb in nbs:
                    print(f"    └ {S.labels.get(nw, nw)}: {snippet(nb, words, 70)}")
        else:
            ls = line_hits(body.split("\n", 1)[-1], words) or [snippet(body.split("\n", 1)[-1], words)]
            print(f"[{S.labels['memory']} {Path(sess).name}] {ls[0]}")
            for ln in ls[1:]:
                print(f"    ・{ln}")


# --------------------------------------------------------------------------- main

def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="omoidasu", description="Recall from Claude Code logs and memory notes (local, no API).")
    ap.add_argument("words", nargs="*", help="cue words (all must match)")
    ap.add_argument("--n", type=int, default=8, help="number of hits (default 8)")
    ap.add_argument("--build", action="store_true", help="index everything now (first run)")
    ap.add_argument("--db", help="database path (env OMOIDASU_DB; default ~/.omoidasu/kioku.db)")
    ap.add_argument("--projects", help="Claude Code projects folder (default ~/.claude/projects)")
    ap.add_argument("--memory", action="append", metavar="GLOB", help="glob of memory notes (repeatable; default <projects>/*/memory/*.md)")
    ap.add_argument("--extra", action="append", metavar="DIR", help="extra folder (or .md file) to index (repeatable)")
    ap.add_argument("--label", action="append", metavar="ROLE=TEXT", help="display name, e.g. user=Director assistant=Ai")
    ap.add_argument("--strong", action="append", metavar="WORD", help="extra strong word (repeatable)")
    ap.add_argument("--config", help="config JSON (env OMOIDASU_CONFIG; default ~/.omoidasu/config.json)")
    ap.add_argument("--version", action="version", version=f"omoidasu {__version__}")
    return ap.parse_intermixed_args(argv)


def main(argv=None) -> None:
    global S
    check_runtime()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    args = parse_args(argv)
    S = Settings(args)
    if not args.build and not args.words:
        parse_args(["--help"])
        return
    c = connect(S.db)
    if args.build:
        while not ingest(c, 600):
            print("... continuing", flush=True)
        print("indexed", c.execute("select count(*) from ep").fetchone()[0], "entries in", f"{time.time() - T0:.1f}s")
        if not args.words:
            return
    done = ingest(c, INGEST_BUDGET)
    hits = recall(c, args.words, args.n)
    reinforce(c, hits, time.time())
    show(c, hits, args.words)
    c.commit()
    tail = "" if done else " (index not fully caught up; continues next run)"
    print(f"--- {len(hits)} hits {time.time() - T0:.1f}s{tail}")


if __name__ == "__main__":
    main()
