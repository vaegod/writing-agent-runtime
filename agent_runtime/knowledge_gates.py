"""Author-specified literal reveal boundaries; not general semantic inference."""
from .story_state import body_sections


def validate_gates(gates):
    result = []
    for gate in gates or []:
        if (not isinstance(gate, dict) or not isinstance(gate.get("literal"), str)
                or not gate["literal"].strip() or len(gate["literal"]) > 100
                or type(gate.get("not_before_section")) is not int
                or not 1 <= gate["not_before_section"] <= 12):
            raise ValueError("Reveal gate requires literal and not_before_section between 1 and 12")
        result.append({"literal": gate["literal"], "not_before_section": gate["not_before_section"]})
    if len(result) > 40:
        raise ValueError("At most 40 reveal gates are supported")
    return result


def check_gates(text, gates):
    violations = []
    for number, section in body_sections(text).items():
        for gate in validate_gates(gates):
            if number < gate["not_before_section"] and gate["literal"] in section:
                position = section.index(gate["literal"])
                violations.append({"section_number": number, **gate,
                                   "evidence": section[max(0, position - 30):position + len(gate["literal"]) + 30]})
    return violations
