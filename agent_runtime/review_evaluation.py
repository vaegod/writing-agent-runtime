"""Paired synthetic continuity evaluation, with labels isolated from model input.

Default mock mode validates plumbing only. --live makes at most one request per
case, with no embeddings, retries or automatic revisions. Frozen outputs include
failures and code/data hashes. Rates describe these fixtures, not literary quality.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
from html import escape
import json
from pathlib import Path
import re
from statistics import mean
import time

from .config import load_settings
from .evaluation import CallBudget, MockTools
from .provider import ProviderResponse, SiliconFlowProvider
from .review_evidence import REVIEW_CONTRACT, audit_review
from .review_prompt import build_review_instruction
from .service import AgentService
from .story_state import body_sections


def read_cases(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    seen = set()
    for row in rows:
        identifier = row.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[a-z0-9_]{1,64}', identifier) or identifier in seen:
            raise ValueError('Unsafe or duplicate case ID')
        seen.add(identifier)
        if row.get('split') not in {'development', 'holdout'} or not isinstance(row.get('pair'), str):
            raise ValueError('Missing pair or split')
        task, label = row['input'], row['judge_only']
        if (set(task) != {'setting', 'body', 'partial'} or type(task['partial']) is not bool
                or not all(isinstance(task[key], str) and task[key].strip() for key in ('setting', 'body'))
                or type(label.get('expected_problem')) is not bool):
            raise ValueError('Invalid public input or reference label')
        sections = body_sections(task['body'])
        if not sections:
            raise ValueError('Fixtures require numbered prose')
        for evidence in label['evidence']:
            if (type(evidence.get('section_number')) is not int or evidence['section_number'] not in sections
                    or not evidence.get('quote') or evidence['quote'] not in sections[evidence['section_number']]):
                raise ValueError('Reference evidence must match its body section')
    if not rows:
        raise ValueError('Empty fixture set')
    groups = {}
    for row in rows:
        groups.setdefault(row['pair'], []).append(row)
    for pair in groups.values():
        if len(pair) != 2 or {r['judge_only']['expected_problem'] for r in pair} != {True, False} or len({r['split'] for r in pair}) != 1:
            raise ValueError('Each pair must contain normal/problem variants in the same split')
    return rows


def grade_case(case: dict, payload: dict | None, *, mode: str) -> dict:
    valid = (isinstance(payload, dict) and type(payload.get('passed')) is bool
             and isinstance(payload.get('issues'), list) and isinstance(payload.get('revision_plan'), list))
    if not valid:
        return {'schema_valid': False, 'model_alert': None, 'policy_decision': 'error', 'reference_evidence_hit': False}
    audit = audit_review(payload, case['input']['body'], partial=case['input']['partial'], setting=case['input']['setting'])
    alert = payload['passed'] is False or any(isinstance(issue, dict) and issue.get('severity') == 'must_fix'
                                             for issue in payload['issues'])
    label = case['judge_only']
    matched = []
    for finding in audit['accepted']:
        if finding['category'] not in label['categories']:
            continue
        cited = [{'section_number': finding['section_number'], 'quote': finding['quote']}, *finding.get('related_evidence', [])]
        if any(quote.get('source', 'body') == 'body' and reference['section_number'] == quote.get('section_number') and reference['quote'] in quote['quote']
               for reference in label['evidence'] for quote in cited):
            matched.append(finding)
    return {'schema_valid': True, 'model_alert': alert, 'policy_decision': audit['decision'],
            'reference_evidence_hit': bool(matched), 'evidence_audit': audit,
            'label_correct': alert == label['expected_problem'] if mode == 'live' else None}


def summarize(rows: list[dict], *, mode: str) -> dict:
    def group(selected):
        valid = [row for row in selected if row['grade']['schema_valid']]
        normals = [row for row in valid if not row['expected_problem']]
        problems = [row for row in valid if row['expected_problem']]
        reference_problems = [row for row in selected if row['expected_problem']]
        can_rate = mode == 'live'
        ratio = lambda n, d: round(n / d, 4) if can_rate and d else None
        return {'cases': len(selected), 'valid_responses': len(valid), 'errors': len(selected) - len(valid),
            'normal_cases_valid': len(normals), 'problem_cases_valid': len(problems),
            'false_positives': sum(row['grade']['model_alert'] for row in normals) if can_rate else None,
            'false_positive_rate': ratio(sum(row['grade']['model_alert'] for row in normals), len(normals)),
            'detected_problems': sum(row['grade']['model_alert'] for row in problems) if can_rate else None,
            'detection_rate': ratio(sum(row['grade']['model_alert'] for row in problems), len(problems)),
            'reference_evidence_hit_rate': ratio(sum(row['grade']['reference_evidence_hit'] for row in reference_problems), len(reference_problems)),
            'manual_or_error_rate': ratio(sum(row['grade']['policy_decision'] in {'manual_review', 'error'} for row in selected), len(selected)),
            'normal_auto_revision_rate': ratio(sum(row['grade']['policy_decision'] == 'revise' for row in normals), len(normals)),
            'mean_prompt_tokens': mean(row['usage']['prompt_tokens'] for row in selected if 'prompt_tokens' in row['usage'])
                if any('prompt_tokens' in row['usage'] for row in selected) else None,
            'reported_total_tokens': sum(row['usage'].get('total_tokens', 0) for row in selected),
            'unknown_usage_cases': sum(not row['usage'] for row in selected),
            'total_calls': sum(row['call_count'] for row in selected)}
    return {'mode': mode, 'overall': group(rows),
            'splits': {split: group([row for row in rows if row['split'] == split]) for split in ('development', 'holdout')},
            'limitations': ['Synthetic fixture labels authored by the coding agent; not human reader quality ratings.',
                'Single repetition at temperature 0; small sample. No significance or production accuracy claim.',
                'False-positive/detection rates use schema-valid replies; coverage and errors are reported separately.',
                'Evidence hit checks expected category and text location, not the truth of all model reasoning.',
                'Mock mode produces no semantic accuracy rates. Failures stay in the result set.']}


class PlumbingProvider:
    is_offline_stub = True
    def chat(self, messages, **kwargs):
        return ProviderResponse(json.dumps({'passed': True, 'summary': 'Mock plumbing only',
                                           'issues': [], 'revision_plan': []}), 'mock', 0, {}, 'mock')


def write_report(output: Path, rows: list[dict], summary: dict) -> None:
    (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    columns = ['id', 'split', 'expected_problem', 'model_alert', 'policy_decision', 'reference_evidence_hit', 'tokens']
    table = ''.join('<tr>' + ''.join('<td>' + escape(str(value)) + '</td>' for value in
        (r['id'], r['split'], r['expected_problem'], r['grade']['model_alert'], r['grade']['policy_decision'],
         r['grade']['reference_evidence_hit'], r['usage'].get('total_tokens', 'unknown'))) + '</tr>' for r in rows)
    html = '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>审查可靠性评测</title><style>body{font:16px/1.6 system-ui;max-width:1180px;margin:36px auto;padding:0 24px;color:#203047}table{border-collapse:collapse;width:100%;font-size:14px}td,th{border:1px solid #cbd5df;padding:8px;text-align:left}pre{white-space:pre-wrap;background:#f4f6f8;padding:16px}</style>'
    html += '<h1>审查可靠性评测</h1><p>10 组成对合成片段。模型判断与程序保护分别统计，原文未参与自动返修。mock 结果只验证流程。</p><pre>' + escape(json.dumps(summary, ensure_ascii=False, indent=2)) + '</pre>'
    html += '<table><tr>' + ''.join('<th>' + escape(c) + '</th>' for c in columns) + '</tr>' + table + '</table>'
    for row in rows:
        html += '<details><summary>' + escape(row['id']) + '</summary><pre>' + escape(json.dumps(row, ensure_ascii=False, indent=2)) + '</pre></details>'
    (output / 'report.html').write_text(html + '</html>', encoding='utf-8')


def run_cases(cases_path: Path, output: Path, *, live: bool = False, max_calls: int = 20) -> dict:
    cases = read_cases(cases_path)
    if max_calls < len(cases):
        raise ValueError('Call cap must cover one request per case; subsets must preserve pairs')
    output.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    base = replace(load_settings(root), embedding_enabled=False, memory_background_index=False,
                   agent_enable_thinking=False, agent_temperature=0.0, agent_max_tokens=1400,
                   max_retries=0, request_timeout=45, run_max_calls=1, run_max_revisions=0, offline=not live)
    mode = 'live' if live else 'mock'
    dataset_hash = hashlib.sha256(cases_path.read_bytes()).hexdigest()
    snapshot = output / 'source'
    snapshot.mkdir()
    code_hashes = {}
    for name in ('service.py', 'review_prompt.py', 'review_evidence.py', 'skills.py', 'review_evaluation.py',
                 'evaluation.py', 'provider.py', 'models.py', 'config.py', 'story_state.py'):
        raw = (root / 'agent_runtime' / name).read_bytes()
        (snapshot / name).write_bytes(raw)
        code_hashes[name] = hashlib.sha256(raw).hexdigest()
    manifest = {'mode': mode, 'dataset_hash': dataset_hash, 'code_hashes': code_hashes,
                'model': base.chat_model if live else 'mock', 'temperature': 0, 'max_output_tokens': 1400,
                'max_calls': max_calls, 'embedding_calls': 0, 'sdk_retries': 0,
                'labels_sent_to_model': False, 'author_approved': False}
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    provider = CallBudget(SiliconFlowProvider(base) if live else PlumbingProvider(), maximum=max_calls, max_tokens=1400)
    rows = []
    for index, case in enumerate(cases):
        directory = output / case['id']
        directory.mkdir()
        provider.prompt_log = directory / 'prompts.jsonl'
        start_calls = len(provider.calls)
        settings = replace(base, workspace_root=directory, story_root=directory / 'stories',
                           memory_index_dir=directory / 'index')
        service = AgentService(settings, provider=provider, tools=MockTools())
        # Only these three public fields are written into the isolated workspace.
        public = case['input']
        (directory / 'public_input.json').write_text(json.dumps(public, ensure_ascii=False, indent=2), encoding='utf-8')
        state = service.create_run(premise='检查当前正文连续性', initial_plan={'setting_markdown': public['setting']})
        state, store = service.repository.find(state.run_id)
        for number, prose in body_sections(public['body']).items():
            service._append_body_section(state, store, number, prose)
        state.phase = 'review'
        if public['partial']:
            state.input['resume_after_review'] = 'draft'
        store.save(state)
        payload, error = None, None
        started = time.perf_counter()
        try:
            instruction = build_review_instruction(public['body'], partial=public['partial'])
            payload, _ = service._json_stage(state, 'review', instruction, compact=True, contract=REVIEW_CONTRACT)
        except Exception as exc:
            error = {'type': type(exc).__name__, 'message': str(exc)[:500]}
        calls = provider.calls[start_calls:]
        (directory / 'calls.json').write_text(json.dumps(calls, ensure_ascii=False, indent=2), encoding='utf-8')
        usage = {}
        for call in calls:
            for key, value in call.get('usage', {}).items():
                usage[key] = usage.get(key, 0) + value
        row = {'id': case['id'], 'pair': case['pair'], 'split': case['split'],
            'expected_problem': case['judge_only']['expected_problem'],
            'grade': grade_case(case, payload, mode=mode), 'payload': payload,
            'usage': usage, 'call_count': len(calls), 'error': error,
            'wall_seconds': round(time.perf_counter() - started, 3),
            'reference': case['judge_only'], 'input_hash': hashlib.sha256(json.dumps(public, ensure_ascii=False).encode()).hexdigest()}
        rows.append(row)
        with (output / 'results.jsonl').open('a', encoding='utf-8') as file:
            file.write(json.dumps(row, ensure_ascii=False) + '\n')
        summary = summarize(rows, mode=mode)
        write_report(output, rows, summary)  # Durable progress even on interruption.
        print(json.dumps({'completed': index + 1, 'of': len(cases), 'case': case['id'],
                          'tokens': usage.get('total_tokens'), 'error': error is not None}, ensure_ascii=False), flush=True)
    # Do not inspect holdout responses to select a prompt improvement.
    print(json.dumps({'development': summary['splits']['development']}, ensure_ascii=False), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, default=Path(__file__).resolve().parents[1] / 'evaluation/fixtures/review_reliability_v1.jsonl')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--max-calls', type=int, default=20)
    args = parser.parse_args()
    run_cases(args.cases, args.output, live=args.live, max_calls=args.max_calls)


if __name__ == '__main__':
    main()
