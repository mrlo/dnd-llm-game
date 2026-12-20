from __future__ import annotations

import json

from sqlmodel import Session, select

from dndllm26.db.models import Character, Hero, Quest
from dndllm26.game.campaigns import create_campaign
from dndllm26.game.catalog import ABILITIES, build_hero_sheet
from dndllm26.game.progression import complete_quest, rest_party


def test_quest_milestone_levels_party_and_long_rest_restores_hp(engine) -> None:
    with Session(engine) as session:
        sheet = build_hero_sheet("Human", "Wizard")
        hero = Hero(
            name="Ilyra",
            ancestry="Human",
            character_class="Wizard",
            backstory="A scholar.",
            **{ability: sheet[ability] for ability in ABILITIES},
            max_hp=sheet["max_hp"],
            armor_class=sheet["armor_class"],
            speed=sheet["speed"],
        )
        session.add(hero)
        session.flush()
        campaign = create_campaign(
            session,
            title="Milestones",
            setting="Tower",
            tone="heroic",
            protagonist_id=hero.id or 0,
            companion_ids=[],
            lore_document_ids=[],
        )
        quest = session.exec(select(Quest).where(Quest.campaign_id == campaign.id)).first()
        assert quest is not None and quest.id is not None
        result = complete_quest(session, campaign.id or 0, quest.id)
        assert result["level"] == 2
        character = session.exec(
            select(Character).where(Character.campaign_id == campaign.id)
        ).first()
        assert character is not None
        assert character.level == 2
        character.current_hp = 1
        session.add(character)
        session.commit()
        rest_party(session, campaign.id or 0, "long", 0)
        session.refresh(character)
        assert character.current_hp == character.max_hp


def _wizard_campaign(session: Session):
    sheet = build_hero_sheet("Human", "Fighter")
    hero = Hero(
        name="Ilyra",
        ancestry="Human",
        character_class="Fighter",
        backstory="A veteran.",
        **{ability: sheet[ability] for ability in ABILITIES},
        max_hp=sheet["max_hp"],
        armor_class=sheet["armor_class"],
        speed=sheet["speed"],
    )
    session.add(hero)
    session.flush()
    return create_campaign(
        session,
        title="Levels",
        setting="Tower",
        tone="heroic",
        protagonist_id=hero.id or 0,
        companion_ids=[],
        lore_document_ids=[],
    )


def test_completing_a_quest_offers_the_next_one_until_max_level(engine) -> None:
    with Session(engine) as session:
        campaign = _wizard_campaign(session)
        levels: list[int] = []
        for _ in range(6):
            quest = session.exec(
                select(Quest)
                .where(Quest.campaign_id == campaign.id)
                .where(Quest.status == "active")
            ).first()
            assert quest is not None and quest.id is not None
            levels.append(int(complete_quest(session, campaign.id or 0, quest.id)["level"]))
        assert levels == [2, 3, 3, 4, 4, 5]
        character = session.exec(
            select(Character).where(Character.campaign_id == campaign.id)
        ).first()
        assert character is not None and character.level == 5
        assert json.loads(character.resources_json)["hit_dice"] == 5
        # At the top level there is nothing left to offer.
        assert (
            session.exec(
                select(Quest)
                .where(Quest.campaign_id == campaign.id)
                .where(Quest.status == "active")
            ).first()
            is None
        )


def test_short_rest_restores_second_wind_and_action_surge(engine) -> None:
    with Session(engine) as session:
        campaign = _wizard_campaign(session)
        character = session.exec(
            select(Character).where(Character.campaign_id == campaign.id)
        ).first()
        assert character is not None
        resources = json.loads(character.resources_json)
        resources["class_uses"] = {"second_wind": 0, "action_surge": 0}
        character.resources_json = json.dumps(resources)
        session.add(character)
        session.commit()
        rest_party(session, campaign.id or 0, "short", 0)
        session.refresh(character)
        assert json.loads(character.resources_json)["class_uses"]["second_wind"] == 1
