"""keyword and hybrid search, the vector cache, embedders without network, and the scoped daemon."""

from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _support import Isolated  # noqa: E402

from memory_system import search  # noqa: E402


def write_note(root: Path, relative_path: str, description: str, body: str) -> Path:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'---\nname: {path.stem}\ndescription: {description}\nmetadata:\n  type: reference\n---\n\n{body}\n',
                    encoding='utf-8')
    return path


class FakeEmbedder:
    cache_key = 'fake'
    model_name = 'fake-model'

    def __init__(self) -> None:
        self.document_calls: list[list[str]] = []

    def embed_documents(self, notes):
        self.document_calls.append([note.relative_path for note in notes])
        return [[1.0, 0.0] if 'alpha' in note.body else [0.0, 1.0] for note in notes]

    def embed_query(self, query):
        return [1.0, 0.0] if query == 'semantic alpha' else [0.0, 1.0]


class StubGeminiEmbedder(search.GeminiEmbedder):
    def __init__(self) -> None:
        self.api_key = 'test-key'
        self.calls: list[tuple[str, dict]] = []

    def _post(self, operation, payload):
        self.calls.append((operation, payload))
        count = len(payload.get('requests', [])) if operation == 'batchEmbedContents' else 1
        return {'embeddings': [{'values': [1.0, 0.0]} for _ in range(count)]}


def wait_for(path: Path) -> None:
    for _ in range(500):
        if path.exists():
            return
        threading.Event().wait(0.01)
    raise AssertionError(f'{path} never appeared')


