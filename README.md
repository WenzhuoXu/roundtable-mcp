# roundtable-mcp

A group chat between three models that ends when all of them agree on one written resolution.

| Seat | Runs through | Login used |
|---|---|---|
| `claude` | Claude Code (`claude -p`), or the convening Claude session itself | Claude Code |
| `gpt` | Codex CLI (`codex exec`) | ChatGPT |
| `gemini` | Antigravity CLI (`agy`) | Google |

No API keys: each seat is the vendor's own CLI running headless with read-only access.

## What a discussion looks like

A dry run with low-effort models: the three seats were asked whether the harness should keep requiring unanimous
agreement or switch to a 2-of-3 majority. Opening statements, cross-checks against the code, two proposals, and
consensus on the second in about a minute. The page is produced by `roundtable html <discussion-id>`
([HTML version](examples/dry-run-chat.html)).

<p align="center"><img src="docs/dry-run.png" alt="Group-chat view of a roundtable dry run: Claude, GPT and Gemini debate the adoption rule and adopt proposal P2" width="760"></p>

## What a discussion is

- **Charter** — topic, goal and rules. Fixed when the discussion opens; the database refuses updates to them.
  Every seat reads the charter on every turn.
- **Evidence** — an append-only list of paths and URLs, each with a line on what it shows. The convener seeds it;
  any seat can add to it mid-discussion. Seats open the files themselves and may search the web.
- **Room** — one append-only event log (messages, evidence, proposals, votes) with a read cursor per seat. A seat
  is woken whenever something it has not read arrives. Opening statements are written independently and in
  parallel; after that, turns interleave as in a group chat.
- **Check before posting** — a seat works from a snapshot and does not see the room mid-turn. If others post
  while it works, it is shown their posts next to its unposted draft and may revise once; then the reply goes up.
  Opening statements are never shown each other, and the check is not repeated, so a busy room cannot keep a seat
  revising. Posts revised this way are marked in the chat view.
- **Ending** — any seat may post a proposal (a complete resolution). Everyone votes agree/disagree with a
  rationale. A proposal is adopted when every seat agrees with it **and** no other open proposal is still waiting
  for someone's vote. The result goes back to whoever opened the discussion.
- **Challenge round** — the first time a proposal has every vote, it is not adopted. The room calls one challenge
  round: each seat must argue against the proposal (the strongest reason it fails, including any earlier attempt of
  the same kind in the evidence; the best alternative that was skipped; what the goal asked for that is missing)
  and then vote again. Votes cast before the call do not count. If the attack lands, the text is revised and the
  revision is adopted in the ordinary way; the round is not repeated. Seats that did not answer are listed in the
  result under `challenge.unanswered_by`.
- **More than one proposal** — a proposal stops being open when its author replaces it (superseded), takes it back
  (withdrawn), or votes agree on a later one (yielded). While a proposal with every vote is held because a rival
  has not been voted on by everyone, the room is told to read the rival against it and, if the rival has something
  worth keeping, to post one merged proposal that says what came from each. Nobody's proposal is passed over
  unread, and the fastest seat's text does not win by default. If the room closes while a rival is still unvoted,
  the unanimous text is adopted and the result lists the rival under `unconsidered_proposals`.

| Result status | Meaning |
|---|---|
| `consensus` | all three seats agreed on the resolution |
| `partial_consensus` | one seat's CLI failed twice and left; the others agreed |
| `unresolved` | no proposal won every vote (after two nudges, the turn limit or the time limit); the open proposals and votes are returned |
| `stopped` / `failed` | stopped by the convener / engine error |

## Use from Claude Code

Install (Python 3.11+, with the three CLIs installed and logged in; `roundtable doctor` checks they are found):

```
git clone https://github.com/WenzhuoXu/roundtable-mcp
cd roundtable-mcp
uv venv
uv pip install -e .
claude mcp add roundtable --scope user -- <full path to>\roundtable-mcp\.venv\Scripts\python.exe -m roundtable.server
```

On macOS/Linux the interpreter is `.venv/bin/python`. Claude Code picks the server up in sessions started after
the `claude mcp add`.

| Tool | Purpose |
|---|---|
| `open_discussion` | topic, goal, rules, evidence, workdir → starts the room |
| `wait_for_updates` | long-poll for new events, or until the discussion ends |
| `read_discussion` | events, board (evidence, proposals, votes), seat states |
| `post_message`, `add_evidence` | the convener speaks or adds evidence; every seat is woken |
| `propose`, `vote`, `withdraw_proposal` | only when the session holds the Claude seat (`claude_seat="host"`) |
| `get_result`, `stop_discussion`, `resume_discussion`, `list_discussions` | outcome and lifecycle |

`claude_seat` chooses who holds the Claude seat: `headless` (default; an independent `claude -p`, the discussion
runs by itself), `host` (the calling session takes part through the tools), or `none`.

## Use from a terminal

```
roundtable run --topic @topic.md --goal @goal.md --rules @rules.md ^
  --evidence "analysis\brief.md::the numbers" --workdir C:\path\to\repo
roundtable list
roundtable show <discussion-id>        # transcript as text
roundtable html <discussion-id>        # transcript as a group-chat web page
roundtable watch [discussion-id]       # live group-chat page on http://127.0.0.1:8765 (default: newest active)
roundtable resume <discussion-id>      # restart the engine of a discussion left active
roundtable doctor
```

Everything is kept under `~/.roundtable` (`ROUNDTABLE_HOME` to move it): `roundtable.db`, and per discussion a
live `transcript.md` plus the prompt, argv, stdout and stderr of every turn under `turns/`.

## Options

| Option | Default | |
|---|---|---|
| `max_minutes` | 60 | wall-clock limit |
| `max_turns` | 8 | activations per seat |
| `turn_timeout_s` | 1200 | one turn of one seat |
| `web` | true | seats may search the web |
| `reconcile` | true | the check before posting described above |
| `challenge` | true | the challenge round described above |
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
