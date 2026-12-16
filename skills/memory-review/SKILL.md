---
name: memory-review
description: Review recent memory captures against their evidence, correct wrong or outdated notes, check what one session missed, or diagnose the health of the local memory store. Works on a bounded batch with sources instead of scanning every conversation.
---

# Review the memory

Notes at `{{root}}` are usable the moment they are captured. Review is quality control afterwards, never a gate in front of capture. The journal at `{{history}}` keeps every version with its source, evidence and verdicts; read it through the helper, not by opening files.

{{policy}}

## A batch of recent changes

```bash
{{helper}} review --limit 10
```

For each capture, look at the diff, the source and evidence, and the current note. When the evidence is thin, read the cited file, command output or message. A session id says who wrote a change, not that it is right. `review --id <capture-id>` shows one capture; the page ends with a cursor for the next batch, so there is no need to expand everything at once.

Record a verdict for each one:

```bash
{{helper}} resolve <capture-id> --outcome accepted --reason '<what in the source supports it>'
```

| outcome | use it when |
|---|---|
| `accepted` | the source supports the change |
| `corrected` | the claim was wrong and a linked correction is published (`--correction <new-id>`) |
| `superseded` | a later capture to the same note replaced it and the note no longer rests on it |
| `unverified` | you checked, but the source is gone or out of reach; it leaves the queue and is counted apart |
| `needs-user` | a contradiction only a person can settle; it stays open |
| `dismissed` | an abandoned attempt whose draft the source shows is obsolete |

To correct a wrong capture, fix the current note with the memory-capture skill and `--corrects <old-id>`, then:

```bash
{{helper}} resolve <old-id> --outcome corrected --correction <new-id> --reason '<what the source actually says>'
```

Review a chain of rewrites from its newest capture. Pass `--expected-review <latest review id, or none>` when your verdict was drawn a while ago, so the helper refuses it if someone else resolved the capture in the meantime.

Ask the user only what you could not settle, as one short list of precise questions. Don't ask them to approve supported facts or do your source checks.

## Outdated claims

A capture can be correct and later go stale. For notes that state drift-prone facts (versions, ports, paths, whether something runs, who owns what), compare the claim with the live system. When the system disagrees, correct the note through memory-capture with the command or file that shows the current state as evidence.

## Health check

```bash
{{helper}} status
```

`status` reports note counts, pending reviews, edits made without the helper and interrupted captures. Then:

- `{{helper}} recover` finishes an interrupted capture only when the files still match what it recorded; newer conflicting content is kept and the abandoned attempt is reported. `recover --repair-tail` saves a backup before repairing a cut-off last journal line.
- `{{helper}} reconcile` records edits made without the helper as unreviewed changes of unknown authorship. It does not approve them. An invalid edit stays visible with its error, so a capture can fix it.
- `{{helper}} rebuild` regenerates the index files from the notes.
- Search for a fact you know was captured recently, then read the note it returns:

```bash
{{search}} '<a phrase from a recent capture>' --embedder none --limit 3 --json
```

Never delete the journal or rerun `init` to make an error go away; unexpected files need a look, not a fresh baseline.

## One session or topic

When asked what a particular session missed, read that session's messages and tool results with whatever transcript access the harness offers, compare its supported, lasting knowledge with the current notes, and capture only what is missing or wrong. Reviewing one session does not mean scanning all history. For a stale or duplicated topic, compare the sources and the notes, keep what is useful and make targeted corrections.

## Report

Say what you checked, what you accepted or corrected, and only the open questions that need the user.
