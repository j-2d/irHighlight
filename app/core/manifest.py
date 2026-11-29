"""Read and migrate Run manifests.

Schema 3 separates Provenance from Severity and gives every Event a stable
identity. Manifests written under older schemas remain readable: their fields
are defaulted and their legacy severity values are interpreted under the new
distinction instead of being discarded.
"""

from __future__ import annotations

import copy
import json
from dataclasses import fields
from pathlib import Path
from typing import Any

from .event_identity import PROVENANCE_CANDIDATE, infer_provenance
from .models import Incident

CURRENT_SCHEMA_VERSION = 3

_INCIDENT_FIELDS = frozenset(field.name for field in fields(Incident))


def _normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Fill the new Event fields without rewriting an existing event id."""

    provenance = str(event.get("provenance") or "").strip()
    if not provenance:
        provenance = infer_provenance(
            str(event.get("kind") or ""), str(event.get("source") or "")
        )
    event["provenance"] = provenance
    event.setdefault("replay_tape_id", "")
    if provenance != PROVENANCE_CANDIDATE:
        # A marker's "Official" or a race start's "Info" was provenance, not
        # heuristic confidence. Keep the row, drop the misleading severity.
        event.pop("severity", None)
    else:
        event.setdefault("severity", None)
    return event


def incident_from_dict(data: dict[str, Any]) -> Incident:
    """Build an Incident from a manifest row, ignoring unknown future keys."""

    values = {key: value for key, value in data.items() if key in _INCIDENT_FIELDS}
    # time and kind had no defaults before schema 3; keep sparse old rows loadable.
    values.setdefault("time", 0.0)
    values.setdefault("kind", "")
    return Incident(**_normalize_event(values))


def migrate_manifest(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a manifest normalized for schema 3.

    Older schemas are bumped to the current version. An unknown future version
    is left intact rather than downgraded; its known fields are still
    normalized so the app can read what it understands.
    """

    result = copy.deepcopy(raw)
    try:
        version = int(result.get("schema_version", 0))
    except (TypeError, ValueError):
        version = 0
    if version <= CURRENT_SCHEMA_VERSION:
        result["schema_version"] = CURRENT_SCHEMA_VERSION

    events = result.get("events")
    if isinstance(events, list):
        result["events"] = [
            _normalize_event(event) if isinstance(event, dict) else event
            for event in events
        ]
    return result


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Load a manifest as JSON and return it with Incident objects for events."""

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    manifest = migrate_manifest(raw)
    manifest["events"] = [
        incident_from_dict(event) if isinstance(event, dict) else event
        for event in manifest.get("events", []) or []
    ]
    return manifest
