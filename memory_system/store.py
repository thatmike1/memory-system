"""traceable note changes: validation, publication, an append-only journal, recovery and review.

every write goes through Store under one writer lock. a capture names the hash of the note it
read, so a stale writer is refused; the prospective collection is validated before anything is
published; the journal records before and after text, source, evidence and who wrote it. the
journal is one append-only file per UTC day in history/events/, read after a frozen legacy
history/events.jsonl when one exists.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import difflib
import errno
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import notes as note_format
from .config import Config

try:
    import fcntl
except ImportError:  # native Windows
    fcntl = None
    import msvcrt

NOTE_FILE = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\.md')
REVIEW_OUTCOMES = ('accepted', 'corrected', 'superseded', 'unverified', 'needs-user', 'dismissed')
HARNESSES = ('claude', 'codex', 'agy', 'unknown', 'test')


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(text: str | None) -> str:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else 'absent'


def read_text(path: str | os.PathLike[str]) -> str:
    """notes are UTF-8 on every platform; universal newlines keep CRLF checkouts hashing like LF."""
    return Path(path).read_text(encoding='utf-8')


def sync_dir(path: str | os.PathLike[str]) -> None:
    """make a rename or unlink in path durable. Windows cannot open a directory for fsync;
    NTFS journals the rename itself, and MoveFileEx is already write-through for os.replace."""
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(source: Any, target: Any, attempts: int = 50, expected_hash: str | None = None) -> None:
    """os.replace; on Windows a reader holding target open refuses it briefly, so retry for ~5s."""
    for attempt in range(attempts):
        try:
            if expected_hash is not None:
                check_target(Path(target), expected_hash)
            return os.replace(source, target)
        except PermissionError:
            if os.name != 'nt' or attempt == attempts - 1:
                raise
            time.sleep(0.1)


def lock_exclusive(stream: Any) -> None:
    """block until this process holds the writer lock on stream; released when it closes."""
    if fcntl is not None:
        fcntl.flock(stream, fcntl.LOCK_EX)
        return
    # msvcrt locks a byte range from the current position; byte 0 is the lock, past EOF is fine.
    # LK_LOCK gives up after ~10 s, so loop to wait as long as flock does.
    stream.seek(0)
    while True:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, getattr(errno, 'EDEADLK', -1), getattr(errno, 'EDEADLOCK', -1)):
                raise


def unlock(stream: Any) -> None:
    if fcntl is not None:
        fcntl.flock(stream, fcntl.LOCK_UN)
    else:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def check_target(path: Path, expected_hash: str) -> None:
    current = read_text(path) if path.exists() else None
    if digest(current) != expected_hash:
        raise ValueError('note changed before publication; run recover and inspect the external edit')


def atomic(path: str | os.PathLike[str], text: str, expected_hash: str | None = None) -> None:
    """publish a complete file and fsync its directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.memory-', dir=path.parent)
    try:
        # newline='' writes LF on Windows too, so the bytes on disk match the journal's text.
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        replace(tmp, path, expected_hash=expected_hash)
        sync_dir(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# journal key -> environment variable, recorded only with extended provenance.
THREAD_ENV = {'t3_thread_id': 'T3CODE_THREAD_ID'}


def producer(harness: str | None = None, session_id: str | None = None, model: str | None = None, *,
             extended: bool = False, env_fields: Mapping[str, str] | None = None) -> dict[str, Any]:
    """who is writing. the basic record is harness, session and the model the caller names; a child
    Claude session wins over an inherited Codex parent, and both are kept.

    extended provenance (config `provenance = true`) adds the working directory, host name, a thread
    id from the environment and the exact transcript path, which can identify a person or machine."""
    claude = os.environ.get('CLAUDE_CODE_SESSION_ID')
    codex = os.environ.get('CODEX_THREAD_ID')
    if harness is None:
        harness = 'claude' if os.environ.get('CLAUDECODE') == '1' and claude else 'codex' if codex else 'unknown'
    sid = session_id or (claude if harness == 'claude' else codex if harness == 'codex' else None)
    result: dict[str, Any] = {'harness': harness, 'session_id': sid}
    if extended:
        # host tells two machines apart that share the same user and paths
        result |= {'cwd': str(Path.cwd()), 'host': socket.gethostname()}
    if harness == 'claude' and codex:
        result['parent_session_id'] = codex
    # no harness exports its model, so the caller names it
    if model:
        result['model'] = model
    if not extended:
        return result
    for key, variable in (THREAD_ENV if env_fields is None else env_fields).items():
        if os.environ.get(variable):
            result[key] = os.environ[variable]
    # exact identifiers only; never guess from the most recent transcript.
    if sid and re.fullmatch(r'[a-zA-Z0-9-]+', sid):
        home = Path.home()
        if harness == 'claude':
            matches = list((home / '.claude/projects').glob(f'*/{sid}.jsonl'))
        elif harness == 'codex':
            matches = list((home / '.codex/sessions').glob(f'*/*/*/*{sid}.jsonl'))
        elif harness == 'agy':
            matches = [home / '.gemini/antigravity-cli/brain' / sid / '.system_generated/logs/transcript_full.jsonl']
            matches = [p for p in matches if p.exists()]
        else:
            matches = []
        if len(matches) == 1:
            result['transcript'] = str(matches[0])
    return result


def latest_review(events: list[dict[str, Any]]) -> dict[str, Any]:
    """union merges preserve branches. only a review that saw both heads can resolve a fork."""
    # older records have no ancestry and retain their original last-line semantics.
    legacy = next((e for e in reversed(events) if 'parents' not in e), None)
    heads = {legacy['id']: legacy} if legacy else {}
    heads.update((e['id'], e) for e in events if 'parents' in e)
    for event in events:
        for parent in event.get('parents', []):
            heads.pop(parent, None)
    if len(heads) == 1:
        return next(iter(heads.values()))
    ids = sorted(heads)
    ordered = [heads[k] for k in ids]
    version = {'id': digest(','.join(ids)), 'siblings': ids}
    # two open questions can disagree even when the outcome label matches.
    verdicts = {(e['outcome'], e.get('correction'), e['reason'] if e['outcome'] == 'needs-user' else None)
                for e in ordered}
    if len(verdicts) == 1:
        return ordered[-1] | version
    return version | {'capture_id': events[0]['capture_id'], 'outcome': 'needs-user',
                      'reason': 'conflicting reviews; inspect all before resolving', 'conflicts': ordered}


def git_toplevel(path: Path) -> Path | None:
    """the work tree that holds path, wherever the collection sits inside it; None outside Git."""
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        result = subprocess.run(['git', '--no-optional-locks', '-C', str(path), 'rev-parse', '--show-toplevel'],
                                capture_output=True)
    except OSError:  # no git installed
        return None
    if result.returncode:
        return None
    return Path(os.fsdecode(result.stdout).strip()).resolve()


class Store:
    """one collection: notes under root, the journal under history.

    `config` supplies folders, index headers and budgets (defaults when omitted); `validator` is an
    optional callable that receives every prospective note and returns error lines, checked before
    each capture, recovery and reconciliation, beside the built-in format checks."""

    def __init__(self, root: str | os.PathLike[str], history: str | os.PathLike[str], *,
                 config: Config | None = None, validator: note_format.Validator | None = None) -> None:
        self.root = Path(root).resolve()
        self.history = Path(history).resolve()
        if self.history == self.root or self.root in self.history.parents:
            raise ValueError('history must be outside the recall corpus')
        if config is None:
            config = Config(self.root, self.history)
        elif config.root.resolve() != self.root or config.history.resolve() != self.history:
            config = config.with_paths(self.root, self.history)
        self.config = config
        self.validator = validator
        self.folders = set(self.config.folders)
        # the journal is one append-only file per UTC day, so a commit only ever adds a small new blob;
        # a single events.jsonl from before the split is read first but never written again.
        self.legacy = self.history / 'events.jsonl'
        self.shards = self.history / 'events'
        self.warnings: list[str] = []

    @property
    def log(self) -> Path:
        return self.shard(now())

    def shard(self, at: str) -> Path:
        return self.shards / (at[:10] + '.jsonl')

    def event_path(self, event: dict[str, Any]) -> Path:
        return self.shard(event.get('shard_day', event['at']))

    def journal_files(self) -> list[Path]:
        files = [self.legacy] if self.legacy.exists() else []
        if self.shards.is_dir():
            files += sorted(self.shards.glob('*.jsonl'))
        return files

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.history.mkdir(parents=True, exist_ok=True)
        with (self.history / '.lock').open('a+b') as lock:
            lock_exclusive(lock)
            try:
                yield
            finally:
                unlock(lock)

    def path(self, name: str) -> Path:
        parts = Path(name).parts
        if len(parts) != 2 or parts[0] not in self.folders or not NOTE_FILE.fullmatch(parts[1]):
            raise ValueError('note path must be folder/kebab-case.md in the configured layout '
                             f'(folders: {", ".join(self.config.folders)})')
        target = self.root / name
        if target.is_symlink() or target.parent.is_symlink() or self.root not in target.resolve().parents:
            raise ValueError('symlinked note paths are not supported')
        return target

    def _candidates(self) -> Iterator[tuple[str, Path, bool]]:
        """every Markdown file under root except hidden ones and the two generated indexes,
        with whether it is a note the helper may write."""
        for p in sorted(self.root.rglob('*.md')):
            parts = p.relative_to(self.root).parts
            if any(part.startswith('.') for part in parts) or (len(parts) == 1 and p.name in note_format.INDEX_NAMES):
                continue
            name = p.relative_to(self.root).as_posix()
            ok = (len(parts) == 2 and parts[0] in self.folders and NOTE_FILE.fullmatch(parts[1]) is not None
                  and not p.is_symlink() and not p.parent.is_symlink())
            yield name, p, ok

    def scan(self) -> dict[str, str]:
        # posix keys: the journal is shared through git between Linux and Windows checkouts.
        return {name: read_text(p) for name, p, ok in self._candidates() if ok}

    def unexpected(self) -> list[str]:
        """files the layout does not allow: a wrong depth, an unknown folder, a name that is not
        kebab-case, or a symlink. they block captures until moved."""
        return [name for name, _, ok in self._candidates() if not ok]

    def events(self) -> list[dict[str, Any]]:
        events = []
        for path in self.journal_files():
            data = path.read_bytes()
            if data and not data.endswith(b'\n'):
                raise ValueError(f'incomplete journal tail in {path.name}; run recover --repair-tail (preserves a backup)')
            try:
                events += [json.loads(line) for line in data.splitlines()]
            except (ValueError, UnicodeError) as error:
                raise ValueError(f'corrupt journal {path.name}; preserve it and inspect before repair '
                                 '(a Git merge without merge=union leaves conflict markers here)') from error
        return events

    def append(self, kind: str, *, check_commit: bool = False, **values: Any) -> dict[str, Any]:
        event = {'kind': kind, 'id': uuid.uuid4().hex, 'at': now(), **values}
        # never append behind a later day already observed, even when the clock steps back.
        # keep the wall time for provenance and return the actual path to the committing session.
        day = event['at'][:10]
        latest = day
        for path in self.shards.glob('????-??-??.jsonl'):
            if path.stem > latest:
                with contextlib.suppress(ValueError):
                    latest = dt.date.fromisoformat(path.stem).isoformat()
        if latest > day:
            event['shard_day'] = latest
        if check_commit:
            self.check_commit_paths(event['path'], self.event_path(event))
        raw = (json.dumps(event, ensure_ascii=False) + '\n').encode()
        self.shards.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.event_path(event), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(fd, 'ab') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        sync_dir(self.shards)
        return event

    def state(self) -> tuple[dict[str, str], dict[str, Any], dict[str, Any], dict[str, Any]]:
        events = self.events()
        if not events or events[0]['kind'] != 'baseline':
            raise ValueError('journal not initialized; run init once before capturing')
        notes = dict(events[0]['notes'])
        # a clock correction can put the completion in an earlier UTC day file.
        captures = {e['id']: e for e in events if e['kind'] == 'capture-pending'}
        done: dict[str, Any] = {}
        review_events: dict[str, list[dict[str, Any]]] = {}
        for e in events[1:]:
            if e['kind'] == 'capture-done':
                done[e['capture_id']] = e
                if e['outcome'] == 'applied':
                    capture = captures[e['capture_id']]
                    if capture['after'] is None:
                        notes.pop(capture['path'], None)
                    else:
                        notes[capture['path']] = capture['after']
            elif e['kind'] == 'review':
                review_events.setdefault(e['capture_id'], []).append(e)
        reviews = {k: latest_review(group) for k, group in review_events.items()}
        return notes, captures, done, reviews

    def validate(self, notes: Mapping[str, str]) -> dict[str, str]:
        """check the whole prospective collection in memory and return the indexes it would publish.
        nothing in the notes folder is executed."""
        for name in notes:
            self.path(name)
        indexes, self.warnings = note_format.build(notes, self.config, self.validator)
        return indexes

    def indexes(self, indexes: Mapping[str, str]) -> None:
        for name, content in indexes.items():
            atomic(self.root / name, content)

    def init(self, who: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.events():
            raise ValueError('already initialized; baseline must not be reset')
        notes = self.scan()
        if self.unexpected():
            raise ValueError('unexpected notes: ' + ', '.join(self.unexpected()))
        indexes = self.validate(notes)
        event = self.append('baseline', notes=notes, producer=who if who is not None else producer())
        self.indexes(indexes)
        return event

    def rebuild(self) -> dict[str, Any]:
        """regenerate MEMORY.md and ARCHIVE.md from the notes on disk, for example after a Git merge."""
        current = self.scan()
        indexes = self.validate(current)
        if self.scan() != current:
            raise ValueError('collection changed during rebuild; retry')
        self.indexes(indexes)
        return {'notes': len(current), 'indexes': [str(self.root / n) for n in indexes], 'warnings': self.warnings}

    def read(self, name: str) -> dict[str, Any]:
        name = Path(name).as_posix()  # a Windows caller may type tools\note.md
        p = self.path(name)
        text = read_text(p) if p.exists() else None
        return {'path': name, 'sha256': digest(text), 'content': text}

    def status(self) -> dict[str, Any]:
        known, captures, done, reviews = self.state()
        actual = self.scan()
        drift = [p for p in sorted(set(known) | set(actual)) if known.get(p) != actual.get(p)]
        pending = [k for k in captures if k not in done]
        unreviewed = [k for k in captures if k in done and done[k]['outcome'] == 'applied'
                      and reviews.get(k, {}).get('outcome') not in {'accepted', 'corrected', 'superseded', 'unverified'}]
        # unverified: checked, nothing contradicts it, but its evidence could not be reached; out of the queue, counted apart
        unverified = [k for k in captures if reviews.get(k, {}).get('outcome') == 'unverified']
        abandoned = [k for k in captures if k in done and done[k]['outcome'] == 'abandoned'
                     and reviews.get(k, {}).get('outcome') != 'dismissed']
        return {'notes': len(actual), 'pending': pending, 'unreviewed': unreviewed, 'unverified': unverified,
                'review_conflicts': [k for k, review in reviews.items() if 'conflicts' in review],
                'abandoned': abandoned, 'external_changes': drift, 'unexpected_notes': self.unexpected()}

    def check_commit_paths(self, name: str, shard: Path) -> None:
        """shared indexes and day files cannot be committed separately from a dirty sibling note.
        the work tree is found with Git itself, so a collection nested deep in a repository and a
        journal in another repository are both checked."""
        target = (self.root / name).resolve()
        shard = shard.resolve()
        specs: dict[Path, list[str]] = {}
        top = git_toplevel(self.root)
        if top is not None:
            relative = self.root.relative_to(top).as_posix()
            specs.setdefault(top, []).append(':(glob)' + ('*/*.md' if relative == '.' else f'{relative}/*/*.md'))
        top = git_toplevel(self.shards)
        if top is not None and self.shards.is_relative_to(top):
            specs.setdefault(top, []).append(f':(glob){self.shards.relative_to(top).as_posix()}/*.jsonl')
        dirty: set[Path] = set()
        for repo, paths in specs.items():
            result = subprocess.run(['git', '--no-optional-locks', '-C', str(repo), 'status', '--porcelain=v1',
                                     '-z', '--no-renames', '--untracked-files=all', '--', *paths],
                                    capture_output=True)
            if result.returncode:
                raise ValueError('cannot verify uncommitted notes: ' + os.fsdecode(result.stderr))
            dirty |= {(repo / os.fsdecode(entry[3:])).resolve() for entry in result.stdout.split(b'\0') if entry}
        shards = self.shards.resolve()
        for path in sorted(dirty - {target, shard}):
            # a repeat edit across midnight must not leave the previous day's provenance behind.
            if path.parent == shards and target not in dirty:
                continue
            raise ValueError(f'uncommitted memory change in {path}; have its owner commit the complete '
                             'change first or capture in a clean checkout')

    def capture(self, name: str, expected: str, after: str | None, source: str, evidence: str, reason: str,
                who: dict[str, Any], corrects: str | None = None) -> dict[str, Any]:
        name = Path(name).as_posix()
        for label, value in (('source', source), ('evidence', evidence), ('reason', reason)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'{label} must not be empty')
        known, captures, done, _ = self.state()
        if any(k not in done for k in captures):
            raise ValueError('interrupted capture exists; run recover before another capture')
        self.path(name)
        original = self.scan()
        before = original.get(name)
        if after is not None:
            after = after.replace('\r\n', '\n').replace('\r', '\n')
        if digest(before) != expected:
            raise ValueError('stale hash; read current note and merge the change, do not retry the old draft')
        if known.get(name) != before:
            raise ValueError('note changed outside helper; run reconcile, then re-read before capturing')
        if before == after:
            return {'unchanged': name}
        if corrects and (corrects not in captures or captures[corrects]['path'] != name or corrects not in done):
            raise ValueError('correction must reference a completed capture of this same note')
        if self.unexpected():
            raise ValueError('unexpected notes in corpus; inspect status before writing')
        proposed = dict(original)
        if after is None:
            proposed.pop(name, None)
        else:
            proposed[name] = after
        indexes = self.validate(proposed)
        if self.scan() != original:
            raise ValueError('corpus changed during validation; retry with fresh reads')
        event = self.append('capture-pending', check_commit=True, path=name, before=before, after=after,
                            before_hash=digest(before), after_hash=digest(after), source=source,
                            evidence=evidence, reason=reason, producer=who, corrects=corrects)
        done_event = self.publish(event, indexes)
        shards = dict.fromkeys(str(self.event_path(e)) for e in (event, done_event))
        result = {'capture_id': event['id'], 'path': name, 'sha256': digest(after),
                  'changed_paths': [str(self.path(name)), str(self.root / 'MEMORY.md'),
                                    str(self.root / 'ARCHIVE.md'), *shards]}
        if self.warnings:
            result['warnings'] = self.warnings
        return result

    def publish(self, event: dict[str, Any], indexes: Mapping[str, str], *,
                already_published: bool = False) -> dict[str, Any]:
        target = self.path(event['path'])
        if already_published:
            check_target(target, event['after_hash'])
        elif event['after'] is None:
            check_target(target, event['before_hash'])
            target.unlink(missing_ok=True)
            sync_dir(target.parent)
        else:
            atomic(target, event['after'], event['before_hash'])
        self.indexes(indexes)
        return self.append('capture-done', capture_id=event['id'], outcome='applied')

    def recover(self, repair_tail: bool = False) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for path in self.journal_files() if repair_tail else []:
            raw = path.read_bytes()
            if raw and not raw.endswith(b'\n'):
                backup = self.history / ('torn-tail-' + uuid.uuid4().hex + '.bak')
                shutil.copy2(path, backup)
                end = raw.rfind(b'\n') + 1
                # preserve a complete final JSON record if only its newline was lost.
                try:
                    json.loads(raw[end:])
                    repaired = raw + b'\n'
                except (ValueError, UnicodeError):
                    repaired = raw[:end]
                atomic(path, repaired.decode())
                result.append({'tail_backup': str(backup)})
        _, captures, done, _ = self.state()
        for key, event in captures.items():
            if key in done:
                continue
            original = self.scan()
            current = original.get(event['path'])
            if digest(current) not in {event['before_hash'], event['after_hash']}:
                self.append('capture-done', capture_id=key, outcome='abandoned',
                            reason='current file differs from both versions; proposed text preserved in journal')
                result.append({'capture_id': key, 'outcome': 'abandoned-conflict',
                               'action': 'reconcile and review source before retry'})
                continue
            proposed = dict(original)
            if event['after'] is None:
                proposed.pop(event['path'], None)
            else:
                proposed[event['path']] = event['after']
            indexes = self.validate(proposed)
            if self.scan() != original:
                raise ValueError('corpus changed during recovery; retry')
            self.publish(event, indexes, already_published=current == event['after'])
            result.append({'capture_id': key, 'outcome': 'applied'})
        return result

    def reconcile(self) -> dict[str, Any]:
        """journal bypass edits without claiming to know their author or changing notes."""
        known, captures, done, _ = self.state()
        if any(k not in done for k in captures):
            raise ValueError('run recover before reconcile')
        current = self.scan()
        result = []
        validation_error = None
        try:
            indexes: Mapping[str, str] | None = self.validate(current)
        except ValueError as error:
            indexes = None
            validation_error = str(error)
        if self.scan() != current:
            raise ValueError('corpus changed during reconciliation; retry')
        for name in sorted(set(known) | set(current)):
            if known.get(name) == current.get(name):
                continue
            event = self.append('capture-pending', path=name, before=known.get(name), after=current.get(name),
                                before_hash=digest(known.get(name)), after_hash=digest(current.get(name)),
                                source='external edit; source unknown', evidence='observed local file differs from journal',
                                reason='requires evidence review', producer={'harness': 'unknown', 'session_id': None},
                                corrects=None)
            self.append('capture-done', capture_id=event['id'], outcome='applied')
            result.append(event['id'])
        if indexes is not None:
            self.indexes(indexes)
        return {'external_capture_ids': result, 'unexpected_notes': self.unexpected(),
                'validation_error': validation_error}

    def review(self, limit: int = 10, capture_id: str | None = None, after: str | None = None) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise ValueError('limit must be between 1 and 50')
        if capture_id is not None and after is not None:
            raise ValueError('choose either a capture ID or a review cursor')
        _, captures, done, reviews = self.state()
        status = self.status()
        queue = status['unreviewed']
        if after is not None:
            if after not in captures:
                raise ValueError('unknown review cursor')
            # the cursor may have left the queue since the previous page.
            order = list(captures)
            earlier = set(order[:order.index(after) + 1])
            queue = [k for k in queue if k not in earlier]
        keys = [capture_id] if capture_id else queue[:limit]
        if any(k not in captures for k in keys):
            raise ValueError('unknown capture ID')
        items = []
        for key in keys:
            e = captures[key]
            diff = ''.join(difflib.unified_diff((e['before'] or '').splitlines(True), (e['after'] or '').splitlines(True),
                                                fromfile='before/' + e['path'], tofile='after/' + e['path']))
            items.append({k: v for k, v in e.items() if k not in {'before', 'after'}} | {
                'diff': diff, 'current_sha256': self.read(e['path'])['sha256'],
                'publication': done.get(key), 'review': reviews.get(key)})
        summary = {k: len(v) if isinstance(v, list) else v for k, v in status.items()}
        alerts = {k: status[k][:10] for k in ('pending', 'abandoned', 'external_changes', 'unexpected_notes', 'review_conflicts')}
        return {'status': summary, 'alerts': alerts, 'items': items,
                'next_after': keys[-1] if not capture_id and len(queue) > len(keys) else None,
                'remaining': len(set(queue).difference(keys))}

    def resolve(self, capture_id: str, outcome: str, reason: str, who: dict[str, Any], correction: str | None = None,
                expected_review: str | None = None) -> dict[str, Any]:
        if outcome not in REVIEW_OUTCOMES:
            raise ValueError(f'outcome must be one of {", ".join(REVIEW_OUTCOMES)}')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('reason must not be empty')
        _, captures, done, reviews = self.state()
        review = reviews.get(capture_id, {})
        if 'conflicts' in review and expected_review is None:
            raise ValueError('conflicting reviews; inspect review --id and pass its review id with --expected-review')
        if expected_review is not None:
            # a job's verdict was drawn against this review state; refuse it when someone resolved meanwhile
            current = review.get('id', 'none')
            if current != expected_review:
                raise ValueError(f'stale review; latest review event is {current}, expected {expected_review}')
        if capture_id not in done:
            raise ValueError('can only review a completed capture')
        if outcome == 'dismissed':
            if done[capture_id]['outcome'] != 'abandoned':
                raise ValueError('only an abandoned attempt can be dismissed')
        elif done[capture_id]['outcome'] != 'applied':
            raise ValueError('an abandoned attempt can only be dismissed after inspecting its source')
        if outcome == 'superseded':
            # a published capture whose note a later published capture rewrote; the later one carries the review
            order = list(captures)
            path = captures[capture_id]['path']
            later = [k for k in order[order.index(capture_id) + 1:]
                     if captures[k]['path'] == path and done.get(k, {}).get('outcome') == 'applied']
            if not later:
                raise ValueError('superseded requires a later published capture to the same note')
        if outcome == 'corrected':
            if correction not in done or done[correction]['outcome'] != 'applied' or captures[correction].get('corrects') != capture_id:
                raise ValueError('corrected requires a published linked correction capture')
        parents = review.get('siblings', [review['id']]) if review else []
        return self.append('review', capture_id=capture_id, outcome=outcome, reason=reason,
                           producer=who, correction=correction, parents=parents)


def open_store(config: Config, validator: note_format.Validator | None = None) -> Store:
    return Store(config.root, config.history, config=config, validator=validator)
