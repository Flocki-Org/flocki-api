"""Keep exported spreadsheet text from being interpreted as a formula."""


def spreadsheet_text(value: str | None) -> str:
    text = value or ""
    # CSV quoting protects cell boundaries, not formula evaluation. Treat
    # suspicious leading content as literal text without changing ordinary cells.
    probe = text.lstrip()
    if text.startswith(("\t", "\r", "\n")) or probe.startswith(
        ("=", "+", "-", "@", "＝", "＋", "－", "＠")
    ):
        return "'" + text
    return text
