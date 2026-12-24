from __future__ import annotations

import json

from sqlmodel import Session, select

from dndllm26.game.lifecycle import playable_campaign
from dndllm26.core.errors import ConflictError, NotFoundError
from dndllm26.db.models import (
    ActionRequest,
    CampaignOpening,
    Character,
    Encounter,
    Quest,
    Turn,
    WorldState,
    now_utc,
)
from dndllm26.game.catalog import (
    CLASSES,
    COMBAT_ACTIONS,
    ability_modifier,
    learnable_options,
    normalise_resources,
    picks_owed,
    spend_item,
)
from dndllm26.game.dice import roll_formula
from dndllm26.game.inventory import (
    ITEMS,
    POTIONS,
    add_gold,
    buy,
    give_item,
    merchant_nearby,
    protagonist,
)

LEVEL_THRESHOLDS = {1: 0, 2: 1, 3: 2, 4: 4, 5: 6}
# Class features that come back on a short rest; the rest recharge on a long rest.
SHORT_REST_ACTIONS = frozenset(
    {
        "second_wind",
        "action_surge",
        "power_strike",
        "shield_bash",
        "battle_cry",
        "whirlwind",
        "poisoned_dart",
        "dirty_trick",
        "smoke_bomb",
        "assassinate",
    }
)
QUEST_GOLD = 25


def _require_idle(session: Session, campaign_id: int) -> None:
    if (
        session.exec(
            select(ActionRequest.id)
            .where(ActionRequest.campaign_id == campaign_id)
            .where(ActionRequest.status.in_(["processing", "roll_required"]))
        ).first()
        is not None
        or session.exec(
            select(CampaignOpening.id)
            .where(CampaignOpening.campaign_id == campaign_id)
            .where(CampaignOpening.status == "processing")
        ).first()
        is not None
    ):
        raise ConflictError("Finish the current turn before changing party progression.")


def _restore_short_rest_uses(character: Character, resources: dict) -> None:
    fresh = normalise_resources(
        character.character_class, character.level, {"learned": resources.get("learned", [])}
    )
    uses = resources.setdefault("class_uses", {})
    for action_id, maximum in fresh.get("class_uses", {}).items():
        if action_id in SHORT_REST_ACTIONS:
            uses[action_id] = maximum


def rest_party(session: Session, campaign_id: int, kind: str, hit_dice: int) -> list[str]:
    campaign = playable_campaign(session, campaign_id)
    _require_idle(session, campaign_id)
    active = session.exec(
        select(Encounter)
        .where(Encounter.campaign_id == campaign_id)
        .where(Encounter.status == "active")
    ).first()
    if active:
        raise ConflictError("The party cannot rest during an active encounter.")
    characters = session.exec(select(Character).where(Character.campaign_id == campaign_id)).all()
    events: list[str] = []
    for character in characters:
        resources = normalise_resources(
            character.character_class, character.level, json.loads(character.resources_json)
        )
        if kind == "long":
            character.current_hp = character.max_hp
            refreshed = normalise_resources(
                character.character_class,
                character.level,
                {"learned": resources.get("learned", [])},
            )
            refreshed.update(
                {
                    "primary_ability": resources.get("primary_ability"),
                    "class_actions": resources.get(
                        "class_actions", CLASSES[character.character_class]["actions"]
                    ),
                    "hit_dice": character.level,
                }
            )
            # Supplies, coin and chosen abilities are not replaced by sleeping.
            for kept in ("kit_uses", "gold", "learned"):
                if kept in resources:
                    refreshed[kept] = resources[kept]
            resources = refreshed
            character.conditions_json = "[]"
            events.append(f"{character.name} completes a long rest.")
        else:
            _restore_short_rest_uses(character, resources)
            available = int(resources.get("hit_dice", character.level))
            spent = min(hit_dice, available) if 0 < character.current_hp < character.max_hp else 0
            if spent:
                hit_die = int(CLASSES[character.character_class]["hit_die"])
                healing = roll_formula(
                    f"{spent}d{hit_die}{ability_modifier(character.constitution) * spent:+d}"
                ).total
                recovered = min(character.max_hp - character.current_hp, max(0, healing))
                character.current_hp += recovered
                resources["hit_dice"] = available - spent
                events.append(
                    f"{character.name} spends {spent} hit dice and recovers {recovered} HP."
                )
        character.resources_json = json.dumps(resources)
        session.add(character)
    if not events:
        session.commit()
        return ["No injured party member could spend a hit die."]
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=" ".join(events)))
    campaign.updated_at = now_utc()
    session.add(campaign)
    session.commit()
    return events


