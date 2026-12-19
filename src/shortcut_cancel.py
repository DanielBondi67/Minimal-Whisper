"""Prevent a held push-to-talk key from restarting after cancellation."""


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

    def press(self, mode):
        if not self.gates[mode].press() or self.dictation.active is not None:
            return
        self.dictation.start(mode)
        if self.dictation.pressed:
            self.owner = (mode, self.dictation.active)

    def release(self, mode, physically_down=False):
        if not self.gates[mode].release(physically_down):
            return
        if self.owner == (mode, self.dictation.active):
            self.owner = None
            if self.dictation.pressed:
                self.dictation.stop_and_transcribe()

    def cancel(self):
        self.owner = None
        for gate in self.gates.values():
            gate.cancel_held_shortcut(gate.held)
