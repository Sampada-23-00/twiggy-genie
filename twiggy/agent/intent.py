"""Deterministic reading of a user message: constraints, edit operations and ambiguity.

Used by both planners. The LLM planner gets these constraints enforced in code around its tool
calls; the rule planner uses them to drive the whole turn. Handles some Hinglish.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from twiggy.guardrails import ALLERGEN_ALIASES

CUISINES = {
    "south indian": "South Indian", "dosa": "South Indian", "idli": "South Indian",
    "north indian": "North Indian", "punjabi": "North Indian",
    "chinese": "Chinese", "indo chinese": "Chinese",
    "biryani": "Biryani",
    "street food": "Street Food", "chaat": "Street Food",
    "healthy": "Healthy", "salad": "Healthy", "light": "Healthy",
    "seafood": "Seafood", "fish": "Seafood",
    "dessert": "Desserts", "desserts": "Desserts", "sweet": "Desserts", "meetha": "Desserts", "mithai": "Desserts",
}
EXPLICIT_CUISINES = {"south indian", "north indian", "chinese", "indo chinese", "punjabi", "street food", "healthy", "seafood"}
# Words that, when the user asks for them, imply an ingredient/allergen or meat.
DISH_ALLERGEN_HINTS = {
    "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish", "crab": "shellfish", "lobster": "shellfish",
    "egg": "egg", "omelette": "egg", "anda": "egg",
    "paneer": "dairy", "cheese": "dairy", "kheer": "dairy", "lassi": "dairy", "butter": "dairy",
    "peanut": "peanut", "soya": "soy", "tofu": "soy",
}
MEAT_WORDS = {"chicken", "mutton", "fish", "prawn", "prawns", "lamb", "keema", "meat", "egg", "seafood", "crab", "kebab"}
FOOD_WORDS = {
    "biryani", "dosa", "idli", "paneer", "rice", "noodles", "pizza", "burger", "curry", "thali", "roti", "naan",
    "chicken", "mutton", "fish", "prawn", "egg", "dal", "chaat", "momos", "sandwich", "salad", "dessert", "cake",
    "ice cream", "kulfi", "gulab", "jamun", "lunch", "dinner", "breakfast", "snack", "meal", "tikka", "kebab",
    "vada", "upma", "pongal", "paratha", "pav", "bhaji", "manchurian", "soup", "wrap", "bowl", "halwa", "rasmalai",
    "khichdi", "poha", "fried rice", "spicy", "teekha", "jain", "veg", "vegetarian", "sweet", "food", "khana",
}
NUM_WORDS = {
    "one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "dozen": 12, "ek": 1, "do": 2, "teen": 3, "char": 4, "paanch": 5, "das": 10,
}
YES = re.compile(
    r"^\s*(yes|y|yeah|yep|yup|sure|ok|okay|confirm|confirmed|go ahead|place it|place the order|do it|haan|han|ha|"
    r"haa|ji|haan ji|theek hai|thik hai|kar do|order kar do|chalega|perfect|sounds good|yes please|go)\b",
    re.I,
)
NO = re.compile(r"^\s*(no|nope|nah|cancel that|don't|dont|stop|nahi|nahin|mat|not now|wait)\b", re.I)


@dataclass
class Intent:
    text: str
    affirm: bool = False
    deny: bool = False
    max_total: int | None = None
    max_eta: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    veg: bool = False
    jain: bool = False
    avoid_allergens: list[str] = field(default_factory=list)
    cuisine: str | None = None
    cuisine_explicit: bool = False  # named as a cuisine ("chinese food"), not implied by a dish word
    dish_terms: list[str] = field(default_factory=list)
    quantity: int | None = None
    restaurant_name: str | None = None
    recommend: bool = False
    # edits / other actions
    set_quantity: int | None = None  # "make it two"
    swap_target: str | None = None  # "swap the paneer ..."
    swap_less_spicy: bool = False
    swap_more_spicy: bool = False
    remove_target: str | None = None
    track: bool = False
    cancel: bool = False
    usual: bool = False
    show_cart: bool = False

    @property
    def is_edit(self) -> bool:
        return self.set_quantity is not None or self.swap_target is not None or self.remove_target is not None

    @property
    def has_food_signal(self) -> bool:
        return bool(
            self.cuisine or self.dish_terms or self.min_spice or self.max_spice or self.restaurant_name or self.veg
            or self.jain or self.max_total or self.usual
        )


def _num(tok: str) -> int | None:
    if tok.isdigit():
        return int(tok)
    return NUM_WORDS.get(tok.lower())


def parse(text: str) -> Intent:
    t = text.strip()
    low = " " + re.sub(r"[^\w\s₹-]", " ", t.lower()) + " "
    low = re.sub(r"\s+", " ", low)
    it = Intent(text=t)
    it.affirm = bool(YES.match(t)) and len(t.split()) <= 6
    it.deny = bool(NO.match(t)) and not it.affirm

    m = re.search(r"(?:under|below|less than|within|upto|up to|max|budget(?: of)?|<|andar|tak)\s*(?:rs\.?|inr|₹)?\s*(\d{2,5})", low)
    if not m:
        m = re.search(r"(?:rs\.?|₹|inr)\s*(\d{2,5})\s*(?:max|tak|ke andar|or less)", low)
    if not m:
        m = re.search(r"(\d{2,5})\s*(?:rs|rupees|ke andar|tak)\b", low)
    if m:
        it.max_total = int(m.group(1))
    m = re.search(r"(?:in|within|under)\s*(\d{1,3})\s*(?:min|mins|minutes|minute)\b", low)
    if m:
        it.max_eta = int(m.group(1))
        if it.max_total == it.max_eta:  # "under 30 minutes" is time, not money
            it.max_total = None
    if re.search(r"\b(spicy|teekha|tikha|hot|fiery|extra spicy|mirchi)\b", low) and not re.search(r"\b(not|less|no|non|mild) (spicy|teekha|hot)\b", low):
        it.min_spice = 4
    if re.search(r"\b(mild|not spicy|less spicy|non spicy|no spice|kam teekha|kam spicy|bland)\b", low):
        it.max_spice = 2
        it.min_spice = None
    if re.search(r"\b(veg|vegetarian|pure veg|shakahari)\b", low) and not re.search(r"\bnon ?-?veg\b", low):
        it.veg = True
    if re.search(r"\bjain\b", low):
        it.jain = it.veg = True

    for m in re.finditer(r"\b(?:no|without|avoid|allergic to|allergy to|free from|bina)\s+([a-z_ ]{3,20}?)(?=\s|$|,)", low):
        word = m.group(1).strip()
        for cand in (word, word.split()[0], word.rstrip("s")):
            if cand in ALLERGEN_ALIASES:
                a = ALLERGEN_ALIASES[cand]
                if a not in it.avoid_allergens:
                    it.avoid_allergens.append(a)
                break
    for m in re.finditer(r"\b([a-z_]+)[ -]free\b", low):
        a = ALLERGEN_ALIASES.get(m.group(1))
        if a and a not in it.avoid_allergens:
            it.avoid_allergens.append(a)

    for key, val in CUISINES.items():
        if re.search(rf"\b{key}s?\b", low):
            if key in EXPLICIT_CUISINES and not it.cuisine_explicit:
                it.cuisine, it.cuisine_explicit = val, True
            it.cuisine = it.cuisine or val
    # Dish terms: food words actually present (keep multiword first)
    for w in sorted(FOOD_WORDS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(w)}s?\b", low) and w not in {"food", "khana", "veg", "vegetarian", "jain", "spicy", "teekha", "lunch", "dinner", "breakfast", "snack", "meal", "sweet"}:
            if not any(w in d for d in it.dish_terms):
                it.dish_terms.append(w)
    for a_word in ("without", "no", "bina", "allergic to", "avoid"):
        for d in list(it.dish_terms):
            if re.search(rf"\b{a_word} {d}", low):
                it.dish_terms.remove(d)
    it.dish_terms.sort(key=lambda w: low.find(w))

    m = re.search(r"\bfrom ([a-z0-9][a-z0-9' ]{2,40}?)(?:,|\s+(?:whatever|and|please|for|under|with)\b|\s*$)", low)
    if m and not re.search(r"\bfrom (the )?(menu|there|them|same|my)\b", low):
        it.restaurant_name = m.group(1).strip()
    if re.search(r"\b(recommend|whatever|anything|surprise|best|popular|chef'?s)\b", low):
        it.recommend = True

    # quantity: "10 paneer biryanis", "for two", "2 x", "do biryani"
    m = re.search(r"\bfor (\w+)(?: people| persons| of us)?\b", low)
    if m and _num(m.group(1)) and not re.search(r"\bfor (the )?(office|lunch|dinner)\b", m.group(0)):
        it.quantity = _num(m.group(1))
    m = re.search(r"(?:^|\b(?:order|get|send|want|need|add)\s+)(\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|do|teen|char|paanch|das)\s+(?!min)", low)
    if m and _num(m.group(1)):
        it.quantity = _num(m.group(1))
    m = re.match(r"^\s*(\d{1,2}|two|three|four|five|six|ten|do|teen|char|paanch|das)\s+([a-z]+)", low)
    if m and _num(m.group(1)) and any(m.group(2).startswith(w.split()[0]) for w in FOOD_WORDS):
        it.quantity = _num(m.group(1))

    # edits
    m = re.search(r"\b(?:make it|make that|change it to|make them|kar do|karo)\s+(\w+)\b", low) or re.search(r"\b(\w+) (?:kar do|karo)\b", low)
    if m and _num(m.group(1)):
        it.set_quantity = _num(m.group(1))
        it.quantity = None
    m = re.search(r"\b(?:swap|replace|change|switch)\s+(?:the\s+)?([a-z ]+?)\s+(?:for|with|to)\b", low)
    if m:
        it.swap_target = m.group(1).strip()
        it.swap_less_spicy = bool(re.search(r"\b(less spicy|milder|mild|kam teekha|not spicy)\b", low))
        it.swap_more_spicy = bool(re.search(r"\b(more spicy|spicier|hotter|extra spicy)\b", low))
        it.min_spice = it.max_spice = None
    m = re.search(r"\b(?:remove|drop|delete|hata do|hatao)\s+(?:the\s+)?([a-z ]+?)\s*$", low)
    if m:
        it.remove_target = m.group(1).strip()
    it.track = bool(re.search(r"\b(track|where is my|status|kahan hai|kab aayega|eta of my)\b", low))
    it.cancel = bool(re.search(r"\bcancel (?:my |the )?order\b", low))
    it.usual = bool(re.search(r"\b(usual|same as last time|repeat (?:my )?(?:last )?order|wahi)\b", low))
    it.show_cart = bool(re.search(r"\b(show|view|what'?s in) (?:my )?cart\b", low))
    return it
