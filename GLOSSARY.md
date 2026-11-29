# irHighlights

irHighlights reviews an iRacing replay for moments worth keeping and records selected ones as videos using iRacing's own recorder. It keeps replay markers and telemetry candidates distinct so the user decides what to record.

## Language

**Event**:
A row in the review table that the user may select to record. An **Event** is a **Replay marker**, a **Candidate**, or a **Race start**.
_Avoid_: Incident (as an umbrella term), moment, row

**Incident**:
A moment iRacing recorded as an incident in the replay tape. Telemetry **Candidates** are not incidents.
_Avoid_: Verified incident, steward finding

**Replay marker**:
An incident marker iRacing stored in the replay tape. "Official" means only that the marker is present in the tape, not that a steward classified it.
_Avoid_: Official incident, steward finding

**Candidate**:
A telemetry-derived **Event** offered for review because it matches a heuristic. Its kind says why it was created — Spin, Off-track, Possible crash (an acceleration spike), Near-miss candidate (a small longitudinal gap), or Player incident count — and it may be a false positive.
_Avoid_: Detected incident, confirmed incident, hint

**Race start**:
A synthetic **Event** that marks the race start for a wide opening clip. It is not an incident.
_Avoid_: Race start incident

**Native clip**:
An untouched video file that iRacing's recorder produced for a selected **Event**.
_Avoid_: Raw clip

**Combined video**:
One video assembled from **Native clips**.
_Avoid_: Raw combine

**Final video**:
The overlaid output the app presents when a **Recording run** finishes. Without overlays there is no **Final video**; the **Combined video** remains available instead.
_Avoid_: Combined video, highlights file

**Intro**:
The title sequence that opens a **Final video**. It is not padding around an **Event**.
_Avoid_: Preroll, title card

**Pre-roll**:
Time added before an **Event** in a **Native clip**.
_Avoid_: Intro

**Post-roll**:
Time added after an **Event** in a **Native clip**.
_Avoid_: Outro

**Provenance**:
Where an **Event** came from: a **Replay marker**, a telemetry **Candidate**, or a synthetic **Race start**. It is a separate axis from **Severity**.
_Avoid_: Official status

**Severity**:
The confidence attached to a **Candidate**, separate from its **Provenance**. A **Replay marker** and a **Race start** carry provenance alone.
_Avoid_: Official, marker severity

**Recording run**:
One pass of recording the selected **Events** from a loaded replay.
_Avoid_: Job, batch

**Run manifest**:
The record of a **Recording run**: its events, clips, settings and stage status.
_Avoid_: Manifest, highlight manifest

**Camera plan**:
The camera behaviour attached to an **Event**: a fixed view for a **Race start** until its **First-corner handoff**, then **Incident auto-shot** for the incident itself.
_Avoid_: Camera setting

**First-corner handoff**:
The switch in a **Race start**'s **Camera plan** from a fixed view to **Incident auto-shot** at the first corner.
_Avoid_: Camera switch

**Incident auto-shot**:
iRacing's automatic shot selection, which the app enables and points at the incident's camera or car. It is part of an **Event**'s **Camera plan**.
_Avoid_: Fixed camera

**Native-only mode**:
A diagnostic mode that produces **Native clips** and a **Combined video** but no **Final video**.
_Avoid_: Overlays disabled, degraded run

**Video title**:
The custom title shown in a **Final video**. It is not an **Event**.
_Avoid_: Event name, highlight name

**Overlay**:
The presentation layer of a **Final video**: the **Intro**, lower-thirds and leaderboard.
_Avoid_: Presentation, graphics

**Stop safely**:
The action that pauses replay playback and ends native capture before a **Recording run** completes its output.
_Avoid_: Stop, cancel

**Session**:
An iRacing replay session, distinct from a **Recording run**.
_Avoid_: Run, recording

**Replay tape**:
The replay iRacing has loaded and the app reviews and records from. It is distinct from the replay file on disk.
_Avoid_: Replay file, .rpy

**Candidate threshold**:
The per-kind limit that decides whether telemetry produces a **Candidate**.
_Avoid_: Detection rule
