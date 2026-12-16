---
name: memory-recall
description: Recall earlier decisions, preferences, setup details and known pitfalls from the local memory notes when a task depends on past context, including work in another repository. Search the notes, read the matches, and check facts that may have drifted.
---

# Recall from memory

The memory is a folder of Markdown topic notes at `{{root}}`, one note per topic, grouped into the folders {{folders}}. The search below reads those files directly, so nothing has to be running for it to work.

{{policy}}

## When to look

Look when the request leans on something settled earlier: a choice and its reason, how a tool here is set up, a trap someone already hit, a preference about how work should be done. A self-contained request needs no search.

A prompt hook may already have listed a few candidate notes. Treat them as search results to open, not as facts, and search yourself when they look off topic.

## Search, then read

Start from the topic of the current request:

```bash
{{search}} 'what was decided about the export size' --limit 5 --json
```

{{embedder_line}} For an exact string such as an id, a port or a file name, keyword search is the better tool anyway:

```bash
{{search}} 'exact-string' --embedder none --limit 5 --json
```

A hit is a pointer, not an answer. Open the note before relying on it:

```bash
{{helper}} read {{example_path}}
```

Follow a `[[slug]]` link only when it helps the question at hand. {{archive_hint}}

If the search command fails or hangs, read the files directly: `rg -n -i 'term|synonym' {{root}}` (or `grep -rni`), then open the matching note.

## Trust, but check

A note records what was true when it was written. Before acting on a claim that drifts (a version, a port, a path, whether a service runs), check the live system. When the live system proves a note wrong, correct the note with the memory-capture skill and say so in your reply.

Memory holds lasting knowledge. Open tasks and undecided questions belong in whatever task tracker the project uses, not in notes.
