import re
import sqlite3

from conftest import hits, msg


def test_local_project_bonus_and_opt_out(env, monkeypatch):
    local = env.tmp / "work"
    subdir = local / "sub"
    subdir.mkdir(parents=True)
    project = re.sub(r"[^A-Za-z0-9]", "-", str(local))
    when = "2026-01-01T12:00:00Z"
    env.log([msg("assistant", "release AA", when)], project, "local")
    env.run("--build")
    env.log([msg("assistant", "release BB", when), msg("user", "release CC", when)],
            "other", "remote")
    env.run("--build")

    def order(*flags):
        with sqlite3.connect(env.db) as db:
            db.execute("update ep set recalls=0, strength=case who when 'user' then 2 else 1 end")
        return [line[-2:] for line in hits(env.recall("release", *flags))]

    monkeypatch.chdir(subdir)
    assert order() == ["CC", "AA", "BB"]
    assert order("--all-projects") == ["CC", "BB", "AA"]
    monkeypatch.chdir(env.tmp)
    assert order() == order("--all-projects")


def test_redaction_before_storage_and_indexing(env):
    secrets = ["sk-" + "X" * 30, "ghp_" + "Y" * 30, "AKIA" + "Z" * 16,
               "fabricatedBearer", "two word password", "testvalue", "fakePemPayload"]
    ordinary = "abcd0123" * 8 + " /some/path/longAlphaNumeric1234"
    env.log([msg("user", f"{ordinary} {secrets[0]} {secrets[1]} {secrets[2]}"),
             msg("assistant", [{"type": "text", "text": f'Bearer {secrets[3]} password="{secrets[4]}" token={secrets[5]}'},
                               {"type": "text", "text": f"-----BEGIN RSA PRIVATE KEY-----\n{secrets[6]}\n-----END RSA PRIVATE KEY-----"},
                               {"type": "tool_use", "name": "Read", "input": {"file_path": secrets[0]}}])])
    assert "redacted 8 secret occurrences" in env.run("--build").stdout
    assert "redacted 0 secret occurrences" in env.run("--build").stdout
    with sqlite3.connect(env.db) as db:
        body = "\n".join(r[0] for r in db.execute("select body from ep"))
        assert ordinary in body and body.count("[REDACTED]") == 8
        for secret in secrets:
            assert secret not in body
            assert not db.execute("select 1 from ep_fts where ep_fts match ?", ('"' + secret + '"',)).fetchone()
        assert not db.execute("select 1 from ep_bigram where ep_bigram match ?", ("XX".lower().encode().hex(),)).fetchone()
    assert hits(env.recall("longAlphaNumeric1234"))


def test_prefixed_and_camel_case_key_names_are_masked(env):
    # Names such as GITHUB_TOKEN or accessToken must not escape the key=value rule.
    values = ["prefixedvalue1", "prefixedvalue2", "prefixedvalue3", "camelvalue4", "snakevalue5"]
    text = (f"GITHUB_TOKEN={values[0]} DB_PASSWORD={values[1]} AWS_SECRET_ACCESS_KEY={values[2]} "
            f'"accessToken": "{values[3]}" "refresh_token":"{values[4]}"')
    env.log([msg("user", text)])
    env.run("--build")
    with sqlite3.connect(env.db) as db:
        stored = " ".join(body for (body,) in db.execute("select body from ep"))
    assert "GITHUB_TOKEN=" in stored
    for value in values:
        assert value not in stored
