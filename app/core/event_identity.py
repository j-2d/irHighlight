"""Provenance labels and stable identities for review-table Events.

An Event identity is keyed on the replay tape, the Event's frame and its kind.
Those three axes are enough to recognise the same moment when a scan is run
again. The iRacing SDK exposes no replay-tape id (no filename, path or id), only
playback variables such as ReplayFrameNum/ReplayFrameNumEnd, so a tape id is a
best-effort fingerprint of observable tape metadata rather than a replay-file
identity.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4

PROVENANCE_REPLAY_MARKER = "Replay marker"
PROVENANCE_CANDIDATE = "Candidate"
PROVENANCE_RACE_START = "Race start"
PROVENANCES = (
    PROVENANCE_REPLAY_MARKER,
    PROVENANCE_CANDIDATE,
    PROVENANCE_RACE_START,
)

# pyirsdk exposes no tape id, so when the observable tape metadata is absent we
# fall back to an honest per-process token. It is deliberately not presented as
# an identity for the .rpy file on disk.
SESSION_TAPE_ID = "tape-session-" + uuid4().hex

_CANDIDATE_KINDS = frozenset({
    "Spin",
    "Off-track",
    "Possible crash",
    "Near-miss candidate",
    "Player incident count",
})
_CANDIDATE_SOURCES = frozenset({"Telemetry heuristic", "Player telemetry"})
_RACE_START_SOURCE = "Race start detector"
_MARKER_SOURCE_HINT = "iracing replay marker"


def make_event_id(tape_id: str, frame: int, kind: str, discriminator: str = "") -> str:
    """Return the deterministic id for a tape/frame/kind tuple.

    The optional discriminator resolves multiple Events that share the same
    tape/frame/kind tuple (for example two cars going off-track on one frame).
    Markers and Race starts leave it empty; the three named axes remain the
    primary identity key.
    """

    if frame is None or not isinstance(frame, int):
        raise ValueError("Event identity requires an integer frame")
    payload = f"{tape_id}|{frame}|{kind}|{discriminator}"
    return "evt-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def infer_provenance(kind: str, source: str) -> str:
    """Infer where an Event came from from its kind and source.

    Unknown legacy rows default to Candidate so old fixtures and manifests
    stay meaningful; a severity on such a row is heuristic confidence, not a
    claim about replay markers.
    """

    kind_text = (kind or "").strip().casefold()
    source_text = (source or "").strip().casefold()
    if _MARKER_SOURCE_HINT in source_text or "marker" in kind_text:
        return PROVENANCE_REPLAY_MARKER
    if source_text == _RACE_START_SOURCE.casefold() or "race start" in kind_text:
        return PROVENANCE_RACE_START
    if kind in _CANDIDATE_KINDS or source in _CANDIDATE_SOURCES:
        return PROVENANCE_CANDIDATE
    return PROVENANCE_CANDIDATE


def provenance_label(value: str) -> str:
    """Return the canonical provenance label, or a placeholder if unknown."""

    text = (value or "").strip()
    for label in PROVENANCES:
        if text.casefold() == label.casefold():
            return label
    return "—"
