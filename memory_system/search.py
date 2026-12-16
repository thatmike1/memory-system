"""search a collection with keyword or hybrid retrieval, and the optional resident daemon.

keyword search is SQLite FTS5 over the full note bodies and needs nothing beyond the standard
library. hybrid search fuses it with one embedding model: a local Sentence Transformers model, or
a hosted one, which sends note text and queries to that provider and is used only when named in
the config or on the command line, never because a key happens to exist.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import os
import re
import socket
import socketserver
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol, Sequence

from . import notes as note_format
from .store import replace

TOKEN = re.compile(r'[^\W_]+', flags=re.UNICODE)
STOPWORDS = frozenset('''
a about an and are as at be been but by can co did do does for from had has have he her here him his how i if
in into is it its jak je jsem just kinda know like me mean mi my na no not of on or our out pro se she so some
stuff ta ten than that the their them then there they thing this to tohle up v ve was we were what when where
which who why with would you your z že
'''.split())
# keyword OR-matching hits most of a large collection, so its tail ranks are noise; a small k lets a
# first place on either side outweigh two middling places.
RRF_K = 10
# with a strong embedding model its rank alone is the better signal; at 5 keyword can still reorder
# close neighbours, which helps exact strings.
SEMANTIC_WEIGHT = 5.0
HOSTED_PREFIXES = ('openrouter:', 'gemini')


@dataclass(frozen=True)
class Note:
    path: Path
    relative_path: str
    slug: str
    description: str
    body: str
    mtime_ns: int
    content_hash: str

    @property
    def embedding_text(self) -> str:
        return f'{self.slug}\n{self.description}\n{self.body}'


@dataclass(frozen=True)
class SearchHit:
    note: Note
    score: float
    keyword_score: float | None
    semantic_score: float | None
    keyword_rank: int | None
    semantic_rank: int | None
    keyword_coverage: float = 0.0


class Embedder(Protocol):
    cache_key: str
    model_name: str

    def embed_documents(self, notes: Sequence[Note]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


def read_note(root: Path, path: Path) -> Note:
    raw = path.read_bytes()
    relative = path.relative_to(root).as_posix()
    doc = note_format.parse(relative, raw.decode('utf-8'))
    if doc.header is None:
        raise RuntimeError(f'missing frontmatter: {path}')
    if not doc.name or not doc.description:
        raise RuntimeError(f'missing name or description: {path}')
    return Note(path=path, relative_path=relative, slug=doc.name, description=doc.description, body=doc.body,
                mtime_ns=path.stat().st_mtime_ns, content_hash=hashlib.sha256(raw).hexdigest())


def note_folders(root: Path) -> list[str]:
    """every visible folder directly under root, when no layout is given."""
    try:
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith('.'))
    except FileNotFoundError:
        return []


def load_notes(root: Path, *, strict: bool = True, folders: Iterable[str] | None = None) -> list[Note]:
    """read the notes of the given folders. strict raises on the first unreadable note; otherwise
    it is skipped with a warning, so one broken file never disables recall."""
    root = Path(root)
    notes: list[Note] = []
    for folder in (note_folders(root) if folders is None else folders):
        for path in sorted((root / folder).glob('*.md')):
            try:
                notes.append(read_note(root, path))
            except (RuntimeError, UnicodeDecodeError) as error:
                if strict:
                    raise
                print(f'memory-search: skipping {path.relative_to(root)} ({error})', file=sys.stderr)
    return notes


def query_terms(query: str) -> list[str]:
    return list(dict.fromkeys(t.casefold() for t in TOKEN.findall(query) if t.casefold() not in STOPWORDS))


def _stem(token: str) -> str:
    """a deliberately tiny stemmer for coverage only: images matches image, resized matches resize."""
    for suffix in ('ing', 'ed', 'es', 's'):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def coverage(note: Note, terms: Sequence[str]) -> float:
    """the share of the query's words that appear in the note, after light stemming."""
    if not terms:
        return 0.0
    words = {_stem(t.casefold()) for t in TOKEN.findall(f'{note.slug.replace("-", " ")} {note.description} {note.body}')}
    return sum(1 for t in terms if _stem(t) in words) / len(terms)


