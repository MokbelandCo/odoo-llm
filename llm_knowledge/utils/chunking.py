"""Deterministic, token-bounded recursive chunking utilities for RAG."""

import re

from odoo.addons.llm.utils.embedding_limits import (
    conservative_token_count,
    has_meaningful_text,
)

# Progressive structural separators: (regex_pattern, rejoin_separator)
_SPLIT_LEVELS = (
    (re.compile(r"\n{2,}"), "\n\n"),
    (re.compile(r"\n+"), "\n"),
    (re.compile(r"(?<=[.!?])\s+"), " "),
    (re.compile(r"\s+"), " "),
    (re.compile(r"(?<=[,;|/>=&\-])"), ""),
)


def normalize_chunk_text(text):
    """Normalize line endings and strip outer whitespace while preserving valid content.

    Returns ``""`` when the input has no meaningful (non-whitespace/non-invisible) text.
    """
    if not has_meaningful_text(text):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return normalized if has_meaningful_text(normalized) else ""


def _slice_unbroken_text(text, max_tokens, token_counter):
    """Split an unbroken string into Unicode-safe slices each <= ``max_tokens``.

    Uses binary search on Python character indices so multi-byte UTF-8 / emoji
    code points are never corrupted and every character is retained without loss.
    """
    pieces = []
    n = len(text)
    pos = 0
    while pos < n:
        # Fast-path: remaining tail already fits
        remaining = text[pos:]
        if token_counter(remaining) <= max_tokens:
            cleaned = normalize_chunk_text(remaining)
            if cleaned:
                pieces.append(cleaned)
            break

        # Binary search for the largest end index in [pos + 1, n] that fits max_tokens
        lo = pos + 1
        hi = n
        best = lo
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = text[pos:mid]
            if token_counter(candidate) <= max_tokens:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1

        # Guaranteed forward progress (best >= pos + 1)
        slice_text = normalize_chunk_text(text[pos:best])
        if slice_text:
            pieces.append(slice_text)
        pos = best

    return pieces


def _split_recursive(text, max_tokens, token_counter, level=0):
    """Recursively split ``text`` into atomic ``(join_sep, segment)`` pairs each <= ``max_tokens``."""
    cleaned = normalize_chunk_text(text)
    if not cleaned:
        return []
    if token_counter(cleaned) <= max_tokens:
        return [("", cleaned)]

    if level < len(_SPLIT_LEVELS):
        pattern, join_sep = _SPLIT_LEVELS[level]
        raw_parts = [p for p in pattern.split(cleaned) if has_meaningful_text(p)]
        if len(raw_parts) > 1:
            result = []
            for idx, part in enumerate(raw_parts):
                sub_items = _split_recursive(part, max_tokens, token_counter, level + 1)
                for sub_idx, (sub_sep, sub_text) in enumerate(sub_items):
                    effective_sep = join_sep if (sub_idx == 0 and idx > 0) else sub_sep
                    result.append((effective_sep, sub_text))
            return result
        return _split_recursive(cleaned, max_tokens, token_counter, level + 1)

    # Final fallback: long unbroken string (base64, hex, minified code, giant URL, etc.)
    slices = _slice_unbroken_text(cleaned, max_tokens, token_counter)
    return [("" if idx == 0 else "", s) for idx, s in enumerate(slices)]


def _join_items(items):
    """Join a list of ``(sep, text)`` pairs into one normalized chunk string."""
    if not items:
        return ""
    out = [items[0][1]]
    for sep, text in items[1:]:
        out.append(sep)
        out.append(text)
    return normalize_chunk_text("".join(out))


def split_text_to_token_bounds(
    text,
    target_tokens,
    max_tokens,
    overlap_tokens=0,
    token_counter=None,
):
    """Deterministically split ``text`` into nonempty chunks within token bounds.

    Guarantees:
    - Never emits empty or whitespace-only chunks.
    - Every emitted chunk satisfies ``token_counter(chunk) <= min(target_tokens, max_tokens)``
      (when ``target_tokens > 0``) and always ``<= max_tokens``.
    - Retains all meaningful source text without silent truncation.
    - Applies configured overlap without ever exceeding the effective token cap.
    """
    normalized = normalize_chunk_text(text)
    if not normalized:
        return []

    counter = token_counter or conservative_token_count
    hard_cap = max(1, int(max_tokens))
    if target_tokens and int(target_tokens) > 0:
        effective_cap = max(1, min(int(target_tokens), hard_cap))
    else:
        effective_cap = hard_cap

    effective_overlap = max(
        0, min(int(overlap_tokens or 0), effective_cap // 2, effective_cap - 1)
    )

    if counter(normalized) <= effective_cap:
        return [normalized]

    atomic_items = _split_recursive(normalized, effective_cap, counter, level=0)
    if not atomic_items:
        return []

    chunks = []
    current_items = []

    for sep, seg in atomic_items:
        if not current_items:
            current_items = [("", seg)]
            continue

        candidate_items = current_items + [(sep, seg)]
        candidate_text = _join_items(candidate_items)
        if counter(candidate_text) <= effective_cap:
            current_items = candidate_items
            continue

        # Flush current chunk
        emitted = _join_items(current_items)
        if emitted:
            chunks.append(emitted)

        # Build tail overlap that respects both effective_overlap and effective_cap with next seg
        overlap_items = []
        if effective_overlap > 0:
            for item in reversed(current_items):
                trial_overlap = [item] + overlap_items
                overlap_text = _join_items(trial_overlap)
                if counter(overlap_text) > effective_overlap:
                    break
                combined_text = _join_items(trial_overlap + [(sep, seg)])
                if counter(combined_text) > effective_cap:
                    break
                overlap_items = trial_overlap

        if overlap_items:
            current_items = [("", overlap_items[0][1])] + overlap_items[1:] + [(sep, seg)]
        else:
            current_items = [("", seg)]

    if current_items:
        emitted = _join_items(current_items)
        if emitted:
            chunks.append(emitted)

    return chunks
