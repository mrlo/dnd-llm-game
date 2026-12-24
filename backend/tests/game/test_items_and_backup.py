"""Loot and gold, the shop, narrator grants, chosen abilities, new enemies and campaign restore."""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session, select

from dndllm26.core.errors import ConflictError, ValidationError
from dndllm26.db.models import Campaign, Character, Encounter, Hero, Quest, Turn, WorldState
from dndllm26.game import combat as combat_module
from dndllm26.game.backup import restore_campaign
from dndllm26.game.campaigns import campaign_detail, create_campaign
from dndllm26.game.catalog import (
    COMBAT_ACTIONS,
    ENEMIES,
    LEARNABLE,
    ABILITIES,
    build_hero_sheet,
    learnable_options,
    picks_owed,
)
from dndllm26.game.combat import balanced_enemy_keys, start_encounter
from dndllm26.game.inventory import (
    ITEMS,
    apply_narrator_grants,
    award_loot,
    gold_of,
    merchant_nearby,
    protagonist,
)
from dndllm26.game.progression import (
    ability_choices,
    buy_item,
    complete_quest,
    learn_ability,
    rest_party,
)


def _hero(session: Session, name: str, character_class: str) -> Hero:
    sheet = build_hero_sheet("Human", character_class)
    hero = Hero(
        name=name,
        ancestry="Human",
        character_class=character_class,
        backstory="Tested.",
        inventory_json=json.dumps(sheet["inventory"]),
        **{ability: sheet[ability] for ability in ABILITIES},
        max_hp=sheet["max_hp"],
        armor_class=sheet["armor_class"],
        speed=sheet["speed"],
    )
    session.add(hero)
    session.flush()
    return hero


def _campaign(session: Session, *classes: str) -> Campaign:
    heroes = [_hero(session, f"{kind}-{i}", kind) for i, kind in enumerate(classes)]
    campaign = create_campaign(
        session,
        title="Gold",
        setting="A road",
        tone="heroic",
        protagonist_id=heroes[0].id or 0,
        companion_ids=[hero.id or 0 for hero in heroes[1:]],
        lore_document_ids=[],
    )
    session.commit()
    return campaign


def _level_to(session: Session, campaign: Campaign, level: int) -> None:
    for character in session.exec(select(Character).where(Character.campaign_id == campaign.id)):
        character.level = level
        session.add(character)
    session.commit()


def test_every_learnable_ability_exists_and_every_enemy_has_a_lane() -> None:
    for options in LEARNABLE.values():
        assert all(action in COMBAT_ACTIONS for action in options)
    assert len(ENEMIES) >= 18
    assert all(data["lane"] in {"front", "back"} for data in ENEMIES.values())


