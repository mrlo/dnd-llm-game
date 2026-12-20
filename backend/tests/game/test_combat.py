from __future__ import annotations

import pytest
from sqlmodel import Session

from dndllm26.core.errors import ConflictError
from dndllm26.db.models import Character, Combatant, DiceRoll, Hero
from dndllm26.game.campaigns import create_campaign
from dndllm26.game.catalog import ABILITIES, build_hero_sheet
from dndllm26.game.combat import (
    apply_combat_roll,
    assess_combat,
    balanced_enemy_keys,
    encounter_detail,
    prepare_combat_action,
    start_encounter,
    _action_roll_formula,
    _combatants,
    _effective_defense,
)
import dndllm26.game.combat as combat_module


def test_mage_armor_and_restrained_modify_engine_calculations() -> None:
    combatant = Combatant(
        encounter_id=1,
        name="Wizard",
        side="party",
        lane="back",
        max_hp=8,
        current_hp=8,
        armor_class=12,
        dexterity_modifier=2,
        attack_bonus=5,
        conditions_json='["mage_armor", "restrained"]',
    )
    assert _effective_defense(combatant) == 13
    assert _action_roll_formula(combatant, {"kind": "attack"}) == "1d20+3"


def test_combat_action_applies_once_and_automates_round(engine) -> None:
    with Session(engine) as session:
        sheet = build_hero_sheet("Dwarf", "Fighter")
        hero = Hero(
            name="Borin",
            ancestry="Dwarf",
            character_class="Fighter",
            backstory="A steadfast guardian.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Combat test",
            setting="A ruined road",
            tone="heroic",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        encounter = start_encounter(session, campaign.id or 0, ["bandit"])
        detail = encounter_detail(session, campaign.id or 0)
        assert detail is not None
        actions = {item["id"]: item for item in detail["legal_actions"]}
        assert actions["second_wind"]["target_type"] == "self"
        assert "action_surge" not in actions
        target = next(item for item in detail["combatants"] if item["side"] == "enemy")
        pending, replayed = prepare_combat_action(
            session,
            campaign_id=campaign.id or 0,
            encounter_id=encounter.id or 0,
            idempotency_key="combat-action-1",
            action_id="weapon_attack",
            target_id=int(target["id"]),
            destination_lane=None,
        )
        assert replayed is False
        replay, replayed = prepare_combat_action(
            session,
            campaign_id=campaign.id or 0,
            encounter_id=encounter.id or 0,
            idempotency_key="combat-action-1",
            action_id="weapon_attack",
            target_id=int(target["id"]),
            destination_lane=None,
        )
        assert replay.id == pending.id
        assert replayed is True
        with pytest.raises(ConflictError, match="different combat action"):
            prepare_combat_action(
                session,
                campaign_id=campaign.id or 0,
                encounter_id=encounter.id or 0,
                idempotency_key="combat-action-1",
                action_id="dodge",
                target_id=None,
                destination_lane=None,
            )
        roll = DiceRoll(
            campaign_id=campaign.id or 0,
            pending_roll_id=pending.id,
            formula=pending.formula,
            rolls_json="[20]",
            modifier=5,
            total=25,
            dc=pending.dc,
            outcome="success",
            reason=pending.reason,
        )
        session.add(roll)
        session.flush()
        first_events = apply_combat_roll(session, pending.id or 0, roll)
        second_events = apply_combat_roll(session, pending.id or 0, roll)
        assert first_events == second_events
        assert any("hits Bandit" in event for event in first_events)
        refreshed = encounter_detail(session, campaign.id or 0)
        assert refreshed is not None
        assert refreshed["recent_events"][-len(first_events) :] == first_events


def test_defeating_the_last_enemy_ends_the_encounter(engine) -> None:
    with Session(engine) as session:
        sheet = build_hero_sheet("Dwarf", "Fighter")
        hero = Hero(
            name="Borin",
            ancestry="Dwarf",
            character_class="Fighter",
            backstory="A steadfast guardian.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Victory test",
            setting="A ruined road",
            tone="heroic",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        encounter = start_encounter(session, campaign.id or 0, ["bandit"])
        enemy = next(item for item in _combatants(session, encounter.id) if item.side == "enemy")
        enemy.current_hp = 1
        session.add(enemy)
        session.flush()
        pending, _ = prepare_combat_action(
            session,
            campaign_id=campaign.id or 0,
            encounter_id=encounter.id or 0,
            idempotency_key="finishing-blow",
            action_id="weapon_attack",
            target_id=enemy.id or 0,
            destination_lane=None,
        )
        roll = DiceRoll(
            campaign_id=campaign.id or 0,
            pending_roll_id=pending.id,
            formula=pending.formula,
            rolls_json="[20]",
            modifier=5,
            total=25,
            dc=pending.dc,
            outcome="success",
            reason=pending.reason,
        )
        session.add(roll)
        session.flush()
        events = apply_combat_roll(session, pending.id or 0, roll)
        assert "The party wins the encounter." in events
        session.refresh(encounter)
        assert encounter.status == "victory"
        detail = encounter_detail(session, campaign.id or 0)
        assert detail is not None
        assert detail["status"] == "victory"
        assert detail["legal_actions"] == []


def _campaign_with_companion(session: Session):
    sheet = build_hero_sheet("Dwarf", "Fighter")
    heroes = [
        Hero(
            name=name,
            ancestry="Dwarf",
            character_class="Fighter",
            backstory="A steadfast guardian.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        for name in ("Borin", "Dagna")
    ]
    session.add_all(heroes)
    session.flush()
    campaign = create_campaign(
        session,
        title="Companion test",
        setting="A ruined road",
        tone="heroic",
        protagonist_id=heroes[0].id or 0,
        companion_ids=[heroes[1].id or 0],
        lore_document_ids=[],
    )
    encounter = start_encounter(session, campaign.id or 0, ["bandit"])
    members = _combatants(session, encounter.id)
    enemy = next(item for item in members if item.side == "enemy")
    companion = next(
        item
        for item in members
        if item.side == "party"
        and (character := session.get(Character, item.character_id))
        and character.role != "protagonist"
    )
    protagonist = next(item for item in members if item.side == "party" and item is not companion)
    enemy.current_hp, enemy.defeated = 1, False
    companion.attack_bonus = 100
    session.add_all([enemy, companion, protagonist])
    return encounter, protagonist, companion, enemy


def test_companion_defeating_the_last_enemy_after_the_hero_ends_the_encounter(engine) -> None:
    with Session(engine) as session:
        encounter, protagonist, companion, enemy = _campaign_with_companion(session)
        # Order after the hero: enemy, then the companion acts last.
        protagonist.initiative, enemy.initiative, companion.initiative = 10, 9, 8
        session.add_all([protagonist, enemy, companion])
        session.flush()
        events: list[str] = []
        combat_module._run_automatic_turns(session, encounter, events)
        assert enemy.defeated is True
        assert "The party wins the encounter." in events
        assert encounter.status == "victory"


def test_companion_defeating_the_last_enemy_in_opening_turns_ends_the_encounter(engine) -> None:
    with Session(engine) as session:
        encounter, protagonist, companion, enemy = _campaign_with_companion(session)
        companion.initiative, protagonist.initiative, enemy.initiative = 20, 10, 5
        session.add_all([protagonist, enemy, companion])
        session.flush()
        events = combat_module.run_opening_turns(session, encounter)
        assert enemy.defeated is True
        assert "The party wins the encounter." in events
        assert encounter.status == "victory"


def test_non_hostile_model_enemy_proposal_does_not_start_combat() -> None:
    assert not assess_combat(
        "Talk to a nearby merchant",
        "The merchant lowers his voice and glances toward the guards.",
        model_enemy_keys=["goblin"] * 6,
    ).starts
    assert assess_combat(
        "Attack the goblin",
        "The goblin bares its teeth.",
        model_enemy_keys=["goblin"],
    ).starts


def test_committed_hostility_does_not_depend_on_model_candidates() -> None:
    known = (
        "Soldiers (mismatched armor)",
        "Soldier (mismatched armor, charging)",
        "Barmaid (grim expression)",
    )
    assessment = assess_combat("Engage the soldier", known_npcs=known)
    assert assessment.starts
    assert assessment.enemy_keys == ("bandit",)
    assert assessment.display_names == ("Soldier",)
    assert assessment.trigger == "player_commitment"


def test_explicit_role_target_becomes_display_identity_without_npc_memory() -> None:
    assessment = assess_combat("Attack the closest guard")
    assert assessment.starts
    assert assessment.enemy_keys == ("bandit",)
    assert assessment.display_names == ("Guard",)


def test_duel_is_limited_to_named_opponent() -> None:
    assessment = assess_combat(
        "Accept the one-on-one duel",
        model_enemy_keys=("bandit", "bandit", "cultist"),
        model_names=("Captain Rusk", "Guard", "Watcher"),
        known_npcs=("Captain Rusk (scarred guard captain)", "Guard", "Watcher"),
        context_text="Captain Rusk awaits the answer to his challenge.",
    )
    assert assessment.starts
    assert assessment.duel
    assert assessment.enemy_keys == ("bandit",)
    assert assessment.display_names == ("Captain Rusk",)


@pytest.mark.parametrize(
    "action",
    [
        "Draw my sword and warn the soldier.",
        "Challenge the soldier to a duel.",
        "Look for an opening to strike.",
        "Fight for the workers' rights.",
    ],
)
def test_preparatory_or_nonviolent_actions_remain_roleplay(action: str) -> None:
    assert not assess_combat(action, known_npcs=("Soldier",)).starts


def test_npc_attack_in_narration_starts_combat_without_model_candidate() -> None:
    assessment = assess_combat(
        "Try to reason with the soldier",
        "The soldier rejects the appeal and lunges at Mira with his spear.",
        known_npcs=("Soldier (mismatched armor)",),
    )
    assert assessment.starts
    assert assessment.trigger == "npc_attack"
    assert assessment.display_names == ("Soldier",)


def test_solo_level_one_threat_budget_limits_enemy_count(engine) -> None:
    with Session(engine) as session:
        sheet = build_hero_sheet("Human", "Rogue")
        hero = Hero(
            name="Solo",
            ancestry="Human",
            character_class="Rogue",
            backstory="Alone.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Solo",
            setting="Road",
            tone="tense",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        assert balanced_enemy_keys(session, campaign.id or 0, ["goblin"] * 6) == ["goblin"] * 2
        assert balanced_enemy_keys(session, campaign.id or 0, ["goblin"]) == ["goblin"]
        assert balanced_enemy_keys(session, campaign.id or 0, ["ogre", "ogre"]) == ["bandit"]
        encounter = start_encounter(session, campaign.id or 0, ["bandit"] * 3)
        foes = [item for item in _combatants(session, encounter.id) if item.side == "enemy"]
        assert [(item.max_hp, item.damage_formula) for item in foes] == [(5, "1d4")] * 2


def test_encounter_preserves_named_npc_identity(engine) -> None:
    with Session(engine) as session:
        sheet = build_hero_sheet("Human", "Fighter")
        hero = Hero(
            name="Mira Voss",
            ancestry="Human",
            character_class="Fighter",
            backstory="A vigilant guardian.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Named foe",
            setting="A guarded road",
            tone="tense",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        encounter = start_encounter(
            session,
            campaign.id or 0,
            ["bandit"],
            ["Captain Rusk"],
        )
        detail = encounter_detail(session, campaign.id or 0)
        assert detail is not None
        enemies = [item for item in detail["combatants"] if item["side"] == "enemy"]
        assert encounter.name == "Conflict with Captain Rusk"
        assert enemies[0]["name"] == "Captain Rusk"


def test_encounter_resolves_enemies_ahead_of_hero_in_initiative(engine, monkeypatch) -> None:
    rolls = iter((1, 20))

    class FixedInitiative:
        def randint(self, _minimum: int, _maximum: int) -> int:
            return next(rolls)

    monkeypatch.setattr(combat_module, "SystemRandom", FixedInitiative)
    with Session(engine) as session:
        sheet = build_hero_sheet("Human", "Fighter")
        hero = Hero(
            name="Mira Voss",
            ancestry="Human",
            character_class="Fighter",
            backstory="A vigilant guardian.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Initiative test",
            setting="A tavern duel",
            tone="tense",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        opening_events: list[str] = []
        start_encounter(
            session,
            campaign.id or 0,
            ["bandit"],
            ["Soldier"],
            opening_events,
        )
        detail = encounter_detail(session, campaign.id or 0)
        assert detail is not None
        assert detail["current_combatant_id"] == detail["protagonist_combatant_id"]
        assert opening_events


def test_explicit_enemy_is_not_replaced_by_unrelated_scene_npc() -> None:
    assessment = assess_combat(
        "I attack the goblin.",
        known_npcs=("Lantern keeper",),
        context_text="The lantern keeper sits near the gate.",
        model_enemy_keys=("goblin",),
        model_names=("Goblin",),
    )
    assert assessment.enemy_keys == ("goblin",)
    assert assessment.display_names == ("Goblin",)
