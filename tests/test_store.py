"""the journal and write path: preservation, concurrency, provenance, recovery and bounded review."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _support import REPO, Isolated, note  # noqa: E402

from memory_system import store as memory  # noqa: E402
from memory_system.config import Config  # noqa: E402

# msvcrt.locking semantics (lock N bytes from the current position, LK_LOCK gives up after
# 10 tries with EDEADLOCK) emulated over POSIX byte-range locks, so the Windows code path in
# lock_exclusive runs and excludes real processes on Linux too.
FAKE_MSVCRT = """
import errno, fcntl, os, time, types
def locking(fd, mode, nbytes):
    start = os.lseek(fd, 0, os.SEEK_CUR)
    if mode == msvcrt.LK_UNLCK:
        return fcntl.lockf(fd, fcntl.LOCK_UN, nbytes, start)
    for _ in range(10):
        try:
            return fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, nbytes, start)
        except OSError:
            time.sleep(0.05)
    raise OSError(errno.EDEADLOCK, 'Resource deadlock avoided')
msvcrt = types.SimpleNamespace(LK_UNLCK=0, LK_LOCK=1, locking=locking)
"""

# hold the writer lock for a while, then append a line; run as a child process.
HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from memory_system import store as memory
if sys.argv[4] == 'msvcrt':
    exec(FAKE)
    memory.fcntl, memory.msvcrt = None, msvcrt
store = memory.Store(sys.argv[2], sys.argv[3])
with store.locked():
    with open(sys.argv[5], 'a') as out: out.write('start\\n'); out.flush()
    time.sleep(float(sys.argv[6]))
    with open(sys.argv[5], 'a') as out: out.write('end\\n')
""".replace('exec(FAKE)', 'exec(' + repr(FAKE_MSVCRT) + ')')


