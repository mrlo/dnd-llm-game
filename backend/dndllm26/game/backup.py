"""Restore a campaign from the JSON file the export route produces."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlmodel import Session, select

from dndllm26.core.errors import ValidationError
from dndllm26.db.models import (
    Campaign,
    CampaignLore,
    CampaignOpening,
    Character,
    Combatant,
    Encounter,
    LoreDocument,
    Quest,
    Turn,
    WorldState,
)

SUPPORTED_VERSION = 1
MAX_TURNS = 20_000
_JSON_FIELDS = {
    "inventory_json": list,
    "skills_json": list,
    "saves_json": list,
    "spells_json": list,
    "resources_json": dict,
    "conditions_json": list,
}


def _rows(payload: dict[str, Any], key: str, limit: int = 2_000) -> list[dict[str, Any]]:
    value = payload.get(key) or []
    if not isinstance(value, list) or len(value) > limit:
        raise ValidationError(f"The backup's {key} section is not usable.")
    return [item for item in value if isinstance(item, dict)]


def _clean(model: Any, data: dict[str, Any], *, drop: tuple[str, ...], **override: Any) -> Any:
    values = {key: value for key, value in data.items() if key not in {"id", *drop}}
    values.update(override)
    try:
        return model.model_validate(values)
    except PydanticValidationError as exc:
        field = ".".join(str(part) for part in exc.errors()[0]["loc"])
        raise ValidationError(f"The backup has an invalid {model.__name__} ({field}).") from exc


def _check_json_fields(data: dict[str, Any]) -> None:
    for field, kind in _JSON_FIELDS.items():
        if field not in data:
            continue
        try:
            parsed = json.loads(data[field])
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"The backup's {field} is not valid JSON.") from exc
        if not isinstance(parsed, kind):
            raise ValidationError(f"The backup's {field} has the wrong shape.")


def restore_campaign(session: Session, payload: dict[str, Any]) -> Campaign:
    """Create a new campaign from a backup. The original is never touched."""
    if not isinstance(payload, dict) or payload.get("schema_version") != SUPPORTED_VERSION:
        raise ValidationError("That file is not a campaign backup this version understands.")
    source = payload.get("campaign")
    if not isinstance(source, dict):
        raise ValidationError("The backup has no campaign in it.")
    campaign = _clean(
        Campaign,
        source,
        drop=("created_at", "updated_at", "archived_at"),
        title=f"{str(source.get('title', 'Campaign'))[:100]} (restored)",
    )
    session.add(campaign)
    session.flush()
    campaign_id = int(campaign.id or 0)

    characters: dict[int, int] = {}
    protagonists = 0
    for row in _rows(payload, "characters", 20):
        _check_json_fields(row)
        character = _clean(Character, row, drop=("campaign_id",), campaign_id=campaign_id)
        protagonists += character.role == "protagonist"
        session.add(character)
        session.flush()
        characters[int(row.get("id", -1))] = int(character.id or 0)
    if protagonists != 1:
        raise ValidationError("The backup needs exactly one protagonist.")

    state = payload.get("world_state")
    if isinstance(state, dict):
        for field in ("choices_json", "facts_json", "npcs_json"):
            try:
                if not isinstance(json.loads(state.get(field, "[]")), list):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"The backup's {field} is not valid.") from exc
        session.add(_clean(WorldState, state, drop=("campaign_id",), campaign_id=campaign_id))
    else:
        session.add(WorldState(campaign_id=campaign_id))

    for row in _rows(payload, "quests", 200):
        session.add(_clean(Quest, row, drop=("campaign_id",), campaign_id=campaign_id))

    for row in _rows(payload, "turns", MAX_TURNS):
        session.add(
            _clean(
                Turn,
                row,
                drop=("campaign_id", "action_request_id"),
                campaign_id=campaign_id,
                action_request_id=None,
            )
        )

    encounter_ids: dict[int, int] = {}
    active_seen = False
    for row in _rows(payload, "encounters", 500):
        status = row.get("status")
        if status == "active":
            if active_seen:
                status = "fled"
            active_seen = True
        encounter = _clean(
            Encounter, row, drop=("campaign_id",), campaign_id=campaign_id, status=status
        )
        session.add(encounter)
        session.flush()
        encounter_ids[int(row.get("id", -1))] = int(encounter.id or 0)
    for row in _rows(payload, "combatants", 5_000):
        encounter_id = encounter_ids.get(int(row.get("encounter_id", -1)))
        if not encounter_id:
            continue
        session.add(
            _clean(
                Combatant,
                row,
                drop=("encounter_id", "character_id"),
                encounter_id=encounter_id,
                character_id=characters.get(int(row.get("character_id") or -1)),
            )
        )

    # Lore files are shared between campaigns, so link the ones this install already has.
    for entry in _rows(payload, "lore", 200):
        document = session.exec(
            select(LoreDocument)
            .where(LoreDocument.filename == str(entry.get("filename", "")))
            .where(LoreDocument.size_bytes == int(entry.get("size_bytes") or 0))
        ).first()
        if document and document.id is not None:
            session.add(CampaignLore(campaign_id=campaign_id, lore_document_id=document.id))

    opening = payload.get("opening")
    complete = isinstance(opening, dict) and opening.get("status") == "complete"
    session.add(
        CampaignOpening(campaign_id=campaign_id, status="complete" if complete else "needed")
    )
    session.commit()
    session.refresh(campaign)
    return campaign