def use_item(session: Session, campaign_id: int, character_id: int, item: str) -> list[str]:
    """Use a potion or healer's kit between fights."""
    campaign = playable_campaign(session, campaign_id)
    _require_idle(session, campaign_id)
    if session.exec(
        select(Encounter.id)
        .where(Encounter.campaign_id == campaign_id)
        .where(Encounter.status == "active")
    ).first():
        raise ConflictError("Use items through the combat actions during an encounter.")
    party = session.exec(
        select(Character).where(Character.campaign_id == campaign_id).order_by(Character.id)
    ).all()
    user = next((member for member in party if member.id == character_id), None)
    if not user:
        raise NotFoundError("Character not found.")
    inventory = json.loads(user.inventory_json)
    if item not in inventory:
        raise ConflictError(f"{user.name} has no {item}.")
    if item in POTIONS:
        if user.current_hp >= user.max_hp:
            raise ConflictError(f"{user.name} is already at full health.")
        healed = min(user.max_hp - user.current_hp, roll_formula(str(ITEMS[item]["heal"])).total)
        user.current_hp += healed
        event = f"{user.name} drinks a {item} and recovers {healed} HP."
    else:
        fallen = next((member for member in party if member.current_hp <= 0), None)
        hurt = fallen or next(
            (member for member in party if "wounded" in json.loads(member.conditions_json)), None
        )
        if not hurt:
            raise ConflictError("Nobody needs tending.")
        if fallen:
            fallen.current_hp = 1
            event = f"{user.name} gets {fallen.name} back up with 1 HP."
        else:
            conditions = [c for c in json.loads(hurt.conditions_json) if c != "wounded"]
            hurt.conditions_json = json.dumps(conditions)
            event = f"{user.name} treats {hurt.name}'s wounds."
        session.add(hurt)
    resources = json.loads(user.resources_json)
    spend_item(inventory, resources, item)
    user.inventory_json = json.dumps(inventory)
    user.resources_json = json.dumps(resources)
    session.add(user)
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=event))
    campaign.updated_at = now_utc()
    session.add(campaign)
    session.commit()
    return [event]


def ability_choices(character: Character) -> dict[str, object]:
    resources = json.loads(character.resources_json)
    learned = [a for a in resources.get("learned", []) if a in COMBAT_ACTIONS]
    owed = picks_owed(character.character_class, character.level, learned)
    return {
        "character_id": character.id,
        "picks": owed,
        "learned": learned,
        "options": [
            {
                "id": action_id,
                "label": COMBAT_ACTIONS[action_id]["label"],
                "kind": COMBAT_ACTIONS[action_id]["kind"],
                "spell_level": COMBAT_ACTIONS[action_id].get("spell_level"),
                "min_level": COMBAT_ACTIONS[action_id].get("min_level", 1),
            }
            for action_id in learnable_options(character.character_class, character.level, learned)
        ]
        if owed
        else [],
    }


def learn_ability(session: Session, campaign_id: int, character_id: int, action_id: str) -> str:
    campaign = playable_campaign(session, campaign_id)
    _require_idle(session, campaign_id)
    character = session.get(Character, character_id)
    if not character or character.campaign_id != campaign_id:
        raise NotFoundError("Character not found.")
    resources = normalise_resources(
        character.character_class, character.level, json.loads(character.resources_json)
    )
    learned = [a for a in resources.get("learned", []) if a in COMBAT_ACTIONS]
    if not picks_owed(character.character_class, character.level, learned):
        raise ConflictError(f"{character.name} has no ability to choose right now.")
    if action_id not in learnable_options(character.character_class, character.level, learned):
        raise ConflictError("That ability is not available to choose.")
    resources["learned"] = [*learned, action_id]
    resources = normalise_resources(character.character_class, character.level, resources)
    character.resources_json = json.dumps(resources)
    label = COMBAT_ACTIONS[action_id]["label"]
    event = f"{character.name} learns {label}."
    session.add(character)
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=event))
    campaign.updated_at = now_utc()
    session.add(campaign)
    session.commit()
    return event


def buy_item(session: Session, campaign_id: int, item: str) -> str:
    """Buy from a merchant in the current scene with the party's gold."""
    campaign = playable_campaign(session, campaign_id)
    _require_idle(session, campaign_id)
    if session.exec(
        select(Encounter.id)
        .where(Encounter.campaign_id == campaign_id)
        .where(Encounter.status == "active")
    ).first():
        raise ConflictError("Nobody is selling in the middle of a fight.")
    world = session.exec(select(WorldState).where(WorldState.campaign_id == campaign_id)).first()
    if not world or not merchant_nearby(
        world.current_location,
        world.scene_summary,
        json.loads(world.npcs_json),
        json.loads(world.facts_json),
    ):
        raise ConflictError("There is no merchant nearby.")
    leader = protagonist(session, campaign_id)
    if not leader:
        raise NotFoundError("Protagonist not found.")
    event = buy(session, leader, item)
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=event))
    campaign.updated_at = now_utc()
    session.add(campaign)
    session.commit()
    return event