class SearchTests(Isolated):
    def test_loads_supported_folders_and_searches_note_bodies(self):
        root = self.base
        write_note(root, 'tools/alpha.md', 'first note', 'contains grommet detail')
        write_note(root, 'archive/beta.md', 'old grommet', 'retired material')
        write_note(root, 'ignored/gamma.md', 'ignored', 'grommet')
        notes = search.load_notes(root, folders=['tools', 'archive'])
        scores = search.keyword_scores(notes, 'what is the grommet thing')
        self.assertEqual({note.relative_path for note in notes}, {'tools/alpha.md', 'archive/beta.md'})
        self.assertGreater(scores['archive/beta.md'], scores['tools/alpha.md'])
        self.assertEqual(len(search.load_notes(root)), 3)  # no layout given: every visible folder

    # regression: two cold-cache writers must not collide on one temporary file
    def test_simultaneous_cold_cache_writers_publish_complete_vectors(self):
        write_note(self.base, 'tools/first.md', 'first', 'alpha')
        notes = search.load_notes(self.base)
        store = search.VectorStore(self.base / 'vectors', FakeEmbedder())
        barrier = threading.Barrier(2)
        replace = search.replace

        def aligned(source, target):
            barrier.wait(timeout=5)
            return replace(source, target)

        with patch.object(search, 'replace', aligned), concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(store.load, [notes, notes]))
        self.assertEqual(results, [{'tools/first.md': [1.0, 0.0]}] * 2)
        self.assertEqual(store._read(notes[0]), [1.0, 0.0])
        self.assertEqual(list(store.root.rglob('*.tmp')), [])

    def test_vector_store_embeds_only_changed_notes(self):
        root = self.base / 'memory'
        first_path = write_note(root, 'tools/first.md', 'first', 'alpha')
        write_note(root, 'tools/second.md', 'second', 'beta')
        embedder = FakeEmbedder()
        store = search.VectorStore(self.base / 'vectors', embedder)
        store.load(search.load_notes(root))
        store.load(search.load_notes(root))
        write_note(root, 'tools/first.md', 'first', 'alpha changed')
        os.utime(first_path, None)
        store.load(search.load_notes(root))
        self.assertEqual(embedder.document_calls, [['tools/first.md', 'tools/second.md'], ['tools/first.md']])

    def test_hybrid_search_uses_semantics_when_words_do_not_match(self):
        root = self.base / 'memory'
        write_note(root, 'tools/first.md', 'first', 'alpha')
        write_note(root, 'tools/second.md', 'second', 'beta')
        hits = search.search_notes(search.load_notes(root), 'semantic alpha', 2, embedder=FakeEmbedder(),
                                   vectors_root=self.base / 'vectors')
        self.assertEqual(hits[0].note.relative_path, 'tools/first.md')
        self.assertEqual(hits[0].semantic_rank, 1)

    def test_semantic_first_place_is_not_buried_by_keyword_tail(self):
        # semantic 1 / keyword 41 once fell to seventh behind notes middling on both sides
        self.assertGreater(search.fused_score(41, 1), search.fused_score(9, 15))
        self.assertGreater(search.fused_score(41, 1), search.fused_score(13, 13))
        self.assertGreater(search.fused_score(None, 1), search.fused_score(None, 2))

    def test_coverage_counts_query_words_with_light_stemming(self):
        write_note(self.base, 'tools/web.md', 'how gallery photos are prepared for the website',
                   'Resize gallery images to 1200 px. Keep the originals.')
        note = search.load_notes(self.base)[0]
        terms = search.query_terms('what size should I resize the gallery images to for the website')
        self.assertEqual(terms, ['size', 'should', 'resize', 'gallery', 'images', 'website'])
        self.assertAlmostEqual(search.coverage(note, terms), 4 / 6)
        self.assertEqual(search.coverage(note, search.query_terms('ok push it and close the ticket')), 0)

    def test_json_output_is_machine_readable(self):
        write_note(self.base, 'tools/alpha.md', 'first note', 'grommet detail')
        hits = search.search_notes(search.load_notes(self.base), 'grommet', 1)
        payload = json.loads(search.render_json('grommet', 'none', hits))
        self.assertEqual(payload['results'][0]['path'], 'tools/alpha.md')
        self.assertEqual(payload['embedder'], 'none')
        self.assertEqual(payload['results'][0]['keyword_coverage'], 1.0)

    def test_gemini_uses_matching_retrieval_formats(self):
        write_note(self.base, 'tools/alpha.md', 'first note', 'grommet detail')
        note = search.load_notes(self.base)[0]
        embedder = StubGeminiEmbedder()
        embedder.embed_documents([note])
        embedder.embed_query('where is the grommet')
        document_text = embedder.calls[0][1]['requests'][0]['content']['parts'][0]['text']
        query_text = embedder.calls[1][1]['content']['parts'][0]['text']
        self.assertTrue(document_text.startswith('title: alpha | text: first note'))
        self.assertEqual(query_text, 'task: search result | query: where is the grommet')

    def test_openrouter_requests_zero_retention_unless_disabled(self):
        sent = []

        def fake_post(url, payload, headers, label):
            sent.append(payload)
            return {'data': [{'index': 0, 'embedding': [1.0, 0.0]}]}

        with patch.object(search, '_post_json', fake_post):
            search.OpenRouterEmbedder('example/model', api_key='k').embed_query('q')
            search.OpenRouterEmbedder('example/model', api_key='k', zdr=False).embed_query('q')
        self.assertEqual(sent[0]['provider'], {'zdr': True})
        self.assertNotIn('provider', sent[1])

    def test_hosted_embedders_read_keys_only_when_named(self):
        key = self.base / 'key'
        key.write_text('from-file\n')
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'present'}):
            self.assertIsNone(search.make_embedder('none'))
        self.assertEqual(search.make_embedder('openrouter:example/model', key_file=key).api_key, 'from-file')
        with self.assertRaisesRegex(RuntimeError, 'OPENROUTER_API_KEY'):
            search.make_embedder('openrouter:example/model')
        self.assertTrue(search.is_hosted('openrouter:x') and search.is_hosted('gemini'))
        self.assertFalse(search.is_hosted('bge-m3') or search.is_hosted('local:x'))
        with self.assertRaises(ValueError):
            search.make_embedder('mystery')

    def test_network_failure_surfaces_as_runtime_error(self):
        import urllib.error
        with patch('urllib.request.urlopen', side_effect=urllib.error.URLError('offline')):
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                search.OpenRouterEmbedder('example/model', api_key='k').embed_query('q')


