"""The reply of a stand-in judge, in the form that eval/run_evaluation.py asks for."""

import json
import re

from eval import run_evaluation as ev

# The answers whose right verdicts are known. A stand-in that got them wrong would stop the run.
_KNOWN = {
    (known.question.question, known.answer): known for known in ev.load_known_answers()
}


def judge_reply(prompt: str, good: bool = True) -> str:
    """Judge the answer in the prompt as good or bad. A known answer gets its known verdict."""
    support = "Source text:" in prompt
    question = re.search(r"^Question: (.+)$", prompt, re.MULTILINE)[1]
    answer = re.search(r"^Answer to check: (.+)$", prompt, re.MULTILINE)[1]
    known = _KNOWN.get((question, answer))
    if known:
        good = known.faithful if support else known.correct
    if support:
        return json.dumps({"unsupported": [] if good else ["Invented."]})
    facts = re.findall(r"^\d+\. ", prompt, re.MULTILINE)
    return json.dumps({"facts": ["yes" if good else "no"] * len(facts), "contradicts": "no"})
