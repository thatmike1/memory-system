# memory-system

Shared memory for Claude Code and Codex, stored as plain Markdown notes on your own disk. The core runs offline on Python 3.11 or newer with SQLite FTS5. Hosted embeddings are optional.

Search reads the current version of each note. A separate, append-only journal keeps earlier versions, the evidence for each change and the review history.

Three skills keep the notes useful across sessions.

- **memory-capture** records a change with its source and evidence. If someone edited the note in the meantime, the helper rejects the stale draft.
- **memory-review** checks changes against their evidence and links corrections to the original mistakes. New notes are available immediately, even before review.
- **memory-recall** searches the current notes and checks details that may have changed.

## How it works

[![A session saves a build cache rule. A later session finds and corrects it. The helper blocks a stale edit. Future sessions see the corrected Markdown note, while the journal keeps both versions, their sources and the review verdicts.](docs/how-it-works.png)](docs/how-it-works.png)

## Try it first

The demo runs in a temporary home folder that is deleted afterwards. It clears the environment and blocks network access, so it cannot touch your real notes or accounts.

```bash
git clone https://github.com/thatmike1/memory-system.git ~/memory-system
cd ~/memory-system
python3 demo.py
```

The demo saves a gallery preview width of 800 px, rejects a stale edit and corrects the width to 1200 px. A search finds the updated note with the instruction to keep the original photos intact. The journal shows both versions and links the correction to the first capture.

Run `python3 demo.py --keep` to inspect the notes, generated index and journal afterwards.

## Set up your own store

```bash
python3 ~/memory-system/memory.py init
```

`init` writes `~/.config/memory-system/config.toml` if it is missing and creates an empty store next to it. The default configuration looks like this.

```toml
root = "notes"        # note folders plus the generated MEMORY.md and ARCHIVE.md
history = "history"   # the append-only journal; must be outside root
archive = "archive"   # the folder listed in ARCHIVE.md instead of MEMORY.md; "" for none
embedder = "none"     # "none" stays offline
scope = []            # folders where the startup and prompt hooks speak; empty means everywhere
provenance = false    # true also journals host, working directory and transcript path

[folders]             # slug = title, in index order
tools = "Tools and how they are set up"
rules = "Rules and preferences"
archive = "Archived notes"
```

Relative paths are resolved from the config file's folder. Change the folders to whatever suits you before the first capture. To keep the notes in a Git repository, point `root` and `history` into it; the helper never commits, it lists the paths it changed so your agent can commit them with its work.

Every command finds the config the same way: `--config FILE`, then the `MEMORY_CONFIG` environment variable, then `~/.config/memory-system/config.toml`. It never looks in the current folder. [CLI.md](CLI.md) lists all commands and options.

## Install the skills

```bash
# Claude Code
python3 ~/memory-system/install-skills.py --dest ~/.claude/skills

# Codex
python3 ~/memory-system/install-skills.py --dest ~/.agents/skills
```

The installer fills the skill templates in with your config: the real command to run, where the notes live, your folder names. Each installed skill is self-contained, with no links back into this checkout except the command it runs, so move the checkout and you re-run the installer.

Run the same command again after changing the config or pulling a new version. It rewrites only what changed, and refuses to overwrite a skill folder it did not create, a file you edited by hand, or a symlink. `--check` compares what is installed with a fresh render and writes nothing; `--dry-run` lists what would change.

The installer pins the selected config in the commands it generates. Leave `MEMORY_ROOT` and `MEMORY_HISTORY` unset for everyday use, since that pair overrides the configured paths for testing. To choose another store, run the installer again with `--config ~/path/to/config.toml`. A custom helper is responsible for selecting its own store.

## Load the index at session start and hint on each prompt

The helper keeps a generated index, `MEMORY.md`, listing every live note with its one-line description. Two hooks make it useful without the agent having to ask:

- `startup` prints the index for a new session.
- `hint` reads the prompt and names up to three notes that look relevant, or stays silent. With the default `embedder = "none"` it is a keyword match on your machine.

An empty `scope` enables these hooks everywhere. To limit them to particular projects, set a value like `scope = ["~/work/gallery"]` in your config. Merge the examples below into existing hook settings to keep your other hooks.

