"""Recognize clear single-dish cart commands against the restaurant's menu."""
from __future__ import annotations

import re
from typing import Any

from maneki.models import MenuItem

_QUANTITY_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5,
}
_QUANTITY = r"(?:[0-9]{1,2}|" + "|".join(_QUANTITY_WORDS) + ")"
_COMMANDS = (
    ("set_quantity", re.compile(rf"(?:change|set) (?:the )?(?P<name>.+?) quantity to (?P<qty>{_QUANTITY})")),
    ("remove_item", re.compile(r"remove (?P<name>.+?)(?: from (?:my |the )?(?:cart|order))?")),
    ("add_item", re.compile(rf"(?:add|i(?:'d| would) like|(?:can|could|may) i (?:get|have)) (?:(?P<qty>{_QUANTITY}) (?:more )?)?(?P<name>.+)")),
    ("add_item", re.compile(rf"(?:bhai )?(?P<qty>{_QUANTITY}) (?:plate |bowl )?(?P<name>.+?) (?:laga do|le aao|de do|dena)")),
    ("add_item", re.compile(rf"(?P<qty>{_QUANTITY}) (?P<name>.+)")),
)


def find_cart_intent(message: str) -> tuple[str, dict[str, Any]] | None:
    """Parse an explicit command. The caller still needs to match the catalog."""
    text = " ".join(message.casefold().split())
    question = text.endswith("?")
    text = text.rstrip(".!?")
    if "," in text or ";" in text:
        return None
    text = text.removeprefix("please ").removesuffix(" please")
    commands = _COMMANDS[:-1] if question else _COMMANDS
    for action, pattern in commands:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        fields = match.groupdict()
        args: dict[str, Any] = {"name": fields["name"]}
        if action != "remove_item":
            qty = fields.get("qty") or "one"
            args["qty"] = int(qty) if qty.isascii() and qty.isdigit() else _QUANTITY_WORDS[qty]
            if action == "add_item" and args["qty"] == 0:
                return None
        return action, args
    return None


def exact_catalog_match(name: str, items: list[MenuItem]) -> str | None:
    """Return a canonical name only when one available menu item matches exactly."""
    matches = [item.name for item in items if item.name.strip().casefold() == name]
    return matches[0] if len(matches) == 1 else None
