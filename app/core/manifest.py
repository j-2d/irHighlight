"""Read and migrate Run manifests.

Schema 3 separates Provenance from Severity and gives every Event a stable
identity. Schema 4 adds the strict output contract: a Run manifest records its
output mode, run status, per-stage status, the Combined video path and a Final
video path that is only ever populated by a real overlaid output. Manifests
written under older schemas remain readable: their fields are defaulted and
their legacy severity values are interpreted under the Provenance/Severity
distinction instead of being discarded. A Final video is never inferred from a
legacy combined output alone.
"""

from __future__ import annotations

import copy
import json
from dataclasses import fields
from pathlib import Path
from typing import Any

from .event_identity import PROVENANCE_CANDIDATE, infer_provenance
from .models import Incident

CURRENT_SCHEMA_VERSION = 4

_STAGE_NAMES = ("native_clips", "combined_video", "presentation")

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


def _migrate_strict_contract(result: dict[str, Any]) -> None:
    """Default the schema-4 output contract without inventing a Final video."""

    overlay_settings = result.get("overlay_settings")
    if not isinstance(overlay_settings, dict):
        overlay_settings = {}

    if "output_mode" not in result:
        result["output_mode"] = (
            "overlays" if overlay_settings.get("overlay_enabled") is True else "native_only"
        )

    if "run_status" not in result:
        # A cancelled run is the only old status we can infer safely. Every
        # other legacy run stays "unknown" instead of being called a success.
        result["run_status"] = "stopped" if result.get("cancelled") else "unknown"

    render = result.get("render")
    if not isinstance(render, dict):
        render = {}

    raw_stages = result.get("stages")
    if not isinstance(raw_stages, dict):
        raw_stages = {}
    stages = {
        name: raw_stages[name]
        for name in _STAGE_NAMES
        if isinstance(raw_stages.get(name), str) and raw_stages[name]
    }
    for name in _STAGE_NAMES:
        stages.setdefault(name, "unknown")

    # Legacy fields only settle a stage when they are unambiguous. An absent
    # render report never turns a presentation into a success.
    if stages["presentation"] == "unknown" and render.get("final_ok") is True:
        stages["presentation"] = "success"
    if (
        stages["presentation"] == "unknown"
        and render.get("final_ok") is False
        and render.get("error")
        and result["output_mode"] == "overlays"
    ):
        stages["presentation"] = "failed"
    if stages["combined_video"] == "unknown" and result.get("combined_output"):
        stages["combined_video"] = "success"
    if stages["native_clips"] == "unknown" and result.get("clips"):
        stages["native_clips"] = "success"
    result["stages"] = stages

    # "combined_output" keeps its legacy key but now means the Combined video.
    result.setdefault("combined_output", None)

    # A legacy combined_output is NOT a Final video. Only a successful render
    # report can establish one.
    if "final_output" not in result:
        reported = render.get("output")
        result["final_output"] = (
            str(reported) if render.get("final_ok") is True and reported else None
        )


def migrate_manifest(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a manifest normalized for schema 4.

    Older schemas are bumped to the current version. An unknown future version
    is left intact rather than downgraded; its known fields are still
    normalized so the app can read what it understands. The input is never
    mutated.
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
    _migrate_strict_contract(result)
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
