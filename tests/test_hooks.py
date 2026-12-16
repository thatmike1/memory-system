"""the prompt hint and the startup index: scope, floors, small collections and offline fallback."""

from __future__ import annotations

import dataclasses
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _support import Isolated, note  # noqa: E402

from memory_system import hooks, search  # noqa: E402
from memory_system.config import Config, HintSettings  # noqa: E402
from memory_system.store import Store  # noqa: E402

GALLERY_PROMPT = 'what size should I resize the gallery images to for the website'
TOPICS = ['frame-orders', 'opening-hours', 'wall-paint', 'ticket-printer', 'lighting-plan', 'newsletter',
          'loan-forms', 'insurance', 'website-domain']


def result(path: str, semantic: float | None = None, keyword: float | None = None, coverage: float = 0.0) -> dict:
    return {'path': path, 'description': f'about {path}', 'semantic_score': semantic, 'keyword_score': keyword,
            'keyword_coverage': coverage}


class HintTests(Isolated):
    def setUp(self):
        super().setUp()
        self.config = Config(self.base / 'notes', self.base / 'history')

    def collection(self, topics: int, name: str = '') -> Config:
        """the gallery note plus `topics` unrelated ones, all captured through the store."""
        config = self.config if not name else Config(self.base / name / 'notes', self.base / name / 'history')
        store = Store(config.root, config.history, config=config)
        store.init()
        store.capture('tools/gallery-images.md', 'absent',
                      note('Resize gallery images to 1200 px for the website. Keep the originals.', 'gallery-images',
                           'resize gallery web images to 1200 px, keep originals'),
                      's', 'e', 'r', {'harness': 'test'})
        for topic in TOPICS[:topics]:
            store.capture(f'tools/{topic}.md', 'absent',
                          note(f'Facts about {topic.replace("-", " ")}.', topic, f'notes about {topic.replace("-", " ")}'),
                          's', 'e', 'r', {'harness': 'test'})
        return config

    def event(self, prompt: str, cwd: Path | None = None) -> dict:
        return {'prompt': prompt, 'cwd': str(cwd or self.base)}

    def test_skips_short_prompts_slash_commands_and_notifications(self):
        self.assertFalse(hooks.wants_hint('ok push it'))
        self.assertFalse(hooks.wants_hint('/start the day please now'))
        self.assertFalse(hooks.wants_hint('<task-notification> something finished in the background'))
        self.assertTrue(hooks.wants_hint('the printer stopped printing tickets again'))

    def test_pick_applies_the_floor_for_the_answering_mode_and_drops_archive(self):
        results = [
            result('archive/old.md', semantic=0.9),
            result('tools/a.md', semantic=0.75, keyword=1.0),
            result('tools/b.md', semantic=0.3, keyword=40.0, coverage=1.0),
            result('tools/c.md', semantic=0.68),
            result('tools/d.md', semantic=0.68),
            result('tools/e.md', semantic=0.68),
        ]
        self.assertEqual([h['path'] for h in hooks.pick(self.config, 'hybrid', results)],
                         ['tools/a.md', 'tools/c.md', 'tools/d.md'])
        self.assertEqual([h['path'] for h in hooks.pick(self.config, 'keyword', results, 'three words here')],
                         ['tools/b.md'])
        floor = dataclasses.replace(self.config, hint=HintSettings(keyword_floor=12.0))
        self.assertEqual([h['path'] for h in hooks.pick(floor, 'keyword', results)], ['tools/b.md'])

    # regression: a BM25 floor never fired below ten notes; coverage works from the first note
    def test_small_collection_gets_an_offline_hint_from_the_first_note(self):
        for count in (0, 4, 9):
            with self.subTest(notes=count + 1):
                config = self.collection(count, f'c{count}')
                output = hooks.hint(config, self.event(GALLERY_PROMPT))
                self.assertIsNotNone(output)
                context = output['hookSpecificOutput']['additionalContext']
                self.assertIn('keyword search hint', context)
                self.assertIn(str(config.root / 'tools/gallery-images.md'), context)
                self.assertNotIn('wall-paint', context)
                for prompt in ('ok push it and close the ticket', 'please run the test suite again now'):
                    self.assertIsNone(hooks.hint(config, self.event(prompt)))

    def test_falls_back_to_keyword_search_when_the_server_is_down_or_foreign(self):
        config = dataclasses.replace(self.collection(2), embedder='openrouter:example/model')
        with mock.patch.dict('os.environ', {'OPENROUTER_API_KEY': 'present'}):
            mode, _ = hooks.search(config, GALLERY_PROMPT)
        self.assertEqual(mode, 'keyword')
        if hasattr(search.socketserver, 'UnixStreamServer'):
            other = Config(self.base / 'other', self.base / 'other-history')
            (other.root / 'tools').mkdir(parents=True)

            class Fake:
                cache_key = model_name = 'fake'

                def embed_documents(self, notes):
                    return [[1.0, 0.0] for _ in notes]

                def embed_query(self, query):
                    return [1.0, 0.0]

            # another collection's daemon listening on this collection's socket path
            threading.Thread(target=search.serve, args=(other.root, config.socket_path, Fake()),
                             kwargs={'collection': other.collection_id, 'vectors_root': self.base / 'v'},
                             daemon=True).start()
            for _ in range(500):
                if config.socket_path.exists():
                    break
                threading.Event().wait(0.01)
            mode, results = hooks.search(config, GALLERY_PROMPT)
            self.assertEqual(mode, 'keyword')
            self.assertEqual(results[0]['path'], 'tools/gallery-images.md')

    def test_hybrid_answer_from_the_collections_own_daemon(self):
        if not hasattr(search.socketserver, 'UnixStreamServer'):
            self.skipTest('Unix socket daemon')
        config = dataclasses.replace(self.collection(1), embedder='local:example')

        class Fake:
            cache_key = model_name = 'fake'

            def embed_documents(self, notes):
                return [[1.0, 0.0] if 'gallery' in n.slug else [0.0, 1.0] for n in notes]

            def embed_query(self, query):
                return [1.0, 0.0]

        threading.Thread(target=search.serve, args=(config.root, config.socket_path, Fake()),
                         kwargs={'collection': config.collection_id, 'vectors_root': config.vectors,
                                 'folders': list(config.folders)}, daemon=True).start()
        for _ in range(500):
            if config.socket_path.exists():
                break
            threading.Event().wait(0.01)
        output = hooks.hint(config, self.event(GALLERY_PROMPT))
        context = output['hookSpecificOutput']['additionalContext']
        self.assertIn('hybrid search hint', context)
        self.assertIn('gallery-images.md', context)

    def test_hosted_key_alone_never_sends_anything(self):
        config = self.collection(1)
        with mock.patch.dict('os.environ', {'OPENROUTER_API_KEY': 'present', 'GEMINI_API_KEY': 'present'}), \
                mock.patch('urllib.request.urlopen', side_effect=AssertionError('network')) as urlopen:
            self.assertIsNotNone(hooks.hint(config, self.event(GALLERY_PROMPT)))
        urlopen.assert_not_called()

    def test_clean_prompt_drops_harness_wrappers(self):
        raw = '[assistant-quote-1] can you add it to codex too\n\n<assistant_citations>\n[{"text": "x"}]\n</assistant_citations>'
        self.assertEqual(hooks.clean_prompt(raw), 'can you add it to codex too')
        agy = '<USER_REQUEST>\nwhere is the printer fix\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>'
        self.assertEqual(hooks.clean_prompt(agy), 'where is the printer fix')

    def test_missing_cwd_uses_process_directory(self):
        config = dataclasses.replace(self.collection(0), scope=(self.home,))
        with mock.patch('os.getcwd', return_value=str(self.base)):
            self.assertIsNone(hooks.hint(config, {'prompt': GALLERY_PROMPT}))

    def test_scope_and_skip_marker(self):
        inside = self.base / 'project'
        (inside / 'sub').mkdir(parents=True)
        scoped = dataclasses.replace(self.collection(1), scope=(inside,))
        self.assertTrue(hooks.in_scope(scoped, [str(inside / 'sub')]))
        self.assertFalse(hooks.in_scope(scoped, [str(self.base / 'elsewhere')]))
        self.assertTrue(hooks.in_scope(self.config, ['/anywhere']))  # empty scope means everywhere
        self.assertIsNone(hooks.hint(scoped, self.event(GALLERY_PROMPT, self.base)))
        self.assertIsNotNone(hooks.hint(scoped, self.event(GALLERY_PROMPT, inside / 'sub')))
        marked = dataclasses.replace(scoped, skip_marker='.no-memory')
        (inside / '.no-memory').touch()
        self.assertIsNone(hooks.hint(marked, self.event(GALLERY_PROMPT, inside / 'sub')))
        self.assertIsNone(hooks.startup(marked, {'cwd': str(inside / 'sub')}))

    def test_custom_path_prefix(self):
        config = dataclasses.replace(self.collection(1), hint=HintSettings(path_prefix='notes/'))
        context = hooks.hint(config, self.event(GALLERY_PROMPT))['hookSpecificOutput']['additionalContext']
        self.assertIn('- notes/tools/gallery-images.md: resize gallery web images', context)

    def test_agy_hints_only_right_after_a_user_message(self):
        config = self.collection(1)
        transcript = self.base / 'transcript.jsonl'
        user = {'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{GALLERY_PROMPT}\n</USER_REQUEST>'}
        transcript.write_text(json.dumps(user) + '\n')
        event = {'workspacePaths': [str(self.base)], 'transcriptPath': str(transcript)}
        output = hooks.hint(config, event, agy=True)
        self.assertIn('gallery-images.md', output['injectSteps'][0]['ephemeralMessage'])
        transcript.write_text(json.dumps(user) + '\n' + json.dumps({'type': 'PLANNER_RESPONSE'}) + '\n')
        with mock.patch.object(hooks, 'search') as searched:
            self.assertIsNone(hooks.hint(config, event, agy=True))
        searched.assert_not_called()


class StartupTests(Isolated):
    def test_prints_the_index_or_a_visible_warning(self):
        config = Config(self.base / 'notes', self.base / 'history')
        warning = hooks.startup(config, {'cwd': str(self.base)})
        self.assertIn('Memory index unavailable', warning['systemMessage'])
        Store(config.root, config.history, config=config).init()
        context = hooks.startup(config, {'cwd': str(self.base)})['hookSpecificOutput']
        self.assertEqual(context['hookEventName'], 'SessionStart')
        self.assertIn('# Memory index', context['additionalContext'])
        self.assertIn(str(config.root), context['additionalContext'])
        tight = dataclasses.replace(config, startup_max_bytes=10)
        self.assertIn('startup budget', hooks.startup(tight, {'cwd': str(self.base)})['systemMessage'])
        scoped = dataclasses.replace(config, scope=(self.base / 'project',))
        self.assertIsNone(hooks.startup(scoped, {'cwd': str(self.base)}))


if __name__ == '__main__':
    unittest.main()
