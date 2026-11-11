"""Keep each dreaming task's input small enough that the model can answer it in one call."""
from typing import List


def split_for_dreaming(text: str, max_chars: int) -> List[str]:
    """Split text into parts of at most max_chars, on line boundaries. Nothing is dropped: a long
    session becomes several dreaming tasks rather than one oversized prompt (the chunker asks for one
    JSON answer per call, so a big input means a big answer, and a reasoning model runs out of output
    budget before it finishes). A single line longer than max_chars is cut at max_chars."""
    if max_chars <= 0:
        raise ValueError(f"dreaming.max_input_chars must be positive, got {max_chars}")
    parts: List[str] = []
    current: List[str] = []
    used = 0
    for line in text.split("\n"):
        while len(line) > max_chars:
            if current:
                parts.append("\n".join(current)); current, used = [], 0
            parts.append(line[:max_chars])
            line = line[max_chars:]
        if current and used + len(line) + 1 > max_chars:
            parts.append("\n".join(current)); current, used = [], 0
        current.append(line)
        used += len(line) + 1
    if current:
        parts.append("\n".join(current))
    return [p for p in parts if p.strip()]
