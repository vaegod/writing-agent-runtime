"""Pinned, explicit OpenMEVA import. No download occurs during normal app use."""
import argparse
import hashlib
import json
from pathlib import Path
import requests

REVISION = '5ee4fe59caafce625670f91d3983f5c1ddab8c1d'
DATASET = 'Jiann/OpenMEVA'
KINDS = ('time', 'cause', 'consistency', 'semantic_rept')
REFERENCE = 'https://github.com/thu-coai/OpenMEVA'


def parse_rows(text):
    rows = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split('|||')
        if len(fields) != 4 or not fields[0].isdecimal():
            raise ValueError('OpenMEVA 行格式不符合已核对的四字段格式')
        # The last field contains the answer-bearing perturbation operation.
        key, context, continuation, operation = fields
        if key in rows:
            raise ValueError('OpenMEVA 来源行标识重复')
        rows[key] = dict(text=context + ' ' + continuation, operation=operation)
    return rows


def select_pairs(positive, negative, kind, count):
    shared = [k for k in positive.keys() & negative.keys()
              if positive[k]['text'] != negative[k]['text']]
    ordered = sorted(shared, key=lambda k: hashlib.sha256(f'openmeva-v1:{kind}:{k}'.encode()).hexdigest())
    if len(ordered) < count:
        raise ValueError('可配对的公开样本不足')
    cases = []
    for key in ordered[:count]:
        for problem, row in ((False, positive[key]), (True, negative[key])):
            cases.append(dict(id=f'openmeva-{kind}-{key}-{int(problem)}',
                pair=f'openmeva-{kind}-{key}', split='external_test', language='en',
                provenance=dict(dataset=DATASET, revision=REVISION, source_id=key, kind=kind,
                                reference=REFERENCE, label_source='publisher_perturbation'),
                input=dict(chapters=[dict(number=1, text=row['text'], complete=True)]),
                judge_only=dict(expected_problem=problem, operation=row['operation'],
                                label_status='publisher_label_not_independently_adjudicated')))
    return cases


def download(root, per_kind=10):
    root = Path(root).resolve()
    cache = root/'evaluation/external/openmeva'
    cache.mkdir(parents=True, exist_ok=True)
    files = []; cases = []
    for kind in KINDS:
        parsed = []
        for suffix in ('', '_perturb'):
            relative = f'data/autos_data/roc/discrimination_test/roc_{kind}{suffix}.txt'
            url = f'https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/{relative}'
            path = cache/Path(relative).name
            if not path.exists():
                response = requests.get(url, timeout=60)
                response.raise_for_status()
                path.write_bytes(response.content)
            raw = path.read_bytes()
            data = parse_rows(raw.decode('utf-8'))
            files.append(dict(path=str(path.relative_to(root)), url=url,
                              sha256=hashlib.sha256(raw).hexdigest(), rows=len(data), bytes=len(raw)))
            parsed.append(data)
        cases.extend(select_pairs(*parsed, kind, per_kind))
    destination = root/'evaluation/fixtures/openmeva_review.jsonl'
    destination.write_text(''.join(json.dumps(c, ensure_ascii=False)+'\n' for c in cases), encoding='utf-8')
    manifest = dict(dataset=DATASET, revision=REVISION, reference=REFERENCE,
        selection='每类共同来源行按固定哈希排序，未按模型成绩筛选；不翻译原文。',
        license='来源数据卡未提供明确许可；仅保存本地评测缓存，不据此授权再分发或训练。',
        source_files=files, cases=len(cases), per_kind=per_kind,
        fixture_sha256=hashlib.sha256(destination.read_bytes()).hexdigest(),
        limitations=['公开英文短片段，不能代表中文整稿能力。',
                    '扰动标签不等于每一条都构成语义漏洞；原故事也可能含其他问题。',
                    '评测反馈查看后属于已见测试集，后续调参需另留新测试集。'])
    (cache/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--per-kind', type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.per_kind <= 100:
        parser.error('--per-kind 必须在1到100之间')
    result = download(Path(__file__).parents[2], args.per_kind)
    print(json.dumps({k:v for k,v in result.items() if k != 'source_files'}, ensure_ascii=False))