def test_a_won_fight_pays_gold_to_the_party_purse(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Fighter")
        encounter = start_encounter(session, campaign.id or 0, ["bandit"])
        enemies = [i for i in combat_module._combatants(session, encounter.id) if i.side == "enemy"]
        message = award_loot(session, campaign.id or 0, enemies)
        session.commit()
        assert "gold" in message
        assert gold_of(protagonist(session, campaign.id or 0)) >= 6


def test_potions_are_capped_at_what_a_hero_can_carry(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Fighter")
        leader = protagonist(session, campaign.id or 0)
        assert leader is not None
        leader.inventory_json = json.dumps(["healing potion"] * ITEMS["healing potion"]["carry"])
        session.add(leader)
        session.commit()
        events = apply_narrator_grants(session, campaign.id or 0, ["healing potion"], 0)
        assert events == []


def test_narrator_grants_are_validated_and_capped(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Wizard")
        events = apply_narrator_grants(
            session, campaign.id or 0, ["healing potion", "greater healing potion"], 9_999
        )
        session.commit()
        leader = protagonist(session, campaign.id or 0)
        assert leader is not None
        assert json.loads(leader.inventory_json).count("healing potion") == 1
        assert "greater healing potion" not in json.loads(leader.inventory_json)
        assert gold_of(leader) == 30
        assert events and "receives" in events[0]


def test_the_shop_needs_a_merchant_and_the_gold(engine) -> None:
    assert merchant_nearby("Market square", "", [])
    assert merchant_nearby("Road", "A peddler waves.", [])
    assert not merchant_nearby("Dark forest", "Wolves howl.", ["Hunter"])
    with Session(engine) as session:
        campaign = _campaign(session, "Wizard")
        campaign_id = campaign.id or 0
        with pytest.raises(ConflictError, match="no merchant"):
            buy_item(session, campaign_id, "healing potion")
        state = session.exec(select(WorldState).where(WorldState.campaign_id == campaign_id)).one()
        state.current_location = "Harbour market"
        session.add(state)
        session.commit()
        with pytest.raises(ConflictError, match="costs 50"):
            buy_item(session, campaign_id, "healing potion")
        leader = protagonist(session, campaign_id)
        assert leader is not None
        leader.resources_json = json.dumps({**json.loads(leader.resources_json), "gold": 120})
        session.add(leader)
        session.commit()
        buy_item(session, campaign_id, "healing potion")
        session.refresh(leader)
        assert gold_of(leader) == 70
        assert "healing potion" in json.loads(leader.inventory_json)
        with pytest.raises(ConflictError, match="beyond"):
            buy_item(session, campaign_id, "greater healing potion")
        detail = campaign_detail(session, campaign_id, turn_limit=20)
        assert detail["gold"] == 70
        assert detail["shop"]["open"] is True


def test_quest_rewards_include_gold_and_a_potion(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Wizard")
        quest = session.exec(select(Quest).where(Quest.campaign_id == campaign.id)).first()
        assert quest is not None
        complete_quest(session, campaign.id or 0, quest.id or 0)
        leader = protagonist(session, campaign.id or 0)
        assert leader is not None
        assert gold_of(leader) == 25
        assert "healing potion" in json.loads(leader.inventory_json)


def test_gold_and_chosen_abilities_survive_a_long_rest(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Fighter")
        campaign_id = campaign.id or 0
        _level_to(session, campaign, 2)
        leader = protagonist(session, campaign_id)
        assert leader is not None
        leader.resources_json = json.dumps({**json.loads(leader.resources_json), "gold": 77})
        session.add(leader)
        session.commit()
        learn_ability(session, campaign_id, leader.id or 0, "power_strike")
        rest_party(session, campaign_id, "long", 0)
        session.refresh(leader)
        resources = json.loads(leader.resources_json)
        assert resources["gold"] == 77
        assert resources["learned"] == ["power_strike"]
        assert resources["class_uses"]["power_strike"] == 2


def test_a_hero_picks_one_ability_per_level_gained(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Wizard")
        campaign_id = campaign.id or 0
        leader = protagonist(session, campaign_id)
        assert leader is not None
        assert not ability_choices(leader)["picks"]
        with pytest.raises(ConflictError, match="no ability"):
            learn_ability(session, campaign_id, leader.id or 0, "thunderwave")
        _level_to(session, campaign, 2)
        session.refresh(leader)
        choices = ability_choices(leader)
        assert choices["picks"] == 1
        offered = {item["id"] for item in choices["options"]}
        assert "thunderwave" in offered
        assert "hold_person" not in offered  # needs level 3
        with pytest.raises(ConflictError, match="not available"):
            learn_ability(session, campaign_id, leader.id or 0, "hold_person")
        learn_ability(session, campaign_id, leader.id or 0, "thunderwave")
        session.refresh(leader)
        assert ability_choices(leader)["picks"] == 0
        assert "thunderwave" in json.loads(leader.resources_json)["learned"]
        assert picks_owed("Wizard", 3, ["thunderwave"]) == 1
        assert "thunderwave" not in learnable_options("Wizard", 3, ["thunderwave"])


def test_companions_choose_their_own_abilities_on_level_up(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Fighter", "Bard")
        quest = session.exec(select(Quest).where(Quest.campaign_id == campaign.id)).first()
        assert quest is not None
        complete_quest(session, campaign.id or 0, quest.id or 0)
        bard = session.exec(
            select(Character)
            .where(Character.campaign_id == campaign.id)
            .where(Character.role == "companion")
        ).one()
        assert bard.level == 2
        assert len(json.loads(bard.resources_json)["learned"]) == 1


def test_a_learned_spell_shows_up_as_a_legal_combat_action(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Wizard")
        campaign_id = campaign.id or 0
        _level_to(session, campaign, 2)
        leader = protagonist(session, campaign_id)
        assert leader is not None
        learn_ability(session, campaign_id, leader.id or 0, "thunderwave")
        encounter = start_encounter(session, campaign_id, ["bandit"])
        members = combat_module._combatants(session, encounter.id)
        actor = next(item for item in members if item.character_id == leader.id)
        order = sorted(members, key=lambda item: (-item.initiative, item.id))
        encounter.turn_index = order.index(actor)
        session.add(encounter)
        session.commit()
        detail = combat_module.encounter_detail(session, campaign_id)
        assert detail is not None
        assert "thunderwave" in {item["id"] for item in detail["legal_actions"]}


def test_tougher_enemies_unlock_as_the_party_levels(engine) -> None:
    with Session(engine) as session:
        campaign = _campaign(session, "Fighter")
        campaign_id = campaign.id or 0
        assert balanced_enemy_keys(session, campaign_id, ["ghoul"]) == ["bandit"]
        _level_to(session, campaign, 3)
        assert balanced_enemy_keys(session, campaign_id, ["ghoul"]) == ["ghoul"]
        assert balanced_enemy_keys(session, campaign_id, ["wight"]) == ["bandit"]


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("a dire wolf", "dire_wolf"),
        ("the giant spiders", "giant_spider"),
        ("two zombies", "zombie"),
        ("the watchman", "guard"),
        ("an archer", "archer"),
    ],
)
def test_foes_are_matched_to_the_right_stat_block(name: str, key: str) -> None:
    assert combat_module._enemy_template(name) == key


def test_restore_rebuilds_a_campaign_from_its_export(engine) -> None:
    from dndllm26.api.routes.campaigns import export_campaign

    with Session(engine) as session:
        campaign = _campaign(session, "Fighter", "Cleric")
        campaign_id = campaign.id or 0
        leader = protagonist(session, campaign_id)
        assert leader is not None
        leader.resources_json = json.dumps({**json.loads(leader.resources_json), "gold": 42})
        session.add(leader)
        session.add(Turn(campaign_id=campaign_id, speaker="DM", content="The road bends north."))
        start_encounter(session, campaign_id, ["bandit"])
        session.commit()
        exported = json.loads(export_campaign(campaign_id, session).body)

        restored = restore_campaign(session, exported)
        assert restored.id != campaign_id
        assert restored.title.endswith("(restored)")
        new_leader = protagonist(session, restored.id or 0)
        assert new_leader is not None and gold_of(new_leader) == 42
        party = session.exec(select(Character).where(Character.campaign_id == restored.id)).all()
        assert len(party) == 2
        turns = session.exec(select(Turn).where(Turn.campaign_id == restored.id)).all()
        assert any(turn.content == "The road bends north." for turn in turns)
        active = session.exec(
            select(Encounter)
            .where(Encounter.campaign_id == restored.id)
            .where(Encounter.status == "active")
        ).all()
        assert len(active) == 1
        # the original is untouched
        assert gold_of(protagonist(session, campaign_id)) == 42


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update(schema_version=99),
        lambda data: data.pop("campaign"),
        lambda data: data.update(characters=[]),
        lambda data: data["characters"][0].update(resources_json="not json"),
        lambda data: data["characters"][0].update(level=50),
        lambda data: data.update(turns="nope"),
    ],
)
def test_restore_rejects_files_that_are_not_valid_backups(engine, mutate) -> None:
    from dndllm26.api.routes.campaigns import export_campaign

    with Session(engine) as session:
        campaign = _campaign(session, "Fighter")
        data = json.loads(export_campaign(campaign.id or 0, session).body)
        mutate(data)
        before = len(session.exec(select(Campaign)).all())
        with pytest.raises(ValidationError):
            restore_campaign(session, data)
        session.rollback()
        assert len(session.exec(select(Campaign)).all()) == before
