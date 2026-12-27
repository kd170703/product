"""Presentation cleanup; source documents and audit values stay unchanged."""

import re


def friendly_period(label):
    """Localize the adapter's ISO stock caption, preserving free-form source text."""
    return re.sub(r"^На (\d{4})-(\d{2})-(\d{2})$", r"На \3.\2.\1", str(label or ""))


def grouped_number(text):
    """Keep number groups together without rounding or converting through float."""
    whole, sep, fraction = text.partition(",")
    return re.sub(r"(?<=\d)(?=(\d{3})+$)", "\u00a0", whole) + sep + fraction


def clean_public_text(value):
    if not isinstance(value, str):
        return value
    value = re.sub(r"(?i)\bтребу(?:ет|ют)\s+проверки\b[.!]?", "", value)
    value = re.sub(r"[ \t]{2,}", " ", value)
    return value.strip(" ;,")


def clean_public_data(value):
    if isinstance(value, str):
        return clean_public_text(value)
    if isinstance(value, list):
        return [clean_public_data(v) for v in value]
    if isinstance(value, dict):
        return {k: clean_public_data(v) for k, v in value.items()}
    return value


def format_source_location(provenance, *, separator=", "):
    """Format both structured import coordinates and free-form manual references."""
    parts = dict.fromkeys(
        str(provenance[key]).strip()
        for key in ("file", "filename", "sheet", "page", "table", "cell", "code", "detail")
        if provenance.get(key) not in (None, "")
    )
    return separator.join(part for part in parts if part)
