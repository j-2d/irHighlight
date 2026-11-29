---
status: accepted
---

# iRacing's recorder is the only video source

irHighlights operates on a replay that iRacing has already loaded; the replay file format is proprietary and the app does not decode it. We use iRacing's own recorder as the sole source of video rather than reading replay data or synthesising footage, because supported broadcast commands are the only way to capture what the user sees in the replay. The rejected alternative — decoding the replay or rendering our own video — would trade a supported integration for an unsupported and brittle one.
