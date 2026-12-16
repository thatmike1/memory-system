# memory.py command reference

```
python3 /absolute/path/to/memory.py [--config FILE] [--root DIR --history DIR] COMMAND [options]
```

Python 3.11 or newer. The core is standard library only and works offline. Every command prints
JSON on stdout (plain `search` prints numbered lines). A rejected capture reports `{"error": "..."}` on stderr. Run `status` after an interrupted write. `hint` and `startup` always exit 0, so a hook never blocks a session.

## Which config is used

1. `--config FILE`
2. `MEMORY_CONFIG`
3. `~/.config/memory-system/config.toml`

The working directory is never searched. Relative paths in the file resolve from the file's own
folder. `--root` and `--history` (or `MEMORY_ROOT` and `MEMORY_HISTORY`) replace both paths
together, for tests and throwaway copies; one without the other is refused, and with both set no
config file is needed.

## Config

`init` writes this file when it is missing:

```toml
root = "notes"        # note folders plus the generated MEMORY.md and ARCHIVE.md
history = "history"   # the append-only journal; must be outside root
archive = "archive"   # the folder listed in ARCHIVE.md instead of MEMORY.md; "" for none
embedder = "none"     # see "What leaves the machine"
scope = []            # folders where startup and hint speak; empty means everywhere
provenance = false    # true also journals host, working directory, transcript path and thread id

[folders]             # slug = title, in index order
tools = "Tools and how they are set up"
rules = "Rules and preferences"
archive = "Archived notes"
```

Optional settings are shown below. Leave the commented keys unset to use generated headers and per-collection paths.

```toml
[index]
# header = "..."          # exact text before the sections of MEMORY.md
# archive_header = "..."  # exact text of ARCHIVE.md before its section
description_cap = 160
soft_cap = 32000        # bytes; a capture still succeeds and returns a warning
cap = 50000             # bytes; a capture that would exceed it is refused

[search]
# cache = "..."           # vector cache; default ~/.cache/memory-system/<collection id>/vectors
# key_file = "..."        # API key file for a hosted embedder; the environment variable wins
zdr = true              # OpenRouter: route only to providers that retain nothing
# socket = "..."          # daemon socket; default $XDG_RUNTIME_DIR/memory-search-<collection id>.sock
timeout = 2.0           # seconds the hint waits for the daemon

[hint]
min_words = 4
max_hints = 3
max_query_chars = 1000
semantic_floor = 0.665  # cosine floor in hybrid mode; calibrated for gemini-embedding-2
keyword_coverage = 0.5  # offline: share of the prompt's words a note must contain
keyword_min_terms = 2   # offline: and at least this many of them
# keyword_floor = 12.0  # an absolute BM25 floor instead of coverage; only for large collections
# path_prefix = "..."   # how hinted notes are named; default the absolute path

[startup]
max_bytes = 100000      # refuse, with a visible warning, an index larger than this
skip_marker = ""        # a file name; a folder holding it (or under one that does) gets no memory
```

Unknown keys are refused, so a typo cannot silently fall back to a default.

## Note format

One note per file at `<folder>/<slug>.md`, slug in lowercase kebab-case. It opens with a header:

```markdown
---
name: gallery-web-images
description: how gallery photos are prepared for the website
---

- Resize gallery images to 1200 px on the long edge.
- Keep the original files.
```

`name` equals the slug, `description` is one line within `description_cap`, and every `[[slug]]`
link resolves. Other header fields are kept as written. `MEMORY.md` and `ARCHIVE.md` are generated:
one `## folder: title` section per folder, one `- slug — description` line per note.

## Commands

