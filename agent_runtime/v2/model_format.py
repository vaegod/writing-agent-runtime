import json

def parse_json(text):
    """Repair only unmistakably internal unescaped quotes; never close truncation."""
    try:
        return json.loads(text),False
    except json.JSONDecodeError:
        output=[];inside=False;escaped=False
        for index,char in enumerate(text):
            if escaped:
                output.append(char);escaped=False;continue
            if char=='\\' and inside:
                output.append(char);escaped=True;continue
            if char=='"':
                if inside:
                    following=text[index+1:].lstrip()
                    if following and following[0] not in ',:}]':
                        output.append('\\"');continue
                inside=not inside
            output.append(char)
        return json.loads(''.join(output)),True


def tokens(text):
    # Conservative UTF-8 byte upper bound; works for every byte-based tokenizer,
    # including unknown OpenAI-compatible models, without downloading a tokenizer.
    return len(text.encode("utf-8")) + 32


def structured_loop(text):
    # Long repeated prose inside a JSON string is a generation loop, not useful reasoning.
    return len(text) >= 3000 and text[-8192:].count(text[-256:]) >= 3


def message_tokens(messages):
    # Tokenizers see message content, not a JSON string containing escaped JSON strings.
    return sum(tokens(m['content']) for m in messages) + 64


def reasoning_allowance(profile, task):
    supported = (
        'Qwen3.5' in profile['model']
        or 'Qwen3.6' in profile['model']
        or 'DeepSeek-V4-Flash' in profile['model']
    )
    return profile.get('pov_thinking_budget',4096) if task=='pov_review' and 'siliconflow' in profile['base_url'] and supported else 0