class MemoryTests(Isolated):
    def setUp(self):
        super().setUp()
        self.root = self.base / 'notes'
        (self.root / 'tools').mkdir(parents=True)
        (self.root / 'tools/test-note.md').write_text(note('retain this existing fact'))
        self.store = memory.Store(self.root, self.base / 'history')
        with self.store.locked():
            self.store.init()
        self.who = {'harness': 'test', 'session_id': 'fixture-session'}

    def save(self, body, corrects=None):
        return self.store.capture('tools/test-note.md', self.store.read('tools/test-note.md')['sha256'],
                                  note(body), 'fixture.txt:1', 'observed in fixture', 'test change', self.who, corrects)

    def search(self, query):
        return self.cli('--root', self.root, '--history', self.store.history, 'search', query,
                        '--embedder', 'none', '--json')

    # regression: an edit between the first read and the full scan must survive
    def test_external_edit_before_first_scan_survives_capture(self):
        target = self.root / 'tools/test-note.md'
        scan = self.store.scan

        def intervene():
            target.write_text(note('outside change'))
            return scan()

        before = self.store.events()
        with patch.object(self.store, 'scan', side_effect=intervene), self.assertRaises(ValueError):
            self.save('stale draft')
        self.assertEqual(target.read_text(), note('outside change'))
        self.assertEqual(self.store.events(), before)

    def test_late_external_edit_survives_publication_and_recovery(self):
        target = self.root / 'tools/test-note.md'
        publish = self.store.publish

        def intervene(*args, **kwargs):
            target.write_text(note('outside change'))
            return publish(*args, **kwargs)

        with patch.object(self.store, 'publish', side_effect=intervene), self.assertRaises(ValueError):
            self.save('stale draft')
        self.assertEqual(target.read_text(), note('outside change'))
        self.assertEqual(self.store.recover()[0]['outcome'], 'abandoned-conflict')

    def test_recovery_checks_the_same_snapshot_it_validates(self):
        with patch.object(self.store, 'publish', side_effect=OSError), self.assertRaises(OSError):
            self.save('interrupted')
        target = self.root / 'tools/test-note.md'
        scan = self.store.scan

        def intervene():
            target.write_text(note('outside change'))
            return scan()

        with patch.object(self.store, 'scan', side_effect=intervene):
            self.assertEqual(self.store.recover()[0]['outcome'], 'abandoned-conflict')
        self.assertEqual(target.read_text(), note('outside change'))

    # regression: validation enforces the header recall parses, so one capture cannot disable search
    def test_rejects_notes_that_would_break_unrelated_recall(self):
        before = self.store.events()
        for draft in ('name: probe\ndescription: outside\n',
                      '---\nname: probe\n---\ndescription: outside\n'):
            with self.subTest(draft=draft), self.assertRaisesRegex(ValueError, 'frontmatter|description'):
                self.store.capture('tools/probe.md', 'absent', draft, 'test', 'test', 'test', self.who)
        self.assertEqual(self.store.events(), before)
        self.assertEqual(json.loads(self.search('retain').stdout)['results'][0]['path'], 'tools/test-note.md')

    def test_git_capture_requires_sibling_note_to_be_committed_first(self):
        self.git(self.base, 'init', '-q')
        self.git(self.base, 'add', '.')
        self.git(self.base, 'commit', '-qm', 'baseline')
        first = self.store.capture('tools/first.md', 'absent', note('one', 'first'), 'test', 'test', 'test', self.who)
        before = self.store.events()
        for staged in (False, True):
            if staged:
                self.git(self.base, 'add', '--', *first['changed_paths'])
            with self.subTest(staged=staged), self.assertRaisesRegex(ValueError, 'uncommitted'):
                self.save('second')
        self.assertEqual(self.store.events(), before)
        self.git(self.base, 'commit', '-qm', 'first')
        (self.base / 'unrelated').write_text('leave me alone')
        second = self.save('second')
        self.git(self.base, 'add', '--', *second['changed_paths'])
        self.git(self.base, 'commit', '-qm', 'second')
        self.git(self.base, 'clone', '-q', '--no-local', '.', 'fresh')
        fresh = memory.Store(self.base / 'fresh/notes', self.base / 'fresh/history')
        self.assertFalse(fresh.status()['external_changes'])
        self.assertFalse((self.base / 'fresh/unrelated').exists())

    def test_git_repeat_capture_cannot_leave_yesterdays_journal_behind(self):
        self.git(self.base, 'init', '-q')
        self.git(self.base, 'add', '.')
        self.git(self.base, 'commit', '-qm', 'baseline')
        with patch.object(memory, 'now', return_value='2099-01-01T23:59:59+00:00'):
            first = self.save('before midnight')
        with patch.object(memory, 'now', return_value='2099-01-02T00:00:00+00:00'):
            with self.assertRaisesRegex(ValueError, 'uncommitted'):
                self.save('after midnight')
            self.assertEqual(self.store.status()['unreviewed'], [first['capture_id']])
            self.git(self.base, 'add', '--', *first['changed_paths'])
            self.git(self.base, 'commit', '-qm', 'first')
            self.save('after midnight')

    def test_concurrent_questions_are_both_visible_before_resolution(self):
        cid = self.save('questionable')['capture_id']
        path = self.store.log
        base = path.read_bytes()
        left = self.store.resolve(cid, 'needs-user', 'which port?', self.who)
        path.write_bytes(base)
        self.store.resolve(cid, 'needs-user', 'which host?', self.who)
        with path.open('ab') as stream:
            stream.write((json.dumps(left) + '\n').encode())
        self.assertIn(cid, self.store.status()['review_conflicts'])
        review = self.store.review(capture_id=cid)['items'][0]['review']
        self.assertEqual({e['reason'] for e in review['conflicts']}, {'which host?', 'which port?'})
        with self.assertRaisesRegex(ValueError, 'conflicting reviews'):
            self.store.resolve(cid, 'accepted', 'only checked one', self.who)

    def test_only_calendar_day_files_can_receive_events(self):
        for name in ('xxxx-01-01.jsonl', '9999-99-99.jsonl'):
            (self.store.shards / name).touch()
        saved = self.save('ordinary')
        self.assertEqual(saved['changed_paths'][3:], [str(self.store.log)])

    def test_review_api_rejects_bad_limits_and_mixed_selection(self):
        cid = self.save('pending')['capture_id']
        for args in ({'limit': 0}, {'limit': 51}, {'capture_id': cid, 'after': cid}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.store.review(**args)

    def test_external_malformed_note_warns_without_disabling_search(self):
        (self.root / 'tools/bad.md').write_text('name: bad\ndescription: outside\n')
        self.assertIn('frontmatter', self.store.reconcile()['validation_error'])
        result = self.search('retain')
        self.assertIn(b'bad.md', result.stderr)
        self.assertEqual(json.loads(result.stdout)['results'][0]['path'], 'tools/test-note.md')

    # regression: two clones accepting opposite verdicts on the same review version
    def test_merged_opposite_reviews_need_an_explicit_resolution(self):
        cid = self.save('first')['capture_id']
        path = self.store.log
        base = path.read_bytes()
        left = self.store.resolve(cid, 'needs-user', 'question', self.who, expected_review='none')
        path.write_bytes(base)
        right = self.store.resolve(cid, 'accepted', 'looks good', self.who, expected_review='none')
        for pair in ((left, right), (right, left)):
            path.write_bytes(base + b''.join((json.dumps(e) + '\n').encode() for e in pair))
            self.assertIn(cid, self.store.status()['unreviewed'])
            batch = self.store.review()
            self.assertIn(cid, batch['alerts']['review_conflicts'])
            conflict = batch['items'][0]['review']
            self.assertEqual({e['id'] for e in conflict['conflicts']}, {left['id'], right['id']})
            with self.assertRaisesRegex(ValueError, 'stale review'):
                self.store.resolve(cid, 'accepted', 'stale', self.who, expected_review=pair[-1]['id'])
            self.store.resolve(cid, 'accepted', 'checked both', self.who, expected_review=conflict['id'])
            self.assertFalse(self.store.status()['unreviewed'])

    # regression: a backward clock step across midnight
    def test_replay_survives_midnight_clock_rollback(self):
        with patch.object(memory, 'now', side_effect=['2099-01-02T00:00:00+00:00', '2099-01-01T23:59:59+00:00']):
            cid = self.save('changed')['capture_id']
        self.assertEqual(self.store.status()['unreviewed'], [cid])
        self.assertFalse(self.store.status()['external_changes'])
        self.assertEqual(self.store.recover(), [])

    def test_clock_rollback_keeps_sequential_edits_in_order(self):
        with patch.object(memory, 'now', return_value='2099-01-02T00:00:00+00:00'):
            first = self.save('original')
        with patch.object(memory, 'now', return_value='2099-01-01T23:59:59+00:00'):
            second = self.save('later')
        self.assertEqual(self.store.status()['unreviewed'], [first['capture_id'], second['capture_id']])
        self.assertFalse(self.store.status()['external_changes'])
        self.assertEqual(second['changed_paths'][3:], first['changed_paths'][3:])

    def test_recovery_does_not_overwrite_a_revert_after_validation(self):
        target = self.root / 'tools/test-note.md'
        before = target.read_bytes()
        with patch.object(self.store, 'indexes', side_effect=OSError), self.assertRaises(OSError):
            self.save('already published')
        publish = self.store.publish

        def revert(*args, **kwargs):
            target.write_bytes(before)
            return publish(*args, **kwargs)

        with patch.object(self.store, 'publish', side_effect=revert), self.assertRaises(ValueError):
            self.store.recover()
        self.assertEqual(target.read_bytes(), before)

    # regression: a CRLF draft on stdin must hash like the file the next read sees
    def test_crlf_stdin_matches_file_hash_and_next_capture(self):
        result = self.cli('--root', self.root, '--history', self.store.history, 'capture', 'tools/test-note.md',
                          '--expected', self.store.read('tools/test-note.md')['sha256'], '--file', '-',
                          '--source', 'test', '--evidence', 'test', '--reason', 'test',
                          stdin=note('new').replace('\n', '\r\n').encode())
        self.assertEqual(json.loads(result.stdout)['sha256'], memory.digest(note('new')))
        self.assertEqual((self.root / 'tools/test-note.md').read_bytes(), note('new').encode())
        self.assertFalse(self.store.status()['external_changes'])
        self.save('next')

    # regression: a waiting question must not hide the next capture from a bounded batch
    def test_review_cursor_skips_pending_question_even_if_resolved_between_pages(self):
        waiting = self.save('first')['capture_id']
        later = self.save('second')['capture_id']
        self.store.resolve(waiting, 'needs-user', 'question', self.who)
        page = self.store.review(limit=1)
        self.assertEqual(page['next_after'], waiting)
        for resolved in (False, True):
            if resolved:
                self.store.resolve(waiting, 'accepted', 'answered', self.who)
            following = self.store.review(limit=1, after=page['next_after'])
            self.assertEqual([item['id'] for item in following['items']], [later])
            self.assertIsNone(following['next_after'])
            self.assertEqual(following['remaining'], 0)

    # regression: inspecting an already reviewed capture must not report zero left
    def test_named_review_counts_only_returned_pending_items(self):
        first = self.save('first')['capture_id']
        second = self.save('second')['capture_id']
        self.store.resolve(first, 'accepted', 'checked', self.who)
        self.assertEqual(self.store.review(capture_id=first)['remaining'], 1)
        self.assertEqual(self.store.review(capture_id=second)['remaining'], 0)

    def test_create_and_provenance(self):
        result = self.store.capture('tools/new-note.md', 'absent', note('new fact', 'new-note'),
                                    'fixture.txt:2', 'user supplied fact', 'new topic', self.who)
        self.assertIn('new-note', (self.root / 'MEMORY.md').read_text())
        review = self.store.review()
        self.assertEqual(review['items'][0]['producer']['session_id'], 'fixture-session')
        self.assertEqual(review['items'][0]['source'], 'fixture.txt:2')
        self.assertEqual(review['items'][0]['id'], result['capture_id'])
        self.assertEqual((self.root / 'tools/test-note.md').read_text(), note('retain this existing fact'))

    def test_invalid_link_leaves_no_change_or_event(self):
        before = self.store.log.read_bytes()
        with self.assertRaisesRegex(ValueError, 'dead link'):
            self.save('[[missing-target]]')
        self.assertEqual(before, self.store.log.read_bytes())
        self.assertEqual((self.root / 'tools/test-note.md').read_text(), note('retain this existing fact'))

    def test_empty_evidence_is_refused(self):
        for field in ('source', 'evidence', 'reason'):
            values = {'source': 's', 'evidence': 'e', 'reason': 'r'} | {field: '  '}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                self.store.capture('tools/test-note.md', self.store.read('tools/test-note.md')['sha256'],
                                   note('x'), values['source'], values['evidence'], values['reason'], self.who)

    def test_correct_bad_capture_preserves_later_good_fact(self):
        bad = self.save('retain this existing fact\nwrong port is 1234')['capture_id']
        self.save('retain this existing fact\nwrong port is 1234\nkeep later good fact')
        correction = self.save('retain this existing fact\nverified port is 1337\nkeep later good fact', bad)['capture_id']
        self.store.resolve(bad, 'corrected', 'checked service configuration', self.who, correction)
        body = self.store.read('tools/test-note.md')['content']
        self.assertIn('keep later good fact', body)
        self.assertNotIn('wrong port', body)
        self.assertNotIn(bad, self.store.status()['unreviewed'])
        self.assertIn('wrong port', self.store.review(capture_id=bad)['items'][0]['diff'])

    def test_false_correction_cannot_clear_review(self):
        bad = self.save('bad fact')['capture_id']
        with self.assertRaisesRegex(ValueError, 'linked correction'):
            self.store.resolve(bad, 'corrected', 'wishful thinking', self.who, 'missing')

    def test_superseded_needs_a_later_capture_to_the_same_note(self):
        first = self.save('first wording')['capture_id']
        with self.assertRaisesRegex(ValueError, 'later published capture'):
            self.store.resolve(first, 'superseded', 'rewritten later', self.who)
        self.save('second wording')
        self.store.resolve(first, 'superseded', 'rewritten later', self.who)
        self.assertNotIn(first, self.store.status()['unreviewed'])

    def test_stale_writer_cannot_overwrite_new_fact(self):
        expected = self.store.read('tools/test-note.md')['sha256']
        self.save('new fact')
        with self.assertRaisesRegex(ValueError, 'stale hash'):
            self.store.capture('tools/test-note.md', expected, note('stale'), 'test', 'test', 'test', self.who)
        self.assertIn('new fact', self.store.read('tools/test-note.md')['content'])

    def test_parallel_cli_writers_only_one_wins(self):
        expected = self.store.read('tools/test-note.md')['sha256']
        processes = []
        for i in range(2):
            draft = self.base / f'draft-{i}.md'
            draft.write_text(note(f'writer {i}'))
            command = [sys.executable, str(REPO / 'memory.py'), '--root', str(self.root),
                       '--history', str(self.store.history), 'capture', 'tools/test-note.md', '--expected', expected,
                       '--file', str(draft), '--source', 'fixture', '--evidence', 'fixture', '--reason', 'concurrent']
            processes.append(subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                              env=self.child_env))
        results = [(p.communicate(), p.returncode) for p in processes]
        self.assertEqual(sorted(code for _, code in results), [0, 1])
        self.assertEqual(len(self.store.status()['unreviewed']), 1)

    def test_recover_before_publication(self):
        with patch.object(self.store, 'publish', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.save('recover me')
        self.assertEqual(len(self.store.status()['pending']), 1)
        with self.assertRaisesRegex(ValueError, 'recover'):
            self.save('another')
        self.store.recover()
        self.assertIn('recover me', self.store.read('tools/test-note.md')['content'])
        self.assertFalse(self.store.status()['pending'])

    def test_recover_after_note_before_indexes(self):
        with patch.object(self.store, 'indexes', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.save('already published')
        self.store.recover()
        self.assertIn('already published', self.store.read('tools/test-note.md')['content'])
        self.assertFalse(self.store.status()['pending'])

    def test_recovery_never_overwrites_third_state(self):
        with patch.object(self.store, 'publish', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.save('old draft')
        (self.root / 'tools/test-note.md').write_text(note('external newer fact'))
        result = self.store.recover()
        self.assertEqual(result[0]['outcome'], 'abandoned-conflict')
        self.assertIn('external newer fact', self.store.read('tools/test-note.md')['content'])
        self.assertIn('tools/test-note.md', self.store.status()['external_changes'])

    def test_external_edit_is_visible_and_never_misattributed(self):
        (self.root / 'tools/test-note.md').write_text(note('external change'))
        with self.assertRaisesRegex(ValueError, 'outside helper'):
            self.save('attempted overwrite')
        self.store.reconcile()
        item = self.store.review()['items'][0]
        self.assertEqual(item['producer']['harness'], 'unknown')
        self.assertIn('retain this existing fact', item['diff'])
        self.assertIn('external change', item['diff'])
        self.assertFalse(self.store.status()['external_changes'])

    def test_invalid_external_edit_can_be_recorded_then_fixed(self):
        (self.root / 'tools/test-note.md').write_text(note('[[missing-target]]'))
        result = self.store.reconcile()
        self.assertIn('dead link', result['validation_error'])
        self.save('fixed supported fact')
        self.assertFalse(self.store.status()['external_changes'])

    def test_abandoned_attempt_remains_visible_until_inspected(self):
        with patch.object(self.store, 'publish', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.save('old draft')
        (self.root / 'tools/test-note.md').write_text(note('newer fact'))
        capture_id = self.store.recover()[0]['capture_id']
        self.assertIn(capture_id, self.store.review()['alerts']['abandoned'])
        self.store.resolve(capture_id, 'dismissed', 'source shows newer fact supersedes draft', self.who)
        self.assertFalse(self.store.status()['abandoned'])

    def test_review_is_bounded_and_needs_user_stays_pending(self):
        first = self.save('first')['capture_id']
        self.save('second')
        self.store.resolve(first, 'needs-user', 'conflicting source', self.who)
        review = self.store.review(limit=1)
        self.assertEqual(len(review['items']), 1)
        self.assertEqual(review['remaining'], 1)
        self.assertEqual(review['items'][0]['review']['outcome'], 'needs-user')

    def test_unverified_leaves_queue_and_is_counted_apart(self):
        first = self.save('first')['capture_id']
        self.store.resolve(first, 'unverified', 'no contradicting evidence; source unavailable', self.who)
        status = self.store.status()
        self.assertNotIn(first, status['unreviewed'])
        self.assertEqual(status['unverified'], [first])

    def test_expected_review_refuses_a_stale_verdict(self):
        first = self.save('first')['capture_id']
        newer = self.store.resolve(first, 'accepted', 'kept after a check', self.who, expected_review='none')
        with self.assertRaisesRegex(ValueError, 'stale review'):
            self.store.resolve(first, 'unverified', 'weekly verdict drawn earlier', self.who, expected_review='none')
        self.store.resolve(first, 'accepted', 'same state', self.who, expected_review=newer['id'])

    def test_torn_tail_preserved_before_repair(self):
        with self.store.log.open('ab') as stream:
            stream.write(b'{"partial":')
        with self.assertRaisesRegex(ValueError, 'incomplete journal'):
            self.store.status()
        result = self.store.recover(repair_tail=True)
        self.assertTrue(Path(result[0]['tail_backup']).read_bytes().endswith(b'{"partial":'))
        self.assertEqual(self.store.status()['notes'], 1)

    def test_journal_reads_frozen_legacy_then_day_files(self):
        # a store whose journal predates daily files keeps its single events.jsonl, read first, never written
        day = self.store.log
        self.store.legacy.write_bytes(day.read_bytes())
        day.unlink()
        frozen = self.store.legacy.read_bytes()
        result = self.save('retain this existing fact\nnew fact after the split')
        self.assertEqual(frozen, self.store.legacy.read_bytes())
        self.assertEqual(result['changed_paths'][3:], [str(day)])
        self.assertEqual([e['kind'] for e in self.store.events()], ['baseline', 'capture-pending', 'capture-done'])
        older = self.store.shards / '2000-01-01.jsonl'
        older.write_bytes(b'')
        self.assertEqual(self.store.journal_files(), [self.store.legacy, older, day])
        self.assertIn('new fact after the split', self.store.read('tools/test-note.md')['content'])

    def test_torn_tail_in_an_older_day_file_is_repaired(self):
        older = self.store.shards / '2000-01-01.jsonl'
        older.write_bytes(b'{"partial":')
        with self.assertRaisesRegex(ValueError, 'incomplete journal tail in 2000-01-01'):
            self.store.status()
        self.store.recover(repair_tail=True)
        self.assertEqual(older.read_bytes(), b'')
        self.assertEqual(self.store.status()['notes'], 1)

    def test_path_traversal_and_symlink_refused(self):
        for path in ['../outside.md', 'tools/../../outside.md', '/tmp/outside.md', 'unknown/x.md', 'tools/Upper.md']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.store.read(path)
        try:
            (self.root / 'tools/link.md').symlink_to(self.base / 'outside.md')
        except OSError:  # Windows without developer mode cannot create symlinks
            self.skipTest('symlinks unavailable')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.store.read('tools/link.md')
        self.assertIn('tools/link.md', self.store.status()['unexpected_notes'])

    def test_unexpected_files_block_writes_without_breaking_reads(self):
        (self.root / 'tools/Readme.md').write_text('stray')
        (self.root / 'loose.md').write_text('stray')
        self.assertEqual(self.store.status()['unexpected_notes'], ['loose.md', 'tools/Readme.md'])
        with self.assertRaisesRegex(ValueError, 'unexpected'):
            self.save('blocked')

    def test_delete_referenced_note_refused(self):
        self.store.capture('tools/ref.md', 'absent', note('[[test-note]]', 'ref'), 'fixture', 'fixture', 'fixture', self.who)
        with self.assertRaisesRegex(ValueError, 'dead link'):
            self.store.capture('tools/test-note.md', self.store.read('tools/test-note.md')['sha256'], None,
                               'fixture', 'fixture', 'fixture', self.who)
        self.assertTrue((self.root / 'tools/test-note.md').exists())

    def test_rebuild_regenerates_indexes_from_disk(self):
        (self.root / 'MEMORY.md').write_text('<<<<<<< merge damage\n')
        result = self.store.rebuild()
        self.assertEqual(result['notes'], 1)
        self.assertIn('- test-note — a fixture note', (self.root / 'MEMORY.md').read_text())


class ProvenanceTests(Isolated):
    def test_basic_record_names_harness_session_and_model_only(self):
        with patch.dict(os.environ, {'T3CODE_THREAD_ID': 'thread-1'}):
            who = memory.producer('test', 'fixture', 'Example Model')
        self.assertEqual(who, {'harness': 'test', 'session_id': 'fixture', 'model': 'Example Model'})

    def test_extended_record_adds_host_directory_thread_and_transcript(self):
        transcript = self.home / '.claude/projects/-example/abc-123.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text('')
        env = {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'abc-123', 'CODEX_THREAD_ID': 'parent',
               'T3CODE_THREAD_ID': 'thread-1'}
        with patch.dict(os.environ, env):
            who = memory.producer(model='Example Model', extended=True)
        self.assertEqual(who['host'], socket.gethostname())
        self.assertEqual(who['cwd'], str(Path.cwd()))
        self.assertEqual((who['harness'], who['session_id'], who['parent_session_id']), ('claude', 'abc-123', 'parent'))
        self.assertEqual((who['model'], who['t3_thread_id'], who['transcript']),
                         ('Example Model', 'thread-1', str(transcript)))
        with patch.dict(os.environ, {'OTHER_THREAD': 'x'}):
            custom = memory.producer('test', 'fixture', extended=True, env_fields={'thread': 'OTHER_THREAD'})
        self.assertEqual(custom['thread'], 'x')
        self.assertNotIn('t3_thread_id', custom)

    def test_cli_journals_extended_details_only_when_configured(self):
        for provenance in (False, True):
            folder = self.base / str(provenance)
            config = folder / 'config.toml'
            folder.mkdir()
            config.write_text(f'provenance = {str(provenance).lower()}\n')
            self.cli('--config', config, 'init')
            self.cli('--config', config, 'capture', 'tools/x.md', '--expected', 'absent', '--file', '-',
                     '--source', 's', '--evidence', 'e', '--reason', 'r', '--harness', 'test',
                     '--model', 'Example Model', stdin=note('x', 'x'), env={'T3CODE_THREAD_ID': 'thread-1'})
            events = [json.loads(line) for f in sorted((folder / 'history/events').glob('*.jsonl'))
                      for line in f.read_text().splitlines()]
            pending = [e for e in events if e['kind'] == 'capture-pending'][-1]['producer']
            self.assertEqual(pending['model'], 'Example Model')
            self.assertEqual('host' in pending, provenance)
            self.assertEqual('t3_thread_id' in pending, provenance)
            self.assertEqual('host' in events[0]['producer'], provenance)


class LayoutTests(Isolated):
    """regressions: Git roots, code in data folders, custom validation."""

    def test_nested_collection_finds_the_real_git_root(self):
        for label, notes, history in (('top', 'notes', 'history'),
                                      ('nested', 'deep/inside/notes', 'deep/inside/notes-history')):
            with self.subTest(label=label):
                repo = self.base / label
                repo.mkdir()
                self.git(repo, 'init', '-q')
                store = memory.Store(repo / notes, repo / history)
                store.init()
                self.git(repo, 'add', '.')
                self.git(repo, 'commit', '-qm', 'base')
                store.capture('tools/one.md', 'absent', note('x', 'one'), 's', 'e', 'r', {'harness': 'test'})
                with self.assertRaisesRegex(ValueError, 'uncommitted'):
                    store.capture('tools/two.md', 'absent', note('y', 'two'), 's', 'e', 'r', {'harness': 'test'})

    def test_journal_in_another_repository_is_checked_too(self):
        notes_repo, history_repo = self.base / 'notes-repo', self.base / 'history-repo'
        for repo in (notes_repo, history_repo):
            repo.mkdir()
            self.git(repo, 'init', '-q')
        store = memory.Store(notes_repo / 'notes', history_repo / 'journal')
        store.init()
        for repo in (notes_repo, history_repo):
            self.git(repo, 'add', '.')
            self.git(repo, 'commit', '-qm', 'base')
        who = {'harness': 'test'}
        with patch.object(memory, 'now', return_value='2099-01-01T23:59:59+00:00'):
            store.capture('tools/one.md', 'absent', note('x', 'one'), 's', 'e', 'r', who)
        # the next day's edit of the same note would strand yesterday's day file in the other repository
        with patch.object(memory, 'now', return_value='2099-01-02T00:00:00+00:00'):
            with self.assertRaisesRegex(ValueError, 'uncommitted memory change in .*history-repo'):
                store.capture('tools/one.md', store.read('tools/one.md')['sha256'], note('y', 'one'), 's', 'e', 'r',
                              who)

    def test_code_in_the_notes_folder_is_never_run(self):
        root = self.base / 'notes'
        root.mkdir()
        marker = self.base / 'ran'
        (root / 'build-index.py').write_text(f'open({str(marker)!r}, "w").write("x")\n')
        store = memory.Store(root, self.base / 'history')
        store.init()
        store.capture('tools/a.md', 'absent', note('x', 'a'), 's', 'e', 'r', {'harness': 'test'})
        store.rebuild()
        self.assertFalse(marker.exists())

    def test_custom_validator_guards_capture_recovery_and_reconcile(self):
        def needs_evidence(docs):
            return [f'{path}: needs an evidence section' for path, doc in docs.items() if '## Evidence' not in doc.body]

        root = self.base / 'lessons'
        (root / 'rules').mkdir(parents=True)
        config = Config(root, self.base / 'lessons-history', folders={'rules': 'Lessons'}, archive='')
        store = memory.open_store(config, validator=needs_evidence)
        store.init()
        good = note('Do the thing.\n\n## Evidence\n- seen once', 'good')
        with self.assertRaisesRegex(ValueError, 'needs an evidence section'):
            store.capture('rules/bad.md', 'absent', note('no proof', 'bad'), 's', 'e', 'r', {'harness': 'test'})
        store.capture('rules/good.md', 'absent', good, 's', 'e', 'r', {'harness': 'test'})
        # an interrupted capture of an invalid note is refused again by recovery
        pending = store.append('capture-pending', path='rules/bad.md', before=None, after=note('x', 'bad'),
                               before_hash='absent', after_hash=memory.digest(note('x', 'bad')), source='s',
                               evidence='e', reason='r', producer={'harness': 'test'}, corrects=None)
        with self.assertRaisesRegex(ValueError, 'needs an evidence section'):
            store.recover()
        store.append('capture-done', capture_id=pending['id'], outcome='abandoned', reason='test')
        # a hand edit that breaks the rule is journaled, with the failure reported
        (root / 'rules/good.md').write_text(note('Do the thing.', 'good'))
        result = store.reconcile()
        self.assertIn('needs an evidence section', result['validation_error'])
        self.assertEqual(len(result['external_capture_ids']), 1)
        # the whole set of notes is visible to the check
        seen = []
        memory.open_store(config, validator=lambda docs: seen.append(sorted(docs)) or []).rebuild()
        self.assertEqual(seen, [['rules/good.md']])


class LockTests(Isolated):
    """both lock implementations must serialise writers across processes."""

    def setUp(self):
        super().setUp()
        self.trace = self.base / 'trace.txt'

    def holder(self, kind, seconds):
        return subprocess.Popen([sys.executable, '-c', HOLDER, str(REPO), str(self.base / 'notes'),
                                 str(self.base / 'history'), kind, str(self.trace), str(seconds)], env=self.child_env)

    def overlap_check(self, kind):
        processes = [self.holder(kind, 0.4) for _ in range(3)]
        for process in processes:
            self.assertEqual(process.wait(timeout=60), 0)
        # mutual exclusion: every start is followed by its own end before the next start.
        self.assertEqual(self.trace.read_text().split(), ['start', 'end'] * 3)

    def test_native_lock_excludes_other_processes(self):
        self.overlap_check('native')

    def test_msvcrt_lock_excludes_other_processes(self):
        if memory.fcntl is None:
            self.skipTest('the emulated msvcrt rides on fcntl; on Windows the native test covers the real one')
        self.overlap_check('msvcrt')

    def test_msvcrt_lock_waits_past_lk_lock_timeout(self):
        if memory.fcntl is None:
            self.skipTest('the emulated msvcrt rides on fcntl')
        namespace: dict = {}
        exec(FAKE_MSVCRT, namespace)
        holder = self.holder('native', 0)  # warm the history directory
        holder.wait(timeout=60)
        self.trace.unlink()
        holder = self.holder('msvcrt', 1.5)  # longer than the fake's 10 x 50 ms LK_LOCK budget
        while not self.trace.exists():
            time.sleep(0.01)
        store = memory.Store(self.base / 'notes', self.base / 'history')
        with patch.object(memory, 'fcntl', None), patch.object(memory, 'msvcrt', namespace['msvcrt'], create=True):
            with store.locked():
                self.assertEqual(self.trace.read_text().split(), ['start', 'end'])
        holder.wait(timeout=60)

    def test_msvcrt_unexpected_error_is_raised_not_retried(self):
        broken = type('Broken', (), {'LK_LOCK': 1, 'LK_UNLCK': 0,
                                     'locking': staticmethod(lambda *a: (_ for _ in ()).throw(OSError(9, 'bad fd')))})
        with patch.object(memory, 'fcntl', None), patch.object(memory, 'msvcrt', broken, create=True):
            with open(self.base / 'lock', 'a+b') as stream, self.assertRaises(OSError):
                memory.lock_exclusive(stream)


class PortabilityTests(Isolated):
    def test_directory_sync_is_skipped_on_windows(self):
        missing = self.base / 'missing'
        if os.name != 'nt':
            with self.assertRaises(FileNotFoundError):
                memory.sync_dir(missing)
        with patch.object(memory.os, 'name', 'nt'):
            memory.sync_dir(missing)

    def test_windows_replace_retries_while_a_reader_holds_the_target(self):
        real, calls = os.replace, []

        def flaky(source, target):
            calls.append(source)
            if len(calls) < 3:
                raise PermissionError(13, 'in use')
            real(source, target)

        (self.base / 'a').write_text('new')
        (self.base / 'b').write_text('old')
        with patch.object(memory.os, 'name', 'nt'), patch.object(memory.os, 'replace', flaky), \
                patch.object(memory.time, 'sleep'):
            memory.replace(self.base / 'a', self.base / 'b')
        self.assertEqual((self.base / 'b').read_text(), 'new')
        self.assertEqual(len(calls), 3)
        with patch.object(memory.os, 'replace', side_effect=PermissionError(13, 'denied')), \
                patch.object(memory.time, 'sleep'):
            with self.assertRaises(PermissionError):
                memory.replace(self.base / 'a', self.base / 'b')

    def test_written_notes_are_utf8_with_lf(self):
        target = self.base / 'note.md'
        memory.atomic(target, 'Zoë — café\nsecond\n')
        self.assertEqual(target.read_bytes(), 'Zoë — café\nsecond\n'.encode('utf-8'))

    def test_crlf_checkout_hashes_like_lf(self):
        target = self.base / 'note.md'
        target.write_bytes(b'line\r\nnext\r\n')
        self.assertEqual(memory.read_text(target), 'line\nnext\n')

    def test_cli_is_utf8_on_a_non_utf8_pipe(self):
        root, history = self.base / 'notes', self.base / 'history'
        (root / 'tools').mkdir(parents=True)
        (root / 'tools/test-note.md').write_text(note('Zoë said'), encoding='utf-8')
        env = {'PYTHONIOENCODING': 'ascii', 'PYTHONUTF8': '0'}  # what a Windows cp1252 pipe would refuse
        cli = ('--root', root, '--history', history)
        self.cli(*cli, 'init', env=env)
        read = json.loads(self.cli(*cli, 'read', 'tools/test-note.md', env=env).stdout.decode('utf-8'))
        self.assertIn('Zoë said', read['content'])
        self.cli(*cli, 'capture', 'tools/test-note.md', '--expected', read['sha256'], '--file', '-',
                 '--source', 'fixture', '--evidence', 'fixture', '--reason', 'utf-8 stdin',
                 stdin=note('Zoë said — again'), env=env)
        self.assertEqual((root / 'tools/test-note.md').read_bytes(), note('Zoë said — again').encode('utf-8'))

    def test_journal_keys_are_posix(self):
        root = self.base / 'notes'
        (root / 'tools').mkdir(parents=True)
        (root / 'tools/test-note.md').write_text(note('x'))
        self.assertEqual(list(memory.Store(root, self.base / 'history').scan()), ['tools/test-note.md'])


if __name__ == '__main__':
    unittest.main()
