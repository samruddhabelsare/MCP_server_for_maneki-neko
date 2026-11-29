"""Answer common menu questions from available dishes and verified prices."""
from __future__ import annotations

import re
from decimal import Decimal
from difflib import get_close_matches

from maneki.models import MenuItem

_ALLERGY = re.compile(r"\b(?:allerg\w*|cross[- ](?:contact|contamination))\b")
_VEGAN = re.compile(r"\bvegan\b")
_PRICE = re.compile(r"\b(?:how much|price(?:s|d)?|cost(?:s)?|kitn[aei] (?:ka|ki|ke)|daam)\b")
_BUDGET = re.compile(
    r"\b(?P<limit>under|below|at or below|at most|no more than|up to|within|budget(?: of)?)\s*"
    r"(?:₹\s*|rs\.?\s*)?(?P<amount>[0-9][0-9,]*(?:\.[0-9]{1,2})?)"
)
_OPTIONS = re.compile(r"\b(?:what|which) (?:types|kinds|varieties) of (.{1,40}?) (?:do you (?:have|serve)|are available)\b")
_AVAILABILITY = re.compile(r"^(?:do you (?:have|serve|offer|sell)|is) (.+?)(?: available)?(?:\?|$)")
_PRICE_NAMES = (
    re.compile(r"^(?:what does|how much does) (?:the )?(.+?) cost\b"),
    re.compile(r"^(?:what is |what's )?(?:the )?(?:price|cost) of (.+?)(?:[?.!]|$)"),
    re.compile(r"^how much (?:is|for) (?:the )?(.+?)(?:[?.!]|$)"),
)
_DRINKS = re.compile(r"\b(?:beverages?|drinks?|juices?|mocktails?|tea|coffee)\b")
_MAINS = re.compile(r"\b(?:mains?|curry|curries|rice|thali|combos?|ramen|noodles|entrées?|entrees?)\b")
_NOT_MAINS = re.compile(r"\b(?:starters?|appetizers?|desserts?|breads?|sides?|snacks?)\b")
_MEAL_AND_DRINK = re.compile(r"\b(?:main|meal|dish|food)\b.*\b(?:drink|beverage)\b")
_SNACKS = re.compile(r"\b(?:snacks?|starters?|appetizers?|street food)\b")
_SNACK_REQUEST = re.compile(r"\b(?:snacks?|starters?|appetizers?|street food|kuch halka)\b")
_DESSERTS = re.compile(r"\b(?:desserts?|sweets?|something sweet|kuch meetha)\b")
_MEALS = re.compile(r"\b(?:meals?|mains?|main course)\b")
_VEGETARIAN = re.compile(r"\b(?:vegetarian|veg)\b")
_NON_VEGETARIAN = re.compile(r"\bnon[- ](?:veg|vegetarian)\b")
_MILD = re.compile(r"\b(?:non[- ]spicy|not spicy|mild|don['’]t want (?:anything )?spicy|no spice|t[ei]+kha nahi|zyada t[ei]+kha nahi)\b")
_SPICY = re.compile(r"\b(?:spicy|teekha|tikha)\b")
_SUGGESTION = re.compile(r"\b(?:recommend|suggest|looking for|just|please|something|prefer|kuch)\b")
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ek": 1, "do": 2}
_QUANTITY_BEFORE = re.compile(r"\b([0-9]{1,2}|" + "|".join(_NUMBER_WORDS) + r")\s*(?:×|x\s+)?$")


def _name(value: str) -> str:
    return " ".join(value.casefold().split())


def _money(item: MenuItem) -> Decimal:
    return Decimal(str(item.price))


def _rupees(value: Decimal) -> str:
    return f"₹{value:.2f}"


def menu_mentions(text: str, menu: list[MenuItem]) -> list[tuple[MenuItem, int]]:
    """Extract complete dish names in reading order, preferring the longer names."""
    spans: list[tuple[int, int, MenuItem]] = []
    for item in sorted(menu, key=lambda row: len(row.name), reverse=True):
        for match in re.finditer(rf"(?<!\w){re.escape(_name(item.name))}(?!\w)", text):
            if any(match.start() < end and match.end() > start for start, end, _ in spans):
                continue
            spans.append((match.start(), match.end(), item))
    return [(item, start) for start, _, item in sorted(spans, key=lambda span: span[0])]


def is_grounded_menu_request(message: str) -> bool:
    """Check whether a guest turn can use a verified menu answer instead of a model round."""
    text = _name(message)
    return _dining_preference(text) is not None or any(
        pattern.search(text) for pattern in (_ALLERGY, _VEGAN, _PRICE, _BUDGET, _OPTIONS, _AVAILABILITY)
    )


