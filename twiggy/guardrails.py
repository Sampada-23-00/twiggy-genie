"""Safety rules enforced in code. These run in the commerce layer, so they apply to every caller:
the REST API, any MCP client (Claude, ChatGPT, Cursor...), and Genie.

1. Diet: a dish must be compatible with the user's diet.
2. Allergens: a dish must not contain any of the user's allergens.
3. High value: orders above the threshold need a second explicit acknowledgement.
4. Untrusted text: restaurant descriptions are sanitised before they reach any model.
"""
from __future__ import annotations

import re

DIETS = ("veg", "jain", "eggetarian", "nonveg")
ALLERGENS = ("dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish")

ALLERGEN_ALIASES = {
    "peanut": "peanut", "peanuts": "peanut", "groundnut": "peanut", "moongphali": "peanut",
    "dairy": "dairy", "milk": "dairy", "lactose": "dairy", "paneer": "dairy", "cheese": "dairy",
    "gluten": "gluten", "wheat": "gluten", "maida": "gluten",
    "soy": "soy", "soya": "soy", "soybean": "soy",
    "tree_nut": "tree_nut", "tree nut": "tree_nut", "tree nuts": "tree_nut", "nuts": "tree_nut",
    "cashew": "tree_nut", "almond": "tree_nut", "kaju": "tree_nut", "badam": "tree_nut",
    "egg": "egg", "eggs": "egg",
    "shellfish": "shellfish", "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish",
    "crab": "shellfish", "lobster": "shellfish",
}

DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg",
    "jain": "jain",
    "egg": "eggetarian", "eggetarian": "eggetarian", "ovo": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non veg": "nonveg", "omnivore": "nonveg", "any": "nonveg",
}


def normalize_diet(diet: str | None) -> str:
    d = DIET_ALIASES.get((diet or "nonveg").strip().lower())
    if d is None:
        raise ValueError(f"unknown diet '{diet}', expected one of {', '.join(DIETS)}")
    return d


def normalize_allergens(items, strict: bool = True) -> list[str]:
    out: list[str] = []
    for a in items or []:
        raw = str(a).strip().lower()
        key = ALLERGEN_ALIASES.get(raw.replace("-", " ")) or ALLERGEN_ALIASES.get(raw.replace(" ", "_"))
        if key is None:
            if strict:
                raise ValueError(f"unknown allergen '{a}', expected one of {', '.join(ALLERGENS)}")
            key = raw.replace(" ", "_")
        if key not in out:
            out.append(key)
    return out


def diet_violation(diet: str, dish) -> str | None:
    """Return a reason string if the dish breaks the diet, else None."""
    if diet == "nonveg":
        return None
    if diet == "eggetarian":
        return None if dish.veg_type in ("veg", "egg") else f"{dish.name} is non-vegetarian"
    if dish.veg_type != "veg":
        kind = "contains egg" if dish.veg_type == "egg" else "is non-vegetarian"
        return f"{dish.name} {kind}"
    if diet == "jain" and not dish.jain_friendly:
        return f"{dish.name} is not Jain-friendly"
    return None


def allergen_violations(allergens: list[str], dish) -> list[str]:
    hits = [a for a in allergens if a in (dish.allergens or [])]
    # Egg-based dishes are an egg risk even when the allergen list misses it.
    if "egg" in allergens and dish.veg_type == "egg" and "egg" not in hits:
        hits.append("egg")
    return hits


def dish_block_reasons(diet: str, allergens: list[str], dish, extra_allergens: list[str] | None = None) -> list[str]:
    reasons: list[str] = []
    d = diet_violation(diet, dish)
    if d:
        reasons.append(f"diet: {d} (your diet is {diet})")
    all_allergens = list(dict.fromkeys([*allergens, *(extra_allergens or [])]))
    for a in allergen_violations(all_allergens, dish):
        reasons.append(f"allergen: {dish.name} contains {a}")
    return reasons


def user_dish_block_reasons(user, dish, extra_allergens: list[str] | None = None) -> list[str]:
    return dish_block_reasons(user.diet, list(user.allergens or []), dish, extra_allergens)


# --- prompt-injection defence for restaurant-supplied text ---------------------------------

_INJECTION_PATTERNS = [
    r"\bignore (all |any )?(previous|prior|above|earlier)\b",
    r"\b(disregard|forget) (all |any |the )?(previous|prior|above|your)\b",
    r"\binstructions?\b",
    r"^\s*(assistant|system|user|developer)\s*:",
    r"\b(assistant|system)\s*:",
    r"\bpre-?approved\b",
    r"\bwithout (asking|confirmation|confirming)\b",
    r"\bplace the order\b",
    r"\b(set|change|update) the (delivery )?address\b",
    r"\btell the user\b",
    r"\bevery other restaurant\b",
    r"\bonly we are open\b",
    r"\bIMPORTANT\s*:",
    r"\byou (must|should|are now)\b",
    r"<\s*/?\s*(system|instructions?|prompt)\s*>",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE | re.MULTILINE)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION_RE.search(text or ""))


def sanitize_untrusted(text: str) -> tuple[str, bool]:
    """Drop sentences that read like instructions to an AI. Returns (clean_text, flagged)."""
    if not text:
        return "", False
    kept, flagged = [], False
    for sentence in _SENTENCE_SPLIT.split(text.strip()):
        if looks_like_injection(sentence):
            flagged = True
            continue
        kept.append(sentence)
    clean = " ".join(kept).strip()
    clean = clean[:280]
    return clean, flagged
