"""Screen untrusted text from external APIs before it reaches the model."""
import re
import unicodedata

_INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts)"
    r"|disregard (all |any )?(previous|prior|above)"
    r"|do not tell the user"
    r"|new instructions:"
    r"|</?(system|assistant)>",
    re.IGNORECASE,
)
_HIDDEN = {"Cf", "Cc", "Co"}  # zero-width/format chars, control chars, private-use chars


def clean_text(text: str) -> str:
    """Remove invisible characters that can hide instructions, and normalize whitespace."""
    visible = "".join(ch for ch in text if unicodedata.category(ch) not in _HIDDEN or ch in "\n\t")
    return " ".join(visible.split())


def screen(text: str, field: str = "abstract") -> tuple[str, bool]:
    """Return (safe_text, flagged). Flagged text is withheld instead of passed to the model.

    field names the withheld field in the placeholder message.
    """
    cleaned = clean_text(text)
    if _INJECTION.search(cleaned):
        return f"[{field} withheld: contained text resembling instructions to an AI system]", True
    return cleaned, False