def keyword_scores(notes: Sequence[Note], query: str) -> dict[str, float]:
    terms = query_terms(query)
    if not terms:
        return {}
    expression = ' OR '.join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)
    connection = sqlite3.connect(':memory:')
    try:
        connection.execute(
            "CREATE VIRTUAL TABLE notes USING fts5(path UNINDEXED, slug, description, body, tokenize='unicode61')"
        )
        connection.executemany(
            'INSERT INTO notes(path, slug, description, body) VALUES (?, ?, ?, ?)',
            [(note.relative_path, note.slug, note.description, note.body) for note in notes],
        )
        rows = connection.execute(
            'SELECT path, -bm25(notes, 0.0, 4.0, 2.0, 1.0) AS score '
            'FROM notes WHERE notes MATCH ? ORDER BY score DESC, path',
            (expression,),
        ).fetchall()
    finally:
        connection.close()
    return {str(path): float(score) for path, score in rows}


def fused_score(keyword_rank: int | None, semantic_rank: int) -> float:
    """weighted reciprocal-rank fusion; a note with no keyword match scores on semantics alone."""
    score = SEMANTIC_WEIGHT / (RRF_K + semantic_rank)
    if keyword_rank is not None:
        score += 1.0 / (RRF_K + keyword_rank)
    return score


def normalize(vector: Sequence[float]) -> list[float]:
    magnitude = math.sqrt(sum(float(value) ** 2 for value in vector))
    if magnitude == 0:
        raise RuntimeError('embedder returned a zero vector')
    return [float(value) / magnitude for value in vector]


