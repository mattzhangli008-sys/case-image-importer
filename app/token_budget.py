"""Model-independent conservative token estimates for request batching.

Exact tokenization differs by model. This estimator counts CJK characters and
punctuation separately, groups Latin/digit runs, then adds a safety multiplier.
"""
from __future__ import annotations

import math
import re


_LATIN_OR_DIGITS = re.compile(r"[A-Za-z0-9_]+")


def estimate_text_tokens(text: str, safety_factor: float = 1.35) -> int:
    cjk = 0
    punctuation = 0
    other = 0
    whitespace = 0
    for char in text:
        point = ord(char)
        if (
            0x3400 <= point <= 0x4DBF
            or 0x4E00 <= point <= 0x9FFF
            or 0xF900 <= point <= 0xFAFF
            or 0x20000 <= point <= 0x3134F
        ):
            cjk += 1
        elif char.isspace():
            whitespace += 1
        elif char.isascii() and (char.isalnum() or char == "_"):
            continue
        elif char.isascii():
            punctuation += 1
        else:
            other += 1
    latin_tokens = sum(math.ceil(len(match.group()) / 3.5) for match in _LATIN_OR_DIGITS.finditer(text))
    base = cjk + other + latin_tokens + punctuation * 0.5 + whitespace * 0.1
    return max(1, math.ceil(base * safety_factor))
