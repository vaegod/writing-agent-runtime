"""Aggregate separately supplied human ratings without inventing missing scores."""
import argparse
import json
from pathlib import Path
from statistics import mean


def summarize_ratings(output: Path, rating_files: list[Path]) -> dict:
    mapping = {row["sample_id"]: row["origin"] for row in json.loads((output / "blind_mapping.json").read_text(encoding="utf-8"))}
    rows, seen = [], set()
    for file in rating_files:
        for row in json.loads(file.read_text(encoding="utf-8-sig")):
            identifier, reviewer = row.get("sample_id"), row.get("reviewer", "").strip()
            values = [row.get(key) for key in ("coherence", "character_consistency", "readability")]
            if all(value is None for value in values):
                continue
            if identifier not in mapping or not reviewer or (identifier, reviewer) in seen:
                raise ValueError("Unknown sample, missing reviewer or duplicate reviewer/sample pair")
            if any(type(value) not in {int, float} or not 1 <= value <= 5 for value in values):
                raise ValueError("Completed ratings require three scores between 1 and 5")
            if not isinstance(row.get("evidence"), str) or not row["evidence"].strip():
                raise ValueError("Completed ratings require concrete evidence")
            group = mapping[identifier].rsplit("_", 2)[-2]
            seen.add((identifier, reviewer))
            rows.append({**row, "group": group})
    groups = {}
    for group in ("direct", "staged", "full"):
        selected = [row for row in rows if row["group"] == group]
        groups[group] = {"ratings": len(selected), "samples": len({row["sample_id"] for row in selected}),
                         **{key: mean(row[key] for row in selected) if selected else None
                            for key in ("coherence", "character_consistency", "readability")}}
    per_sample = {}
    for row in rows:
        per_sample.setdefault(row["sample_id"], []).append(row)
    result = {"groups": groups, "rated_samples": len(per_sample),
              "samples_with_two_reviewers": sum(len({row['reviewer'] for row in sample}) >= 2 for sample in per_sample.values()),
              "disagreements": {identifier: {key: max(row[key] for row in sample) - min(row[key] for row in sample)
                                               for key in ("coherence", "character_consistency", "readability")}
                                for identifier, sample in per_sample.items() if len(sample) >= 2},
              "claim": "Descriptive ratings only; no statistical significance or generalization claim"}
    (output / "human_review_summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description="Aggregate human blind ratings")
    parser.add_argument("output", type=Path)
    parser.add_argument("ratings", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        print(json.dumps(summarize_ratings(args.output, args.ratings), ensure_ascii=False, indent=2))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
