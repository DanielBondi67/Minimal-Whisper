---
name: ui-evaluation
description: Evaluate Not So Minimal Whisper Qt layouts and states after visible changes.
---

Run `python3 tools/preview.py` from the checkout. Open the fresh PNGs under
`/tmp/minimal-whisper-preview` with the image viewer. The preview uses real
Qt widgets with synthetic status, devices and credentials. It does not record.

Compare narrow and wide windows, both themes, scale changes, recording and
generation, notices and the providers dialog. Check text edges, control heights,
column alignment, contrast, keyboard focus, and unused vertical space.
Fix observed issues and render those views again. Report which desktop
interactions still require a live session.
