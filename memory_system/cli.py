"""the memory.py command line. every command prints JSON (search can print plain lines) and exits 1
with {"error": ...} on stderr when it refuses."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import config as config_module
from . import hooks, search
from . import notes as note_format
from .config import Config, ConfigError
from .store import HARNESSES, REVIEW_OUTCOMES, Store, git_toplevel, producer, read_text

WRITE_COMMANDS = {'init', 'status', 'reconcile', 'read', 'capture', 'review', 'recover', 'resolve', 'rebuild'}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='memory.py', description='traceable Markdown memory for coding agents')
    p.add_argument('--config', help='config file (default: $MEMORY_CONFIG, then ~/.config/memory-system/config.toml)')
    p.add_argument('--root', default=os.environ.get(config_module.ENV_ROOT),
                   help='override the notes root; needs --history too ($MEMORY_ROOT)')
    p.add_argument('--history', default=os.environ.get(config_module.ENV_HISTORY),
                   help='override the journal folder; needs --root too ($MEMORY_HISTORY)')
    commands = p.add_subparsers(dest='command', required=True)
    commands.add_parser('init', help='create the config if missing, the folders and the journal baseline')
    commands.add_parser('status', help='counts and alerts: pending, unreviewed, external changes')
    commands.add_parser('reconcile', help='journal edits made outside the helper as unknown-author changes')
    commands.add_parser('rebuild', help='regenerate MEMORY.md and ARCHIVE.md from the notes, e.g. after a merge')
    read = commands.add_parser('read', help='a note with the sha256 a capture must name')
    read.add_argument('path')
    capture = commands.add_parser('capture', help='write a note through validation and the journal')
    capture.add_argument('path')
    capture.add_argument('--expected', required=True, help="sha256 from read, or 'absent' for a new note")
    content = capture.add_mutually_exclusive_group(required=True)
    content.add_argument('--file', help='UTF-8 draft of the whole note; - for stdin')
    content.add_argument('--delete', action='store_true', help='only for an explicitly justified removal')
    capture.add_argument('--source', required=True)
    capture.add_argument('--evidence', required=True)
    capture.add_argument('--reason', required=True)
    capture.add_argument('--corrects', help='capture id this change corrects')
    review = commands.add_parser('review', help='a bounded batch of unreviewed captures with diffs')
    review.add_argument('--limit', type=int, default=10)
    selection = review.add_mutually_exclusive_group()
    selection.add_argument('--id')
    selection.add_argument('--after', help="continue after the previous page's next_after capture id")
    recover = commands.add_parser('recover', help='finish or abandon interrupted captures')
    recover.add_argument('--repair-tail', action='store_true', help='repair a torn journal line, keeping a backup')
    resolve = commands.add_parser('resolve', help='record a review verdict')
    resolve.add_argument('capture_id')
    resolve.add_argument('--outcome', choices=REVIEW_OUTCOMES, required=True)
    resolve.add_argument('--reason', required=True)
    resolve.add_argument('--correction', help='the capture id that corrected this one')
    resolve.add_argument('--expected-review', help="latest review event id the verdict was drawn against, or 'none'")
    for command in (capture, resolve):
        command.add_argument('--harness', choices=HARNESSES)
        command.add_argument('--session-id')
        command.add_argument('--model', help='the model writing this turn, as it names itself')
    find = commands.add_parser('search', help='keyword or hybrid search over full note bodies')
    find.add_argument('query')
    find.add_argument('--embedder', help='none, bge-m3, local:<model>, gemini or openrouter:<model>; '
                                         'default: the config')
    find.add_argument('--limit', type=int, default=5)
    find.add_argument('--json', action='store_true')
    hint = commands.add_parser('hint', help='prompt hook: name notes relevant to the prompt on stdin')
    hint.add_argument('--agy', action='store_true', help='read an Antigravity CLI PreInvocation event')
    commands.add_parser('startup', help='session start hook: print the index as context')
    serve = commands.add_parser('serve', help='keep document vectors in memory and answer on a Unix socket')
    serve.add_argument('--socket', type=Path, help="default: [search] socket or a per-collection runtime path")
    return p


def resolve_config(args: argparse.Namespace, given: Config | None) -> tuple[Config, bool]:
    """the config this run uses and whether init just created its file."""
    override = bool(args.root) and bool(args.history)
    if given is not None:
        return (given.with_paths(args.root, args.history) if override else given), False
    path = config_module.resolve_config_path(args.config)
    if path.exists():
        loaded = config_module.load(path)
        return (loaded.with_paths(args.root, args.history) if override else loaded), False
    if override:
        return Config(Path(args.root), Path(args.history)), False
    if args.command == 'init':
        config_module.write_default(path)
        return config_module.load(path), True
    raise ConfigError(f'no config at {path}; run `memory.py init` first, or pass --config')


def git_advice(store: Store) -> dict[str, Any] | None:
    """when the journal sits in a Git work tree, say how day files merge and whether that is set up."""
    top = git_toplevel(store.history)
    if top is None:
        return None
    pattern = f'{store.shards.relative_to(top).as_posix()}/*.jsonl' if store.shards.is_relative_to(top) else None
    probe = store.shard('2000-01-01T00:00:00')
    result = subprocess.run(['git', '-C', str(top), 'check-attr', 'merge', '--', str(probe)], capture_output=True,
                            text=True)
    union = result.returncode == 0 and result.stdout.strip().endswith(': union')
    return {
        'repository': str(top),
        'journal_union_merge': union,
        'advice': ('journal day files merge line by line' if union else
                   f'add "{pattern} merge=union" to {top / ".gitattributes"} so journal day files written on two '
                   'branches merge line by line instead of conflicting')
        + '; after any merge run `memory.py rebuild` to regenerate MEMORY.md and ARCHIVE.md, then `status`',
    }


def run(args: argparse.Namespace, config: Config, created: bool, validator: note_format.Validator | None,
        env_fields: Mapping[str, str] | None) -> Any:
    if args.command == 'search':
        return run_search(args, config)
    if args.command == 'serve':
        embedder = search.make_embedder(config.embedder, key_file=config.key_file, zdr=config.zdr)
        if embedder is None:
            raise ValueError('serve needs an embedder; set embedder in the config (keyword search needs no daemon)')
        try:
            search.serve(config.root, args.socket or config.socket_path, embedder, folders=list(config.folders),
                         vectors_root=config.vectors, collection=config.collection_id)
        except KeyboardInterrupt:
            pass
        return None

    store = Store(config.root, config.history, config=config, validator=validator)

    def who() -> dict[str, Any]:
        return producer(getattr(args, 'harness', None), getattr(args, 'session_id', None),
                        getattr(args, 'model', None), extended=config.provenance, env_fields=env_fields)

    with store.locked():
        if args.command == 'init':
            return run_init(store, config, created, who())
        if args.command == 'capture':
            after = None if args.delete else sys.stdin.read() if args.file == '-' else read_text(args.file)
            return store.capture(args.path, args.expected, after, args.source, args.evidence, args.reason,
                                 who(), args.corrects)
        if args.command == 'read':
            return store.read(args.path)
        if args.command == 'review':
            return store.review(args.limit, args.id, args.after)
        if args.command == 'resolve':
            return store.resolve(args.capture_id, args.outcome, args.reason, who(), args.correction,
                                 args.expected_review)
        if args.command == 'recover':
            return store.recover(args.repair_tail)
        return getattr(store, args.command)()


def run_init(store: Store, config: Config, created: bool, who: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {'config': str(config.path) if config.path else None, 'config_created': created,
                              'root': str(store.root), 'history': str(store.history)}
    if store.journal_files() and store.events():
        result |= {'already_initialized': True, 'status': store.status()}
    else:
        for folder in config.folders:
            (store.root / folder).mkdir(parents=True, exist_ok=True)
        baseline = store.init(who)
        result |= {'baseline_id': baseline['id'], 'notes': len(baseline['notes']),
                   'indexes': [str(store.root / n) for n in note_format.INDEX_NAMES]}
    advice = git_advice(store)
    if advice:
        result['git'] = advice
    return result


def run_search(args: argparse.Namespace, config: Config) -> Any:
    if args.limit < 1:
        raise ValueError('--limit must be at least 1')
    name = args.embedder or config.embedder
    notes = search.load_notes(config.root, strict=False, folders=list(config.folders))
    fallback = None
    try:
        embedder = search.make_embedder(name, key_file=config.key_file, zdr=config.zdr)
        hits = search.search_notes(notes, args.query, args.limit, embedder=embedder, vectors_root=config.vectors)
    except (RuntimeError, OSError) as error:
        # an embedder named on the command line must work; the configured default may fall back.
        if args.embedder or name == 'none':
            raise
        fallback = str(error)
        name = 'none'
        hits = search.search_notes(notes, args.query, args.limit)
    if not args.json:
        if fallback:
            print(f'memory.py: {fallback}; showing keyword results', file=sys.stderr)
        return '\n'.join(f'{i}. {h.note.relative_path} — {h.note.description}' for i, h in enumerate(hits, 1))
    payload = search.render_payload(args.query, name, hits) | {'root': str(config.root)}
    if fallback:
        payload['fallback'] = fallback
    return payload


def read_event() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def main(argv: Sequence[str] | None = None, *, config: Config | None = None,
         validator: note_format.Validator | None = None, env_fields: Mapping[str, str] | None = None) -> int:
    """run one command. a wrapper may pass its own config (ignoring MEMORY_CONFIG), a custom
    validator for its collection, and the environment variables extended provenance records."""
    p = parser()
    args = p.parse_args(argv)
    # Windows pipes default to the ANSI code page; notes and drafts are UTF-8.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    if bool(args.root) != bool(args.history):
        p.error('override root and history together, so test data cannot enter a live journal')
    if args.command in ('hint', 'startup'):
        # a hook must never block or break the session
        try:
            resolved, _ = resolve_config(args, config)
            event = read_event()
            output = hooks.hint(resolved, event, args.agy) if args.command == 'hint' else hooks.startup(resolved, event)
            if output is not None:
                print(json.dumps(output, ensure_ascii=False))
        except Exception as error:  # noqa: BLE001
            print(f'memory.py {args.command}: {type(error).__name__}: {error}', file=sys.stderr)
        return 0
    try:
        resolved, created = resolve_config(args, config)
        result = run(args, resolved, created, validator, env_fields)
        if isinstance(result, str):
            if result:
                print(result)
        elif result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError, RuntimeError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
