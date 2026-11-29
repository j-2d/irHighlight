## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues for `j-2d/irHighlight`. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles mapped to GitHub labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` at the root and ADRs in `docs/adr/`. See `docs/agents/domain.md`.

### Pull requests

Every PR must carry at least one screenshot or GIF attached and embedded in the **Demo** section of `.github/pull_request_template.md`. Generate one even in an unattended worktree instead of skipping the preview; for changes without a visual UI, capture the resulting output or artifact. See `README.md`.

Never capture a Qt GUI screenshot with `QT_QPA_PLATFORM=offscreen`: that plugin has no font database here and renders labels as empty boxes. Clear the variable before importing PySide6, use `python docs/media/capture_widget.py --out demo.png --title "Candidate thresholds"` (or `--object-name`/no selector for the whole window), and run `docs/media/verify_screenshot_text.ps1` to prove the image contains readable text before attaching it.
