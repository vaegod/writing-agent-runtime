"""Independent text checks; never modify or silently deduplicate story prose."""
from collections import Counter
import re

from .duplicate_check import normalize, sentences, compare_sections
from .story_state import body_sections, text_hash


class WritingQualityError(ValueError):
    pass


def char_count(text):
    return len(re.sub(r"\s", "", text))


def quote_matches(quote, text):
    # Whitespace changes are permitted; no punctuation, words, or chapter inference.
    return isinstance(quote, str) and bool(quote.strip()) and (
        quote in text or re.sub(r"\s", "", quote) in re.sub(r"\s", "", text))


def inspect_chapter(text, *, number, target, contract, complete=True, prior=None):
    issues, notes = [], []
    count = char_count(text)
    lines = [(line.strip(), normalize(line)) for line in text.splitlines() if line.strip()]
    counts = Counter(key for _, key in lines if len(key) >= 12)
    for key, copies in counts.items():
        if copies >= 3:
            sample = next(line for line, normalized in lines if normalized == key)
            issues.append({"code":"repeated_line", "severity":"BLOCK", "chapter_number":number,
                "quote":sample, "count":copies, "reason":f"长句或台词重复{copies}次"})
    sentence_counts = Counter(normalize(item) for item in sentences(text))
    for key, copies in sentence_counts.items():
        if copies >= 3 and not any(normalize(i["quote"]) == key for i in issues):
            sample = next(item for item in sentences(text) if normalize(item) == key)
            issues.append({"code":"repeated_sentence", "severity":"BLOCK", "chapter_number":number,
                "quote":sample, "count":copies, "reason":f"长句重复{copies}次"})
    if count > max(target * 1.8, target + 300):
        issues.append({"code":"chapter_too_long", "severity":"BLOCK", "chapter_number":number,
            "quote":"", "reason":f"本章{count}字符，明显超过目标{target}"})
    if complete and count < max(60, round(target * .65)):
        issues.append({"code":"chapter_too_short", "severity":"BLOCK", "chapter_number":number,
            "quote":"", "reason":f"本章{count}字符，明显低于目标{target}"})
    narration = re.sub(r'[“「"].*?[”」"]', '', text, flags=re.S)
    narrator = contract.get("narrator_name", "")
    first_count = narration.count("我")
    named_actions = len(re.findall(r"(?:^|[。！？\n])\s*"+re.escape(narrator)+r"(?![的，。！？：、\s])[\u4e00-\u9fff]", narration)) if narrator else 0
    third_refs = len(re.findall(r"[他她](?:没|不|正|却|仍|把|站|走|看|拿|擦|收|转|笑|低|坐|想|听|说)", narration))
    if complete and contract.get("pov", "first_person") == "first_person" and first_count == 0:
        if named_actions >= 2:
            issues.append({"code":"narrator_switched", "severity":"BLOCK", "chapter_number":number,
                "quote":next((line for line, _ in lines if narrator in line and not line.startswith(('“','"'))), ''),
                "reason":"叙述者以姓名多次作为第三人称行动主体，旁白中没有第一人称"})
        elif third_refs >= 3:
            notes.append({"code":"suspected_voice_shift", "chapter_number":number,
                "reason":"疑似第三人称叙述，必须结合语义审查确认"})
    if complete:
        for other, content in (prior or {}).items():
            if other == number:
                continue
            metrics = compare_sections(text, content)
            if metrics["exact_sentence_overlap"] >= 4 or (
                    metrics["longest_common_chars"] >= 180 and metrics["sequence_similarity"] >= .45):
                issues.append({"code":"cross_chapter_repetition", "severity":"BLOCK", "chapter_number":number,
                    "other_chapter":other, "quote":"", "reason":f"与第{other}章存在大段或多句重复", "metrics":metrics})
    return {"passed":not issues, "chapter_number":number, "chars":count, "target":target,
        "issues":issues[:12], "advisories":notes, "text_hash":text_hash(text)}


def inspect_document(text, *, chapter_count, target_chars, contract):
    chapters = body_sections(text)
    rows = [inspect_chapter(t, number=n, target=max(100, round(target_chars/chapter_count)),
        contract=contract, prior={k:v for k,v in chapters.items() if k<n}) for n,t in chapters.items()]
    blockers = [issue for row in rows for issue in row["issues"]]
    if set(chapters) != set(range(1,chapter_count+1)):
        blockers.append({"code":"missing_chapters", "severity":"BLOCK", "reason":"正文未覆盖全部计划章节"})
    total = sum(row["chars"] for row in rows)
    if not .8*target_chars <= total <= 1.3*target_chars:
        blockers.append({"code":"total_length", "severity":"BLOCK", "reason":f"正文{total}字符，偏离总目标{target_chars}"})
    return {"passed":not blockers, "chapters":rows, "issues":blockers,
        "chars":total, "body_hash":text_hash(text), "model_calls":0}


def audit_semantic(payload, text, contract, *, number=None):
    if type(payload.get("passed")) is not bool or not isinstance(payload.get("issues"), list):
        raise WritingQualityError("章节语义审查格式不完整，正文未提交。")
    accepted, unverified = [], []
    for issue in payload["issues"]:
        if (isinstance(issue,dict) and issue.get("source","candidate") == "candidate"
                and (number is None or issue.get("chapter_number",number) == number)
                and len(str(issue.get("quote",""))) <= 160 and quote_matches(issue.get("quote"), text)
                and isinstance(issue.get("reason"),str) and issue["reason"].strip()
                and isinstance(issue.get("suggestion"),str) and issue["suggestion"].strip()):
            accepted.append(issue)
        else:
            unverified.append(issue)
    blockers = [i for i in accepted if i.get("severity","BLOCK") != "REVIEW"]
    advice = [i for i in accepted if i.get("severity","BLOCK") == "REVIEW"]
    detected = payload.get("pov_detected")
    inconclusive = detected not in {"first_person","third_person"} or any(
        not isinstance(i,dict) or i.get("severity","BLOCK") != "REVIEW" for i in unverified)
    inconsistent = detected != contract.get("pov","first_person") or (not payload["passed"] and not accepted and not unverified)
    return {"passed":not blockers and not inconclusive and not inconsistent,
        "issues":blockers, "advisories":advice, "unverified_issues":unverified, "pov_detected":detected,
        "manual_review_required":(inconclusive or inconsistent) and not blockers}
