#!/usr/bin/env python3
"""memory-system command line: python3 /path/to/memory.py [--config FILE] COMMAND. see CLI.md."""

import sys
from pathlib import Path

# the installed code is read-only to this tool: no bytecode caches beside it, and only its own
# folder on the import path, never the working directory or the notes.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from memory_system.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
