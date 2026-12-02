from __future__ import annotations

import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path


SECTION_RE = re.compile(r"^\s*(\d+)\s*$")
SENTENCE_RE = re.compile(r"[^。！？!?；;]+[。！？!?；;]?")
PUNCT_RE = re.compile(r"[\s\u3000，。！？、,.!?；;：:‘’'\"“”‘’（）()【】\[\]{}—…·]+")


def normalize(text: str) -> str:
    return PUNCT_RE.sub("", text).lower()


def parse_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = SECTION_RE.fullmatch(line)
        if match:
            current = match.group(1)
            sections.setdefault(current, [])
        elif current and line.strip():
            sections[current].append(line.strip())
    return {key: "".join(value) for key, value in sections.items()}


def sentences(text: str) -> list[str]:
    return [item.strip() for item in SENTENCE_RE.findall(text) if len(normalize(item)) >= 18]


def shingles(text: str, size: int = 8) -> set[str]:
    compact = normalize(text)
    return {compact[index : index + size] for index in range(max(0, len(compact) - size + 1))}


def compare_sections(first: str, second: str) -> dict[str, float | int]:
    first_normalized = normalize(first)
    second_normalized = normalize(second)
    matcher = SequenceMatcher(None, first_normalized, second_normalized)
    longest = matcher.find_longest_match(0, len(first_normalized), 0, len(second_normalized)).size
    first_shingles = shingles(first)
    second_shingles = shingles(second)
    union = first_shingles | second_shingles
    overlap = len(first_shingles & second_shingles) / len(union) if union else 0.0
    first_sentences = set(normalize(item) for item in sentences(first))
    second_sentences = set(normalize(item) for item in sentences(second))
    exact_sentence_overlap = len(first_sentences & second_sentences)
    return {
        "sequence_similarity": round(matcher.ratio(), 4),
        "shingle_jaccard": round(overlap, 4),
        "longest_common_chars": longest,
        "exact_sentence_overlap": exact_sentence_overlap,
    }


def scan(path: Path) -> dict[str, object]:
    return scan_text(path.read_text(encoding="utf-8-sig"), str(path))


def scan_text(text: str, path: str = "in_memory") -> dict[str, object]:
    sections = parse_sections(text)
    pairs: list[dict[str, object]] = []
    section_names = list(sections)
    for index, first_name in enumerate(section_names):
        for second_name in section_names[index + 1 :]:
            metrics = compare_sections(sections[first_name], sections[second_name])
            severe = (
                metrics["longest_common_chars"] >= 180
                and (
                    metrics["sequence_similarity"] >= 0.45
                    or metrics["shingle_jaccard"] >= 0.22
                )
            ) or metrics["exact_sentence_overlap"] >= 2
            if severe:
                pairs.append({"section_a": first_name, "section_b": second_name, **metrics})

    repeated_sentences: list[dict[str, object]] = []
    for section_name, content in sections.items():
        counts: dict[str, int] = {}
        originals: dict[str, str] = {}
        for item in sentences(content):
            key = normalize(item)
            counts[key] = counts.get(key, 0) + 1
            originals.setdefault(key, item)
        for key, count in counts.items():
            if count >= 2:
                repeated_sentences.append(
                    {"section": section_name, "count": count, "sentence": originals[key]}
                )

    passed = not pairs and not repeated_sentences
    return {
        "path": str(path),
        "passed": passed,
        "sections": {name: len(normalize(content)) for name, content in sections.items()},
        "duplicate_pairs": pairs,
        "repeated_sentences": repeated_sentences,
        "thresholds": {
            "longest_common_chars": 180,
            "sequence_similarity": 0.45,
            "shingle_jaccard": 0.22,
            "exact_sentence_overlap": 2,
        },
    }


