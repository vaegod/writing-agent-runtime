"""Version-scoped retrieval of verbatim passages from earlier chapters."""

from collections import Counter
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
import json
import logging
from urllib.parse import urlsplit
from time import perf_counter

import numpy as np

from ..provider import ProviderError, SiliconFlowProvider
from .primitives import digest, encode
from .trace import trace_span


_LOG = logging.getLogger(__name__)
_CHUNK_FORMAT = 1
_CHUNK_MAX = 500
_OVERLAP = 64
_TOP_PER_ROUTE = 10
_RRF_K = 60
LOCAL_BGE_MODEL = "BAAI/bge-small-zh-v1.5"


@lru_cache(maxsize=1)
def _local_encoder():
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=LOCAL_BGE_MODEL, threads=2)


def local_bge_embeddings(texts):
    try:
        return list(_local_encoder().embed(texts))
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        raise ProviderError("Local BGE could not produce embeddings") from exc


@dataclass(frozen=True)
class Passage:
    chunk_id: str
    chapter: int
    paragraph: int
    paragraph_end: int
    start_offset: int
    end_offset: int
    content: str
    source_hash: str
    entities: tuple[str, ...]


def paragraph_offsets(text):
    """Use the same numbering and offsets as the verbatim excerpt tool."""
    offsets = []
    start = 0
    for line in text.splitlines(keepends=True):
        if line.strip():
            offsets.append((start + len(line) - len(line.lstrip()), start + len(line.rstrip())))
        start += len(line)
    return offsets


def chapter_passages(book_id, chapter, entity_names=()):
    text = chapter["text"]
    source_hash = digest(text)
    offsets = paragraph_offsets(text)
    units = []
    for number, (start, end) in enumerate(offsets, 1):
        left = start
        while True:
            right = min(left + _CHUNK_MAX, end)
            units.append((number, left, right))
            if right == end:
                break
            left = right - _OVERLAP
    first = 0
    passages = []
    while first < len(units):
        number, start, end = units[first]
        after = first + 1
        while after < len(units) and units[after][2] - start <= _CHUNK_MAX:
            end = units[after][2]
            after += 1
        last = units[after - 1][0]
        snippet = text[start:end]
        passages.append(Passage(
            digest([_CHUNK_FORMAT, book_id, chapter["number"], source_hash, start, end, entity_names]),
            chapter["number"], number, last, start, end, snippet, source_hash,
            tuple(name for name in entity_names if name in snippet),
        ))
        if after == len(units):
            break
        # Reuse a short tail, keeping its original paragraph ID even when the
        # boundary falls inside a long paragraph.
        overlap = max(start, end - _OVERLAP)
        if overlap > start and units[after][1] >= end and units[after][2] - overlap <= _CHUNK_MAX:
            owner = next(i for i in range(first, after) if units[i][2] > overlap)
            units[after:after] = [(units[owner][0], overlap, end)]
        first = after
    return tuple(passages)


def _tokens(text, entities=()):
    import jieba

    terms = [term for term in jieba.lcut(text.casefold(), HMM=False)
             if any(char.isalnum() for char in term)]
    terms.extend(f"实体:{name}" for name in entities if name in text)
    return terms


@lru_cache(maxsize=12)
def _lexical_index(passages):
    from rank_bm25 import BM25Okapi

    terms = tuple(_tokens(row.content, row.entities) or [""] for row in passages)
    names = tuple(sorted({name for row in passages for name in row.entities}))
    return BM25Okapi(terms), tuple(frozenset(row) for row in terms), names


def _lexical_hits(passages, query):
    index, document_terms, entity_names = _lexical_index(passages)
    terms = list(dict.fromkeys(_tokens(query, entity_names)))
    query_set = set(terms)
    scores = index.get_scores(terms)
    matches = [i for i, tokens in enumerate(document_terms) if query_set & tokens]
    matches.sort(key=lambda i: (float(scores[i]), len(query_set & document_terms[i])), reverse=True)
    return matches[:_TOP_PER_ROUTE]


def _rrf(*routes):
    scores = Counter()
    for hits in routes:
        for rank, index in enumerate(hits, 1):
            scores[index] += 1 / (_RRF_K + rank)
    return [i for i, _ in scores.most_common()]


