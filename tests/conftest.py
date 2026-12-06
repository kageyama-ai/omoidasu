"""Test helpers: made-up Claude Code logs and memory notes in a temporary folder.

Nothing here reads real logs: HOME/USERPROFILE point into the temporary folder, and
--db / --projects / --config are always passed explicitly.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid as uuidlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "omoidasu.py"


def ts(days_ago: float = 0.0, minutes: int = 0) -> str:
    """A Claude Code style UTC timestamp, `days_ago` days before now (+ minutes)."""
    t = datetime.now(timezone.utc) - timedelta(days=days_ago) + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def line(obj) -> str:
    # Claude Code writes compact JSON; omoidasu looks for '"type":"user"' without spaces.
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def msg(kind: str, content, when: str | None = None, **extra) -> dict:
    d = {
        "type": kind,
        "uuid": str(uuidlib.uuid4()),
        "timestamp": when or ts(),
        "message": {"role": kind, "content": content},
    }
    d.update(extra)
    return d


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.home = tmp / "home"
        self.home.mkdir()
        self.projects = tmp / "projects"
        self.db = tmp / "index" / "kioku.db"
        self.config = tmp / "config.json"
        self.config.write_text("{}", encoding="utf-8")

    def log(self, records, project: str = "proj-a", session: str | None = None, raw_tail: str = "") -> Path:
        """Write a session log. `records` are dicts (dumped compactly) or raw strings (written as is)."""
        d = self.projects / project
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{session or uuidlib.uuid4()}.jsonl"
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            for r in records:
                f.write((r if isinstance(r, str) else line(r)) + "\n")
            f.write(raw_tail)
        return p

    def note(self, name: str, text: str, project: str = "proj-a") -> Path:
        d = self.projects / project / "memory"
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_text(text, encoding="utf-8")
        return p

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("OMOIDASU_")}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, str(SCRIPT), *args,
               "--db", str(self.db), "--projects", str(self.projects), "--config", str(self.config)]
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=120)
        if check and r.returncode != 0:
            raise AssertionError(f"exit {r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        return r

    def recall(self, *words: str) -> list[str]:
        """Output lines of a recall run (hits, context lines and the summary line)."""
        return self.run(*words).stdout.splitlines()


def hits(lines: list[str]) -> list[str]:
    """Only the hit lines (not the context lines or the summary)."""
    return [x for x in lines if x.startswith("[")]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)
