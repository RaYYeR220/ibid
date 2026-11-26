"""Masking of connection ids, secrets and long hex strings in anything that is stored or printed."""

import re
from collections.abc import Sequence

MASK_KEEP = 4
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def mask(value: str) -> str:
    return "****" + value[-MASK_KEEP:] if len(value) > MASK_KEEP else "****"


def mask_text(text: str, secrets: Sequence[str] = ()) -> str:
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, mask(secret))
    return _LONG_HEX.sub(lambda m: mask(m.group(0)), text)
