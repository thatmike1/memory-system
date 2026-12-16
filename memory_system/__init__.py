"""memory-system: a traceable Markdown memory for coding agents.

the command line is memory.py; these are the pieces a wrapper or another tool can import.

    from memory_system import Config, Store, load_config, open_store
    store = open_store(load_config('/path/to/config.toml'), validator=my_check)
"""

from .config import Config, ConfigError, HintSettings, resolve_config_path
from .config import load as load_config
from .notes import NoteDocument, ValidationError, Validator
from .notes import build as build_indexes
from .store import Store, atomic, digest, open_store, producer, read_text

__version__ = '0.1.0'

__all__ = [
    'Config', 'ConfigError', 'HintSettings', 'NoteDocument', 'Store', 'ValidationError', 'Validator',
    'atomic', 'build_indexes', 'digest', 'load_config', 'open_store', 'producer', 'read_text',
    'resolve_config_path', '__version__',
]
