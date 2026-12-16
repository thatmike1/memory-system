"""shared fixtures: an isolated home, runtime and cache per test, a cleared environment for child
processes, and a network guard so nothing can leave the machine."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

ENGINE = REPO / 'memory.py'

# loaded into every child Python through sitecustomize; only Unix sockets may connect.
NETWORK_GUARD = '''\
import socket

def _blocked(*args, **kwargs):
    raise OSError('network access is blocked in tests')

_connect = socket.socket.connect

def _guarded(self, address):
    if getattr(socket, 'AF_UNIX', None) is not None and self.family == socket.AF_UNIX:
        return _connect(self, address)
    return _blocked(address)

socket.socket.connect = _guarded
socket.getaddrinfo = _blocked
socket.create_connection = _blocked
'''

CLEARED = ('MEMORY_CONFIG', 'MEMORY_ROOT', 'MEMORY_HISTORY', 'OPENROUTER_API_KEY', 'GEMINI_API_KEY',
           'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'T3CODE_THREAD_ID', 'GIT_DIR',
           'GIT_WORK_TREE')


def note(body: str, slug: str = 'test-note', description: str = 'a fixture note') -> str:
    return f'---\nname: {slug}\ndescription: {description}\nmetadata:\n  type: reference\n---\n\n{body}\n'


class Isolated(unittest.TestCase):
    """a temporary base folder with its own HOME, runtime and cache folders, and no network."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix='memory-test-')
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / 'home'
        self.runtime = self.base / 'run'
        guard = self.base / 'guard'
        for folder in (self.home, self.runtime, guard):
            folder.mkdir(mode=0o700)
        (guard / 'sitecustomize.py').write_text(NETWORK_GUARD, encoding='utf-8')
        overrides = {'HOME': str(self.home), 'USERPROFILE': str(self.home), 'XDG_RUNTIME_DIR': str(self.runtime),
                     'XDG_CACHE_HOME': str(self.base / 'cache'), 'GIT_CONFIG_NOSYSTEM': '1',
                     'GIT_CONFIG_GLOBAL': os.devnull}
        patcher = mock.patch.dict(os.environ, overrides)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in CLEARED:
            os.environ.pop(name, None)
        net = mock.patch('urllib.request.urlopen', side_effect=AssertionError('no network in tests'))
        net.start()
        self.addCleanup(net.stop)
        self.child_env = {
            'PATH': os.environ.get('PATH', ''), 'HOME': str(self.home), 'USERPROFILE': str(self.home),
            'XDG_RUNTIME_DIR': str(self.runtime), 'XDG_CACHE_HOME': str(self.base / 'cache'),
            'PYTHONPATH': str(guard), 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'TMPDIR': str(self.base),
        }
        if 'SYSTEMROOT' in os.environ:  # Windows cannot start Python without it
            self.child_env['SYSTEMROOT'] = os.environ['SYSTEMROOT']

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cli(self, *args: object, stdin: str | bytes | None = None, env: dict[str, str] | None = None,
            check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
        data = stdin.encode('utf-8') if isinstance(stdin, str) else stdin
        result = subprocess.run([sys.executable, str(ENGINE), *map(str, args)], input=data, capture_output=True,
                                env=self.child_env | (env or {}), cwd=cwd or self.base)
        if check and result.returncode:
            self.fail(f'memory.py {args[:3]} exited {result.returncode}: {result.stderr.decode("utf-8", "replace")}')
        return result

    def cli_json(self, *args: object, **kwargs: object) -> dict:
        return json.loads(self.cli(*args, **kwargs).stdout)

    def git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull, '-c', 'user.name=Fixture',
                               '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false',
                               '-c', 'init.defaultBranch=main', *args],
                              cwd=cwd, check=check, capture_output=True, text=True)
