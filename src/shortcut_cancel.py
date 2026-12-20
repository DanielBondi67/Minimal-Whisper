"""Prevent a held push-to-talk key from restarting after cancellation."""


import time


class ShortcutReleaseGate:
    def __init__(self):
        self.blocked_until_release = False
        self.held = False

    def press(self):
        if not self.may_start():
            return False
        self.held = True
        return True

    def cancel_held_shortcut(self, is_pressed):
        if is_pressed:
            self.blocked_until_release = True

    def may_start(self):
        return not self.blocked_until_release and not self.held

    def release(self, physically_down=False):
        if physically_down:
            return False
        was_held = self.held
        self.held = False
        if self.blocked_until_release:
            self.blocked_until_release = False
            return False
        return was_held


class PushToTalk:
    """Only the key that started an operation may finish it."""

    def __init__(self, dictation):
        self.dictation = dictation
        self.gates = {mode: ShortcutReleaseGate() for mode in ('transcribe', 'write')}
        self.owner = None
        self.started_ms = 0

    def press(self, mode, timestamp=None):
        if not self.gates[mode].press():
            return
        if self.dictation.active is not None:
            if (self.owner == (mode, self.dictation.active.id) and self.dictation.pressed
                    and self.dictation.active.locked):
                self.owner = None
                self.dictation.stop_and_transcribe()
            return
        self.started_ms = time.monotonic() * 1000 if timestamp is None else timestamp
        self.dictation.start(mode)
        if self.dictation.pressed:
            self.owner = (mode, self.dictation.active.id)

    def release(self, mode, physically_down=False, timestamp=None):
        if not self.gates[mode].release(physically_down):
            return
        if not self.dictation.pressed or self.owner != (mode, self.dictation.active.id):
            return
        # X11 timestamps wrap every 2**32 milliseconds. Use event time so
        # starting the microphone cannot turn a quick tap into a long hold.
        now = time.monotonic() * 1000 if timestamp is None else timestamp
        if (now - self.started_ms) % (1 << 32) < 1000:
            self.dictation.lock_recording()
        else:
            self.owner = None
            self.dictation.stop_and_transcribe()

    def cancel(self):
        self.owner = None
        for gate in self.gates.values():
            gate.cancel_held_shortcut(gate.held)
