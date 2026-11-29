## What changed

<!-- Bullet the user-visible change and any config/manifest changes. -->

## Verification

<!-- Commands run and their results, e.g. `python -m unittest discover -s tests`. -->

## Demo

**Required.** Replace the placeholder below with a real screenshot or GIF attached to this PR. Never leave `./demo.png` in the body and never remove this section. UI changes show the visible change; other changes show the resulting output or artifact (for example the review table, Run manifest, or command output) instead of skipping the section.

Never capture a Qt GUI with `QT_QPA_PLATFORM=offscreen`: that plugin renders text as empty boxes. Use `python docs/media/capture_widget.py --out demo.png --title "Candidate thresholds"` (or `--object-name`/no selector for the whole window), then verify readable text with `powershell -ExecutionPolicy Bypass -File docs/media/verify_screenshot_text.ps1 -Path demo.png -Expected "Player incident count increase"` before attaching the image.

![Screenshot](./demo.png)

<!--
Web UI: paste or drag the image into this section, keeping it outside this comment.
CLI: `gh pr create --body-file pr.md --attach ./demo.png`. The path in the
Markdown image and in --attach must match; --body-file resolves paths relative
to the body file. --attach needs a recent gh with write access and cannot be
combined with --web or --dry-run. For an existing PR use
`gh pr edit <number> --attach ./demo.png` or `gh pr comment <number> --attach ./demo.png`.
-->

## Notes

<!-- Known limitations, follow-ups, or reviewer context. -->