**Claude Code**, in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "python3 \"$HOME/memory-system/memory.py\" startup", "timeout": 5 }] }
    ],
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "python3 \"$HOME/memory-system/memory.py\" hint", "timeout": 5 }] }
    ]
  }
}
```

Claude Code shortens long `SessionStart` output to a preview. Once your index grows past a few thousand words, drop the `SessionStart` hook and import the index from `~/.claude/CLAUDE.md` instead, with a line such as `@~/.config/memory-system/notes/MEMORY.md`.

**Codex**, in `~/.codex/config.toml`:

```toml
[[hooks.SessionStart]]
matcher = "^(startup|resume|clear|compact)$"

[[hooks.SessionStart.hooks]]
type = "command"
command = 'python3 "$HOME/memory-system/memory.py" startup'
timeout = 5

[[hooks.UserPromptSubmit]]

[[hooks.UserPromptSubmit.hooks]]
type = "command"
command = 'python3 "$HOME/memory-system/memory.py" hint'
timeout = 5
```

Codex runs a new or changed hook only after you trust it in `/hooks`.

If you turn on an embedder, `memory.py serve` keeps the note vectors in memory so hints stay fast; the hint falls back to keyword search whenever the service is not running. See [CLI.md](CLI.md).

## Day to day

Talk to the agent normally:

- "Remember that the staging database is reset every Sunday."
- "What did we decide about the export size?"
- "That note about the build cache is wrong, it was fixed in version 3."
- "Review the memory."

The agent also captures and recalls on its own when the work calls for it. Capture is the model's judgment, so it will not notice everything; say "remember this" when something matters. Open tasks and undecided questions belong in your task tracker, not in notes.

## What stays on your machine

By default the Python helper stores and searches data locally. Your coding agent can still send anything it reads to its model provider. The startup hook adds the index to the session, and prompt hints include matching note descriptions. Set `scope` before enabling hooks if you want to limit which projects receive that context.

Keep both notes and history private. The journal includes previous versions, including text removed from a note. If you use Git, review the destination and the files you stage before pushing.

Hosted search requires an explicit selection in the config or on the command line. An API key alone leaves the default search offline. Once you do, the text of each new or changed note and each search query and prompt hint is sent to that provider. [CLI.md](CLI.md) lists the embedders and what each one sends. `--embedder none` keeps any single search local.

The journal records which agent session made each change when the harness exposes its session id. Details that can identify a person or machine (host name, working directory, transcript path) are recorded only with `provenance = true`.

## Scheduled review (optional)

Review is quality control after the fact: notes are usable the moment they are captured. If you want it to happen without remembering, run an agent on a schedule with a bounded job. For example, weekly with cron:

```cron
0 9 * * 1  umask 077 && mkdir -p ~/.local/state && cd ~ && claude -p "Use the memory-review skill: review up to 10 pending captures against their evidence, check notes that state versions, ports or paths against the live system, correct what is wrong through memory-capture, and list only the questions you could not settle." >> ~/.local/state/memory-review.log 2>&1
```

`codex exec "..."` works the same way. Give the agent only the permissions it needs to run the helper and read the sources it checks. The verdicts land in the journal: `accepted`, `corrected` with a link to the fix, `superseded`, `unverified`, `needs-user` for a question only you can answer, or `dismissed`. `memory.py status` shows what is still pending.

## Teams and custom setups

`install-skills.py` takes a few options for people who wrap the helper:

```bash
python3 install-skills.py --dest ./rendered-skills --config ./config.toml \
  --helper 'python3 ~/tools/our-memory.py' \
  --policy team-policy.md --policy memory-capture=capture-rules.md \
  --tilde
```

- `--helper` replaces the command the skills run, for example a wrapper that adds your own validation. `--search` does the same for search.
- `--policy FILE` adds your rules to every skill under a "Local policy" heading; `--policy SKILL=FILE` adds them to one.
- `--tilde` writes paths under your home folder as `~/...`, so a rendered copy reads the same on every machine with the same layout.
- `--skill NAME` installs just one.

Rendering is deterministic, so a team can commit the rendered skills and have CI run the same command with `--check`.

## Remove it

```bash
python3 ~/memory-system/install-skills.py --dest ~/.claude/skills --remove
python3 ~/memory-system/install-skills.py --dest ~/.agents/skills --remove
```

This deletes only the files the installer wrote and leaves anything else in those folders, including skill folders you edited (pass `--force` to remove them anyway). Then take the hooks out of your settings. Your notes and journal stay where the config points until you delete them yourself.

## Development

```bash
python3 -m unittest discover -s tests
python3 demo.py
```

MIT licensed, see [LICENSE](LICENSE).
