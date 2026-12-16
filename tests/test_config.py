"""config resolution, relative paths, layout checks, and exact index headers."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _support import Isolated, note  # noqa: E402

from memory_system import config as cfg  # noqa: E402
from memory_system import notes as note_format  # noqa: E402
from memory_system.config import Config, ConfigError  # noqa: E402


class ResolutionTests(Isolated):
    def test_flag_then_environment_then_user_default_never_the_working_directory(self):
        (self.base / 'config.toml').write_text('root = "here"\n')  # a decoy in the working directory
        with mock.patch.object(Path, 'cwd', return_value=self.base):
            self.assertEqual(cfg.resolve_config_path(None), self.home / '.config/memory-system/config.toml')
            with mock.patch.dict(os.environ, {'MEMORY_CONFIG': str(self.base / 'env.toml')}):
                self.assertEqual(cfg.resolve_config_path(None), self.base / 'env.toml')
                self.assertEqual(cfg.resolve_config_path(self.base / 'flag.toml'), self.base / 'flag.toml')

    def test_relative_paths_resolve_from_the_config_folder(self):
        path = self.base / 'store/config.toml'
        path.parent.mkdir()
        path.write_text('root = "n"\nhistory = "../h"\nscope = ["proj"]\n[search]\ncache = "c"\n')
        config = cfg.load(path)
        self.assertEqual(config.root, self.base / 'store/n')
        self.assertEqual(config.history, self.base / 'store/../h')
        self.assertEqual(config.scope, (self.base / 'store/proj',))
        self.assertEqual(config.vectors, self.base / 'store/c')
        self.assertEqual(config.path, path)

    def test_defaults(self):
        config = Config(self.base / 'n', self.base / 'h')
        self.assertEqual(list(config.folders), ['tools', 'rules', 'archive'])
        self.assertEqual((config.archive, config.embedder, config.provenance, config.scope),
                         ('archive', 'none', False, ()))
        self.assertEqual(config.live_folders, ['tools', 'rules'])
        self.assertTrue(str(config.vectors).startswith(str(self.base / 'cache/memory-system')))
        self.assertEqual(config.socket_path.parent, self.runtime)

    def test_collections_get_separate_caches_and_sockets(self):
        first = Config(self.base / 'a', self.base / 'ah')
        second = Config(self.base / 'b', self.base / 'bh')
        self.assertNotEqual(first.vectors, second.vectors)
        self.assertNotEqual(first.socket_path, second.socket_path)
        moved = Config(self.base / 'a', self.base / 'ah', cache=self.base / 'pinned').with_paths(
            self.base / 'b', self.base / 'bh')
        self.assertEqual(moved.vectors, second.vectors)  # an override never reuses the original cache

    def test_invalid_configs_are_refused(self):
        cases = {
            'history inside root': 'root = "n"\nhistory = "n/h"\n',
            'unknown key': 'roots = "n"\n',
            'unknown table key': '[search]\ncache_dir = "c"\n',
            'archive not a folder': 'archive = "old"\n',
            'bad folder slug': '[folders]\nMy_Notes = "x"\n',
            'only an archive': 'archive = "archive"\n[folders]\narchive = "Old"\n',
            'provenance type': 'provenance = "yes"\n',
            'broken toml': 'root = \n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                path = self.base / f'{label}.toml'
                path.write_text(text)
                with self.assertRaises(ConfigError):
                    cfg.load(path)
        with self.assertRaisesRegex(ConfigError, 'init'):
            cfg.load(self.base / 'missing.toml')

    def test_folders_without_archive_and_custom_order(self):
        path = self.base / 'c.toml'
        path.write_text('[folders]\nrecipes = "Recipes"\nsuppliers = "Suppliers"\n')
        config = cfg.load(path)
        self.assertIsNone(config.archive)
        self.assertEqual(config.live_folders, ['recipes', 'suppliers'])

    def test_write_default_never_overwrites(self):
        path = self.base / 'x/config.toml'
        cfg.write_default(path)
        self.assertEqual(cfg.load(path).root, self.base / 'x/notes')
        with self.assertRaises(FileExistsError):
            cfg.write_default(path)


class IndexTests(Isolated):
    def test_exact_custom_headers_are_reproduced_byte_for_byte(self):
        header = '# Team memory\nGenerated; do not edit. Entries are `folder/slug.md`.\n'
        archive_header = '# Retired\nRetired notes are deleted; the journal keeps them.\n'
        config = Config(self.base / 'n', self.base / 'h', folders={'rules': 'What we do differently'}, archive='',
                        index_header=header, archive_header=archive_header)
        notes = {'rules/b-rule.md': note('b', 'b-rule', 'second'), 'rules/a-rule.md': note('a', 'a-rule', 'first')}
        indexes, warnings = note_format.build(notes, config)
        self.assertEqual(indexes['MEMORY.md'], header + '## rules: What we do differently\n'
                         '- a-rule — first\n- b-rule — second\n')
        self.assertEqual(indexes['ARCHIVE.md'], archive_header)
        self.assertEqual(warnings, [])

    def test_sections_follow_folder_order_and_archive_goes_apart(self):
        config = Config(self.base / 'n', self.base / 'h', folders={'zeta': 'Z', 'alpha': 'A', 'old': 'Old'},
                        archive='old')
        indexes, _ = note_format.build({'old/gone.md': note('x', 'gone', 'retired'),
                                        'alpha/kept.md': note('y', 'kept', 'live')}, config)
        lines = indexes['MEMORY.md'].splitlines()
        self.assertLess(lines.index('## zeta: Z'), lines.index('## alpha: A'))
        self.assertNotIn('gone', indexes['MEMORY.md'])
        self.assertTrue(indexes['ARCHIVE.md'].endswith('## old: Old\n- gone — retired\n'))

    def test_every_failure_is_reported_at_once(self):
        config = Config(self.base / 'n', self.base / 'h', description_cap=10)
        notes = {
            'tools/one.md': note('[[nowhere]]', 'wrong-name', 'fine'),
            'tools/two.md': note('x', 'two', 'far too long a description'),
            'tools/three.md': 'no header at all\n',
            'misc/four.md': note('x', 'four'),
        }
        with self.assertRaises(note_format.ValidationError) as caught:
            note_format.build(notes, config)
        text = '\n'.join(caught.exception.errors)
        for fragment in ('name: in the frontmatter must equal the filename', 'dead link [[nowhere]]',
                         'description is 26 chars, cap 10', 'no frontmatter header', 'folder misc is not in the layout'):
            self.assertIn(fragment, text)

    def test_budgets_warn_then_refuse(self):
        notes = {f'tools/n-{i}.md': note('x', f'n-{i}', 'd' * 50) for i in range(10)}
        warn = Config(self.base / 'n', self.base / 'h', index_soft_cap=100)
        self.assertTrue(note_format.build(notes, warn)[1])
        hard = Config(self.base / 'n', self.base / 'h', index_cap=100)
        with self.assertRaisesRegex(ValueError, 'cap 100'):
            note_format.build(notes, hard)

    def test_duplicate_slug_across_folders(self):
        config = Config(self.base / 'n', self.base / 'h')
        with self.assertRaisesRegex(ValueError, 'exists twice'):
            note_format.build({'tools/same.md': note('a', 'same'), 'rules/same.md': note('b', 'same')}, config)

    def test_custom_validator_errors_and_exceptions_both_count(self):
        config = Config(self.base / 'n', self.base / 'h')

        def raises(docs):
            raise ValueError('collection-level problem')

        with self.assertRaisesRegex(ValueError, 'collection-level problem'):
            note_format.build({'tools/a.md': note('x', 'a')}, config, raises)
        with self.assertRaisesRegex(ValueError, 'custom line'):
            note_format.build({'tools/a.md': note('x', 'a')}, config, lambda docs: ['custom line'])


if __name__ == '__main__':
    unittest.main()