| command | what it does |
|---|---|
| `init` | Creates the config if missing, the folders, the journal baseline and the indexes. Running it again changes nothing and reports `already_initialized`. Inside a Git work tree it also reports whether journal day files merge with `merge=union` and the exact `.gitattributes` line if not. |
| `read PATH` | The note's content and `sha256`, or `"absent"` for a note that does not exist yet. |
| `capture PATH --expected SHA (--file FILE \| --file - \| --delete) --source S --evidence E --reason R [--corrects ID] [--harness H] [--session-id ID] [--model NAME]` | Writes the whole note. Refused when `--expected` is not the current hash, when the note was edited outside the helper, when any note in the collection would fail validation, or (inside Git) when another uncommitted note would be committed alongside. Returns `capture_id`, the new `sha256` and `changed_paths` to commit. |
| `status` | Note count plus lists: `pending`, `unreviewed`, `unverified`, `review_conflicts`, `abandoned`, `external_changes`, `unexpected_notes`. |
| `review [--limit N] [--id ID \| --after ID]` | Up to N unreviewed captures with diffs, sources and evidence. `next_after` pages on past items still waiting on a person. |
| `resolve ID --outcome O --reason R [--correction ID] [--expected-review ID]` | Records a verdict: `accepted`, `corrected` (needs `--correction`, a later capture made with `--corrects ID`), `superseded`, `unverified`, `needs-user` or `dismissed` (abandoned attempts only). `--expected-review` refuses the verdict if someone resolved the capture meanwhile; pass `none` for a capture with no review yet. |
| `recover [--repair-tail]` | Finishes an interrupted capture when the note still matches its before or after text, otherwise marks it abandoned. `--repair-tail` saves a backup, then repairs a torn last journal line. |
| `reconcile` | Journals notes edited outside the helper as unknown-author captures for review, without changing them. |
| `rebuild` | Regenerates `MEMORY.md` and `ARCHIVE.md` from the notes on disk, for example after a Git merge conflicted in the index. |
| `search QUERY [--embedder NAME] [--limit N] [--json]` | Keyword search over full note bodies, fused with an embedding model when one is configured or named. If the configured embedder fails, results fall back to keyword with a `fallback` reason; an embedder named on the command line must work. |
| `hint [--agy]` | Prompt hook. Reads the hook event on stdin and prints context naming up to `max_hints` relevant live notes, or nothing. |
| `startup` | Session start hook. Prints the whole `MEMORY.md` as context, or a visible warning when it is missing, empty or over budget. |
| `serve [--socket PATH]` | Keeps document vectors in memory and answers hybrid queries on a Unix socket private to the user. Needs an embedder. |

All commands except `search`, `hint`, `startup` and `serve` hold the collection's writer lock.

## Hooks

Both Claude Code and Codex accept the same JSON. Register the commands with absolute paths:

- Claude Code, `~/.claude/settings.json` or a project's `.claude/settings.json`: a `SessionStart`
  hook running `python3 /path/to/memory.py startup` and a `UserPromptSubmit` hook running
  `python3 /path/to/memory.py hint`. Claude Code keeps only the first 10,000 characters of hook
  output, so for a larger index set `[startup] max_bytes = 9000` and rely on recall, or import the
  index file from the project's CLAUDE.md instead.
- Codex, `~/.codex/config.toml`: the same two commands as `SessionStart` and `UserPromptSubmit`
  hooks, then trust them in `/hooks`.
- Antigravity CLI: `python3 /path/to/memory.py hint --agy` as a `PreInvocation` hook.

`scope` limits both hooks to the listed folders. Without an embedder, or when the daemon is down,
slow, or answering for another collection, the hint runs keyword search in process: a note must
contain at least half the prompt's words, and at least two of them, so it works from the first
note on. It never calls a hosted embedding API itself.

## What leaves the machine

The default helper runs locally. Your agent may send note contents, hook output and tool results to its model provider. The search options below control the helper itself.

| embedder | where note text and queries go |
|---|---|
| `none` | nowhere |
| `bge-m3`, `local:<model>` | nowhere after the model download; needs `sentence-transformers` installed for the Python that runs memory.py |
| `openrouter:<model>` | OpenRouter and the provider hosting the model; `zdr = true` asks for zero-retention providers only and fails rather than falling back |
| `gemini` | Google's Gemini API |

A hosted embedder sends every note's slug, description and body when the cache is first filled
and again whenever a note changes, plus each search query and, through the daemon, each prompt
the hint sends (up to 1000 characters by default). A key in the environment is never enough: the embedder has
to be named in the config or on the command line. Vectors are cached per collection under
`[search] cache`.

## Git

The helper never stages, commits or pushes. Commit the paths a capture returns. For a store kept
in Git, add the line `init` prints, `<history>/events/*.jsonl merge=union`, to `.gitattributes`:
two branches then merge journal day files line by line, and replay detects conflicting review
verdicts. A merge can still conflict in the generated indexes; resolve the notes, run `rebuild`,
then `status`.

## Python API

For wrappers and tools that keep their own entry point:

```python
from memory_system import Config, load_config, open_store, producer
from memory_system.cli import main

config = Config('/srv/lessons', '/srv/lessons-history', folders={'rules': 'Lessons'}, archive='',
                index_header='# Lessons\n', provenance=True)

def check(notes):  # every prospective note, keyed by folder/slug.md
    return [f'{path}: needs an evidence list' for path, doc in notes.items() if '## Evidence' not in doc.body]

store = open_store(config, validator=check)   # capture, recover, reconcile and rebuild all run check
main(['status'], config=config, validator=check)  # the full CLI with this config; MEMORY_CONFIG is ignored
```

`memory_system.search` exposes `load_notes`, `search_notes`, `search_payload`, `make_embedder`,
`query_server` and `serve`; `memory_system.hooks` exposes `hint` and `startup`.
