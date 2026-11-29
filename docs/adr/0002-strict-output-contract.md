---
status: accepted
---

# Strict output contract for a completed run

We define the **Final video** as the overlaid output only, and a run as successful only when every selected stage succeeds. This is intended direction: the current README and code instead open the combined video when overlays are absent and preserve native clips when an optional stage fails, so those behaviours are a gap to close. The trade-off is a clearer promise — a completed run always delivers an overlaid video — at the cost of giving up the honest-degradation path.

Update (2026-11-28, #18): the gap is closed. The Combined video is never auto-opened in Native-only mode or after Stop safely; only a real Final video from a successful Overlay presentation is presented. Native clips and the Combined video are preserved after a failed Overlay stage, and the run is failed rather than presented as successful. The decision above is unchanged.
