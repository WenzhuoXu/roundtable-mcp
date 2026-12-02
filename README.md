# roundtable-mcp

A group chat between three models that ends when all of them agree on one written resolution.

| Seat | Runs through | Login used |
|---|---|---|
| `claude` | Claude Code (`claude -p`), or the convening Claude session itself | Claude Code |
| `gpt` | Codex CLI (`codex exec`) | ChatGPT |
| `gemini` | Antigravity CLI (`agy`) | Google |

No API keys: each seat is the vendor's own CLI running headless with read-only access.

## What a discussion is

- **Charter** — topic, goal and rules. Fixed when the discussion opens; the database refuses updates to them.
  Every seat reads the charter on every turn.
- **Evidence** — an append-only list of paths and URLs, each with a line on what it shows. The convener seeds it;
  any seat can add to it mid-discussion. Seats open the files themselves and may search the web.
- **Room** — one append-only event log (messages, evidence, proposals, votes) with a read cursor per seat. A seat
  is woken whenever something it has not read arrives. Opening statements are written independently and in
  parallel; after that, turns interleave as in a group chat.
- **Ending** — any seat may post a proposal (a complete resolution). Everyone votes agree/disagree with a
  rationale. The proposal is adopted when every seat agrees. The result goes back to whoever opened the
  discussion.

| Result status | Meaning |
|---|---|
| `consensus` | all three seats agreed on the resolution |
| `partial_consensus` | one seat's CLI failed twice and left; the others agreed |
| `unresolved` | no proposal won every vote (after two nudges, the turn limit or the time limit); the open proposals and votes are returned |
| `stopped` / `failed` | stopped by the convener / engine error |

## Use from Claude Code

```
claude mcp add roundtable --scope user -- C:\Users\xuwen\roundtable-mcp\.venv\Scripts\python.exe -m roundtable.server
```

| Tool | Purpose |
|---|---|
| `open_discussion` | topic, goal, rules, evidence, workdir → starts the room |
| `wait_for_updates` | long-poll for new events, or until the discussion ends |
| `read_discussion` | events, board (evidence, proposals, votes), seat states |
| `post_message`, `add_evidence` | the convener speaks or adds evidence; every seat is woken |
| `propose`, `vote` | only when the session holds the Claude seat (`claude_seat="host"`) |
| `get_result`, `stop_discussion`, `resume_discussion`, `list_discussions` | outcome and lifecycle |

`claude_seat` chooses who holds the Claude seat: `headless` (default; an independent `claude -p`, the discussion
runs by itself), `host` (the calling session takes part through the tools), or `none`.

## Use from a terminal

```
roundtable run --topic @topic.md --goal @goal.md --rules @rules.md ^
  --evidence "analysis\brief.md::the numbers" --workdir C:\path\to\repo
roundtable list
roundtable show <discussion-id>
roundtable doctor
```

Everything is kept under `~/.roundtable` (`ROUNDTABLE_HOME` to move it): `roundtable.db`, and per discussion a
live `transcript.md` plus the prompt, argv, stdout and stderr of every turn under `turns/`.

## Options

| Option | Default | |
|---|---|---|
| `max_minutes` | 60 | wall-clock limit |
| `max_turns` | 8 | activations per seat |
| `web` | true | seats may search the web |
| `models` / `efforts` | CLI defaults; gemini `gemini-4-neon-high` | per-seat overrides |
| `read_dirs` | none | extra readable directories |

Environment: `ROUNDTABLE_CODEX`, `ROUNDTABLE_AGY`, `ROUNDTABLE_CLAUDE` override the executable paths.

## Where the design comes from

Surveyed 2026-12-02. No existing project combined a fixed charter, shared appendable evidence, an asynchronous
room and a consensus stop while driving Codex and Antigravity headless, so this takes one mechanism from each:

| Borrowed | From |
|---|---|
| shared room, numbered messages, per-reader cursors, long-poll reads, SQLite WAL | [chatnut](https://github.com/runno-ai/chatnut) |
| proposal lifecycle, per-proposal votes, unanimous threshold, dropping failed agents, result statuses | [argue](https://github.com/onevcat/argue) |
| structured vote with rationale, early stop on agreement | [ai-counsel](https://github.com/blueman82/ai-counsel) |
| headless invocation of `claude`, `codex`, `agy`: prompt on stdin, read-only sandbox, agy NDJSON framing | [ai-jury](https://github.com/berkayturanci/ai-jury) |
| independent first answers before anyone sees the others | [llm-council](https://github.com/karpathy/llm-council) |
