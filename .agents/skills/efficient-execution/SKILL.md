---
name: efficient-execution
description: Keep Not So Minimal Whisper implementation and verification focused across UI, listener, delivery and provider changes.
---

Check git status and locate the relevant functions with rg. Read only the
affected paths and their tests. Keep service lifecycle and UI in the controller,
recording and cancellation in the listener, HTTP in providers, and focused
output in delivery. Preserve the operation cancellation boundary.

When authorized, delegate independent changes with explicit file ownership.
Run focused unittest discovery with -p first. Use the loopback HTTP fixtures
for API changes and the offscreen preview for visible changes. Keep output
short, review the final diff, run the suite, and stop once behavior is verified.
