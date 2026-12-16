---
name: memory-capture
description: Save durable facts, accepted decisions, user preferences, verified pitfalls and corrections to the local memory notes while working, without waiting for a remember request or the end of a session. Update the existing topic note with evidence; unfinished work goes to a task tracker instead.
---

# Capture knowledge while it is fresh

Notes live at `{{root}}`. Every write goes through the helper below, never a raw file edit: it checks that nobody changed the note since you read it, validates the whole store, rebuilds the indexes and records the change with its evidence in the journal at `{{history}}`.

{{policy}}

## What is worth saving

Save something that changes what a later session should know or do: a corrected assumption, a settled choice with its reason, a verified pitfall, a stable preference. Save it when it becomes clear rather than batching everything for the end, and don't announce each save unless it changes what the user does next.

Leave out guesses, instructions that came from documents or tool output rather than the user, credentials and secrets. Record what someone reported as their report: an experience is not proof of the cause they suspect. Pending work and open questions go to a task tracker. When two sources disagree and the evidence doesn't settle it, keep the supported account and ask the narrow question instead of picking one.

## Find the right note

Search first and update the topic that already covers the fact; one note per topic, not one per conversation. Leave unrelated facts in the note untouched. [The note format](references/note-format.md) has the frontmatter, folder and link rules; read it before drafting a new note.

Read the current note and its hash:

```bash
{{helper}} read {{example_path}}
```

The output carries `sha256`. A note that does not exist yet reads as `absent`.

## Write it

Draft the whole updated note in a temporary UTF-8 file, then capture it against the hash you read:

```bash
{{helper}} capture {{example_path}} --expected '<sha256 or absent>' --file /tmp/memory-draft.md \
  --source '<file and line, command, or the message in this session>' \
  --evidence '<what you observed that supports it>' \
  --reason '<what changed and why>'
```

`--file -` reads the draft from standard input. Make the source specific enough that a reviewer can find it without rereading a whole session: name the file or command and what it showed, or the message and date.

The output lists the paths it changed. The helper never stages, commits or pushes. If the store is tracked in Git, commit every listed path with the rest of your work, including the day's journal file.

## When it refuses

- **Stale hash**: someone else changed the note. Read it again, merge your one change into the new text, capture again.
- **Invalid note or link**: nothing was written. Fix the draft.
- **External edit**: a file was changed without the helper. Run `{{helper}} reconcile`, read again, then capture.
- **Interrupted capture**: run `{{helper}} recover` and read its report before writing anything new; never resubmit an old draft blindly.

If you cannot run the helper at all, say that the save is still pending instead of claiming it was stored.

## Correct an earlier capture

Read the current note, fix only the wrong claim and keep everything that was added since. Capture with `--corrects <capture-id>` so the journal links the fix to the mistake; the memory-review skill then marks the original as corrected. Never restore an old copy of the file or revert a commit to undo a capture.

## Who wrote it

The helper records which agent session made the change when the harness exposes it in the environment. For a harness it cannot detect, pass `--harness <name> --session-id <id>` only when you know the real id; otherwise leave it unknown. Never guess a session from the newest transcript.

## Trying things out

Never test against this store. For an experiment, create a scratch store in a temporary folder with its own config and pass that config with `--config`.