def _entity_names(book, revision):
    names = set()
    for row in (book.get("plan") or {}).get("characters", []):
        if name := row.get("name"):
            names.add(name.strip())
    # Include established entities from earlier facts as well as the outline.
    for row in revision.get("facts", []):
        for field in ("subject", "object"):
            name = row.get(field)
            if isinstance(name, str) and 1 < len(name.strip()) <= 24:
                names.add(name.strip())
    return tuple(sorted(names - {""}))


def _normalised(vectors, count):
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] != count or matrix.shape[1] == 0:
        raise ValueError("unexpected embedding shape")
    norm = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norm).all() or np.any(norm == 0):
        raise ValueError("invalid embedding values")
    return matrix / norm


class ChapterRetriever:
    def __init__(self, store, *, embed=None, model_key="", batch_size=16):
        self.store = store
        self.embed = embed
        self.model_key = model_key
        self.batch_size = batch_size

    @classmethod
    def from_settings(cls, store, settings):
        if not settings.chapter_rag_enabled:
            return None
        if settings.embedding_enabled and settings.chapter_local_bge:
            return cls(store, embed=local_bge_embeddings, model_key=digest(["local", LOCAL_BGE_MODEL]),
                       batch_size=settings.embedding_batch_size)
        base_url = settings.chapter_embedding_base_url or settings.base_url
        api_key = (settings.chapter_embedding_api_key if settings.chapter_embedding_base_url
                   else settings.api_key)
        embedding_settings = replace(settings, base_url=base_url, api_key=api_key,
                                     request_timeout=min(settings.request_timeout, 15), max_retries=0)
        if not (settings.embedding_enabled and embedding_settings.has_api_key and not settings.remote_calls_disabled):
            return cls(store)
        if urlsplit(base_url).hostname == "api.openai.com" and settings.embedding_model.startswith("BAAI/"):
            return cls(store)
        provider = SiliconFlowProvider(embedding_settings)
        return cls(store, embed=lambda texts: provider.embed(texts).vectors, batch_size=settings.embedding_batch_size,
                   model_key=digest([base_url, settings.embedding_model, settings.embedding_dimensions]))

    def _passages(self, book, revision, before_chapter):
        rows = []
        chapters = [c for c in revision["chapters"] if c["number"] < before_chapter]
        # Future facts cannot influence retrieval filters or matching tokens.
        earlier = {**revision, "facts": [f for f in revision.get("facts", []) if 0 < f.get("chapter", 0) < before_chapter]}
        entities = _entity_names(book, earlier)
        cache_rows = []
        with self.store.read() as db:
            for chapter in chapters:
                source_hash = digest(chapter["text"])
                # Only entities present in this chapter affect its index.
                names = tuple(name for name in entities if name in chapter["text"])
                key = (book["id"], chapter["number"], digest([_CHUNK_FORMAT, source_hash, names]))
                cached = db.execute(
                    "SELECT data FROM story_chunks WHERE book_id=? AND chapter=? AND version_key=?", key
                ).fetchone()
                if cached:
                    pieces = tuple(Passage(**{**item, "entities": tuple(item["entities"])})
                                   for item in json.loads(cached[0]))
                else:
                    pieces = chapter_passages(book["id"], chapter, names)
                    cache_rows.append((*key, encode([asdict(piece) for piece in pieces])))
                rows.extend(pieces)
        if cache_rows:
            with self.store.tx() as db:
                db.executemany("INSERT OR IGNORE INTO story_chunks VALUES(?,?,?,?)", cache_rows)
        return tuple(rows)

    def _vectors(self, book_id, passages):
        with self.store.read() as db:
            cached = dict(db.execute(
                "SELECT chunk_id, vector FROM story_chunk_vectors WHERE book_id=? AND model_key=?",
                (book_id, self.model_key),
            ))
        missing = [row for row in passages if row.chunk_id not in cached]
        for start in range(0, len(missing), self.batch_size):
            batch = missing[start:start + self.batch_size]
            matrix = _normalised(self.embed([row.content for row in batch]), len(batch))
            inserts = [(book_id, row.chunk_id, self.model_key, vector.tobytes())
                       for row, vector in zip(batch, matrix)]
            with self.store.tx() as db:
                db.executemany("INSERT OR IGNORE INTO story_chunk_vectors VALUES(?,?,?,?)", inserts)
            cached.update((chunk_id, value) for _, chunk_id, _, value in inserts)
        return np.stack([np.frombuffer(cached[row.chunk_id], dtype=np.float32) for row in passages])

    def search(self, book, revision, queries, *, before_chapter, mode="hybrid", limit=5):
        """Query the pinned revision, including only chapters before the requested one."""
        if mode not in {"bm25", "vector", "hybrid"}:
            raise ValueError("unknown chapter retrieval mode")
        start = perf_counter()
        queries = tuple(dict.fromkeys(query.strip()[:512] for query in queries if query.strip()))[:3]
        passages = self._passages(book, revision, before_chapter) if queries else ()
        lexical, semantic = [], []
        used_mode = mode
        if passages and mode != "vector":
            lexical = [_lexical_hits(passages, query) for query in queries]
        if passages and mode != "bm25":
            if self.embed:
                try:
                    matrix = self._vectors(book["id"], passages)
                    vectors = _normalised(self.embed(list(queries)), len(queries))
                    for scores in vectors @ matrix.T:
                        semantic.append(list(np.argsort(-scores, kind="stable")[:_TOP_PER_ROUTE]))
                except (ProviderError, ValueError):
                    _LOG.info("Chapter embeddings unavailable; using lexical evidence where enabled")
            if not semantic:
                used_mode = "bm25_fallback" if mode == "hybrid" else "vector_unavailable"
        ranked = _rrf(*lexical, *semantic)
        selected = []
        for index in ranked:
            row = passages[index]
            if any(other.chapter == row.chapter and
                   max(0, min(row.end_offset, other.end_offset) - max(row.start_offset, other.start_offset))
                   >= 0.6 * min(row.end_offset - row.start_offset, other.end_offset - other.start_offset)
                   for other in selected):
                continue
            selected.append(row)
            if len(selected) == limit:
                break
        return dict(
            revision=revision.get("id"), mode=used_mode, queries=list(queries),
            elapsed_ms=round((perf_counter() - start) * 1000, 3),
            hits=[{**asdict(row), "source": f"[Ch.{row.chapter}-P.{row.paragraph}]"} for row in selected],
        )

    def search_for_job(self, job_id, book, revision, queries, *, before_chapter, limit=5):
        """Keep the prompt stable across model retries and checkpoint resumes."""
        if job_id is None:
            return self.search(book, revision, queries, before_chapter=before_chapter, limit=limit)
        key = (book["id"], job_id, digest([revision["id"], queries, before_chapter, limit]))
        query = "SELECT data FROM story_retrieval_results WHERE book_id=? AND job_id=? AND request_key=?"
        with self.store.read() as db:
            cached = db.execute(query, key).fetchone()
        if cached:
            return json.loads(cached[0])
        result = self.search(book, revision, queries, before_chapter=before_chapter, limit=limit)
        with self.store.tx() as db:
            db.execute("INSERT OR IGNORE INTO story_retrieval_results VALUES(?,?,?,?)", (*key, encode(result)))
            return json.loads(db.execute(query, key).fetchone()[0])

    def drafting_context(self, job, book, revision, chapter, scene, instruction):
        if not revision.get("chapters"):
            return []
        inputs = [scene.get(key) for key in ("goal", "event", "before", "after", "beats", "new_information", "location", "information_source", "source_evidence")]
        goal = _query_text(inputs)
        anchors = _query_text([scene.get("entities"), scene.get("characters"), instruction])
        names = " ".join(name for name in _entity_names(book, {"facts": []}) if name in goal or name in anchors)
        queries = [goal[:512], " ".join(part for part in (names, anchors) if part)[:512]]
        queries = [query for query in queries if query]
        if not queries:
            return []
        with trace_span(self.store, job["id"], "write", "writer", "chapter_retrieval", queries=queries) as span:
            result = self.search_for_job(job["id"], book, revision, queries, before_chapter=chapter)
            span.update(mode=result["mode"], retrieval_ms=result["elapsed_ms"],
                        chunk_ids=[row["chunk_id"] for row in result["hits"]])
        return result["hits"]


def _query_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return " ".join(filter(None, map(_query_text, value.values())))
    if isinstance(value, (list, tuple)):
        return " ".join(filter(None, map(_query_text, value)))
    return ""
