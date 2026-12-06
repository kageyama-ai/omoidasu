from __future__ import annotations

import re
import subprocess
import sys

from conftest import ROOT, hits, msg, ts


# ---------------------------------------------------------------- index -> recall -> context

def test_build_then_recall_shows_the_scene(env):
    env.log([
        msg("user", "First we compared three color schemes for the dashboard.", ts(2, 0)),
        msg("assistant", "Here is a summary of the three schemes.", ts(2, 1)),
        msg("user", "Let's go with the zephyrine palette for the dashboard.", ts(2, 2)),
        msg("assistant", "Switching the dashboard to that palette now.", ts(2, 3)),
        msg("user", "Next, the login page.", ts(2, 4)),
    ])
    out = env.run("--build").stdout
    assert re.search(r"indexed 5 entries", out)

    lines = env.recall("zephyrine")
    h = hits(lines)
    assert len(h) == 1
    assert "user(" in h[0] and "zephyrine palette" in h[0]
    i = lines.index(h[0])
    # the utterances right before and after, from the same session
    assert lines[i + 1].startswith("    └ assistant: ") and "summary of the three" in lines[i + 1]
    assert lines[i + 2].startswith("    └ assistant: ") and "Switching the dashboard" in lines[i + 2]
    assert lines[-1].startswith("--- 1 hits")


def test_recall_indexes_new_lines_without_build(env):
    p = env.log([msg("user", "The release train leaves on Thursday.", ts(1))])
    assert hits(env.recall("release train"))
    # appended later: picked up by the next recall (incremental)
    env.log([msg("user", "Moved the release train to Friday.", ts(0))], session=p.stem)
    h = hits(env.recall("release train"))
    assert any("Friday" in x for x in h) and any("Thursday" in x for x in h)


def test_context_does_not_cross_sessions(env):
    env.log([msg("user", "Only line in session one about the walrus budget.", ts(1))])
    env.log([msg("user", "Unrelated chatter in session two.", ts(1, 1))])
    lines = env.recall("walrus budget")
    assert len(hits(lines)) == 1
    assert not any(x.startswith("    └") for x in lines)


def test_all_words_must_match(env):
    env.log([
        msg("user", "Lantern colors are amber and teal.", ts(1)),
        msg("user", "Lantern sizes are small and large.", ts(1, 1)),
    ])
    h = hits(env.recall("lantern", "amber"))
    assert len(h) == 1 and "amber" in h[0]


def test_short_words_use_the_scan_path(env):
    env.log([msg("user", "締切は金曜にしよう", ts(1)), msg("user", "ほかの話", ts(1, 1))])
    h = hits(env.recall("締切"))
    assert len(h) == 1 and "金曜" in h[0]


def test_memory_notes_are_recalled(env):
    env.note("project_rules.md", "# rules\n- Deadline is every Friday (decided 11-20)\n- Other rule\n")
    lines = env.recall("deadline")
    assert lines[0] == "[memory project_rules.md] - Deadline is every Friday (decided 11-20)"


def test_tool_calls_are_remembered_with_secrets_masked(env):
    secret = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0K1"
    env.log([msg("assistant", [
        {"type": "text", "text": "Deploying."},
        {"type": "tool_use", "id": "t1", "name": "Bash",
         "input": {"description": "Upload the gazebo build", "command": f"curl -H 'x-api-key: {secret}' https://example.invalid"}},
    ], ts(1))])
    out = env.run("gazebo").stdout
    assert "assistant (tool)" in out and "[Bash] Upload the gazebo build" in out
    assert secret not in out and "[REDACTED]" in out


def test_labels_can_be_renamed(env):
    env.log([msg("user", "Remember the pelican protocol.", ts(1))])
    out = env.run("pelican", "--label", "user=Me").stdout
    assert out.splitlines()[0].split("] ", 1)[1].startswith("Me(")


# ---------------------------------------------------------------- order

def _order(lines: list[str], *keys: str) -> list[int]:
    h = hits(lines)
    return [next(i for i, x in enumerate(h) if k in x) for k in keys]


def test_newer_episodes_come_first(env):
    env.log([msg("user", "The marmalade plan, version one.", ts(200))])
    env.log([msg("user", "The marmalade plan, version two.", ts(1))])
    newer, older = _order(env.recall("marmalade"), "version two", "version one")
    assert newer < older