def _next_quest(session: Session, campaign_id: int, milestone_points: int) -> Quest | None:
    """Offer the next milestone quest so the party can keep levelling.

    The campaign starts with a single quest, so without a follow-up the milestone total
    never passes 1 and levels 3-5 are unreachable.
    """
    if milestone_points >= max(LEVEL_THRESHOLDS.values()):
        return None
    if session.exec(
        select(Quest.id).where(Quest.campaign_id == campaign_id).where(Quest.status == "active")
    ).first():
        return None
    finished = len(session.exec(select(Quest.id).where(Quest.campaign_id == campaign_id)).all())
    world = session.exec(select(WorldState).where(WorldState.campaign_id == campaign_id)).first()
    objective = (world.active_objective if world else "").strip()
    if not objective or objective == "Establish the first scene.":
        objective = "Follow the consequences of what you have done and choose the next step."
    return Quest(
        campaign_id=campaign_id,
        title=f"Chapter {finished + 1}: The story continues",
        objective=objective,
        status="active",
        milestone_reward=1,
    )


def complete_quest(session: Session, campaign_id: int, quest_id: int) -> dict[str, object]:
    campaign = playable_campaign(session, campaign_id)
    _require_idle(session, campaign_id)
    quest = session.get(Quest, quest_id)
    if not quest or quest.campaign_id != campaign_id:
        raise NotFoundError("Quest not found.")
    if quest.status != "active":
        raise ConflictError("Only an active quest can be completed.")
    quest.status = "complete"
    quest.updated_at = now_utc()
    if not quest.reward_claimed:
        campaign.milestone_points += quest.milestone_reward
        quest.reward_claimed = True
    target_level = max(
        level
        for level, threshold in LEVEL_THRESHOLDS.items()
        if campaign.milestone_points >= threshold
    )
    levelled: list[str] = []
    for character in session.exec(
        select(Character).where(Character.campaign_id == campaign_id)
    ).all():
        resources = normalise_resources(
            character.character_class, character.level, json.loads(character.resources_json)
        )
        previous_level = character.level
        while character.level < target_level:
            character.level += 1
            gain = max(
                1,
                (int(CLASSES[character.character_class]["hit_die"]) // 2 + 1)
                + ability_modifier(character.constitution),
            )
            character.max_hp += gain
            character.current_hp += gain
            resources["hit_dice"] = int(resources.get("hit_dice", previous_level)) + 1
            if character.level == 4:
                primary = str(resources.get("primary_ability", "strength"))
                setattr(character, primary, min(20, int(getattr(character, primary)) + 2))
        resources = normalise_resources(character.character_class, character.level, resources)
        if character.role == "companion":  # companions choose for themselves
            learned = [a for a in resources.get("learned", []) if a in COMBAT_ACTIONS]
            while picks_owed(character.character_class, character.level, learned):
                options = learnable_options(character.character_class, character.level, learned)
                if not options:
                    break
                learned.append(options[0])
            resources["learned"] = learned
            resources = normalise_resources(character.character_class, character.level, resources)
        resources["class_actions"] = CLASSES[character.character_class]["actions"]
        character.resources_json = json.dumps(resources)
        session.add(character)
        if character.level > previous_level:
            levelled.append(character.name)
    campaign.updated_at = now_utc()
    session.add(quest)
    session.add(campaign)
    follow_up = _next_quest(session, campaign_id, campaign.milestone_points)
    notes = f"Quest completed: {quest.title}. Milestone total: {campaign.milestone_points}."
    leader = protagonist(session, campaign_id)
    if leader and quest.milestone_reward:
        gold = QUEST_GOLD * quest.milestone_reward
        add_gold(leader, gold)
        reward = f"{gold} gold"
        if give_item(leader, "healing potion"):
            reward += " and a healing potion"
        session.add(leader)
        notes += f" Reward: {reward}."
    if follow_up:
        session.add(follow_up)
        notes += f" New quest: {follow_up.title}."
    session.add(Turn(campaign_id=campaign_id, speaker="System", content=notes))
    session.commit()
    return {
        "quest_id": quest.id,
        "milestone_points": campaign.milestone_points,
        "level": target_level,
        "levelled_characters": levelled,
    }
