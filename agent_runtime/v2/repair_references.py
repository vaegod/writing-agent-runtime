"""Short model-facing task ids with evidence bound to numbered current prose."""
from copy import deepcopy
from .quality import lines


def paragraph_quote(text, ref, number=None):
    if not isinstance(ref, dict) or (number is not None and ref.get('chapter', number) != number):
        return None
    p = ref.get('paragraph')
    blocks = lines(text)
    if p is None and isinstance(ref.get('paragraphs'),list):
        refs=ref['paragraphs']
        if not refs or any(type(n) is not int or not 1<=n<=len(blocks) for n in refs):
            return None
        p=refs[0]  # One of the model's explicit citations, never a new anchor.
    return blocks[p-1] if type(p) is int and 1 <= p <= len(blocks) else None


def range_quote(text, ref, number):
    """Resolve a model-selected range against the exact request's current text."""
    if not isinstance(ref, dict) or type(ref.get('chapter')) is not int or ref['chapter'] != number:
        return None
    start, end = ref.get('paragraph'), ref.get('paragraph_end', ref.get('paragraph'))
    spans, offset = [], 0
    for line in text.splitlines(keepends=True):
        if line.strip():
            spans.append((offset + len(line) - len(line.lstrip()), offset + len(line.rstrip())))
        offset += len(line)
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(spans):
        return None
    return text[spans[start-1][0]:spans[end-1][1]]


class RepairReferences:
    def __init__(self, requests):
        self.requests = requests
        self.public, self.members, self.by_id = [], {}, {}
        groups = {}
        for request in requests:
            # Only identical edit obligations share a model-facing task. All
            # original ids still receive their own stored verification row.
            key = tuple(request.get(k) for k in ('kind', 'instruction', 'quote', 'paragraph', 'paragraph_end'))
            alias = groups.get(key)
            if alias is None:
                alias = 'r' + str(len(self.public)+1)
                groups[key] = alias
                self.public.append(dict(request, id=alias, issue_id=alias))
                self.members[alias] = []
            self.members[alias].append(request['id'])
            self.by_id[request['id']] = alias

    def originals(self, value):
        if not isinstance(value, str):
            return []
        return self.members.get(value, [value] if value in self.by_id else [])

    def edits(self, data, text=None, number=None):
        result = deepcopy(data)
        for patch in result.get('patches', []):
            if 'before_evidence' in patch and text is not None:
                selected = range_quote(text, patch['before_evidence'], number)
                # Conflicting quote and range are rejected rather than guessed.
                if patch.get('before') and patch['before'] != selected:
                    selected = None
                patch['before'] = selected or ''
                patch['paragraph'] = patch['before_evidence'].get('paragraph') if selected else None
                patch['paragraph_end'] = patch['before_evidence'].get('paragraph_end', patch['paragraph']) if selected else None
            patch['request_ids'] = list(dict.fromkeys(n for value in patch.get('request_ids', [])
                for n in self.originals(value)))
        result['unresolved_requests'] = [dict(row, request_id=n)
            for row in result.get('unresolved_requests', []) for n in self.originals(row.get('request_id'))]
        return result

    def validation(self, data, text, number, context=()):
        result = deepcopy(data)
        if 'preservation_evidence' in result:
            result['preservation_quote'] = paragraph_quote(text, result['preservation_evidence'], number) or ''
            ref=result['preservation_evidence']
            if result['preservation_quote'] and isinstance(ref,dict) and isinstance(ref.get('paragraphs'),list):
                result['preservation_references']=[dict(chapter=number,paragraph=p,quote=lines(text)[p-1]) for p in ref['paragraphs']]
        for key in ('request_checks', 'fact_checks'):
            rows = []
            for original in result.get(key, []):
                row = dict(original)
                if 'evidence' in row:
                    row['quote'] = paragraph_quote(text, row['evidence'], number) or ''
                if 'after_evidence' in row:
                    row['after_quote'] = paragraph_quote(text, row['after_evidence'], number) or ''
                if 'premise_evidence' in row:
                    ref = row['premise_evidence']
                    matches = [s for s in context if isinstance(ref, dict) and type(ref.get('paragraph')) is int
                        and s['chapter'] == ref.get('chapter') and s['paragraph'] == ref['paragraph']]
                    row['premise_chapter'] = ref.get('chapter') if isinstance(ref, dict) else None
                    row['premise_quote'] = matches[0]['text'] if len(matches) == 1 else ''
                rows.extend(dict(row, request_id=n) for n in self.originals(row.get('request_id')))
            if key in result:
                result[key] = rows
        return result