def test_user_words_outrank_assistant_words(env):
    env.log([msg("assistant", "Quokka notes alpha here.", ts(3))])
    env.log([msg("user", "Quokka notes bravo here.", ts(3))])
    user, assistant = _order(env.recall("quokka"), "bravo", "alpha")
    assert user < assistant


def test_n_limits_the_number_of_hits(env):
    for k in range(6):
        env.log([msg("user", f"Ocelot entry number {k}.", ts(k + 1))])
    lines = env.recall("ocelot", "--n", "3")
    assert len(hits(lines)) == 3
    assert lines[-1].startswith("--- 3 hits")


# ---------------------------------------------------------------- empty

def test_no_logs_at_all(env):
    lines = env.recall("anything")  # the projects folder does not even exist
    assert lines[-1].startswith("--- 0 hits")
    assert not hits(lines)


def test_empty_log_and_no_match(env):
    env.log([])
    env.log([msg("user", "Something about turnips.", ts(1))])
    lines = env.recall("rutabaga")
    assert lines[-1].startswith("--- 0 hits")


def test_no_words_prints_help(env):
    r = env.run(check=False)
    assert r.returncode == 2 and "usage:" in r.stdout


def test_empty_word_is_rejected(env):
    r = env.run("", check=False)
    assert r.returncode == 2 and "empty cue word" in r.stderr


# ---------------------------------------------------------------- broken input

def test_broken_lines_are_skipped(env):
    env.log([
        msg("user", "Before the mess: heliotrope one.", ts(1, 0)),
        '{"type":"user","message":{"content":"heliotrope cut off',      # truncated JSON
        '{"type":"user" this is not json heliotrope}',
        '["type":"user","heliotrope"]',                                  # not an object
        '{"type":"user","message":"heliotrope as a bare string"}',      # wrong shape
        '{"type":"user","message":{"content":42}}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":7},null,"x"]}}',
        "﻿\x00garbage heliotrope",
        "",
        msg("user", "After the mess: heliotrope two.", ts(1, 1)),
    ])
    h = hits(env.recall("heliotrope"))
    assert len(h) == 2
    assert any("heliotrope one" in x for x in h) and any("heliotrope two" in x for x in h)


def test_line_still_being_written_is_read_next_time(env):
    partial = '{"type":"user","uuid":"u-partial","timestamp":"%s","message":{"role":"user","content":"Half written kestrel line."}}' % ts(1)
    p = env.log([msg("user", "A complete line.", ts(1))], raw_tail=partial)  # no newline yet
    assert not hits(env.recall("kestrel"))
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n")
    assert len(hits(env.recall("kestrel"))) == 1


def test_non_user_lines_are_not_indexed(env):
    env.log([
        msg("user", "Meta line about the albatross.", ts(1), isMeta=True),
        msg("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "albatross tool output"}], ts(1, 1)),
        msg("user", "<task-notification>albatross agent finished</task-notification>", ts(1, 2)),
        msg("user", "Real words.<system-reminder>albatross reminder</system-reminder>", ts(1, 3)),
        msg("user", "Summary with albatross", ts(1, 4), isCompactSummary=True),
    ])
    assert not hits(env.recall("albatross"))
    assert len(hits(env.recall("Real words"))) == 1


def test_broken_config_falls_back_to_defaults(env):
    env.config.write_text("{not json", encoding="utf-8")
    env.log([msg("user", "Config-proof mongoose.", ts(1))])
    r = env.run("mongoose")
    assert "cannot read config" in r.stderr and len(hits(r.stdout.splitlines())) == 1


# ---------------------------------------------------------------- packaging

def _version() -> str:
    src = (ROOT / "omoidasu.py").read_text(encoding="utf-8")
    return re.search(r'^__version__ = "([^"]+)"', src, re.M).group(1)


def test_version_flag(env):
    assert env.run("--version").stdout.strip() == f"omoidasu {_version()}"


def test_entry_point_main_reads_sys_argv():
    # what the installed `omoidasu` command does: import omoidasu; omoidasu.main()
    code = "import sys, omoidasu; sys.argv = ['omoidasu', '--version']; omoidasu.main()"
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, encoding="utf-8")
    assert r.returncode == 0 and r.stdout.strip() == f"omoidasu {_version()}"


def test_pyproject_points_at_main_and_version():
    py = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'omoidasu = "omoidasu:main"' in py
    assert 'version = { attr = "omoidasu.__version__" }' in py
    assert re.search(r'^dependencies = \[\]$', py, re.M)
