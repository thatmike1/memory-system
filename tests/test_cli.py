"""the command line end to end, in cleared child processes with the network blocked: the gallery
walkthrough, custom folders, two collections, invalid input, a stale writer, Git merges, and the
wrapper entry point a private tool uses."""

from __future__ import annotations

import io
import json
import shutil
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _support import REPO, Isolated, note  # noqa: E402

from memory_system import cli  # noqa: E402
from memory_system.config import Config  # noqa: E402

GALLERY = 'tools/gallery-web-images.md'


def gallery_note(width: int) -> str:
    return note(f'- Resize gallery images to {width} px on the long edge before they go on the website.\n'
                '- Keep the original files; never overwrite them.',
                'gallery-web-images', 'how gallery photos are prepared for the website')


class GalleryWalkthrough(Isolated):
    """the approved first proof: start empty, capture 800 px, correct to 1200 px, recall 1200 px only."""

    def test_capture_correct_recall_and_journal(self):
        config = self.home / '.config/memory-system/config.toml'
        created = self.cli_json('init')
        self.assertTrue(created['config_created'])
        self.assertEqual(created['config'], str(config))
        self.assertEqual(created['notes'], 0)
        self.assertTrue(self.cli_json('init')['already_initialized'])

        first = self.cli_json('capture', GALLERY, '--expected', self.cli_json('read', GALLERY)['sha256'],
                              '--file', '-', '--source', 'conversation with the gallery owner',
                              '--evidence', 'owner: resize web images to 800 px, keep originals',
                              '--reason', 'new web image rule', stdin=gallery_note(800))
        stale = self.cli('capture', GALLERY, '--expected', 'absent', '--file', '-', '--source', 'old draft',
                         '--evidence', 'none', '--reason', 'stale writer', stdin=gallery_note(640), check=False)
        self.assertEqual(stale.returncode, 1)
        self.assertIn('stale hash', json.loads(stale.stderr)['error'])

        second = self.cli_json('capture', GALLERY, '--expected', first['sha256'], '--file', '-',
                               '--source', 'follow-up with the gallery owner',
                               '--evidence', 'owner: it is 1200 px, not 800', '--reason', 'correct the width',
                               '--corrects', first['capture_id'], stdin=gallery_note(1200))
        self.cli_json('resolve', first['capture_id'], '--outcome', 'corrected', '--correction',
                      second['capture_id'], '--reason', 'owner corrected the width')
        self.cli_json('resolve', second['capture_id'], '--outcome', 'accepted', '--reason', 'owner said so directly')

        hits = self.cli_json('search', 'how wide should website images be', '--json')
        self.assertEqual(hits['results'][0]['path'], GALLERY)
        self.assertEqual(hits['embedder'], 'none')
        current = self.cli_json('read', GALLERY)['content']
        self.assertIn('1200 px', current)
        self.assertNotIn('800 px', current)
        self.assertIn('Keep the original files', current)

        journal = [json.loads(line) for f in sorted((self.home / '.config/memory-system/history/events').glob('*.jsonl'))
                   for line in f.read_text(encoding='utf-8').splitlines()]
        captures = [e for e in journal if e['kind'] == 'capture-pending']
        self.assertIn('800 px', captures[0]['after'])
        self.assertIn('1200 px', captures[1]['after'])
        self.assertEqual(captures[1]['corrects'], first['capture_id'])
        verdict = [e for e in journal if e['kind'] == 'review' and e['capture_id'] == first['capture_id']]
        self.assertEqual((verdict[0]['outcome'], verdict[0]['correction']), ('corrected', second['capture_id']))
        status = self.cli_json('status')
        self.assertEqual((status['unreviewed'], status['external_changes']), ([], []))

        # the first-run hint, offline, from a one-note collection
        event = json.dumps({'prompt': 'what size should I resize the gallery images to for the website',
                            'cwd': str(self.base)})
        hint = json.loads(self.cli('hint', stdin=event).stdout)
        context = hint['hookSpecificOutput']['additionalContext']
        self.assertIn('keyword search hint', context)
        self.assertIn(str(config.parent / 'notes' / GALLERY), context)
        startup = json.loads(self.cli('startup', stdin='{}').stdout)
        self.assertIn('- gallery-web-images — how gallery photos', startup['hookSpecificOutput']['additionalContext'])


