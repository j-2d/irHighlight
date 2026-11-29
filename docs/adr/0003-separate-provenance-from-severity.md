---
status: accepted
---

# Separate Provenance from Severity

An **Event** carries two independent axes. **Provenance** says where it came from: a **Replay marker**, a telemetry **Candidate**, or a synthetic **Race start**. **Severity** is heuristic confidence and applies only to **Candidates**; **Replay marker** and **Race start** Events carry provenance alone. Older manifests remain readable by interpreting their legacy severity values under this distinction, so a marker's provenance can no longer be mistaken for a confidence score.