@unittest.skipUnless(hasattr(search.socketserver, 'UnixStreamServer'), 'Unix socket daemon')
class DaemonTests(Isolated):
    def start(self, root: Path, sock: Path, embedder, collection: str | None) -> None:
        thread = threading.Thread(target=search.serve, args=(root, sock, embedder),
                                  kwargs={'collection': collection, 'vectors_root': self.base / collection_dir(collection)},
                                  daemon=True)
        thread.start()
        wait_for(sock)

    def test_server_answers_queries_and_sees_note_edits(self):
        root = self.base / 'memory'
        write_note(root, 'tools/first.md', 'first', 'alpha')
        write_note(root, 'tools/second.md', 'second', 'beta')
        sock = self.runtime / 'search.sock'
        embedder = FakeEmbedder()
        self.start(root, sock, embedder, None)
        payload = search.query_server(sock, 'semantic alpha', 1, 2.0)
        self.assertEqual(payload['results'][0]['path'], 'tools/first.md')
        self.assertEqual(payload['embedder'], 'fake')
        write_note(root, 'tools/second.md', 'second', 'alpha now')
        search.query_server(sock, 'semantic alpha', 2, 2.0)
        self.assertEqual(embedder.document_calls[-1], ['tools/second.md'])
        with self.assertRaises(ValueError):
            search.query_server(sock, 'x', 'not a number', 2.0)  # type: ignore[arg-type]
        self.assertEqual(sock.stat().st_mode & 0o777, 0o600)

    # regression: one daemon socket served the wrong collection to another collection's hook
    def test_a_client_never_takes_another_collections_answer(self):
        first, second = self.base / 'a', self.base / 'b'
        write_note(first, 'tools/alpha-private.md', 'private alpha figures', 'alpha')
        write_note(second, 'tools/beta-paint.md', 'wall paint', 'beta')
        sock = self.runtime / 'shared.sock'
        self.start(first, sock, FakeEmbedder(), 'collection-a')
        self.assertEqual(search.query_server(sock, 'semantic alpha', 1, 2.0, collection='collection-a')
                         ['results'][0]['path'], 'tools/alpha-private.md')
        with self.assertRaisesRegex(ValueError, 'collection'):
            search.query_server(sock, 'semantic alpha', 1, 2.0, collection='collection-b')

    def test_wrong_collection_never_receives_query_text(self):
        sock = self.runtime / 'other.sock'
        received = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(sock))
            server.listen()
            server.settimeout(3)

            def answer():
                client, _ = server.accept()
                with client:
                    client.settimeout(3)
                    received.append(client.recv(4096))
                    client.sendall(b'{"collection":"other"}\n')
                    received.append(client.recv(4096))

            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                task = pool.submit(answer)
                with self.assertRaisesRegex(ValueError, 'collection'):
                    search.query_server(sock, 'gallery previews', 2, 2.0, collection='gallery')
                task.result()
        self.assertEqual(json.loads(received[0]), {'identify': True})
        self.assertEqual(received[1], b'')

    def test_default_sockets_are_named_per_collection(self):
        self.assertNotEqual(search.default_socket_path('aaa'), search.default_socket_path('bbb'))
        self.assertEqual(search.default_socket_path('aaa').parent, self.runtime)

    def test_unavailable_unix_socket_uses_the_documented_fallback_error(self):
        with patch.dict(socket.__dict__):
            socket.__dict__.pop('AF_UNIX', None)
            with self.assertRaises(OSError):
                search.query_server(Path('unused.sock'), 'query', 1, 0.1)
        with self.assertRaises(OSError):
            search.query_server(self.runtime / 'missing.sock', 'query', 1, 0.1)

    def test_socket_path_does_not_require_a_unix_user_id(self):
        with patch.dict(os.__dict__), patch.dict(os.environ, {}, clear=True):
            os.__dict__.pop('getuid', None)
            self.assertTrue(search.default_socket_path().is_absolute())


def collection_dir(collection: str | None) -> str:
    return f'vectors-{collection or "default"}'


if __name__ == '__main__':
    unittest.main()
