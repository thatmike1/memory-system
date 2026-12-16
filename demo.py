#!/usr/bin/env python3
"""walk through the memory store with a made-up photo gallery, offline, in a throwaway home.

Everything happens in a temporary folder that is deleted at the end: a fresh
home directory, a fresh store, the rendered skills. The environment is cleared
and Python's network access is blocked for every step, so the demo shows
exactly what a new user gets and cannot touch real notes or accounts.

    python3 demo.py          # run and clean up
    python3 demo.py --keep   # leave the temporary folder for a look around
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE / 'memory.py'
INSTALLER = HERE / 'install-skills.py'
NOTE = 'tools/gallery-export.md'

# loaded by every Python process the demo starts; refuses anything but local sockets
NETWORK_GUARD = '''\
import os, socket

def _blocked(*args, **kwargs):
    with open(os.environ['DEMO_NETWORK_LOG'], 'a', encoding='utf-8') as log:
        log.write(repr(args[:2]) + '\\n')
    raise OSError('network access is blocked in the demo')

_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex

def _local(self):
    return getattr(socket, 'AF_UNIX', None) is not None and self.family == socket.AF_UNIX

socket.socket.connect = lambda self, address: _connect(self, address) if _local(self) else _blocked(address)
socket.socket.connect_ex = lambda self, address: _connect_ex(self, address) if _local(self) else _blocked(address)
socket.getaddrinfo = _blocked
socket.create_connection = _blocked
'''


def note(size):
    return textwrap.dedent(f'''\
        ---
        name: gallery-export
        description: How the sample gallery exports preview images
        metadata:
          type: reference
        ---

        Export gallery previews at {size} px wide.

        Keep the original files next to the previews; never overwrite them.
        ''')


class Demo:
    def __init__(self, base):
        self.base = base
        self.home = base / 'home'
        self.work = base / 'work'
        guard = base / 'guard'
        for folder in (self.home, self.work, guard):
            folder.mkdir()
        (guard / 'sitecustomize.py').write_text(NETWORK_GUARD, encoding='utf-8')
        self.network_log = base / 'network.log'
        self.network_log.write_text('', encoding='utf-8')
        self.env = {
            'PATH': os.environ.get('PATH', ''),
            'HOME': str(self.home),
            'USERPROFILE': str(self.home),
            'TMPDIR': str(base),
            'TMP': str(base),
            'TEMP': str(base),
            'XDG_RUNTIME_DIR': str(base),
            'PYTHONPATH': str(guard),
            'PYTHONUTF8': '1',
            'PYTHONIOENCODING': 'utf-8',
            'PYTHONDONTWRITEBYTECODE': '1',
            'DEMO_NETWORK_LOG': str(self.network_log),
        }
        if 'SYSTEMROOT' in os.environ:  # windows cannot start Python without it
            self.env['SYSTEMROOT'] = os.environ['SYSTEMROOT']

    def run(self, script, *args, stdin=None, expect_ok=True):
        result = subprocess.run([sys.executable, str(script), *args], cwd=self.work, env=self.env,
                                input=stdin, text=True, encoding='utf-8', capture_output=True)
        if (result.returncode == 0) != expect_ok:
            raise SystemExit(f'demo step failed: {Path(script).name} {" ".join(args[:2])}\n'
                             f'exit {result.returncode}\n{result.stdout}\n{result.stderr}')
        return result

    def memory(self, *args, stdin=None, expect_ok=True):
        result = self.run(ENGINE, *args, stdin=stdin, expect_ok=expect_ok)
        if not expect_ok:
            return result
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise SystemExit(f'memory.py {args[0]} did not print JSON:\n{result.stdout}\n{result.stderr}')

    def capture(self, text, expected, reason, *extra, expect_ok=True):
        return self.memory('capture', NOTE, '--expected', expected, '--file', '-',
                           '--source', 'demo.py, the gallery walkthrough',
                           '--evidence', 'the sample gallery settings used by this demo',
                           '--reason', reason, *extra, stdin=text, expect_ok=expect_ok)


def step(number, text):
    print(f'\n{number}. {text}')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--keep', action='store_true', help='keep the temporary folder and print its path')
    args = parser.parse_args()
    if not ENGINE.is_file():
        sys.exit(f'memory.py is missing next to {Path(__file__).name}')
    base = Path(tempfile.mkdtemp(prefix='memory-demo-'))
    try:
        walk(Demo(base))
    finally:
        if args.keep:
            print(f'\nkept {base}')
        else:
            shutil.rmtree(base, ignore_errors=True)


def walk(demo):
    print(f'Temporary home: {demo.home}  (deleted at the end, network blocked)')

    step(1, 'Create the config and an empty store.')
    demo.memory('init')
    config = demo.home / '.config' / 'memory-system' / 'config.toml'
    if not config.is_file():
        raise SystemExit(f'init did not create {config}')
    print(f'   config: {config.relative_to(demo.home.parent)}')
    print(f'   notes in the store: {demo.memory("status").get("notes")}')

    step(2, 'Render the three skills for this store, as you would into ~/.claude/skills.')
    skills = demo.home / '.claude' / 'skills'
    demo.run(INSTALLER, '--dest', str(skills))
    rendered = (skills / 'memory-capture' / 'SKILL.md').read_text(encoding='utf-8')
    command = next(line for line in rendered.splitlines() if ' read ' in line and 'memory.py' in line)
    print(f'   {", ".join(sorted(p.name for p in skills.iterdir()))}')
    print(f'   a command the capture skill tells the agent to run:\n     {command}')

    step(3, 'Capture a fact: previews are exported at 800 px and originals are kept.')
    first = demo.capture(note(800), 'absent', 'record the gallery export settings')
    print(f'   capture {first["capture_id"]}')

    step(4, 'A second writer still holds the old hash; its write is refused, nothing changes.')
    refused = demo.capture(note(640), 'absent', 'a writer that never read the note', expect_ok=False)
    print(f'   refused: {(refused.stderr or refused.stdout).strip().splitlines()[-1][:110]}')

    step(5, 'The size was wrong. Correct it to 1200 px and link the fix to the first capture.')
    second = demo.capture(note(1200), first['sha256'], 'previews are 1200 px, not 800',
                          '--corrects', first['capture_id'])
    demo.memory('resolve', first['capture_id'], '--outcome', 'corrected', '--correction', second['capture_id'],
                '--reason', 'the gallery settings say 1200 px')
    demo.memory('resolve', second['capture_id'], '--outcome', 'accepted', '--reason', 'matches the gallery settings')
    print(f'   capture {second["capture_id"]} corrects {first["capture_id"]}')

    step(6, 'Recall: search offline, then read the note the search points to.')
    hits = demo.memory('search', 'gallery preview size', '--embedder', 'none', '--limit', '3', '--json')
    found = json.dumps(hits)
    if 'gallery-export' not in found:
        raise SystemExit(f'search did not find the note: {found[:300]}')
    event = json.dumps({'cwd': str(demo.work), 'prompt': 'How wide are the gallery previews?'})
    hint = demo.memory('hint', stdin=event)
    if str(Path(NOTE)) not in hint['hookSpecificOutput']['additionalContext']:
        raise SystemExit('the first note did not appear in the offline prompt hint')
    print('   The prompt hook suggested the gallery note.')
    current = demo.memory('read', NOTE)['content']
    if '1200 px' not in current or '800 px' in current or 'Keep the original files' not in current:
        raise SystemExit(f'unexpected note content:\n{current}')
    for line in current.strip().splitlines()[-3:]:
        if line:
            print(f'   | {line}')

    step(7, 'The journal still has both versions and the verdict.')
    history = json.dumps(demo.memory('review', '--id', second['capture_id']), ensure_ascii=False)
    original = json.dumps(demo.memory('review', '--id', first['capture_id']), ensure_ascii=False)
    for needle, where in (('800 px', history), ('1200 px', history), ('corrected', original),
                          (second['capture_id'], original)):
        if needle not in where:
            raise SystemExit(f'journal is missing {needle!r}')
    print('   800 px version, 1200 px version, and "corrected" with a link to the fix: all there')

    step(8, 'Remove the skills again.')
    demo.run(INSTALLER, '--dest', str(skills), '--remove')
    print(f'   left in the skills folder: {sorted(p.name for p in skills.iterdir()) or "nothing"}')

    attempts = demo.network_log.read_text(encoding='utf-8').strip()
    if attempts:
        raise SystemExit(f'something tried to reach the network:\n{attempts}')
    print('\nDone. No network calls were attempted.')


if __name__ == '__main__':
    main()