def dot(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise RuntimeError(f'embedding dimensions differ: query={len(left)} document={len(right)}')
    return sum(a * b for a, b in zip(left, right, strict=True))


class VectorStore:
    """per-collection cache of document vectors, one JSON file per note under <root>/<model>/.
    an entry records the note's content hash, so a stale entry is re-embedded rather than trusted."""

    def __init__(self, root: Path, embedder: Embedder) -> None:
        self.root = Path(root) / embedder.cache_key
        self.embedder = embedder

    def load(self, notes: Sequence[Note]) -> dict[str, list[float]]:
        vectors: dict[str, list[float]] = {}
        missing: list[Note] = []
        for note in notes:
            cached = self._read(note)
            if cached is None:
                missing.append(note)
            else:
                vectors[note.relative_path] = cached
        if missing:
            embedded = self.embedder.embed_documents(missing)
            if len(embedded) != len(missing):
                raise RuntimeError('embedder returned the wrong number of document vectors')
            for note, vector in zip(missing, embedded, strict=True):
                normalized = normalize(vector)
                self._write(note, normalized)
                vectors[note.relative_path] = normalized
        return vectors

    def _path(self, note: Note) -> Path:
        return self.root / Path(note.relative_path).with_suffix('.json')

    def _read(self, note: Note) -> list[float] | None:
        try:
            cached = json.loads(self._path(note).read_text(encoding='utf-8'))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if not isinstance(cached, dict) or cached.get('model') != self.embedder.model_name:
            return None
        if cached.get('source_sha256') != note.content_hash:
            return None
        vector = cached.get('vector')
        if not isinstance(vector, list) or not vector or not all(isinstance(v, (int, float)) for v in vector):
            return None
        return [float(value) for value in vector]

    def _write(self, note: Note, vector: Sequence[float]) -> None:
        path = self._path(note)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {'model': self.embedder.model_name, 'source_mtime_ns': note.mtime_ns,
                   'source_sha256': note.content_hash, 'dimensions': len(vector), 'vector': list(vector)}
        # a distinct temporary file per writer, so a daemon and a CLI refreshing together never collide.
        fd, filename = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
        temporary = Path(filename)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(json.dumps(payload, separators=(',', ':')) + '\n')
            replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class CachedVectorStore:
    """keep document vectors in memory for a long-running server; reread only changed notes."""

    def __init__(self, store: VectorStore) -> None:
        self.store = store
        self.embedder = store.embedder
        self._vectors: dict[str, tuple[str, list[float]]] = {}

    def load(self, notes: Sequence[Note]) -> dict[str, list[float]]:
        stale = [note for note in notes if self._vectors.get(note.relative_path, ('',))[0] != note.content_hash]
        if stale:
            hashes = {note.relative_path: note.content_hash for note in stale}
            for path, vector in self.store.load(stale).items():
                self._vectors[path] = (hashes[path], vector)
        return {note.relative_path: self._vectors[note.relative_path][1] for note in notes}


def search_notes(notes: Sequence[Note], query: str, limit: int, embedder: Embedder | None = None,
                 vectors_root: Path | None = None, store: CachedVectorStore | VectorStore | None = None
                 ) -> list[SearchHit]:
    keyword = keyword_scores(notes, query)
    keyword_order = sorted(keyword, key=lambda path: (-keyword[path], path))
    keyword_rank = {path: index + 1 for index, path in enumerate(keyword_order)}
    terms = query_terms(query)
    by_path = {note.relative_path: note for note in notes}

    if embedder is None:
        return [SearchHit(note=by_path[path], score=keyword[path], keyword_score=keyword[path], semantic_score=None,
                          keyword_rank=index + 1, semantic_rank=None,
                          keyword_coverage=coverage(by_path[path], terms))
                for index, path in enumerate(keyword_order[:limit])]

    if store is None:
        if vectors_root is None:
            raise ValueError('vectors_root is required for embedding search')
        store = VectorStore(vectors_root, embedder)
    document_vectors = store.load(notes)
    query_vector = normalize(embedder.embed_query(query))
    semantic = {note.relative_path: dot(query_vector, document_vectors[note.relative_path]) for note in notes}
    semantic_order = sorted(semantic, key=lambda path: (-semantic[path], path))
    semantic_rank = {path: index + 1 for index, path in enumerate(semantic_order)}
    hits = [SearchHit(note=by_path[path], score=fused_score(keyword_rank.get(path), semantic_rank[path]),
                      keyword_score=keyword.get(path), semantic_score=semantic[path],
                      keyword_rank=keyword_rank.get(path), semantic_rank=semantic_rank[path],
                      keyword_coverage=coverage(by_path[path], terms))
            for path in semantic_order]
    hits.sort(key=lambda hit: (-hit.score, hit.note.relative_path))
    return hits[:limit]


# --- embedders ------------------------------------------------------------------------------------

class SentenceTransformerEmbedder:
    """a local model through sentence-transformers; nothing leaves the machine after the download."""

    def __init__(self, model_name: str = 'BAAI/bge-m3', cache_key: str | None = None) -> None:
        self.model_name = model_name
        self.cache_key = cache_key or 'local-' + model_name.replace('/', '-').replace(':', '-')
        self._model: Any | None = None

    def _load_model(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as error:
            raise RuntimeError('local embeddings need the sentence-transformers package; see CLI.md') from error
        self._model = SentenceTransformer(self.model_name, device='cpu')
        return self._model

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        encoded = self._load_model().encode(list(texts), batch_size=4, show_progress_bar=len(texts) > 1,
                                            normalize_embeddings=True)
        return [vector.tolist() for vector in encoded]

    def embed_documents(self, notes: Sequence[Note]) -> list[list[float]]:
        return self._encode([note.embedding_text for note in notes])

    def embed_query(self, query: str) -> list[float]:
        return self._encode([query])[0]


def BgeM3Embedder() -> SentenceTransformerEmbedder:  # noqa: N802 - kept for older callers
    return SentenceTransformerEmbedder('BAAI/bge-m3', cache_key='bge-m3')


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], label: str) -> Any:
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json', **headers}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors='replace')
        raise RuntimeError(f'{label} embedding request failed: {error.code} {detail}') from error
    except urllib.error.URLError as error:
        raise RuntimeError(f'{label} embedding request failed: {error.reason}') from error