class CommandLineTests(Isolated):
    def config(self, name: str, text: str = '') -> Path:
        path = self.base / name / 'config.toml'
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding='utf-8')
        return path

    def test_custom_folders_with_their_own_titles(self):
        config = self.config('kitchen', 'archive = "retired"\n[folders]\nrecipes = "Recipes we cook"\n'
                                        'suppliers = "Who we buy from"\nretired = "No longer used"\n')
        self.cli('--config', config, 'init')
        for folder in ('recipes', 'suppliers', 'retired'):
            self.assertTrue((config.parent / 'notes' / folder).is_dir())
        self.cli('--config', config, 'capture', 'recipes/bread.md', '--expected', 'absent', '--file', '-',
                 '--source', 's', '--evidence', 'e', '--reason', 'r', stdin=note('flour', 'bread', 'house bread'))
        refused = self.cli('--config', config, 'capture', 'tools/x.md', '--expected', 'absent', '--file', '-',
                           '--source', 's', '--evidence', 'e', '--reason', 'r', stdin=note('x', 'x'), check=False)
        self.assertIn('recipes, suppliers, retired', json.loads(refused.stderr)['error'])
        index = (config.parent / 'notes/MEMORY.md').read_text()
        self.assertIn('## recipes: Recipes we cook\n- bread — house bread\n## suppliers: Who we buy from\n', index)
        self.assertNotIn('retired', index.split('\n', 2)[2])

    def test_two_collections_stay_apart(self):
        first, second = self.config('one'), self.config('two')
        for path, slug in ((first, 'alpha-budget'), (second, 'beta-paint')):
            self.cli('--config', path, 'init')
            self.cli('--config', path, 'capture', f'tools/{slug}.md', '--expected', 'absent', '--file', '-',
                     '--source', 's', '--evidence', 'e', '--reason', 'r',
                     stdin=note(f'{slug} shared word', slug, slug.replace('-', ' ')))
        for path, slug in ((first, 'alpha-budget'), (second, 'beta-paint')):
            hits = self.cli_json('--config', path, 'search', 'shared word', '--json')
            self.assertEqual([h['name'] for h in hits['results']], [slug])
            self.assertEqual(self.cli_json('--config', path, 'status')['notes'], 1)
        env_hits = self.cli_json('search', 'shared word', '--json', env={'MEMORY_CONFIG': str(second)})
        self.assertEqual(env_hits['results'][0]['name'], 'beta-paint')
        flag_hits = self.cli_json('--config', first, 'search', 'shared word', '--json',
                                  env={'MEMORY_CONFIG': str(second)})
        self.assertEqual(flag_hits['results'][0]['name'], 'alpha-budget')

    def test_invalid_input_changes_nothing(self):
        config = self.config('c')
        self.cli('--config', config, 'init')
        journal = sorted((config.parent / 'history/events').glob('*.jsonl'))[0]
        before = journal.read_bytes()
        cases = [
            (['capture', '../escape.md', '--expected', 'absent', '--file', '-'], note('x', 'escape'), 'folder/kebab-case'),
            (['capture', 'tools/bad.md', '--expected', 'absent', '--file', '-'], 'no header\n', 'frontmatter'),
            (['capture', 'tools/bad.md', '--expected', 'absent', '--file', '-'], note('[[ghost]]', 'bad'), 'dead link'),
            (['capture', 'tools/bad.md', '--expected', 'absent', '--file', '-'], note('x', 'other'), 'filename'),
            (['capture', 'tools/bad.md', '--expected', 'nonsense', '--file', '-'], note('x', 'bad'), 'stale hash'),
        ]
        for args, draft, message in cases:
            with self.subTest(message):
                result = self.cli('--config', config, *args, '--source', 's', '--evidence', 'e', '--reason', 'r',
                                  stdin=draft, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, json.loads(result.stderr)['error'])
        empty = self.cli('--config', config, 'capture', 'tools/x.md', '--expected', 'absent', '--file', '-',
                         '--source', ' ', '--evidence', 'e', '--reason', 'r', stdin=note('x', 'x'), check=False)
        self.assertIn('source must not be empty', json.loads(empty.stderr)['error'])
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(list((config.parent / 'notes/tools').iterdir()), [])
        half = self.cli('--root', self.base / 'r', 'status', check=False)
        self.assertEqual(half.returncode, 2)
        self.assertIn('together', half.stderr.decode())
        missing = self.cli('status', check=False)
        self.assertIn('run `memory.py init`', json.loads(missing.stderr)['error'])

    def test_root_and_history_overrides_need_no_config_file(self):
        root, history = self.base / 'r', self.base / 'h'
        self.cli('--root', root, '--history', history, 'init')
        self.assertFalse((self.home / '.config').exists())
        env = {'MEMORY_ROOT': str(root), 'MEMORY_HISTORY': str(history)}
        self.assertEqual(self.cli_json('status', env=env)['notes'], 0)

    def test_hooks_never_fail_the_prompt(self):
        broken = self.config('broken', 'root = \n')
        for args in (('hint',), ('startup',)):
            result = self.cli('--config', broken, *args, stdin='not json')
            self.assertEqual(result.stdout, b'')
            self.assertIn(b'memory.py', result.stderr)

    def test_configured_hosted_embedder_falls_back_offline_but_a_named_one_fails(self):
        config = self.config('hosted', 'embedder = "openrouter:example/model"\n')
        self.cli('--config', config, 'init')
        self.cli('--config', config, 'capture', 'tools/a.md', '--expected', 'absent', '--file', '-',
                 '--source', 's', '--evidence', 'e', '--reason', 'r', stdin=note('offline words', 'a'))
        missing = self.cli_json('--config', config, 'search', 'offline words', '--json')
        self.assertIn('OPENROUTER_API_KEY', missing['fallback'])
        self.assertEqual(missing['results'][0]['name'], 'a')
        env = {'OPENROUTER_API_KEY': 'present'}
        fallback = self.cli_json('--config', config, 'search', 'offline words', '--json', env=env)
        self.assertEqual(fallback['embedder'], 'none')
        self.assertIn('blocked', fallback['fallback'])
        named = self.cli('--config', config, 'search', 'offline words', '--embedder', 'openrouter:example/model',
                         env=env, check=False)
        self.assertEqual(named.returncode, 1)
        self.assertEqual(self.cli_json('--config', config, 'search', 'offline words', '--embedder', 'none',
                                       '--json', env=env)['results'][0]['name'], 'a')
        serve = self.cli('--config', self.config('plain'), 'serve', check=False)
        self.assertIn('needs an embedder', serve.stderr.decode())

    def test_code_folder_stays_untouched(self):
        code = self.base / 'installed'
        shutil.copytree(REPO / 'memory_system', code / 'memory_system',
                        ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(REPO / 'memory.py', code / 'memory.py')
        before = sorted(p.relative_to(code) for p in code.rglob('*'))
        env = self.child_env.copy()
        env.pop('PYTHONDONTWRITEBYTECODE')
        import subprocess
        subprocess.run([sys.executable, str(code / 'memory.py'), '--root', str(self.base / 'r'),
                        '--history', str(self.base / 'h'), 'init'], env=env, check=True, capture_output=True,
                       cwd=self.base)
        self.assertEqual(sorted(p.relative_to(code) for p in code.rglob('*')), before)


class GitTests(Isolated):
    def test_init_explains_journal_union_and_rebuild_repairs_a_merge(self):
        repo = self.base / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q')
        config = repo / 'memory/config.toml'
        advice = self.cli_json('--config', config, 'init')['git']
        self.assertFalse(advice['journal_union_merge'])
        self.assertIn('memory/history/events/*.jsonl merge=union', advice['advice'])
        self.assertIn('rebuild', advice['advice'])
        (repo / '.gitattributes').write_text('memory/history/events/*.jsonl merge=union\n')
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'base')
        self.assertTrue(self.cli_json('--config', config, 'init')['git']['journal_union_merge'])

        self.git(repo, 'branch', 'other')
        for branch, slug in (('main', 'one'), ('other', 'two')):
            self.git(repo, 'switch', '-q', branch)
            self.cli('--config', config, 'capture', f'tools/{slug}.md', '--expected', 'absent', '--file', '-',
                     '--source', 's', '--evidence', 'e', '--reason', 'r', stdin=note(slug, slug))
            self.git(repo, 'add', '.')
            self.git(repo, 'commit', '-qm', slug)
        self.git(repo, 'switch', '-q', 'main')
        merge = self.git(repo, 'merge', '--no-edit', 'other', check=False)
        self.assertIn('MEMORY.md', merge.stdout)  # the generated index conflicts, the journal does not
        self.assertFalse([line for line in merge.stdout.splitlines() if 'CONFLICT' in line and 'jsonl' in line])
        rebuilt = self.cli_json('--config', config, 'rebuild')
        self.assertEqual(rebuilt['notes'], 2)
        index = (repo / 'memory/notes/MEMORY.md').read_text()
        self.assertIn('- one', index)
        self.assertIn('- two', index)
        self.assertNotIn('<<<<', index)
        self.assertEqual(self.cli_json('--config', config, 'status')['external_changes'], [])


