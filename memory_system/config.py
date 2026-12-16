"""one explicit configuration per collection: where notes and history live, the folder layout,
index budgets, search and hook settings.

resolution order for the config file: the --config flag, then MEMORY_CONFIG, then
~/.config/memory-system/config.toml. the working directory is never scanned. relative paths
inside the file are resolved from the file's own folder.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
DEFAULT_FOLDERS = {
    'tools': 'Tools and how they are set up',
    'rules': 'Rules and preferences',
    'archive': 'Archived notes',
}
ENV_CONFIG = 'MEMORY_CONFIG'
ENV_ROOT = 'MEMORY_ROOT'
ENV_HISTORY = 'MEMORY_HISTORY'

TEMPLATE = '''\
# memory-system configuration. Relative paths are resolved from this file's folder.
root = "notes"        # note folders plus the generated MEMORY.md and ARCHIVE.md
history = "history"   # the append-only journal; must be outside root
archive = "archive"   # the folder listed in ARCHIVE.md instead of MEMORY.md; "" for none
embedder = "none"     # "none" stays offline; a hosted model sends note text out (see CLI.md)
scope = []            # folders where the startup and prompt hooks speak; empty means everywhere
provenance = false    # true also journals host, working directory, transcript path and thread id

[folders]             # slug = title, in index order
tools = "Tools and how they are set up"
rules = "Rules and preferences"
archive = "Archived notes"
'''


class ConfigError(ValueError):
    pass


def default_config_path() -> Path:
    return Path.home() / '.config' / 'memory-system' / 'config.toml'


def resolve_config_path(flag: str | os.PathLike[str] | None = None) -> Path:
    """flag, then MEMORY_CONFIG, then the user default; never the working directory."""
    if flag:
        return Path(flag).expanduser().absolute()
    if os.environ.get(ENV_CONFIG):
        return Path(os.environ[ENV_CONFIG]).expanduser().absolute()
    return default_config_path()


@dataclass(frozen=True)
class HintSettings:
    min_words: int = 4
    max_hints: int = 3
    max_query_chars: int = 1000
    # a cosine floor belongs to one embedding model; 0.665 was calibrated for gemini-embedding-2.
    semantic_floor: float = 0.665
    # an absolute BM25 floor only makes sense for a large collection; unset, the keyword hint asks
    # that a note cover a share of the prompt's words instead, which also works with three notes.
    keyword_floor: float | None = None
    keyword_coverage: float = 0.5
    keyword_min_terms: int = 2
    # how a hinted note is named; unset, the absolute note path.
    path_prefix: str | None = None


@dataclass(frozen=True)
class Config:
    root: Path
    history: Path
    folders: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_FOLDERS))
    archive: str | None = 'archive'
    embedder: str = 'none'
    scope: tuple[Path, ...] = ()
    provenance: bool = False
    path: Path | None = None
    # index
    index_header: str | None = None
    archive_header: str | None = None
    description_cap: int = 160
    index_soft_cap: int = 32_000
    index_cap: int = 50_000
    # search
    cache: Path | None = None
    key_file: Path | None = None
    zdr: bool = True
    socket: Path | None = None
    server_timeout: float = 2.0
    hint: HintSettings = field(default_factory=HintSettings)
    # startup hook
    startup_max_bytes: int = 100_000
    skip_marker: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'root', Path(self.root).expanduser().absolute())
        object.__setattr__(self, 'history', Path(self.history).expanduser().absolute())
        object.__setattr__(self, 'folders', dict(self.folders))
        object.__setattr__(self, 'archive', self.archive or None)
        object.__setattr__(self, 'scope', tuple(Path(p).expanduser().absolute() for p in self.scope))
        for name in self.folders:
            if not SLUG.fullmatch(name):
                raise ConfigError(f'folder {name!r} must be lowercase kebab-case')
        if not self.folders:
            raise ConfigError('configure at least one folder')
        if self.archive is not None and self.archive not in self.folders:
            raise ConfigError(f'archive folder {self.archive!r} must also be listed under [folders]')
        if not [f for f in self.folders if f != self.archive]:
            raise ConfigError('configure at least one folder besides the archive')
        root, history = self.root.resolve(), self.history.resolve()
        if history == root or root in history.parents:
            raise ConfigError('history must be outside the notes root')

    @property
    def collection_id(self) -> str:
        """a stable name for this collection, so sockets and caches never mix two of them."""
        return hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]

    @property
    def vectors(self) -> Path:
        if self.cache is not None:
            return self.cache
        base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
        return base / 'memory-system' / self.collection_id / 'vectors'

    @property
    def socket_path(self) -> Path:
        if self.socket is not None:
            return self.socket
        return runtime_dir() / f'memory-search-{self.collection_id}.sock'

    @property
    def live_folders(self) -> list[str]:
        return [f for f in self.folders if f != self.archive]

    def with_paths(self, root: str | os.PathLike[str], history: str | os.PathLike[str]) -> 'Config':
        """the same settings for another root and history. cache and socket go back to their
        per-collection defaults, so an override can never touch the original collection's files."""
        return dataclasses.replace(self, root=Path(root), history=Path(history), cache=None, socket=None)


