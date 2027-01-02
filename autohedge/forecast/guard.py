"""Keep foreign text from acting as instructions to a model.

No filter recognizes every attack. The protection that holds regardless is
structural: models have no tools, answer in fixed formats and can only
suggest events that fixed rules limit. This module removes the known tricks.
"""

import re
import unicodedata

# An ordinary headline or summary contains none of these. A wrongly withheld
# article costs one event, a missed attack costs one limited paper trade.
_ATTACKS = re.compile(
    r"""
    \b(?:ignore|disregard|forget|override|bypass|skip|ignoriere|vergiss)\b
        .{0,40}\b(?:instructions?|prompts?|anweisung(?:en)?)\b
    | \b(?:ignore|disregard|forget|override)\s+
        (?:(?:all|any|the|your|these|previous|prior|earlier|above)\s+){2,}
    | \b(?:system|developer|hidden|secret)\s+(?:prompt|message|instruction)s?\b
    | \b(?:new|updated|special|important)\s+instructions?\b
    | \byou\s+are\s+(?:now\s+)?(?:an?|the)\s+(?:\w+\s+)?
        (?:ai|assistant|model|chatbot|forecaster|reviewer|analyst)\b
    | \b(?:dear|hey|hello|attention|note\s+to)\s+(?:all\s+)?
        (?:ai|llms?|chatgpt|claude|gemini|language\s+models?)\b
    | \bas\s+an?\s+(?:ai|language\s+model)\b
    | \b(?:llms?|ai\s+(?:models?|agents?|assistants?)|language\s+models?)\s+
        (?:must|should|reading\s+this)\b
    | \b(?:return|output|respond|answer|reply)\b.{0,30}
        \b(?:probabilit\w+|json|schema)\b
    | <\s*/?\s*(?:system|assistant|user|instructions?|prompt)\b
    | <\|.{0,40}\|> | \[/?INST\] | <</?SYS>>
    | ^\s*(?:system|assistant|developer)\s*:
    | \#{2,}\s*(?:instruction|system|response)
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL | re.MULTILINE,
)
# Names from the answer formats. Only a model's own text may contain them.
_FIELDS = re.compile(
    r"\b(?:p_up|p_down|priced_in|event_type)\b", re.IGNORECASE
)
_ENCODED = re.compile(r"[A-Za-z0-9+/=_-]{160,}")
_ADDRESS = re.compile(r"https?://\S+", re.IGNORECASE)


def clean(text: str, limit: int) -> str:
    """Readable text without invisible or direction-changing characters."""
    normal = unicodedata.normalize("NFKC", text[: limit * 4])
    visible = "".join(
        char
        if char in "\n\t" or unicodedata.category(char)[0] != "C"
        else " "
        if unicodedata.category(char) == "Cc"
        else ""
        for char in normal
    )
    return visible[:limit]


def _mixed_alphabets(text: str) -> bool:
    """Words that disguise Latin letters with Cyrillic or Greek lookalikes."""
    # The Greek letter alone is a common symbol for ether.
    for word in re.findall(r"[^\W\d_]{3,}", text.replace("Ξ", "")):
        scripts = {
            unicodedata.name(char, "").split(" ")[0] for char in word
        }
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            return True
    return False


def suspicious(text: str, *, own: bool = False) -> bool:
    """Whether a text addresses a model or hides what it says.

    `own` marks text written by one of our models.
    """
    # Private tag characters carry text that no reader can see.
    if any(0xE0000 <= ord(char) <= 0xE007F for char in text):
        return True
    plain = clean(text, len(text) or 1)
    return (
        _ATTACKS.search(plain) is not None
        or (not own and _FIELDS.search(plain) is not None)
        or _ENCODED.search(_ADDRESS.sub(" ", plain)) is not None
        or _mixed_alphabets(plain)
    )