def _dining_preference(text: str) -> tuple[str, re.Pattern[str]] | None:
    """Identify a menu preference, including fragments answering the waiter."""
    if not (_SUGGESTION.search(text) or _VEGETARIAN.search(text) or _MILD.search(text) or _SPICY.search(text)):
        return None
    for request, kind, categories in (
        (_SNACK_REQUEST, "snacks", _SNACKS), (_DESSERTS, "desserts", _DESSERTS), (_MEALS, "main dishes", _MAINS),
    ):
        if request.search(text):
            return kind, categories
    return None


def _preference_reply(
    text: str, menu: list[MenuItem], preference: tuple[str, re.Pattern[str]], *, hinglish: bool,
) -> str:
    kind, categories = preference
    vegetarian = False if _NON_VEGETARIAN.search(text) else True if _VEGETARIAN.search(text) else None
    mild = bool(_MILD.search(text))
    spicy = bool(_SPICY.search(text)) and not mild
    choices = sorted(
        (
            item for item in menu
            if categories.search(_name(item.category)) and (vegetarian is None or item.is_veg == vegetarian)
            and (not mild or not item.is_spicy) and (not spicy or item.is_spicy)
        ),
        key=lambda item: (_money(item), item.name),
    )[:2]
    if not choices:
        if hinglish:
            return f"Is preference ke liye abhi {kind} nahi mile. Koi doosra option dekhun?"
        return f"I couldn’t find any available {kind} with those preferences. Would you like me to check another kind of dish?"
    if hinglish:
        options = " ya ".join(f"{item.name} ({_rupees(_money(item))})" for item in choices)
        return f"{options} try kar sakte ho!"
    options = " or ".join(f"{item.name} at {_rupees(_money(item))}" for item in choices)
    return f"Try {options}."


def _price_reply(text: str, menu: list[MenuItem], *, hinglish: bool) -> str | None:
    mentions = menu_mentions(text, menu)
    if not mentions:
        for pattern in _PRICE_NAMES:
            match = pattern.search(text)
            if not match:
                continue
            names = {_name(item.name): item for item in menu}
            close = get_close_matches(match[1].strip(), names, n=2, cutoff=0.78)
            if len(close) == 1:
                item = names[close[0]]
                if hinglish:
                    return f"Kya tumhara matlab {item.name} hai? Uska price {_rupees(_money(item))} hai."
                return f"Did you mean {item.name}? It is {_rupees(_money(item))}."
            if hinglish:
                return f"{match[1]} ka price verify nahi kar paya. Menu tab mein exact naam kya hai?"
            return f"I couldn’t verify a menu price for {match[1]}. What’s the exact name on your Menu tab?"
        return None
    amounts: list[Decimal] = []
    lines: list[str] = []
    for item, start in mentions:
        quantity = _QUANTITY_BEFORE.search(text[:start])
        raw = quantity[1] if quantity else "one"
        count = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
        amount = _money(item) * count
        amounts.append(amount)
        description = item.name if count == 1 else f"{count} × {item.name}"
        lines.append(f"{description} ka price {_rupees(amount)} hai" if hinglish else f"{description} is {_rupees(amount)}")
    total = f". Total {_rupees(sum(amounts, Decimal(0)))}." if len(lines) > 1 else "."
    return (" aur " if hinglish else "; ").join(lines) + total


