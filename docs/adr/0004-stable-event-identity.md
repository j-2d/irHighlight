---
status: accepted
---

# Stable Event identity

**Events** receive an identity keyed on the **Replay tape**, the Event's frame and its Event kind, so the same moment in a replay is recognised across **Recording runs**. When more than one Event shares a tape/frame/kind tuple (for example two cars going off-track on the same frame), a stable car-index tiebreaker distinguishes them; the three named axes remain the primary key. The SDK exposes no tape id, so the tape axis is a best-effort fingerprint of observable tape metadata with a clearly named per-process fallback; it is not a replay-file identity. Selections and edits can therefore survive rediscovery, at the cost of handling collisions when the tape or frame is uncertain.