def _read_key(env: str, key_file: Path | None) -> str | None:
    if os.environ.get(env):
        return os.environ[env]
    if key_file is not None and key_file.is_file():
        return key_file.read_text(encoding='utf-8').strip() or None
    return None


class GeminiEmbedder:
    """Google's Gemini API directly. Sends note text and queries to Google."""

    cache_key = 'gemini-embedding-2'
    model_name = 'gemini-embedding-2'
    endpoint = 'https://generativelanguage.googleapis.com/v1beta/models'

    def __init__(self, api_key: str | None = None, key_file: Path | None = None) -> None:
        self.api_key = api_key or _read_key('GEMINI_API_KEY', key_file)
        if not self.api_key:
            raise RuntimeError('Gemini embeddings need GEMINI_API_KEY or [search] key_file')

    def _post(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        decoded = _post_json(f'{self.endpoint}/{self.model_name}:{operation}', payload,
                             {'x-goog-api-key': self.api_key or ''}, 'Gemini')
        if not isinstance(decoded, dict):
            raise RuntimeError('Gemini embedding response was not an object')
        return decoded

    @staticmethod
    def _document_text(note: Note) -> str:
        return f'title: {note.slug} | text: {note.description}\n{note.body}'

    def embed_documents(self, notes: Sequence[Note]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(notes), 50):
            batch = notes[start:start + 50]
            response = self._post('batchEmbedContents', {'requests': [
                {'model': f'models/{self.model_name}', 'content': {'parts': [{'text': self._document_text(n)}]}}
                for n in batch]})
            embeddings = response.get('embeddings')
            if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                raise RuntimeError('Gemini returned the wrong number of embeddings')
            vectors.extend(_response_vectors(embeddings))
        return vectors

    def embed_query(self, query: str) -> list[float]:
        response = self._post('embedContent', {'content': {'parts': [{'text': f'task: search result | query: {query}'}]}})
        embeddings = response.get('embeddings')
        if not isinstance(embeddings, list) or len(embeddings) != 1:
            raise RuntimeError('Gemini returned the wrong number of query embeddings')
        return _response_vectors(embeddings)[0]


def _response_vectors(embeddings: Sequence[Any]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for embedding in embeddings:
        if not isinstance(embedding, dict) or not isinstance(embedding.get('values'), list):
            raise RuntimeError('Gemini returned an invalid embedding')
        vectors.append(normalize(embedding['values']))
    return vectors


# query and document prefixes each model was trained with; a model missing here gets none.
OPENROUTER_PREFIXES: dict[str, tuple[str, str]] = {
    'qwen/qwen3-embedding-8b': (
        'Instruct: Given a question about a personal notes collection, retrieve the note that answers it\nQuery: ', ''),
    'qwen/qwen3-embedding-4b': (
        'Instruct: Given a question about a personal notes collection, retrieve the note that answers it\nQuery: ', ''),
    'intfloat/multilingual-e5-large': ('query: ', 'passage: '),
    'google/gemini-embedding-2': ('task: search result | query: ', 'title: none | text: '),
}
# google's api folds a multi-input request into one vector for this model, so send notes singly.
OPENROUTER_BATCH_SIZE = {'google/gemini-embedding-2': 1}


class OpenRouterEmbedder:
    """any embedding model on OpenRouter. Sends note text and queries to OpenRouter and the model host.
    zero data retention routing is requested unless the config turns it off."""

    endpoint = 'https://openrouter.ai/api/v1/embeddings'
    # hosted models reject over-long input where local ones truncate; 24k characters stays under 8k tokens.
    max_document_chars = 24000

    def __init__(self, model: str, api_key: str | None = None, key_file: Path | None = None,
                 zdr: bool = True) -> None:
        self.model_name = model
        self.cache_key = 'openrouter-' + model.replace('/', '-').replace(':', '-')
        self.query_prefix, self.document_prefix = OPENROUTER_PREFIXES.get(model, ('', ''))
        self.zdr = zdr
        self.api_key = api_key or _read_key('OPENROUTER_API_KEY', key_file)
        if not self.api_key:
            raise RuntimeError('OpenRouter embeddings need OPENROUTER_API_KEY or [search] key_file')

    def _embed(self, texts: Sequence[str]) -> list[list[float]]:
        payload: dict[str, Any] = {'model': self.model_name, 'input': list(texts)}
        if self.zdr:
            payload['provider'] = {'zdr': True}
        decoded = _post_json(self.endpoint, payload, {'Authorization': f'Bearer {self.api_key}'}, 'OpenRouter')
        data = decoded.get('data') if isinstance(decoded, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise RuntimeError(f'OpenRouter returned an unexpected embedding response: {str(decoded)[:300]}')
        ordered = sorted(data, key=lambda item: item.get('index', 0))
        return [normalize(item['embedding']) for item in ordered]

    def embed_documents(self, notes: Sequence[Note]) -> list[list[float]]:
        vectors: list[list[float]] = []
        texts = [(self.document_prefix + note.embedding_text)[: self.max_document_chars] for note in notes]
        size = OPENROUTER_BATCH_SIZE.get(self.model_name, 32)
        batches = [texts[start:start + size] for start in range(0, len(texts), size)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for embedded in pool.map(self._embed, batches):
                vectors.extend(embedded)
        return vectors

    def embed_query(self, query: str) -> list[float]:
        return self._embed([self.query_prefix + query])[0]


def is_hosted(name: str) -> bool:
    return name.startswith(HOSTED_PREFIXES)


def make_embedder(name: str, *, key_file: Path | None = None, zdr: bool = True) -> Embedder | None:
    """none, bge-m3 or local:<model> (sentence-transformers), gemini, or openrouter:<model>."""
    if name == 'none':
        return None
    if name == 'bge-m3':
        return BgeM3Embedder()
    if name.startswith('local:'):
        return SentenceTransformerEmbedder(name.removeprefix('local:'))
    if name == 'gemini':
        return GeminiEmbedder(key_file=key_file)
    if name.startswith('openrouter:'):
        return OpenRouterEmbedder(name.removeprefix('openrouter:'), key_file=key_file, zdr=zdr)
    raise ValueError(f'unknown embedder: {name}')


# --- output and the daemon ------------------------------------------------------------------------

def render_payload(query: str, embedder_name: str, hits: Sequence[SearchHit]) -> dict[str, Any]:
    return {
        'query': query,
        'embedder': embedder_name,
        'results': [
            {'rank': index + 1, 'path': hit.note.relative_path, 'name': hit.note.slug,
             'description': hit.note.description, 'score': hit.score, 'keyword_score': hit.keyword_score,
             'semantic_score': hit.semantic_score, 'keyword_rank': hit.keyword_rank,
             'semantic_rank': hit.semantic_rank, 'keyword_coverage': hit.keyword_coverage}
            for index, hit in enumerate(hits)
        ],
    }


def render_json(query: str, embedder_name: str, hits: Sequence[SearchHit]) -> str:
    return json.dumps(render_payload(query, embedder_name, hits), ensure_ascii=False, indent=2)


def default_socket_path(collection: str | None = None) -> Path:
    identity = str(os.getuid()) if hasattr(os, 'getuid') else 'user'
    runtime = os.environ.get('XDG_RUNTIME_DIR') or str(Path(tempfile.gettempdir()) / f'memory-search-{identity}')
    name = f'memory-search-{collection}.sock' if collection else 'memory-search.sock'
    return Path(runtime) / name


def search_payload(root: Path, query: str, limit: int, embedder: Embedder | None,
                   store: CachedVectorStore | VectorStore | None = None, *, folders: Iterable[str] | None = None,
                   vectors_root: Path | None = None) -> dict[str, Any]:
    root = Path(root)
    notes = load_notes(root, strict=False, folders=folders)
    hits = search_notes(notes, query, limit, embedder=embedder,
                        vectors_root=vectors_root if vectors_root is not None else root / 'vectors', store=store)
    return render_payload(query, 'none' if embedder is None else embedder.cache_key, hits)


def serve(root: Path, socket_path: Path, embedder: Embedder, *, folders: Iterable[str] | None = None,
          vectors_root: Path | None = None, collection: str | None = None) -> None:
    """answer one JSON-line query per connection with document vectors kept in memory.

    every answer carries the collection id, and a request naming another collection is refused, so a
    hook can never take one collection's notes for another's."""
    if not hasattr(socketserver, 'UnixStreamServer'):
        raise OSError('the memory search daemon needs Unix sockets; use direct search on Windows')
    root = Path(root)
    folders = list(folders) if folders is not None else None
    vectors_root = vectors_root if vectors_root is not None else root / 'vectors'
    store = CachedVectorStore(VectorStore(vectors_root, embedder))
    search_payload(root, 'warm up', 1, embedder, store, folders=folders, vectors_root=vectors_root)
    socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if socket_path.is_symlink() or (socket_path.exists() and not socket_path.is_socket()):
        raise ValueError(f'not a socket: {socket_path}')
    socket_path.unlink(missing_ok=True)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            try:
                request = json.loads(self.rfile.readline(1_000_000))
                if request.get('identify') is True:
                    self.wfile.write((json.dumps({'collection': collection}) + '\n').encode())
                    self.connection.settimeout(2.0)
                    line = self.rfile.readline(1_000_000)
                    if not line:
                        return
                    request = json.loads(line)
                asked = request.get('collection')
                if collection is not None and asked is not None and asked != collection:
                    raise ValueError(f'this server answers collection {collection}, not {asked}')
                query = str(request['query'])
                limit = max(1, min(int(request.get('limit', 5)), 50))
                response = search_payload(root, query, limit, embedder, store, folders=folders,
                                          vectors_root=vectors_root)
            except Exception as error:  # a bad request must not stop the server.
                response = {'error': f'{type(error).__name__}: {error}'}
            if collection is not None:
                response['collection'] = collection
            self.wfile.write((json.dumps(response, ensure_ascii=False) + '\n').encode())

    previous = os.umask(0o177)  # the socket is created private, not chmod-ed after a window
    try:
        server = socketserver.UnixStreamServer(str(socket_path), Handler)
    finally:
        os.umask(previous)
    with server:
        socket_path.chmod(0o600)
        print(f'memory-search serving {root} on {socket_path}', file=sys.stderr, flush=True)
        server.serve_forever()


def query_server(socket_path: Path, query: str, limit: int, timeout: float, *,
                 collection: str | None = None) -> dict[str, Any]:
    """ask a running server; raises OSError or ValueError when it is down, slow, broken, owned by
    another user or serving another collection."""
    if not hasattr(socket, 'AF_UNIX'):
        raise OSError('Unix sockets are unavailable; use direct memory search')
    if hasattr(os, 'getuid'):
        owner = os.stat(socket_path).st_uid
        if owner != os.getuid():
            raise OSError(f'{socket_path} belongs to another user')
    request: dict[str, Any] = {'query': query, 'limit': limit}
    if collection is not None:
        request['collection'] = collection
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(socket_path))
        with client.makefile('rb') as stream:
            # check the collection on this connection before sending any prompt text.
            if collection is not None:
                client.sendall(b'{"identify":true}\n')
                identity = json.loads(stream.readline(4096))
                if identity.get('collection') != collection:
                    raise ValueError(f'the server at {socket_path} answers another collection')
            client.sendall((json.dumps(request) + '\n').encode())
            payload = json.loads(stream.readline())
    if 'error' in payload:
        raise ValueError(payload['error'])
    if collection is not None and payload.get('collection') != collection:
        raise ValueError(f'the server at {socket_path} answers another collection')
    return payload
