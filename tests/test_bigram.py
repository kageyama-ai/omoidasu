"""Regression coverage for short cues, using only synthetic local conversations."""
import sqlite3

from conftest import hits, msg


def test_full_history_after_automatic_migration(env):
    def records():
        yield msg("user", "密約 合意 合意 合意 保存先", uuid="first")
        for i in range(300000):
            body = f"合意 {i}" if i < 650 else "作業記録"
            yield f'{{"type":"assistant","uuid":"r{i}","message":{{"content":"{body}"}}}}'

    env.log(records())
    env.run("--build")
    # Reproduce the old schema, keeping the original episodes, FTS and file offset.
    with sqlite3.connect(env.db) as c:
        c.execute("drop table ep_bigram")
    assert "密約" in hits(env.recall("密約"))[0]
    assert "密約" in hits(env.recall("合意"))[0]
    assert "密約" in hits(env.recall("密約", "先"))[0]


def test_trigram_results_survive_migration(env):
    env.log([msg("assistant", "保存先 第一案"), msg("user", "保存先 第二案")])
    env.run("--build")
    with sqlite3.connect(env.db) as c:
        original = c.execute('select strength, id from ep').fetchall()
    expected = hits(env.recall("保存先"))
    assert len(expected) == 2 and "第二案" in expected[0]
    with sqlite3.connect(env.db) as c:
        c.executemany("update ep set recalls=0, strength=? where id=?", original)
        c.execute("drop table ep_bigram")
    assert hits(env.recall("保存先")) == expected


def test_appended_and_replaced_bigrams(env):
    env.log([msg("user", "最初の発言")], session="demo")
    env.run("--build")
    env.log([msg("user", "次の発言 Ab と %_")], session="demo")
    assert "次の発言" in hits(env.recall("aB", "%_"))[0]
    note = env.note("memo.md", "旧案")
    assert hits(env.recall("旧案"))
    note.unlink()
    env.note("replacement.md", "新案")
    assert hits(env.recall("新案"))
    assert not hits(env.recall("旧案"))


def test_common_bigrams_bound_episode_candidates_and_keep_old_notes(env):
    env.note("plan.md", "保存すべき進捗 進捗 進捗")
    env.log([msg("user", "最古の発言 進捗 進捗 進捗")], session="old")
    env.run("--build")
    env.log((msg("assistant", f"進捗報告 {i}") for i in range(1498)), session="recent")
    at_limit = hits(env.recall("進捗"))
    assert any("最古の発言" in line for line in at_limit)
    assert any("保存すべき進捗" in line for line in at_limit)

    env.log([msg("assistant", f"進捗報告 追加分 {i}") for i in range(2)], session="recent")
    over_limit = hits(env.recall("進捗"))
    assert any("保存すべき進捗" in line for line in over_limit)
    assert any("進捗報告" in line for line in over_limit)
    assert all("最古の発言" not in line for line in over_limit)
