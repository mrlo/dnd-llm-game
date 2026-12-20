"""Class abilities, death saves and the enemy budget."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlmodel import Session

from dndllm26.core.errors import ModelResponseError

from dndllm26.db.models import Character, Combatant, DiceRoll, Encounter, Hero
from dndllm26.game import combat as combat_module
from dndllm26.game.campaigns import create_campaign
from dndllm26.game.catalog import ABILITIES, build_hero_sheet
from dndllm26.game.combat import (
    CombatAssessment,
    apply_combat_roll,
    encounter_detail,
    hold_back_note,
    limit_to_budget,
    prepare_combat_action,
    start_encounter,
)
from dndllm26.game.dice import RollResult
from dndllm26.game.types import WorldSnapshot
from dndllm26.game.world import analyse_world_update


def _fight(session: Session, character_class: str):
    sheet = build_hero_sheet("Human", character_class)
    hero = Hero(
        name="Vale",
        ancestry="Human",
        character_class=character_class,
        backstory="Tested.",
        **{ability: sheet[ability] for ability in ABILITIES},
        max_hp=sheet["max_hp"],
        armor_class=sheet["armor_class"],
        speed=sheet["speed"],
    )
    session.add(hero)
    session.flush()
    campaign = create_campaign(
        session,
        title="Abilities",
        setting="A yard",
        tone="heroic",
        protagonist_id=hero.id or 0,
        companion_ids=[],
        lore_document_ids=[],
    )
    encounter = start_encounter(session, campaign.id or 0, ["bandit"])
    members = combat_module._combatants(session, encounter.id)
    actor = next(item for item in members if item.side == "party")
    enemy = next(item for item in members if item.side == "enemy")
    # Keep the fight going and the hero alive whatever the dice do.
    actor.current_hp = actor.max_hp = 200
    enemy.current_hp = enemy.max_hp = 200
    enemy.lane = "front"
    encounter.status = "active"
    session.add_all([actor, enemy, encounter])
    session.commit()
    return campaign, encounter, actor, enemy


def _act(session, campaign, encounter, action_id, target=None, key="k", natural=15):
    pending, _ = prepare_combat_action(
        session,
        campaign_id=campaign.id or 0,
        encounter_id=encounter.id or 0,
        idempotency_key=f"ability-{action_id}-{key}",
        action_id=action_id,
        target_id=target.id if target else None,
        destination_lane=None,
    )
    roll = DiceRoll(
        campaign_id=campaign.id or 0,
        pending_roll_id=pending.id,
        formula=pending.formula,
        rolls_json=json.dumps([natural]),
        modifier=0,
        total=natural,
        dc=pending.dc,
        outcome="success" if natural >= pending.dc else "failure",
        reason=pending.reason,
    )
    pending.status = "resolved"
    session.add_all([roll, pending])
    session.flush()
    events = apply_combat_roll(session, pending.id or 0, roll)
    return pending, events


def test_bardic_inspiration_boosts_the_next_attack_once(engine) -> None:
    with Session(engine) as session:
        campaign, encounter, actor, enemy = _fight(session, "Bard")
        _act(session, campaign, encounter, "bardic_inspiration")
        session.refresh(actor)
        assert "inspired" in json.loads(actor.conditions_json)
        plain = actor.attack_bonus
        pending, _ = _act(session, campaign, encounter, "weapon_attack", enemy)
        assert pending.formula == f"1d20{plain + 2:+d}"
        session.refresh(actor)
        assert "inspired" not in json.loads(actor.conditions_json)


def test_faerie_fire_makes_the_target_easier_to_hit(engine) -> None:
    with Session(engine) as session:
        campaign, encounter, _, enemy = _fight(session, "Bard")
        _act(session, campaign, encounter, "faerie_fire", enemy)
        pending, _ = _act(session, campaign, encounter, "weapon_attack", enemy)
        assert pending.dc == enemy.armor_class - 2


def test_spell_attacks_use_the_casting_ability(engine) -> None:
    with Session(engine) as session:
        campaign, encounter, actor, enemy = _fight(session, "Wizard")
        character = session.get(Character, actor.character_id)
        assert character is not None
        pending, _ = _act(session, campaign, encounter, "fire_bolt", enemy)
        assert pending.formula == f"1d20{(character.intelligence - 10) // 2 + 2:+d}"


def test_sneak_attack_adds_to_the_weapon_hit(engine, monkeypatch) -> None:
    with Session(engine) as session:
        campaign, encounter, _, enemy = _fight(session, "Rogue")
        rolled: list[str] = []

        def fake(formula, random_source=None):
            rolled.append(formula)
            return RollResult(formula, (1,), 0, 1)

        monkeypatch.setattr(combat_module, "roll_formula", fake)
        _act(session, campaign, encounter, "sneak_attack", enemy)
        assert rolled[:2] == ["1d8+3", "1d6"]


def test_front_line_blocks_melee_on_the_back_line_from_either_lane(engine) -> None:
    with Session(engine) as session:
        campaign, encounter, actor, enemy = _fight(session, "Fighter")
        other = Combatant(
            encounter_id=encounter.id,
            name="Archer",
            side="enemy",
            lane="back",
            initiative=1,
            max_hp=9,
            current_hp=9,
            armor_class=10,
            dexterity_modifier=0,
            attack_bonus=0,
            damage_formula="1d4",
        )
        actor.lane = "back"
        session.add_all([actor, other])
        session.commit()
        with pytest.raises(Exception, match="blocks that melee"):
            _act(session, campaign, encounter, "weapon_attack", other)


@pytest.mark.parametrize(
    ("naturals", "status", "hp_at_least"),
    [([12, 12, 12], "defeat", 1), ([2, 2, 2], "defeat", 1), ([20], "active", 1)],
)
def test_death_save_outcomes(engine, monkeypatch, naturals, status, hp_at_least) -> None:
    with Session(engine) as session:
        campaign, encounter, actor, _ = _fight(session, "Fighter")
        monkeypatch.setattr(
            combat_module, "roll_formula", lambda f, random_source=None: RollResult(f, (1,), 0, 1)
        )
        actor.current_hp = 0
        session.add(actor)
        session.commit()
        for index, natural in enumerate(naturals):
            _act(session, campaign, encounter, "death_save", key=str(index), natural=natural)
        stored = session.get(Encounter, encounter.id)
        assert stored is not None and stored.status == status
        session.refresh(actor)
        assert actor.current_hp >= hp_at_least


def test_weapon_damage_follows_the_ability_score(engine) -> None:
    with Session(engine) as session:
        _, _, actor, _ = _fight(session, "Wizard")
        character = session.get(Character, actor.character_id)
        assert character is not None
        modifier = (character.strength - 10) // 2
        assert actor.damage_formula == (f"1d8{modifier:+d}" if modifier else "1d8")


def test_extra_enemies_already_narrated_are_explained(engine) -> None:
    with Session(engine) as session:
        campaign, _, _, _ = _fight(session, "Fighter")
        three = CombatAssessment(
            starts=True,
            enemy_keys=("bandit",) * 3,
            display_names=("Guard 1", "Guard 2", "Guard 3"),
        )
        limited = limit_to_budget(session, campaign.id or 0, three)
        note = hold_back_note(three, limited)
        assert note == "Only Guard 1 and Guard 2 step in to fight; the others hang back."
        assert hold_back_note(limited, limited) == ""


def test_enemy_budget_is_settled_before_narration(engine) -> None:
    with Session(engine) as session:
        campaign, encounter, _, _ = _fight(session, "Fighter")
        two_guards = CombatAssessment(
            starts=True,
            enemy_keys=("bandit", "bandit"),
            display_names=("Guard 1", "Guard 2"),
        )
        ogres = CombatAssessment(
            starts=True, enemy_keys=("ogre", "ogre"), display_names=("Brute 1", "Brute 2")
        )
        assert limit_to_budget(session, campaign.id or 0, two_guards).enemy_keys == ("bandit",) * 2
        assert limit_to_budget(session, campaign.id or 0, ogres).enemy_keys == ("bandit",)
        assert encounter_detail(session, campaign.id or 0) is not None


@pytest.mark.parametrize("combat_outcome", ["", "victory"])
def test_choices_from_before_a_fight_are_not_reused(combat_outcome) -> None:
    class Offline:
        utility_model = "x"

        async def chat_structured(self, *args, **kwargs):
            raise ModelResponseError("offline")

    current = WorldSnapshot(
        current_location="Yard",
        active_objective="Get past the guard",
        scene_summary="A guard blocks the gate.",
        choices=("Attack the guard.",),
        facts=(),
        npcs=(),
    )
    update = asyncio.run(
        analyse_world_update(
            Offline(), "The yard falls quiet.", current, combat_outcome=combat_outcome
        )
    )
    assert ("Attack the guard." in update.choices) is (combat_outcome == "")
