# omoidasu(思い出す)

Claude Code の会話記録と記憶のメモから、語で「その時の場面」を数秒で思い出す道具。
AI も API も使わない。手元の SQLite だけで動くので、使用枠(トークン)を食わない。

[English below](#english)

---

## 何をする道具か

```
$ python omoidasu.py 約束 締め切り
[2026-11-20 14:03] user(3f2a9c1d): 締め切りは金曜。これは約束ね
    └ assistant: 了解、金曜に間に合わせます
[memory project_rules.md] - 締め切りは毎週金曜(11-20 に決めた)
--- 2 hits 0.6s
```

- Claude Code が書いている会話記録(`~/.claude/projects/*/*.jsonl`)と、記憶のメモ(`*/memory/*.md`)を、SQLite FTS5(trigram)の索引に入れる。
- 語を渡すと、当たった発言と、その直前・直後の発言(同じ会話)をまとめて返す。
- 回すたびに、前回の続きから新しく書かれた分だけを取り込む。常駐もフックも要らない。

## なぜ作ったか

Claude Code は長い仕事の途中で会話を「圧縮」する。圧縮の後は、前に決めた事・言われた事・やって失敗した事を忘れて、同じ事を聞き直したり、同じ失敗をやり直したりする。
会話の全部は手元の `.jsonl` に残っているのに、それを引く速い道が無かった。
AI に要約させると枠を食い、遅い。そこで、枠を使わずに 10 秒以内で「その時の場面」を引けるものを作った。

## 入れ方

- Python 3.10 以上(標準ライブラリだけ。pip で入れる物は無い)
- SQLite 3.34 以上(FTS5 の trigram を使う)。python.org の Python なら入っている。足りない時は分かる言葉で止まる。

```
git clone <このリポ>
cd omoidasu
python omoidasu.py --build      # 初回だけ。会話記録が多いと数分〜数十分かかる
python omoidasu.py 約束          # 引く
```

Windows・macOS・Linux で動く。

## 使い方

```
python omoidasu.py <語> [語 ...]        # 全部の語を含む物を引く(既定 8 件)
python omoidasu.py <語> --n 20          # 件数
python omoidasu.py --build              # 全部を取り込む(初回)
python omoidasu.py <語> --extra <フォルダ>  # 会話と記憶の外の .md も索引に入れる(何度でも書ける)
```

### Claude Code に使わせる

プロジェクトの `CLAUDE.md` に1行書く:

```
- 答える・案を言う・調べる前に `python /path/to/omoidasu.py <語>` を回し、前に決めた事・言われた事を確かめる
```

圧縮の後でも、Claude が自分で過去の会話を引いてから動くようになる。

### 設定

引数 > 環境変数 > 設定ファイル > 既定 の順に効く。設定ファイルは `~/.omoidasu/config.json`(`--config` か `OMOIDASU_CONFIG` で替えられる)。

```json
{
  "db": "~/.omoidasu/kioku.db",
  "projects": "~/.claude/projects",
  "memory": ["~/.claude/projects/*/memory/*.md"],
  "extra": ["~/notes", "~/Documents/answers"],
  "labels": {"user": "わたし", "assistant": "Claude"},
  "strong_words": ["締め切り", "deadline"]
}
```

| 項目 | 引数 | 既定 |
|---|---|---|
| 索引の置き場 | `--db` / 環境変数 `OMOIDASU_DB` | `~/.omoidasu/kioku.db` |
| 会話記録 | `--projects` | `~/.claude/projects` |
| 記憶のメモ | `--memory GLOB`(何度でも) | `<projects>/*/memory/*.md` |
| 外の .md | `--extra DIR`(何度でも) | なし |
| 名札 | `--label user=わたし` | `user` / `assistant` / `assistant (tool)` / `memory` |
| 強く刻む語 | `--strong 語`(何度でも) | 日本語と英語の組み込みの一覧 |

名札の役は `user`・`user_paste`(貼り付け)・`assistant`・`assistant_tool`(道具を使った手)・`memory`。

## 仕組み(人間の記憶に寄せた所)

- **符号化**:1つの発言 = 1つの出来事(時刻・誰・どの会話)。ユーザーの言葉と、強い語(約束・忘れ・絶対・never・remember など)を含む発言は、最初から強く刻む。
- **した事も覚える**:言った事だけでなく、Claude が使った道具(コマンド・編集したファイル)も出来事として入る。
- **意味記憶**:記憶のメモ(.md)は同じ索引に入れ、出来事より強く置く。古くても弱まらない。
- **想起**:手がかりの語の一致の強さ(BM25)× 忘却曲線(日が経つほど弱まる・べき乗)× 刻みの強さ × 思い出した回数。
- **文脈**:当たった発言の直前・直後を一緒に出す。その時の場面ごと思い出す。
- **再固定化**:思い出された出来事は少し強くなる(上限あり。引くたびに上がり続けて上を占めないように)。
- **取り込み**:常駐もフックも使わない。会話記録は Claude Code がその場で書いている。引く時に、前に読んだ所の続きから新しい分だけを足す(1回 3 秒まで。残りは次の回)。
- **重複**:同じ会話が別の会話に写っていても1つとして覚える。同じ日の同じ会話からは2件まで出す(今日の言い直しで昔の記憶が埋もれないように)。

## 限り

- trigram なので、**3字より短い語**(1〜2字)は索引が効かない。その時は新しい 30 万件の中を順に探すので、遅く・古い物が漏れる。なるべく3字以上の語で引く。
- 意味では引けない(言い換え・類義語は当たらない)。語の一致だけ。
- 初回の `--build` は会話記録の量に比例して時間がかかる。
- 索引の DB は会話記録と同じ中身を持つ。人に渡さない。
- `--extra` で一度入れた .md は、そのファイルが消えるまで索引に残る。外したい時は DB を消して `--build` し直す。
- Claude Code の会話記録の形式が変わると、取り込みが効かなくなる事がある。
- 時刻は会話記録の世界時を、手元の時刻にして出す。

## ライセンス

MIT。[LICENSE](LICENSE) を見てください。作者:kageyama-ai

---

<a id="english"></a>

# omoidasu ("to recall")

Recall the *scene* from your Claude Code history in seconds, by keyword.
No AI, no API, no network — just local SQLite, so it never touches your token quota.

## What it does

```
$ python omoidasu.py deadline promise
[2026-11-20 14:03] user(3f2a9c1d): The deadline is Friday. That's a promise.
    └ assistant: Understood, I'll have it ready by Friday.
[memory project_rules.md] - Deadline is every Friday (decided 11-20)
--- 2 hits 0.6s
```

- Indexes Claude Code conversation logs (`~/.claude/projects/*/*.jsonl`) and memory notes (`*/memory/*.md`) into SQLite FTS5 (trigram).
- Returns the matching utterances plus the utterance right before and after (same session).
- Every run first indexes only what was appended since the last run. No daemon, no hooks.

## Why

Claude Code compacts the conversation during long tasks. After compaction it forgets decisions, instructions and past failures, and starts asking again or repeating mistakes.
The full history is sitting in local `.jsonl` files, but there was no fast way to look things up. Asking an AI to summarize costs quota and time.
This tool brings back "what was said and done back then" in under 10 seconds without spending any quota.

## Install

- Python 3.10+ (standard library only, nothing to pip install)
- SQLite 3.34+ (for the FTS5 trigram tokenizer). The python.org builds have it. If yours does not, it stops with a clear message.

```
git clone <this repo>
cd omoidasu
python omoidasu.py --build      # first time only; minutes to tens of minutes for large histories
python omoidasu.py promise      # recall
```

Works on Windows, macOS and Linux.

## Usage

```
python omoidasu.py <word> [word ...]        # entries containing all words (8 by default)
python omoidasu.py <word> --n 20            # number of hits
python omoidasu.py --build                  # index everything (first run)
python omoidasu.py <word> --extra <folder>  # also index *.md outside logs/memory (repeatable)
```

### Let Claude Code use it

Add one line to your project's `CLAUDE.md`:

```
- Before answering, proposing or investigating, run `python /path/to/omoidasu.py <words>` to check past decisions and instructions.
```

Even after compaction, Claude will look up the past conversation before acting.

### Configuration

Precedence: command line > environment > config file > default. The config file is `~/.omoidasu/config.json` (override with `--config` or `OMOIDASU_CONFIG`). See the JSON example and the table in the Japanese section above; keys are `db`, `projects`, `memory`, `extra`, `labels`, `strong_words`.

Display roles for `--label ROLE=TEXT`: `user`, `user_paste`, `assistant`, `assistant_tool`, `memory`.

## How it works (modeled on human memory)

- **Encoding**: one utterance = one episode (time, speaker, session). User words and utterances with strong words (promise, never, remember, 約束 ...) are encoded stronger.
- **Actions are memories too**: tool calls (commands, edited files) are stored as episodes.
- **Semantic memory**: memory notes live in the same index, weighted above episodes, and do not fade.
- **Recall**: cue match (BM25) × forgetting curve (power law over days) × encoding strength × times recalled.
- **Context**: the neighbors of each hit are shown, so you get the scene, not a lone line.
- **Reconsolidation**: recalled episodes get slightly stronger (capped, so they don't take over).
- **Ingestion**: incremental from the last byte read, 3-second budget per run; the rest continues next time.
- **Duplicates**: copied sessions are stored once; at most 2 hits per session per day are shown.

## Limitations

- Trigram index: **words shorter than 3 characters** cannot use the index. Such queries scan the newest 300k entries, so they are slower and may miss old entries. Prefer words of 3+ characters.
- Keyword match only; no semantic/synonym search.
- The first `--build` takes time proportional to your history.
- The DB contains your conversation text. Don't share it.
- Files added with `--extra` stay indexed until the file is deleted; to drop them, delete the DB and `--build` again.
- If Claude Code changes its log format, ingestion may stop working.

## License

MIT — see [LICENSE](LICENSE). Author: kageyama-ai
