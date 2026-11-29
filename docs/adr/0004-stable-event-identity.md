---
status: proposed
---

# Stable Event identity

**Events** currently receive a fresh identifier each time they are discovered, so the same moment in a replay cannot be recognised across **Recording runs**. We key a stable identity on the **Replay tape**, the Event's frame and its Event kind. That lets selections and edits survive rediscovery, at the cost of handling collisions when the tape or frame is uncertain.