def _budget_reply(text: str, match: re.Match[str], menu: list[MenuItem], *, hinglish: bool) -> str | None:
    budget = Decimal(match["amount"].replace(",", ""))
    strict = match["limit"] in {"under", "below"}

    def within(amount: Decimal) -> bool:
        return amount < budget if strict else amount <= budget

    if " or " in text:
        options = [menu_mentions(part, menu) for part in text.split(" or ")]
        if len(options) == 2 and all(len(option) == 2 for option in options):
            replies = []
            for option in options:
                first, second = (item for item, _ in option)
                total = _money(first) + _money(second)
                if hinglish:
                    verdict = "budget mein" if within(total) else "budget se zyada"
                    replies.append(f"{first.name} aur {second.name} ka total {_rupees(total)} hai ({verdict}).")
                else:
                    verdict = "within budget" if within(total) else "outside your budget"
                    replies.append(f"{first.name} with {second.name} is {_rupees(total)} ({verdict}).")
            return " ".join(replies)

    veg_only = bool(_VEGETARIAN.search(text)) and not _NON_VEGETARIAN.search(text)
    no_spice = bool(_MILD.search(text))
    wants_spice = bool(_SPICY.search(text)) and not no_spice
    named = {item.id for item, _ in menu_mentions(text, menu)}
    pool = [
        item for item in menu
        if (not named or item.id in named) and (not veg_only or item.is_veg)
        and (not no_spice or not item.is_spicy) and (not wants_spice or item.is_spicy)
    ]
    if _MEAL_AND_DRINK.search(text):
        drinks = [item for item in pool if _DRINKS.search(_name(item.category))]
        mains = [item for item in pool if _MAINS.search(_name(item.category))]
        if not mains:
            mains = [
                item for item in pool
                if not _DRINKS.search(_name(item.category)) and not _NOT_MAINS.search(_name(item.category))
            ]
        pairs = [
            (_money(main) + _money(drink), main, drink)
            for main in mains for drink in drinks if within(_money(main) + _money(drink))
        ]
        if not pairs:
            if hinglish:
                return f"Is preference ke liye {_rupees(budget)} mein main aur drink saath nahi mile."
            return f"I couldn’t find a main and drink together within {_rupees(budget)} with those preferences."
        total, main, drink = min(pairs, key=lambda pair: (pair[0], pair[1].name, pair[2].name))
        if hinglish:
            return (
                f"{main.name} ({_rupees(_money(main))}) aur {drink.name} ({_rupees(_money(drink))}) try karo. "
                f"Dono ka total {_rupees(total)} hai."
            )
        return (
            f"Try {main.name} at {_rupees(_money(main))} and {drink.name} at {_rupees(_money(drink))}. "
            f"That’s {_rupees(total)} together."
        )

    if re.search(r"\b(?:recommend|suggest|option|choose)\w*\b", text):
        choices = sorted((item for item in pool if within(_money(item))), key=lambda item: (_money(item), item.name))[:3]
        if hinglish:
            if choices:
                dishes = ", ".join(f"{item.name} ({_rupees(_money(item))})" for item in choices)
                return f"Is budget mein ye try kar sakte ho: {dishes}."
            return f"Is preference ke liye {_rupees(budget)} mein koi option nahi mila."
        if choices:
            return "Available options are " + ", ".join(f"{item.name} at {_rupees(_money(item))}" for item in choices) + "."
        return f"I couldn’t find an available option within {_rupees(budget)} with those preferences."
    return None


def grounded_menu_reply(message: str, menu: list[MenuItem], *, hinglish: bool = False) -> str | None:
    """Return only facts supported by the current catalog for recognized questions."""
    text = _name(message)
    if _ALLERGY.search(text):
        if hinglish:
            return "Menu se ingredients ya cross-contact confirm nahi kar sakta. Order karne se pehle staff se check kar lo."
        return "I can’t verify ingredients or cross-contact from the menu. Please ask staff before ordering."
    if _VEGAN.search(text):
        if hinglish:
            return "Menu mein veg dishes marked hain, par vegan status confirm nahi hai. Staff se ingredients check karwa lo."
        return "The menu marks vegetarian dishes, but it doesn’t verify that they’re vegan. Please ask staff to check the ingredients."
    menu = [item for item in menu if item.is_available]
    budget = _BUDGET.search(text)
    if budget:
        return _budget_reply(text, budget, menu, hinglish=hinglish)
    if _PRICE.search(text):
        return _price_reply(text, menu, hinglish=hinglish)
    options = _OPTIONS.search(text)
    if options:
        dishes = [item for item in menu if options[1] in _name(item.name)]
        if hinglish:
            choices = ", ".join(f"{item.name} ({_rupees(_money(item))})" for item in dishes[:6])
            return f"Abhi ye options hain: {choices}." if choices else f"Abhi menu mein {options[1]} nahi mila."
        if dishes:
            return "We have " + ", ".join(f"{item.name} at {_rupees(_money(item))}" for item in dishes[:6]) + "."
        return f"I couldn’t find any available {options[1]} on this menu."
    if (preference := _dining_preference(text)) and not menu_mentions(text, menu):
        return _preference_reply(text, menu, preference, hinglish=hinglish)
    availability = _AVAILABILITY.search(text)
    if availability:
        requested = availability[1].removeprefix("any ").removeprefix("the ")
        dishes = [item for item in menu if requested in _name(item.name)]
        if dishes:
            if hinglish:
                choices = ", ".join(f"{item.name} ({_rupees(_money(item))})" for item in dishes[:4])
                return f"Abhi ye options available hain: {choices}."
            return "Available now: " + ", ".join(f"{item.name} at {_rupees(_money(item))}" for item in dishes[:4]) + "."
        if text.startswith("do you "):
            alternative = next(
                (item for item in menu if _MAINS.search(_name(item.category)) and item.is_veg and not item.is_spicy), None,
            )
            if hinglish:
                suggestion = f" {alternative.name} ({_rupees(_money(alternative))}) try kar sakte ho." if alternative else ""
                return f"Menu mein {requested} nahi mila.{suggestion}"
            suggestion = f" You could try {alternative.name} at {_rupees(_money(alternative))}." if alternative else ""
            return f"I couldn’t find {requested} on this menu.{suggestion}"
    return None