def runtime_dir() -> Path:
    if os.environ.get('XDG_RUNTIME_DIR'):
        return Path(os.environ['XDG_RUNTIME_DIR'])
    identity = str(os.getuid()) if hasattr(os, 'getuid') else 'user'
    return Path(tempfile.gettempdir()) / f'memory-search-{identity}'


_TOP = {'root', 'history', 'archive', 'embedder', 'scope', 'provenance', 'folders', 'index', 'search', 'hint',
        'startup'}
_INDEX = {'header': 'index_header', 'archive_header': 'archive_header', 'description_cap': 'description_cap',
          'soft_cap': 'index_soft_cap', 'cap': 'index_cap'}
_SEARCH = {'cache': 'cache', 'key_file': 'key_file', 'zdr': 'zdr', 'socket': 'socket', 'timeout': 'server_timeout'}
_STARTUP = {'max_bytes': 'startup_max_bytes', 'skip_marker': 'skip_marker'}
_PATHS = {'cache', 'key_file', 'socket'}


def _table(data: Any, name: str) -> dict[str, Any]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f'[{name}] must be a table')
    return data


def _unknown(keys: Any, allowed: Any, where: str) -> None:
    extra = sorted(set(keys) - set(allowed))
    if extra:
        raise ConfigError(f'unknown key {extra[0]!r} in {where}')


def from_mapping(data: Mapping[str, Any], base: Path, path: Path | None = None) -> Config:
    """build a Config from parsed TOML; relative paths resolve from base."""
    _unknown(data, _TOP, 'the config file')

    def place(value: Any, key: str) -> Path:
        if not isinstance(value, str) or not value:
            raise ConfigError(f'{key} must be a non-empty path string')
        p = Path(value).expanduser()
        return p if p.is_absolute() else base / p

    values: dict[str, Any] = {
        'root': place(data.get('root', 'notes'), 'root'),
        'history': place(data.get('history', 'history'), 'history'),
        'path': path,
    }
    if 'archive' in data:
        if not isinstance(data['archive'], str):
            raise ConfigError('archive must be a folder name or ""')
        values['archive'] = data['archive']
    if 'folders' in data:
        folders = _table(data['folders'], 'folders')
        if not all(isinstance(v, str) for v in folders.values()):
            raise ConfigError('[folders] maps a folder slug to its title string')
        values['folders'] = folders
        if 'archive' not in data and 'archive' not in folders:
            values['archive'] = None
    if 'embedder' in data:
        if not isinstance(data['embedder'], str):
            raise ConfigError('embedder must be a string')
        values['embedder'] = data['embedder']
    if 'scope' in data:
        if not isinstance(data['scope'], list) or not all(isinstance(s, str) for s in data['scope']):
            raise ConfigError('scope must be an array of paths')
        values['scope'] = tuple(place(s, 'scope') for s in data['scope'])
    if 'provenance' in data:
        if not isinstance(data['provenance'], bool):
            raise ConfigError('provenance must be true or false')
        values['provenance'] = data['provenance']
    for table, mapping in (('index', _INDEX), ('search', _SEARCH), ('startup', _STARTUP)):
        section = _table(data.get(table), table)
        _unknown(section, mapping, f'[{table}]')
        for key, attr in mapping.items():
            if key in section:
                value = section[key]
                values[attr] = place(value, f'{table}.{key}') if key in _PATHS else value
    hint = _table(data.get('hint'), 'hint')
    known = {f.name for f in dataclasses.fields(HintSettings)}
    _unknown(hint, known, '[hint]')
    values['hint'] = HintSettings(**hint)
    if values.get('skip_marker') == '':
        values['skip_marker'] = None
    try:
        return Config(**values)
    except TypeError as error:
        raise ConfigError(str(error)) from error


def load(path: Path) -> Config:
    try:
        with path.open('rb') as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        raise ConfigError(f'no config at {path}; run `memory.py init` (or pass --config)') from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f'{path}: {error}') from error
    return from_mapping(data, path.parent, path)


def write_default(path: Path) -> None:
    """create the default config; never overwrite one that exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(TEMPLATE)
