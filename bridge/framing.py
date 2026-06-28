from __future__ import annotations

import re

_TAG_RE = re.compile(r"^<<([^>]+)>>(.*)<<>>$", re.DOTALL)


def wrap(tag: str, body: str) -> str:
    """Wrap a payload with a structured callsign/header tag.

    Produces: <<TAG>>body<<>>
    """
    return f"<<{tag}>>{body}<<>>"


def unwrap(message: str) -> tuple[str | None, str]:
    """Parse a tagged payload.

    Returns (tag, body). If the message isn't tagged, tag is None and
    body is the original message unchanged.
    """
    match = _TAG_RE.match(message.strip())
    if not match:
        return None, message
    return match.group(1), match.group(2)


def strip_keyword(text: str, keyword: str) -> str | None:
    """Require `keyword` (case-insensitive) to appear in `text`.

    Returns the text with the first occurrence of the keyword removed,
    or None if the keyword isn't present (i.e. the message should be
    rejected). An empty keyword means no gate is active: text passes
    through unchanged.
    """
    if not keyword:
        return text
    idx = text.lower().find(keyword.lower())
    if idx == -1:
        return None
    return (text[:idx] + text[idx + len(keyword):]).strip()
