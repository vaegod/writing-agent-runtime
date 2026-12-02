from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable


_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+")
_SKIP_PARTS = {".agent", ".git", "archive", "__pycache__"}
_MAX_FILE_CHARS = 260_000
_CHUNK_SIZE = 1_600
_CHUNK_OVERLAP = 180


@dataclass(frozen=True)
class MemoryHit:
    """A small, explainable retrieval result from the local story workspace."""

    path: str
    title: str
    snippet: str
    score: float
    matched_terms: tuple[str, ...]
    retrieval: str = "lexical"
    source_type: str = "reference_material"
    authority: str = "reference_only"

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "title": self.title,
            "snippet": self.snippet,
            "score": round(self.score, 4),
            "matched_terms": list(self.matched_terms),
            "retrieval": self.retrieval,
            "source_type": self.source_type,
            "authority": self.authority,
        }


@dataclass(frozen=True)
class _Chunk:
    path: Path
    title: str
    content: str
    terms: Counter[str]


class WorkspaceMemory:
    """Lightweight local lexical memory for existing story materials.

    This intentionally does not call the network or require an embedding package. It
    indexes Markdown under ``短篇/`` plus workspace Markdown, ledgers, and ``拆文库/`` on
    demand, uses Chinese character n-grams plus ordinary words, and returns source
    paths/snippets so every retrieved memory is inspectable by the writer.
    """

    def __init__(self, story_root: Path) -> None:
        self.story_root = story_root.resolve()
        self.workspace_root = self.story_root.parent.resolve()
        self._cache: dict[str, tuple[tuple[int, int], tuple[_Chunk, ...]]] = {}
        self._cache_lock = threading.RLock()

    def search(
        self,
        query: str,
        *,
        exclude_project: str | Path | None = None,
        limit: int = 6,
    ) -> list[MemoryHit]:
        query = query.strip()
        if not query:
            return []
        query_terms = Counter(_tokenize(query))
        if not query_terms:
            return []
        limit = max(1, min(int(limit), 12))
        excluded = Path(exclude_project).resolve() if exclude_project else None
        chunks = self.chunks(exclude_project=excluded)
        if not chunks:
            return []

        document_count = len(chunks)
        document_frequency: Counter[str] = Counter()
        for chunk in chunks:
            document_frequency.update(chunk.terms.keys())

        ranked: list[tuple[float, _Chunk, tuple[str, ...]]] = []
        for chunk in chunks:
            matched = tuple(term for term in query_terms if term in chunk.terms)
            if not matched:
                continue
            score = 0.0
            for term in matched:
                # A compact BM25-like weight keeps common Chinese unigrams from
                # drowning out distinctive bigrams and words.
                idf = math.log((document_count + 1) / (document_frequency[term] + 0.5) + 1)
                frequency = chunk.terms[term]
                score += idf * min(2.0, 0.7 + math.log1p(frequency))
            score /= math.sqrt(max(1, len(chunk.terms) / 80))
            ranked.append((score, chunk, matched))

        ranked.sort(key=lambda item: (item[0], str(item[1].path)), reverse=True)
        hits: list[MemoryHit] = []
        seen_paths: set[Path] = set()
        for score, chunk, matched in ranked:
            if chunk.path in seen_paths:
                continue
            seen_paths.add(chunk.path)
            hits.append(
                MemoryHit(
                    path=self._display_path(chunk.path),
                    title=chunk.title,
                    snippet=_snippet(chunk.content, query, matched),
                    score=score,
                    matched_terms=matched[:8],
                    retrieval="lexical",
                )
            )
            if len(hits) >= limit:
                break
        return hits

    def chunks(self, *, exclude_project: str | Path | None = None) -> list[_Chunk]:
        excluded = Path(exclude_project).resolve() if exclude_project else None
        with self._cache_lock:
            return self._load_chunks(excluded)

    def _load_chunks(self, excluded: Path | None) -> list[_Chunk]:
        if not self.workspace_root.is_dir():
            return []
        active: set[str] = set()
        chunks: list[_Chunk] = []
        for path in self._candidate_paths():
            resolved = path.resolve()
            if not _within(self.workspace_root, resolved) or _is_skipped(resolved, self.workspace_root):
                continue
            if excluded and _within(excluded, resolved):
                continue
            try:
                stat = resolved.stat()
            except OSError:
                continue
            cache_key = str(resolved)
            signature = (stat.st_mtime_ns, stat.st_size)
            active.add(cache_key)
            cached = self._cache.get(cache_key)
            if cached and cached[0] == signature:
                chunks.extend(cached[1])
                continue
            try:
                text = resolved.read_text(encoding="utf-8-sig", errors="replace")[:_MAX_FILE_CHARS]
            except OSError:
                continue
            file_chunks = tuple(_make_chunks(resolved, text))
            self._cache[cache_key] = (signature, file_chunks)
            chunks.extend(file_chunks)
        for key in set(self._cache) - active:
            self._cache.pop(key, None)
        return chunks

    def _candidate_paths(self) -> Iterable[Path]:
        if self.story_root.is_dir():
            for project in self.story_root.iterdir():
                if project.is_file() and project.suffix == ".md":
                    yield project
                    continue
                if not project.is_dir():
                    continue
                state_path = project / ".agent" / "state.json"
                if state_path.is_file():
                    try:
                        payload = json.loads(state_path.read_text(encoding="utf-8"))
                        artifacts = payload.get("artifacts", {}) if isinstance(payload, dict) else {}
                        if not isinstance(artifacts, dict):
                            continue
                    except (OSError, ValueError):
                        continue  # Corrupt state must not promote superseded copies.
                    for key in ("setting", "outline", "body", "title_lead"):
                        value = artifacts.get(key)
                        if isinstance(value, str):
                            path = (project / value).resolve()
                            if _within(project.resolve(), path) and path.suffix == ".md":
                                yield path
                else:
                    yield from project.rglob("*.md")
        for path in self.workspace_root.glob("*.md"):
            if path.name not in {"AGENTS.md", "WORKFLOW.md"}:
                yield path
        analysis_root = self.workspace_root / "拆文库"
        if analysis_root.is_dir():
            yield from analysis_root.rglob("*.md")

    def _display_path(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.workspace_root))
        except ValueError:
            return str(path)


