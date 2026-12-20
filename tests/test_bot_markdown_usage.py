"""A usage string sent with legacy Markdown must not contain a bare ``_``/``*``/backtick
that opens an entity it never closes: Telegram answers 400 and the player sees nothing."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BOT = Path(__file__).resolve().parents[1] / "src" / "server" / "telegram_bot"


def unbalanced(text: str) -> list[str]:
    """The legacy-Markdown marks that occur an odd number of times (backslash-escaped ones excluded)."""
    plain = text.replace("\\_", "").replace("\\*", "").replace("\\`", "").replace("\\[", "")
    return [m for m in "_*`" if plain.count(m) % 2]


def test_balance_check_catches_the_dummy_bug() -> None:
    assert unbalanced("/dummy <game_id> <power>") == ["_"]
    assert unbalanced("add `off` to open") == []
    assert unbalanced("snake\\_case") == []


def _strings(node: ast.AST, constants: dict[str, str]) -> list[str]:
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
        elif isinstance(n, ast.Name) and n.id in constants:
            out.append(constants[n.id])
    return out


def test_usage_strings_sent_with_markdown_are_balanced() -> None:
    for path in BOT.glob("*.py"):
        tree = ast.parse(path.read_text())
        constants = {
            t.id: "".join(_strings(a.value, {}))
            for a in tree.body if isinstance(a, ast.Assign)
            for t in a.targets if isinstance(t, ast.Name)
        }
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            markdown = any(
                k.arg == "parse_mode" and isinstance(k.value, ast.Constant) and k.value.value == "Markdown"
                for k in call.keywords
            )
            if not markdown or not call.args:
                continue
            text = "".join(_strings(call.args[0], constants))
            if "Usage:" in text:
                assert unbalanced(text) == [], f"{path.name}: {text!r}"
