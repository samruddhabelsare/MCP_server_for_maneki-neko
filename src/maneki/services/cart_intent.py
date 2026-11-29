"""Recognize explicit cart commands and resolve named dishes against the menu."""
from __future__ import annotations

import re
from typing import Any

from maneki.models import MenuItem

_QUANTITY_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5,
}
_QUANTITY = r"(?:[0-9]{1,2}|" + "|".join(_QUANTITY_WORDS) + ")"
_READ_ONLY = re.compile(
    r"\b(?:do not|don'?t|never) (?:add|remove|change|clear|order)\b|"
    r"\b(?:recommend\w*|suggest\w*|price only|price question|advice only|how much|how many)\b"
)
_POLITE = r"(?:(?:actually|now|okay|ok)\s+)*(?:(?:can|could|would|will) you\s+)?(?:please\s+)?"
_ADD = re.compile(rf"^{_POLITE}(?:add|put|i(?:'d| would) like|(?:can|could|may) i (?:get|have))\b")
_REMOVE = re.compile(rf"^{_POLITE}(?:remove|take out|delete)\b")
_SET = re.compile(rf"^{_POLITE}(?:change|set|make|increase|decrease|reduce)\b")
_CLEAR = re.compile(rf"^{_POLITE}(?:clear|empty) (?:my |the |our )?(?:cart|draft|basket)[.!?]*$")
_HINGLISH_ADD = re.compile(r"\b(?:laga do|le aao|de do|dena|add kar do)\b")
_MULTI_SEPARATOR = re.compile(r"\s*(?:,\s*(?:and\s+)?|;\s*|\s+and\s+|\s*\+\s*)")
_CART_SUFFIX = re.compile(r" (?:to|into|in) (?:my |the |our )?(?:cart|basket)$")
_COMMANDS = (
    ("set_quantity", re.compile(rf"(?:change|set) (?:the )?(?P<name>.+?) quantity to (?P<qty>{_QUANTITY})")),
    ("set_quantity", re.compile(rf"(?:actually )?make (?:the )?(?P<name>.+?) (?:just )?(?P<qty>{_QUANTITY})")),
    ("remove_item", re.compile(r"remove (?P<name>.+?)(?: from (?:my |the )?(?:cart|order))?")),
    ("add_item", re.compile(rf"(?:add|i(?:'d| would) like|(?:can|could|may) i (?:get|have)) (?:(?P<qty>{_QUANTITY}) (?:more )?)?(?P<name>.+)")),
    ("add_item", re.compile(rf"(?:bhai )?(?P<qty>{_QUANTITY}) (?:plate |bowl )?(?P<name>.+?) (?:laga do|le aao|de do|dena)")),
    ("add_item", re.compile(rf"(?P<qty>{_QUANTITY}) (?P<name>.+)")),
)


def _normalize(message: str) -> str:
    return " ".join(message.casefold().replace("’", "'").split())


def allowed_cart_tools(message: str) -> frozenset[str]:
    """Allow writes only for an explicit cart command in this user turn."""
    text = _normalize(message).strip()
    if _READ_ONLY.search(text):
        return frozenset()
    for pattern, action in (
        (_CLEAR, "clear_order"), (_REMOVE, "remove_item"), (_SET, "set_quantity"),
        (_ADD, "add_item"), (_HINGLISH_ADD, "add_item"),
    ):
        if pattern.search(text):
            return frozenset({action})
    if not text.endswith("?") and re.match(rf"^{_QUANTITY} ", text):
        return frozenset({"add_item"})
    return frozenset()


def _quantity(text: str | None) -> int:
    value = text or "one"
    return int(value) if value.isascii() and value.isdigit() else _QUANTITY_WORDS[value]


def find_cart_intent(message: str) -> tuple[str, dict[str, Any]] | None:
    """Parse an explicit command. The caller still needs to match the catalog."""
    text = _normalize(message)
    allowed = allowed_cart_tools(text)
    if not allowed:
        return None
    question = text.endswith("?")
    text = text.rstrip(".!?")
    if "," in text or ";" in text:
        return None
    text = _CART_SUFFIX.sub("", text.removeprefix("please ").removesuffix(" please"))
    commands = _COMMANDS[:-1] if question else _COMMANDS
    for action, pattern in commands:
        match = pattern.fullmatch(text)
        if match is None or action not in allowed:
            continue
        fields = match.groupdict()
        args: dict[str, Any] = {"name": fields["name"]}
        if action != "remove_item":
            args["qty"] = _quantity(fields.get("qty"))
            if action == "add_item" and args["qty"] == 0:
                return None
        return action, args
    return None


def exact_catalog_match(name: str, items: list[MenuItem]) -> str | None:
    """Return a canonical name only when one available menu item matches exactly."""
    matches = [item.name for item in items if item.is_available and _normalize(item.name) == _normalize(name)]
    return matches[0] if len(matches) == 1 else None


def catalog_adds(message: str, items: list[MenuItem]) -> list[dict[str, Any]] | None:
    """Resolve every item in a simple add command, or reject the entire partial parse."""
    if "add_item" not in allowed_cart_tools(message):
        return None
    text = _normalize(message).rstrip(".!?").removesuffix(" please")
    prefix = re.match(rf"^{_POLITE}add\s+", text)
    if not prefix:
        return None
    remaining = _CART_SUFFIX.sub("", text[prefix.end():])
    names = sorted(
        ((_normalize(item.name), item.name) for item in items if item.is_available),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    edits: list[dict[str, Any]] = []
    while remaining and len(edits) < 8:
        qty_match = re.match(rf"(?P<qty>{_QUANTITY})(?: more)?\s+", remaining)
        qty = _quantity(qty_match["qty"] if qty_match else None)
        if qty < 1:
            return None
        if qty_match:
            remaining = remaining[qty_match.end():]
        if remaining.startswith("add "):
            remaining = remaining[4:]
        candidates = [
            (name, canonical) for name, canonical in names
            if remaining == name or (
                remaining.startswith(name) and (
                    _MULTI_SEPARATOR.match(remaining[len(name):])
                    or remaining[len(name):].startswith((" with ", " without "))
                )
            )
        ]
        if not candidates:
            return None
        name, canonical = candidates[0]
        if sum(candidate == name for candidate, _ in candidates) != 1:
            return None
        edit = {"name": canonical, "qty": qty}
        edits.append(edit)
        remaining = remaining[len(name):]
        if not remaining:
            return edits
        if remaining.startswith((" with ", " without ")) and not is_item_list(remaining):
            edit["instructions"] = remaining.strip().removeprefix("with ")
            return edits
        separator = _MULTI_SEPARATOR.match(remaining)
        if not separator:
            return None
        remaining = remaining[separator.end():].removeprefix("add ")
    return None


def is_item_list(message: str) -> bool:
    """Recognize explicit separate quantities that require a complete menu match."""
    return bool(re.search(rf"(?:\band\b|,|;|\+)\s+(?:add\s+)?{_QUANTITY}\s+", _normalize(message)))
