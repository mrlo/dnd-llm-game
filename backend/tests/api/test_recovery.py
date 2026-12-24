"""Failures that used to leave a campaign stuck or saving stale state."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session, select

from dndllm26.api.routes import play as play_routes
from dndllm26.api.sse import GuardedStreamingResponse
from dndllm26.db.models import ActionRequest, Character, Combatant
from dndllm26.game.combat import start_encounter
from dndllm26.game.dice import RollResult
from dndllm26.game.play import (
    create_pending_roll,
    mark_request_failed,
    persist_narrative,
    prepare_action,
    prepare_roll_resolution,
)
from dndllm26.game.schemas import fallback_roll_decision
from dndllm26.game.types import WorldUpdate
from dndllm26.main import create_app


def _campaign(client: TestClient) -> int:
    hero = client.get("/api/heroes").json()[0]
    response = client.post(
        "/api/campaigns",
        json={
            "title": "Recovery",
            "setting": "A quiet testing ground.",
            "tone": "hopeful",
            "protagonist_id": hero["id"],
            "companion_ids": [],
            "lore_document_ids": [],
        },
    )
    campaign_id = int(response.json()["id"])
    return campaign_id


def _finish_opening(app, campaign_id: int) -> None:
    from dndllm26.db.models import CampaignOpening

    with Session(app.state.resources.engine) as session:
        opening = session.exec(
            select(CampaignOpening).where(CampaignOpening.campaign_id == campaign_id)
        ).one()
        opening.status = "complete"
        session.add(opening)
        session.commit()


def test_roll_retry_with_a_new_key_does_not_lock_the_campaign(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        _finish_opening(app, campaign_id)
        with Session(app.state.resources.engine) as session:
            action = prepare_action(
                session,
                campaign_id=campaign_id,
                idempotency_key="action-key-1",
                action="I search the room",
            )
            pending = create_pending_roll(
                session,
                request_id=action.request_id,
                decision=fallback_roll_decision("I search the room"),
            )
            first = prepare_roll_resolution(
                session,
                campaign_id=campaign_id,
                pending_roll_id=pending.id,
                idempotency_key="roll-key-one",
            )
            mark_request_failed(
                session,
                request_id=first.request_id,
                code="model_response",
                message="narration failed",
                retryable=True,
            )
            second = prepare_roll_resolution(
                session,
                campaign_id=campaign_id,
                pending_roll_id=pending.id,
                idempotency_key="roll-key-two",
            )
            assert second.request_id == first.request_id
            assert second.dice_roll == first.dice_roll
            persist_narrative(
                session,
                request_id=second.request_id,
                dm_text="You find a key.",
                world_update=WorldUpdate(
                    location="Room",
                    objective="Leave",
                    summary="Found it.",
                    choices=("Leave",),
                    facts=(),
                    npcs=(),
                ),
            )
            session.commit()
            following = prepare_action(
                session,
                campaign_id=campaign_id,
                idempotency_key="action-key-2",
                action="I leave",
            )
            assert following.request_id != action.request_id
            leftovers = session.exec(
                select(ActionRequest).where(ActionRequest.retryable.is_(True))
            ).all()
            assert leftovers == []


def test_roll_narration_uses_the_state_after_defeat_recovery(settings, monkeypatch) -> None:
    seen: list[str] = []
    real_builder = play_routes.build_roll_resolution_prompt

    def spy(context, *args, **kwargs):
        seen.append(context.world.current_location)
        return real_builder(context, *args, **kwargs)

    async def narrate(*args, **kwargs):
        yield "The world goes dark."

    monkeypatch.setattr(play_routes, "build_roll_resolution_prompt", spy)
    monkeypatch.setattr(play_routes, "bounded_narration", narrate)
    monkeypatch.setattr(
        "dndllm26.game.play.roll_formula",
        lambda formula, random_source=None: RollResult(formula, (2,), 0, 2),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        with Session(app.state.resources.engine) as session:
            encounter = start_encounter(session, campaign_id, ["bandit"])
            hero = session.exec(
                select(Combatant)
                .where(Combatant.encounter_id == encounter.id)
                .where(Combatant.side == "party")
            ).one()
            hero.current_hp = 0
            hero.death_failures = 2
            session.add(hero)
            session.commit()
            encounter_id = int(encounter.id or 0)
        response = client.post(
            f"/api/campaigns/{campaign_id}/encounters/{encounter_id}/actions/stream",
            json={"action_id": "death_save"},
            headers={"Idempotency-Key": "death-save-1"},
        )
        assert response.status_code == 200
        detail = client.get(f"/api/campaigns/{campaign_id}").json()
        client.post(
            f"/api/campaigns/{campaign_id}/rolls/{detail['pending_roll']['id']}/resolve/stream",
            headers={"Idempotency-Key": "death-save-roll"},
        )
        assert seen == ["A place of recovery"]


def test_abandoned_stream_releases_the_campaign(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        _finish_opening(app, campaign_id)
        resources = app.state.resources
        with Session(resources.engine) as session:
            action = prepare_action(
                session,
                campaign_id=campaign_id,
                idempotency_key="abandoned-1",
                action="I wait",
            )
        started = False

        async def events():
            nonlocal started
            started = True
            yield "never sent"

        response = GuardedStreamingResponse(
            events(),
            on_close=lambda: play_routes._release_if_processing(resources, action.request_id),
        )

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            raise OSError("client went away")

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        try:
            asyncio.run(response(scope, receive, send))
        except Exception:
            pass
        assert started is False
        with Session(resources.engine) as session:
            stored = session.get(ActionRequest, action.request_id)
            assert stored is not None
            assert (stored.status, stored.retryable) == ("interrupted", True)


def test_hero_patch_keeps_omitted_fields_and_rebuilds_only_on_rule_changes(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/heroes",
            json={
                "name": "Nox",
                "ancestry": "Human",
                "character_class": "Fighter",
                "backstory": "Keeps watch.",
                "inventory": ["lantern"],
            },
        ).json()
        url = f"/api/heroes/{created['id']}"
        abilities = ("strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma")

        renamed = client.patch(url, json={"name": "Nyx"})
        assert renamed.status_code == 200
        body = renamed.json()
        assert body["inventory_json"] == created["inventory_json"]
        assert body["backstory"] == "Keeps watch."
        assert [body[a] for a in abilities] == [created[a] for a in abilities]

        # The editor resends the old scores when only the class changes.
        payload = {"name": "Nyx", "character_class": "Wizard"}
        payload.update({a: created[a] for a in abilities})
        changed = client.patch(url, json=payload).json()
        fresh = client.post("/api/heroes", json={"name": "Ref", "character_class": "Wizard"}).json()
        assert [changed[a] for a in abilities] == [fresh[a] for a in abilities]
        assert changed["max_hp"] == fresh["max_hp"]


def _combat_roll(client: TestClient, app, campaign_id: int) -> str:
    with Session(app.state.resources.engine) as session:
        encounter = start_encounter(session, campaign_id, ["bandit"])
        hero = session.exec(
            select(Combatant)
            .where(Combatant.encounter_id == encounter.id)
            .where(Combatant.side == "party")
        ).one()
        hero.current_hp = 0
        session.add(hero)
        session.commit()
        encounter_id = int(encounter.id or 0)
    client.post(
        f"/api/campaigns/{campaign_id}/encounters/{encounter_id}/actions/stream",
        json={"action_id": "death_save"},
        headers={"Idempotency-Key": "fallback-action"},
    )
    pending = client.get(f"/api/campaigns/{campaign_id}").json()["pending_roll"]
    return client.post(
        f"/api/campaigns/{campaign_id}/rolls/{pending['id']}/resolve/stream",
        headers={"Idempotency-Key": "fallback-roll"},
    ).text


def test_bad_combat_prose_falls_back_to_the_combat_log(settings, monkeypatch) -> None:
    attempts: list[str] = []

    async def narrate(models, system, prompt, **kwargs):
        attempts.append(prompt)
        yield "A bird sings somewhere."

    monkeypatch.setattr(play_routes, "bounded_narration", narrate)
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        body = _combat_roll(client, app, campaign_id)
        assert len(attempts) == 2
        assert "event: error" not in body
        assert "death save" in body
        detail = client.get(f"/api/campaigns/{campaign_id}").json()
        assert detail["pending_roll"] is None
        assert detail["recoverable_operation"] is None


def test_action_stream_completes_a_plain_action(settings, monkeypatch) -> None:
    async def decide(models, context, action):
        return fallback_roll_decision("I wait quietly")

    async def narrate(*args, **kwargs):
        yield "You wait by the gate."

    monkeypatch.setattr(play_routes, "decide_roll", decide)
    monkeypatch.setattr(play_routes, "bounded_narration", narrate)
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        _finish_opening(app, campaign_id)
        response = client.post(
            f"/api/campaigns/{campaign_id}/actions/stream",
            json={"content": "I wait quietly"},
            headers={"Idempotency-Key": "plain-action-1"},
        )
        assert response.status_code == 200
        assert "You wait by the gate." in response.text
        assert "event: error" not in response.text
        detail = client.get(f"/api/campaigns/{campaign_id}").json()
        assert detail["turns"][-1]["speaker"] == "DM"
        assert detail["recoverable_operation"] is None


@pytest.mark.parametrize("finisher", ["companion", "nobody"])
def test_companion_turns_over_the_api(settings, monkeypatch, finisher) -> None:
    async def narrate(*args, **kwargs):
        yield "The dust settles."

    monkeypatch.setattr(play_routes, "bounded_narration", narrate)
    app = create_app(settings)
    with TestClient(app) as client:
        first = client.get("/api/heroes").json()[0]
        second = client.post("/api/heroes", json={"name": "Ally"}).json()
        campaign_id = client.post(
            "/api/campaigns",
            json={
                "title": "Pair",
                "setting": "A yard.",
                "tone": "heroic",
                "protagonist_id": first["id"],
                "companion_ids": [second["id"]],
                "lore_document_ids": [],
            },
        ).json()["id"]
        with Session(app.state.resources.engine) as session:
            encounter = start_encounter(session, campaign_id, ["bandit"])
            members = session.exec(
                select(Combatant).where(Combatant.encounter_id == encounter.id)
            ).all()
            companion = next(
                item
                for item in members
                if item.character_id
                and session.get(Character, item.character_id).role != "protagonist"
            )
            hero = next(item for item in members if item.side == "party" and item != companion)
            enemy = next(item for item in members if item.side == "enemy")
            hero.initiative, enemy.initiative, companion.initiative = 30, 20, 10
            hero.current_hp = hero.max_hp = 100
            enemy.current_hp = 1 if finisher == "companion" else 100
            enemy.max_hp = 100
            companion.attack_bonus = 100 if finisher == "companion" else -100
            encounter.turn_index = 0
            encounter.status = "active"
            session.add_all([hero, enemy, companion, encounter])
            session.commit()
            encounter_id = int(encounter.id or 0)
        client.post(
            f"/api/campaigns/{campaign_id}/encounters/{encounter_id}/actions/stream",
            json={"action_id": "dodge"},
            headers={"Idempotency-Key": "companion-dodge"},
        )
        pending = client.get(f"/api/campaigns/{campaign_id}").json()["pending_roll"]
        body = client.post(
            f"/api/campaigns/{campaign_id}/rolls/{pending['id']}/resolve/stream",
            headers={"Idempotency-Key": "companion-roll"},
        ).text
        assert "event: error" not in body
        status = client.get(f"/api/campaigns/{campaign_id}").json()["encounter"]["status"]
        assert status == ("victory" if finisher == "companion" else "active")


def test_dodge_needs_no_dice_and_an_attack_does(settings, monkeypatch) -> None:
    async def narrate(*args, **kwargs):
        yield "Steel flashes."

    monkeypatch.setattr(play_routes, "bounded_narration", narrate)
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        with Session(app.state.resources.engine) as session:
            encounter = start_encounter(session, campaign_id, ["bandit"])
            members = session.exec(
                select(Combatant).where(Combatant.encounter_id == encounter.id)
            ).all()
            hero = next(item for item in members if item.side == "party")
            enemy = next(item for item in members if item.side == "enemy")
            hero.initiative, enemy.initiative = 30, 1
            hero.current_hp = hero.max_hp = 200
            encounter.turn_index = 0
            encounter.status = "active"
            session.add_all([hero, enemy, encounter])
            session.commit()
            encounter_id, enemy_id = int(encounter.id or 0), int(enemy.id or 0)
        url = f"/api/campaigns/{campaign_id}/encounters/{encounter_id}/actions/stream"
        client.post(url, json={"action_id": "dodge"}, headers={"Idempotency-Key": "auto-dodge-1"})
        pending = client.get(f"/api/campaigns/{campaign_id}").json()["pending_roll"]
        assert pending["automatic"] is True
        body = client.post(
            f"/api/campaigns/{campaign_id}/rolls/{pending['id']}/resolve/stream",
            headers={"Idempotency-Key": "auto-dodge-2"},
        ).text
        assert "event: error" not in body
        assert "event: roll_result" not in body
        detail = client.get(f"/api/campaigns/{campaign_id}").json()
        assert detail["last_roll"] is None
        rolls = [turn["content"] for turn in detail["turns"] if turn["speaker"] == "Roll"]
        assert not any("vs DC" in content for content in rolls)
        client.post(
            url,
            json={"action_id": "weapon_attack", "target_id": enemy_id},
            headers={"Idempotency-Key": "auto-attack-1"},
        )
        pending = client.get(f"/api/campaigns/{campaign_id}").json()["pending_roll"]
        assert pending["automatic"] is False


def test_item_use_over_the_api(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        hero = client.get(f"/api/campaigns/{campaign_id}").json()["characters"][0]
        response = client.post(
            f"/api/campaigns/{campaign_id}/items/use",
            json={"character_id": hero["id"], "item": "healing potion"},
        )
        assert response.status_code == 409  # already at full health


def test_shop_abilities_and_restore_over_the_api(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        campaign_id = _campaign(client)
        _finish_opening(app, campaign_id)
        base = f"/api/campaigns/{campaign_id}"
        detail = client.get(base).json()
        assert detail["gold"] == 0 and detail["shop"]["open"] is False
        assert detail["shop"]["stock"] and detail["ability_choices"] == []
        assert client.post(f"{base}/shop/buy", json={"item": "healing potion"}).status_code == 409
        hero = detail["characters"][0]
        assert (
            client.post(
                f"{base}/characters/{hero['id']}/abilities", json={"action_id": "power_strike"}
            ).status_code
            == 409
        )
        backup = client.get(f"{base}/export")
        restored = client.post("/api/campaigns/restore", json=backup.json())
        assert restored.status_code == 201
        assert restored.json()["title"].endswith("(restored)")
        assert client.post("/api/campaigns/restore", json={"schema_version": 7}).status_code == 422
