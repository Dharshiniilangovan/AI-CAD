from __future__ import annotations

import re

_BLOCK = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def split_think(content: str, thinking: str | None = None) -> tuple[str, str | None]:
    """Separate reasoning from the answer.

    Handles, in order: a reasoning trace already supplied by Ollama (`message.thinking`),
    complete `<think>...</think>` blocks, an *orphan* `</think>` (qwen3:4b with think=false
    emits "reasoning</think>answer" with no opening tag), and an unclosed `<think>` (output
    cut off mid-reasoning). Returns (answer, reasoning-or-None)."""
    parts: list[str] = []
    if thinking and thinking.strip():
        parts.append(thinking.strip())

    for block in _BLOCK.findall(content):
        if block.strip():
            parts.append(block.strip())
    content = _BLOCK.sub("", content)

    if "</think>" in content:
        before, _, after = content.rpartition("</think>")
        before = before.replace("<think>", "")
        if before.strip():
            parts.append(before.strip())
        content = after

    if "<think>" in content:
        before, _, after = content.partition("<think>")
        if after.strip():
            parts.append(after.strip())
        content = before

    return content.strip(), ("\n\n".join(parts) if parts else None)