class WrapperTests(Isolated):
    """a private tool runs the same CLI with its own config and validator, ignoring MEMORY_CONFIG."""

    def run_main(self, argv, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch('sys.stdin', io.StringIO(kwargs.pop('stdin', ''))):
            code = cli.main(argv, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def test_wrapper_config_and_validator_cover_every_write_path(self):
        lessons = Config(self.base / 'lessons', self.base / 'lessons-history', folders={'rules': 'Lessons'},
                         archive='', provenance=True, index_header='# Lessons\nOne per line.\n')

        def evidence(docs):
            return [f'{p}: add an evidence line' for p, d in docs.items() if '- evidence:' not in d.body]

        decoy = self.base / 'decoy.toml'
        decoy.write_text('root = "elsewhere"\n')
        with mock.patch.dict('os.environ', {'MEMORY_CONFIG': str(decoy), 'THREAD': 'thread-9'}):
            self.assertEqual(self.run_main(['init'], config=lessons, validator=evidence)[0], 0)
            code, _, err = self.run_main(['capture', 'rules/a.md', '--expected', 'absent', '--file', '-',
                                          '--source', 's', '--evidence', 'e', '--reason', 'r'],
                                         config=lessons, validator=evidence, stdin=note('no proof', 'a'))
            self.assertEqual(code, 1)
            self.assertIn('add an evidence line', err)
            code, out, _ = self.run_main(['capture', 'rules/a.md', '--expected', 'absent', '--file', '-',
                                          '--source', 's', '--evidence', 'e', '--reason', 'r', '--harness', 'test'],
                                         config=lessons, validator=evidence, env_fields={'thread': 'THREAD'},
                                         stdin=note('do it\n- evidence: seen', 'a'))
            self.assertEqual(code, 0, out)
        self.assertFalse((self.base / 'elsewhere').exists())
        self.assertEqual((self.base / 'lessons/MEMORY.md').read_text(), '# Lessons\nOne per line.\n## rules: Lessons\n- a — a fixture note\n')
        events = [json.loads(line) for f in (self.base / 'lessons-history/events').glob('*.jsonl')
                  for line in f.read_text().splitlines()]
        self.assertEqual(events[-2]['producer']['thread'], 'thread-9')
        # a hand edit that breaks the custom rule is journaled with the failure named
        (self.base / 'lessons/rules/a.md').write_text(note('proof removed', 'a'))
        code, out, _ = self.run_main(['reconcile'], config=lessons, validator=evidence)
        self.assertIn('add an evidence line', json.loads(out)['validation_error'])
        # paired overrides still apply on top of a wrapper's config
        code, out, _ = self.run_main(['--root', str(self.base / 't'), '--history', str(self.base / 'th'), 'init'],
                                     config=lessons)
        self.assertEqual(json.loads(out)['root'], str(self.base / 't'))


if __name__ == '__main__':
    unittest.main()
