---
status: proposed
---

# Separate Provenance from Severity

An **Event** currently carries one severity value that mixes provenance ("Official" for a replay marker) with heuristic confidence (High/Medium/Low for candidates). We separate the two: **Provenance** says where the Event came from, while **Severity** applies only to **Candidates**. This changes the Event model and makes older manifests need interpretation under the new distinction; the payoff is that a marker's provenance can no longer be mistaken for a confidence score.
