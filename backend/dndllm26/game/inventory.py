"""Gold, loot and shop rules. The engine owns these; the narrator may only ask for small grants."""

from __future__ import annotations

import json
import re
from random import SystemRandom
from typing import Any, Sequence

from sqlmodel import Session, select

from dndllm26.core.errors import ConflictError, ValidationError

from dndllm26.db.models import Character, Combatant, Turn
from dndllm26.game.catalog import normalise_resources
from dndllm26.game.dice import roll_formula

# What can be carried, drunk or bought. "heal" is the dice a potion restores.
ITEMS: dict[str, dict[str, Any]] = {
    "healing potion": {"price": 50, "heal": "2d4+2", "carry": 3, "min_level": 1},
    "greater healing potion": {"price": 125, "heal": "4d4+4", "carry": 2, "min_level": 3},
    "healer's kit": {"price": 40, "carry": 1, "min_level": 1},
}
POTIONS = tuple(name for name, data in ITEMS.items() if "heal" in data)
# Items the narrator may hand over in the story; anything stronger comes from loot or the shop.
NARRATOR_ITEMS = ("healing potion", "healer's kit")
MAX_NARRATOR_GOLD = 30

_MERCHANT_RE = re.compile(
    r"\b(merchant|shopkeep\w*|vendor|trader|peddler|apothecar\w*|alchemist|innkeep\w*|"
    r"market\w*|bazaar|shop|store|tavern|inn|smith|chandler|stall|caravan|hawker|herbalist)\b",
    re.IGNORECASE,
)


def protagonist(session: Session, campaign_id: int) -> Character | None:
    return session.exec(
        select(Character)
        .where(Character.campaign_id == campaign_id)
        .where(Character.role == "protagonist")
    ).first()


def _resources(character: Character) -> dict[str, Any]:
    return normalise_resources(
        character.character_class, character.level, json.loads(character.resources_json)
    )


def gold_of(character: Character | None) -> int:
    if not character:
        return 0
    try:
        return max(0, int(json.loads(character.resources_json).get("gold", 0)))
    except (ValueError, TypeError):
        return 0


def add_gold(character: Character, amount: int) -> int:
    """Change the party purse (held by the protagonist); never below zero."""
    resources = json.loads(character.resources_json)
    total = max(0, int(resources.get("gold", 0)) + amount)
    resources["gold"] = total
    character.resources_json = json.dumps(resources)
    return total


def carried(character: Character, item: str) -> int:
    return json.loads(character.inventory_json).count(item)


def give_item(character: Character, item: str) -> bool:
    """Add one item unless the hero already carries as many as allowed."""
    limit = int(ITEMS[item]["carry"])
    inventory = json.loads(character.inventory_json)
    if inventory.count(item) >= limit:
        return False
    inventory.append(item)
    character.inventory_json = json.dumps(inventory)
    return True


def _article(item: str) -> str:
    return "an" if item[0] in "aeiou" else "a"


def award_loot(session: Session, campaign_id: int, enemies: Sequence[Combatant]) -> str:
    """Coins and the occasional potion from a won fight. Returns a line for the combat log."""
    leader = protagonist(session, campaign_id)
    if not leader or not enemies:
        return ""
    rng = SystemRandom()
    gold = sum(max(1, roll_formula("2d6").total + item.max_hp // 2) for item in enemies)
    parts = [f"{gold} gold"]
    add_gold(leader, gold)
    toughest = max(item.max_hp for item in enemies)
    roll = rng.random()
    found = None
    if toughest >= 30 and roll < 0.35:
        found = "greater healing potion" if leader.level >= 3 else "healing potion"
    elif roll < 0.2:
        found = "healing potion"
    if found and give_item(leader, found):
        parts.append(f"{_article(found)} {found}")
    session.add(leader)
    return f"The party finds {' and '.join(parts)} among the fallen."


def apply_narrator_grants(
    session: Session, campaign_id: int, items: Sequence[str], gold: int
) -> list[str]:
    """Validated pickups from the story. Unknown items and big sums are ignored."""
    leader = protagonist(session, campaign_id)
    if not leader:
        return []
    gained: list[str] = []
    for item in dict.fromkeys(items):
        if item in NARRATOR_ITEMS and give_item(leader, item):
            gained.append(f"{_article(item)} {item}")
    amount = max(0, min(int(gold), MAX_NARRATOR_GOLD))
    if amount:
        add_gold(leader, amount)
        gained.append(f"{amount} gold")
    if not gained:
        return []
    session.add(leader)
    event = f"{leader.name} receives {' and '.join(gained)}."
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=event))
    return [event]


def merchant_nearby(
    location: str, summary: str, npcs: Sequence[str], facts: Sequence[str] = ()
) -> bool:
    text = " ".join([location, summary, *npcs, *facts])
    return bool(_MERCHANT_RE.search(text))


def shop_stock(party_level: int) -> list[dict[str, object]]:
    return [
        {"item": name, "price": data["price"], "heal": data.get("heal")}
        for name, data in ITEMS.items()
        if int(data["min_level"]) <= party_level
    ]


def buy(session: Session, leader: Character, item: str) -> str:
    """Spend the party's gold on an item for the protagonist. Caller checks the shop is open."""
    data = ITEMS.get(item)
    if not data:
        raise ValidationError("The merchant does not sell that.")
    if int(data["min_level"]) > leader.level:
        raise ConflictError("That is beyond what the merchant will part with for you yet.")
    price = int(data["price"])
    if gold_of(leader) < price:
        raise ConflictError(f"{item.capitalize()} costs {price} gold; you have {gold_of(leader)}.")
    if carried(leader, item) >= int(data["carry"]):
        raise ConflictError(f"{leader.name} cannot carry any more of those.")
    add_gold(leader, -price)
    give_item(leader, item)
    session.add(leader)
    return f"{leader.name} buys {_article(item)} {item} for {price} gold."
