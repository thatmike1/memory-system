"""agent hooks: the startup index and the per-prompt hint.

`startup` prints the generated MEMORY.md as SessionStart context (Claude Code and Codex share the
JSON shape). `hint` reads a UserPromptSubmit event on stdin and names up to a few notes that look
relevant; with `--agy` it reads an Antigravity CLI PreInvocation event instead. Both stay silent
outside the configured scope and never fail the prompt.

the hint asks the collection's own daemon when an embedder is configured, and otherwise, or when
the daemon is down, slow or serving another collection, runs keyword search in process. it never
calls a hosted embedding API itself.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from . import search as search_module
from .config import Config

USER_REQUEST = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
WRAPPER_BLOCK = re.compile(r'<([A-Za-z_][\w-]*)[^>]*>.*?</\1>', re.DOTALL)
QUOTE_MARKER = re.compile(r'\[assistant-quote-\d+\]')


def in_scope(config: Config, paths: Iterable[str]) -> bool:
    """an empty scope means everywhere; otherwise some path must sit inside a scope folder."""
    if not config.scope:
        return True
    scope = [s.resolve() for s in config.scope]
    for raw in paths:
        try:
            path = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if any(path == s or s in path.parents for s in scope):
            return True
    return False


def skipped_by_marker(config: Config, paths: Iterable[str]) -> bool:
    """a folder (or any folder above it) holding the configured marker file gets no memory."""
    if not config.skip_marker:
        return False
    for raw in paths:
        folder = Path(raw).expanduser()
        if any((step / config.skip_marker).exists() for step in (folder, *folder.parents)):
            return True
    return False


def clean_prompt(prompt: str) -> str:
    """keep what the user typed; drop harness wrappers like citation or metadata blocks."""
    request = USER_REQUEST.search(prompt)
    if request:
        prompt = request.group(1)
    return QUOTE_MARKER.sub(' ', WRAPPER_BLOCK.sub(' ', prompt)).strip()


def latest_agy_request(transcript: Path) -> str | None:
    """the user's text when this model call directly follows a user message, else None."""
    last = None
    with transcript.expanduser().open(encoding='utf-8') as lines:
        for line in lines:
            if line.strip():
                last = line
    if last is None:
        return None
    step = json.loads(last)
    if step.get('type') != 'USER_INPUT':
        return None
    return str(step.get('content') or '')


def wants_hint(prompt: str, min_words: int = 4) -> bool:
    stripped = prompt.lstrip()
    if stripped.startswith(('/', '<')):
        return False
    return len(stripped.split()) >= min_words


def search(config: Config, prompt: str) -> tuple[str, list[dict[str, Any]]]:
    query = prompt[: config.hint.max_query_chars]
    if config.embedder != 'none':
        try:
            payload = search_module.query_server(config.socket_path, query, 10, config.server_timeout,
                                                 collection=config.collection_id)
            return 'hybrid', payload['results']
        except (OSError, ValueError, KeyError):
            pass
    payload = search_module.search_payload(config.root, query, 10, None, folders=list(config.folders))
    return 'keyword', payload['results']


def pick(config: Config, mode: str, results: list[dict[str, Any]], query: str = '') -> list[dict[str, Any]]:
    """keep live notes that clear the floor for the mode that answered."""
    settings = config.hint
    terms = len(search_module.query_terms(query))
    archive = f'{config.archive}/' if config.archive else None
    kept = []
    for hit in results:
        if archive and hit['path'].startswith(archive):
            continue
        if mode == 'hybrid':
            if (hit.get('semantic_score') or 0.0) < settings.semantic_floor:
                continue
        elif settings.keyword_floor is not None:
            if (hit.get('keyword_score') or 0.0) < settings.keyword_floor:
                continue
        else:
            share = hit.get('keyword_coverage') or 0.0
            if share < settings.keyword_coverage or round(share * terms) < settings.keyword_min_terms:
                continue
        kept.append(hit)
        if len(kept) == settings.max_hints:
            break
    return kept


def render(config: Config, mode: str, hits: list[dict[str, Any]]) -> str:
    prefix = config.hint.path_prefix
    lines = [f'Memory notes that may bear on this prompt ({mode} search hint, unverified; '
             'read a note before relying on it, ignore the hint if it is off topic):']
    for hit in hits:
        path = config.root / hit['path'] if prefix is None else prefix + hit['path']
        lines.append(f'- {path}: {hit["description"]}')
    return '\n'.join(lines)


def hint(config: Config, event: dict[str, Any], agy: bool = False) -> dict[str, Any] | None:
    """the hook output for one prompt event, or None to stay silent."""
    if agy:
        workspaces = event.get('workspacePaths') or []
        if not in_scope(config, workspaces) or skipped_by_marker(config, workspaces):
            return None
        prompt = latest_agy_request(Path(event['transcriptPath'])) or ''
    else:
        cwd = event.get('cwd') or os.getcwd()
        if not in_scope(config, [cwd]) or skipped_by_marker(config, [cwd]):
            return None
        prompt = event.get('prompt') or ''
    if prompt.lstrip().startswith('/'):
        return None
    prompt = clean_prompt(prompt)
    if not wants_hint(prompt, config.hint.min_words):
        return None
    mode, results = search(config, prompt)
    query = prompt[: config.hint.max_query_chars]
    hits = pick(config, mode, results, query)
    if not hits:
        return None
    text = render(config, mode, hits)
    if agy:
        return {'injectSteps': [{'ephemeralMessage': text}]}
    return {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': text}}


def startup(config: Config, event: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """SessionStart context holding the whole index, a visible warning when it cannot load, or None
    outside the scope."""
    cwd = (event or {}).get('cwd') or os.getcwd()
    if not in_scope(config, [cwd]) or skipped_by_marker(config, [cwd]):
        return None
    index_path = config.root / 'MEMORY.md'
    try:
        index = index_path.read_text(encoding='utf-8')
        if not index.strip():
            raise ValueError('the index is empty')
        size = len(index.encode('utf-8'))
        if size > config.startup_max_bytes:
            raise ValueError(f'the index is {size} bytes, over the {config.startup_max_bytes} byte startup budget')
    except (OSError, ValueError) as error:
        return {'systemMessage': f'Memory index unavailable: {error}. Use memory-recall to search {config.root}.'}
    context = (
        f'Memory index. Notes live in {config.root}\n'
        'Resolve index entries relative to that folder. Read a note through memory-recall before relying '
        'on its one-line summary; dated status may need live verification. Capture and review go through '
        'the memory-capture and memory-review skills: the helper is the only write path, so never edit a '
        'note or the generated MEMORY.md directly.\n\n'
        f'{index}\nEnd of memory index.'
    )
    return {'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': context}}