class SemanticMemoryError(RuntimeError):
    pass


class FaissMemoryIndex:
    """Persistent FAISS index with content-hash based incremental updates."""

    def __init__(
        self,
        index_dir: Path,
        memory: WorkspaceMemory,
        *,
        model: str,
        batch_size: int = 16,
        dimensions: int | None = None,
    ) -> None:
        self.index_dir = index_dir.resolve()
        self.memory = memory
        self.model = model
        self.batch_size = max(batch_size, 1)
        self.dimensions = dimensions
        self.index_path = self.index_dir / "memory.faiss"
        self.metadata_path = self.index_dir / "metadata.json"
        self._lock = threading.RLock()

    def status(self) -> dict[str, Any]:
        metadata = self._read_metadata()
        return {
            "available": _faiss_available(),
            "configured": bool(self.model),
            "model": self.model,
            "index_path": str(self.index_path),
            "indexed_chunks": len(metadata.get("entries", {})),
            "dimension": metadata.get("dimension"),
            "last_built_at": metadata.get("last_built_at"),
        }

    def rebuild(self, embedder: Callable[[list[str]], Any], *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            faiss, numpy = _load_faiss()
            chunks = self.memory.chunks()
            current = {_chunk_key(chunk, self.memory.workspace_root): chunk for chunk in chunks}
            metadata = self._read_metadata()
            old_entries = metadata.get("entries") if isinstance(metadata.get("entries"), dict) else {}
            valid_index = self._load_existing_index(faiss, metadata, force=force)
            if valid_index is None:
                old_entries = {}

            current_ids = {str(_vector_id(key)) for key in current}
            old_ids = set(old_entries)
            removed_ids = old_ids - current_ids
            if valid_index is not None and removed_ids:
                valid_index.remove_ids(numpy.asarray([int(value) for value in removed_ids], dtype="int64"))

            new_keys = [key for key in current if str(_vector_id(key)) not in old_entries]
            vectors: list[list[float]] = []
            if new_keys:
                vectors = self._embed_chunks(embedder, [current[key].content for key in new_keys], numpy)
            if valid_index is None and vectors:
                dimension = len(vectors[0])
                if self.dimensions and dimension != self.dimensions:
                    raise SemanticMemoryError(
                        f"Embedding dimension mismatch: expected {self.dimensions}, got {dimension}"
                    )
                valid_index = faiss.IndexIDMap2(faiss.IndexFlatIP(dimension))
            elif valid_index is not None:
                dimension = int(valid_index.d)
                if vectors and len(vectors[0]) != dimension:
                    raise SemanticMemoryError(
                        f"Embedding dimension mismatch: index={dimension}, vectors={len(vectors[0])}"
                    )
            else:
                dimension = metadata.get("dimension")

            if new_keys:
                if valid_index is None:
                    raise SemanticMemoryError("Cannot create a FAISS index without embedding vectors")
                matrix = numpy.asarray(vectors, dtype="float32")
                faiss.normalize_L2(matrix)
                ids = numpy.asarray([_vector_id(key) for key in new_keys], dtype="int64")
                valid_index.add_with_ids(matrix, ids)

            entries = {
                str(_vector_id(key)): _entry_for_chunk(chunk, self.memory.workspace_root)
                for key, chunk in current.items()
            }
            result = {
                "available": True,
                "configured": bool(self.model),
                "model": self.model,
                "index_path": str(self.index_path),
                "indexed_chunks": len(entries),
                "dimension": dimension,
                "added": len(new_keys),
                "removed": len(removed_ids),
                "last_built_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            self.index_dir.mkdir(parents=True, exist_ok=True)
            if valid_index is not None:
                temporary = self.index_path.with_suffix(".faiss.tmp")
                faiss.write_index(valid_index, str(temporary))
                os.replace(temporary, self.index_path)
            elif self.index_path.exists():
                self.index_path.unlink()
            self._write_metadata({**result, "entries": entries})
            return result

    def search(self, query, embedder, *, exclude_project=None, limit=6, auto_build=False):
        # An embedding batch may take minutes. Retrieval must not queue behind it.
        if not self._lock.acquire(blocking=False):
            return [], {"needs_build": True, "indexing": True}
        try:
            return self._search_locked(query, embedder, exclude_project=exclude_project,
                                       limit=limit, auto_build=auto_build)
        finally:
            self._lock.release()

    def _search_locked(
        self,
        query: str,
        embedder: Callable[[list[str]], Any],
        *,
        exclude_project: str | Path | None = None,
        limit: int = 6,
        auto_build: bool = False,
    ) -> tuple[list[MemoryHit], dict[str, Any]]:
        with self._lock:
            if auto_build:
                build = self.rebuild(embedder)
            elif self.index_path.is_file():
                # Do not synchronously rescan and re-embed the whole workspace on
                # every chat turn. The background indexer and explicit refresh
                # endpoint handle updates; reads should stay responsive.
                build = self.status()
                build.update({"added": 0, "removed": 0, "needs_build": False})
            else:
                build = self.status()
                build.update({"added": 0, "removed": 0, "needs_build": True})
            if not self.index_path.is_file() or not build.get("indexed_chunks"):
                return [], build
            faiss, numpy = _load_faiss()
            index = faiss.read_index(str(self.index_path))
            embedded = embedder([query])
            vectors = _embedding_vectors(embedded)
            if len(vectors) != 1:
                raise SemanticMemoryError("Query embedding returned an unexpected vector count")
            matrix = numpy.asarray(vectors, dtype="float32")
            if matrix.shape[1] != int(index.d):
                raise SemanticMemoryError(
                    f"Query embedding dimension mismatch: index={index.d}, query={matrix.shape[1]}"
                )
            faiss.normalize_L2(matrix)
            candidate_count = min(int(index.ntotal), max(limit * 10, 32))
            distances, ids = index.search(matrix, candidate_count)
            metadata = self._read_metadata().get("entries") or {}
            excluded = Path(exclude_project).resolve() if exclude_project else None
            hits: list[MemoryHit] = []
            seen_paths: set[str] = set()
            query_terms = tuple(_tokenize(query))
            for score, raw_id in zip(distances[0], ids[0]):
                entry = metadata.get(str(int(raw_id)))
                if not isinstance(entry, dict):
                    continue
                path = (self.memory.workspace_root / str(entry.get("relative_path", ""))).resolve()
                if excluded and _within(excluded, path):
                    continue
                display_path = str(entry.get("relative_path", ""))
                if display_path in seen_paths:
                    continue
                seen_paths.add(display_path)
                content = str(entry.get("content", ""))
                matched = tuple(term for term in query_terms if term and term in _tokenize(content))
                hits.append(
                    MemoryHit(
                        path=display_path,
                        title=str(entry.get("title", path.parent.name)),
                        snippet=_snippet(content, query, matched),
                        score=float(score),
                        matched_terms=matched[:8],
                        retrieval="semantic",
                    )
                )
                if len(hits) >= limit:
                    break
            return hits, build

    def _embed_chunks(self, embedder: Callable[[list[str]], Any], texts: list[str], numpy: Any) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            response = embedder(texts[start : start + self.batch_size])
            batch = _embedding_vectors(response)
            if len(batch) != min(self.batch_size, len(texts) - start):
                raise SemanticMemoryError("Embedding provider returned an unexpected batch size")
            vectors.extend(batch)
        if not vectors:
            return []
        dimension = len(vectors[0])
        if any(len(vector) != dimension for vector in vectors):
            raise SemanticMemoryError("Embedding provider returned inconsistent dimensions")
        numpy.asarray(vectors, dtype="float32")
        return vectors

    def _load_existing_index(self, faiss: Any, metadata: dict[str, Any], *, force: bool) -> Any | None:
        if force or metadata.get("model") != self.model or not self.index_path.is_file():
            return None
        try:
            index = faiss.read_index(str(self.index_path))
        except Exception:
            return None
        entries = metadata.get("entries") or {}
        if not hasattr(index, "add_with_ids") or int(index.ntotal) != len(entries):
            return None
        return index

    def _read_metadata(self) -> dict[str, Any]:
        if not self.metadata_path.is_file():
            return {}
        try:
            payload = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write_metadata(self, payload: dict[str, Any]) -> None:
        temporary = self.metadata_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.metadata_path)


def fuse_memory_hits(
    lexical_hits: list[MemoryHit],
    semantic_hits: list[MemoryHit],
    *,
    limit: int = 6,
    rrf_k: int = 60,
) -> list[MemoryHit]:
    """Fuse lexical and semantic rankings with reciprocal rank fusion."""

    combined: dict[str, dict[str, Any]] = {}
    for source, hits in (("lexical", lexical_hits), ("semantic", semantic_hits)):
        for rank, hit in enumerate(hits, start=1):
            row = combined.setdefault(hit.path, {"score": 0.0, "hits": {}, "terms": []})
            row["score"] += 1 / (rrf_k + rank)
            row["hits"][source] = hit
            for term in hit.matched_terms:
                if term not in row["terms"]:
                    row["terms"].append(term)
    result: list[MemoryHit] = []
    for path, row in sorted(combined.items(), key=lambda item: (item[1]["score"], item[0]), reverse=True):
        hits = row["hits"]
        preferred = hits.get("lexical") or hits.get("semantic")
        result.append(
            MemoryHit(
                path=path,
                title=preferred.title,
                snippet=preferred.snippet,
                score=row["score"],
                matched_terms=tuple(row["terms"][:8]),
                retrieval="hybrid" if len(hits) > 1 else preferred.retrieval,
                source_type=preferred.source_type,
                authority=preferred.authority,
            )
        )
        if len(result) >= max(1, limit):
            break
    return result


def current_story_hits(query: str, sources: dict[str, str], *, limit: int = 3) -> list[MemoryHit]:
    """Read active artifact text supplied by the service, never old draft copies."""
    terms = tuple(_tokenize(query))
    ranked = []
    for path, text in sources.items():
        for chunk in _make_chunks(Path(path), text):
            matched = tuple(term for term in terms if term in chunk.terms)
            if matched:
                score = sum(min(chunk.terms[term], 3) for term in matched)
                ranked.append((score, path, chunk, matched))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    hits, seen = [], set()
    for score, path, chunk, matched in ranked:
        if path in seen:
            continue
        seen.add(path)
        hits.append(MemoryHit(path, chunk.title, _snippet(chunk.content, query, matched),
                              float(score), matched[:8], source_type="current_story",
                              authority="active_artifact"))
        if len(hits) >= limit:
            break
    return hits


def render_memory_context(hits: list[MemoryHit]) -> str:
    current = [hit for hit in hits if hit.source_type == "current_story"]
    references = [hit for hit in hits if hit.source_type != "current_story"]
    def render(rows):
        return "\n\n".join(f"[{hit.path}; {hit.source_type}; {hit.authority}]\n{hit.snippet}" for hit in rows) or "None."
    return ("<CURRENT_STORY_RECALL>\n" + render(current) + "\n</CURRENT_STORY_RECALL>\n"
            "<REFERENCE_MATERIAL>\nReference only: do not import characters, events, or facts into the current story.\n"
            + render(references) + "\n</REFERENCE_MATERIAL>")


def _load_faiss() -> tuple[Any, Any]:
    try:
        import faiss
        import numpy
    except ImportError as exc:
        raise SemanticMemoryError("Install faiss-cpu and numpy to enable semantic memory") from exc
    return faiss, numpy


def _faiss_available() -> bool:
    try:
        _load_faiss()
    except (ImportError, SemanticMemoryError):
        return False
    return True


def _embedding_vectors(response: Any) -> list[list[float]]:
    vectors = getattr(response, "vectors", response)
    if not isinstance(vectors, list):
        raise SemanticMemoryError("Embedding provider must return a list of vectors")
    cleaned: list[list[float]] = []
    for vector in vectors:
        if not isinstance(vector, (list, tuple)) or not vector:
            raise SemanticMemoryError("Embedding provider returned an invalid vector")
        cleaned.append([float(value) for value in vector])
    return cleaned


def _chunk_key(chunk: _Chunk, workspace_root: Path) -> str:
    relative = str(chunk.path.resolve().relative_to(workspace_root.resolve()))
    return hashlib.sha256(f"{relative}\0{chunk.content}".encode("utf-8")).hexdigest()


def _vector_id(chunk_hash: str) -> int:
    # 60 bits leaves the sign bit clear for FAISS int64 IDs.
    return int(chunk_hash[:15], 16)


def _entry_for_chunk(chunk: _Chunk, workspace_root: Path) -> dict[str, Any]:
    return {
        "relative_path": str(chunk.path.resolve().relative_to(workspace_root.resolve())),
        "title": chunk.title,
        "content": chunk.content,
    }


def _make_chunks(path: Path, text: str) -> Iterable[_Chunk]:
    clean = text.strip()
    if not clean:
        return ()
    title = _title_for(path, clean)
    if len(clean) <= _CHUNK_SIZE:
        return (_Chunk(path, title, clean, Counter(_tokenize(clean))),)
    result: list[_Chunk] = []
    start = 0
    step = _CHUNK_SIZE - _CHUNK_OVERLAP
    while start < len(clean):
        content = clean[start : start + _CHUNK_SIZE]
        result.append(_Chunk(path, title, content, Counter(_tokenize(content))))
        if start + _CHUNK_SIZE >= len(clean):
            break
        start += step
    return tuple(result)


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        value = match.group(0)
        if value[0].isascii():
            tokens.append(value)
            continue
        tokens.extend(value)
        tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
        tokens.extend(value[index : index + 3] for index in range(len(value) - 2))
    return tokens


def _title_for(path: Path, text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
            if heading:
                return heading[:100]
    return path.parent.name or path.stem


def _snippet(content: str, query: str, matched: tuple[str, ...]) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    needles = [part for part in re.findall(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+", query.lower()) if part]
    needles.extend(term for term in matched if len(term) >= 2)
    offset = -1
    for needle in needles:
        offset = compact.lower().find(needle)
        if offset >= 0:
            break
    if offset < 0:
        offset = 0
    start = max(0, offset - 90)
    end = min(len(compact), start + 260)
    snippet = compact[start:end]
    if start:
        snippet = "…" + snippet
    if end < len(compact):
        snippet += "…"
    return snippet


def _is_skipped(path: Path, root: Path) -> bool:
    try:
        parts = {part.lower() for part in path.relative_to(root).parts[:-1]}
    except ValueError:
        return True
    return bool(parts & _SKIP_PARTS)


def _within(root: Path, child: Path) -> bool:
    try:
        child.relative_to(root)
    except ValueError:
        return False
    return True
