#!/usr/bin/env python3
import json
import os
import queue
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_backend import AudioBackend
from audio_waveform import pcm_waveform_levels, wav_data_offset
from dictation_operation import DictationOperation, OperationCancelled
from shortcut_cancel import PushToTalk
from providers import load_config
import delivery

HOME = Path.home()
CONFIG_HOME = Path(os.environ.get('XDG_CONFIG_HOME', HOME / '.config'))
STATE_HOME = Path(os.environ.get('XDG_STATE_HOME', HOME / '.local/state'))
CONFIG = CONFIG_HOME / 'minimal-whisper/settings.json'
LEGACY_CONFIG = CONFIG_HOME / 'openai-whisper/settings.json'
STATE = STATE_HOME / 'minimal-whisper/status.json'
PTT_PID = STATE_HOME / 'minimal-whisper/ptt.pid'
DEFAULTS = {'mode': 'transcribe', 'copy_to_clipboard': False, 'language': 'auto',
            'shortcut': 'Meta+Ctrl+Y', 'write_shortcut': 'Meta+Ctrl+U', 'audio_source': ''}


def load_settings():
    try:
        config = CONFIG if CONFIG.exists() else LEGACY_CONFIG
        settings = json.loads(config.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = {}
    merged = {**DEFAULTS, **settings}
    if 'write_shortcut' not in settings and merged['shortcut'] in ('Meta+Ctrl+U', 'Ctrl+Meta+U'):
        merged['write_shortcut'] = 'Meta+Ctrl+Y'
    return merged


SETTINGS = load_settings()
MODEL = load_config()['stt_model']
LANGUAGE = SETTINGS['language']
LOG = STATE_HOME / 'minimal-whisper/ptt.log'
_STATE_LOCK = threading.RLock()
_STATE_REVISION = 0

def log(message):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open('a', encoding='utf-8') as f:
        f.write(f'{time.strftime("%F %T")} {message}\n')
        f.flush()


def set_state(state, detail='', waveform=None, operation_id=None):
    global _STATE_REVISION
    STATE.parent.mkdir(parents=True, exist_ok=True)
    payload = {'state': state, 'detail': detail, 'model': MODEL,
               'language': LANGUAGE, 'updated': time.time(), 'operation_id': operation_id}
    if waveform is not None:
        payload['waveform'] = waveform
    with _STATE_LOCK:
        _STATE_REVISION += 1
        revision = _STATE_REVISION
        tmp = STATE.with_name(
            f'.{STATE.name}.{os.getpid()}.{threading.get_ident()}.{revision}.tmp')
        try:
            tmp.write_text(json.dumps(payload), encoding='utf-8')
            tmp.replace(STATE)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            log(f'could not update UI status: {exc!r}')


def insert_transcription(text, dictation, operation):
    def cancelled():
        return dictation.cancel_pending.is_set() or not dictation.is_current(operation)
    if cancelled():
        return None
    return delivery.deliver(text,
                            operation.settings.get('copy_to_clipboard', False), cancelled)


def shortcut_parts(sequence, dpy):
    from Xlib import X, XK
    parts = [part.strip() for part in sequence.split('+') if part.strip()]
    if len(parts) < 2:
        raise ValueError('Shortcut must include at least one modifier and one key')
    modifier_names = {'ctrl': X.ControlMask, 'control': X.ControlMask,
                      'meta': X.Mod4Mask, 'super': X.Mod4Mask,
                      'alt': X.Mod1Mask, 'shift': X.ShiftMask}
    modifiers = 0
    for part in parts[:-1]:
        mask = modifier_names.get(part.lower())
        if mask is None:
            raise ValueError(f'Unsupported shortcut modifier: {part}')
        modifiers |= mask
    key_name = parts[-1]
    aliases = {'esc': 'Escape', 'enter': 'Return', 'backspace': 'BackSpace',
               'pageup': 'Page_Up', 'pagedown': 'Page_Down', 'space': 'space'}
    key_name = aliases.get(key_name.lower(), key_name)
    if len(key_name) == 1:
        key_name = key_name.lower()
    keycode = dpy.keysym_to_keycode(XK.string_to_keysym(key_name))
    if not keycode:
        raise ValueError(f'Could not map shortcut key {parts[-1]!r} in the current X11 layout')
    return keycode, modifiers


class Dictation:
    def __init__(self):
        self.active = None
        self.cancel_pending = threading.Event()
        self._lock = threading.RLock()
        self._completed = queue.SimpleQueue()
        self._delivering = False

    @property
    def pressed(self):
        return self.active is not None and self.active.stage == 'recording'

    def is_current(self, operation):
        return self.active is operation and not operation.cancelled.is_set()

    def publish(self, operation, state, detail='', waveform=None):
        with self._lock:
            if not self.is_current(operation):
                return False
            if state == 'recording' and operation.locked:
                detail = 'locked'
            set_state(state, detail, waveform, operation.id)
            return True

    def start(self, mode=None):
        # Repeated presses while transcribing never create another recording.
        if self.active is not None or self.cancel_pending.is_set():
            return
        global MODEL
        MODEL = load_config()['stt_model']
        operation = DictationOperation()
        operation.settings = load_settings()
        if mode is not None:
            operation.settings['mode'] = mode
        with self._lock:
            self.active = operation
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            # Capture devices can change while the listener stays running (for
            # example after Bluetooth disconnects). Bind each new recording to
            # the latest saved selection, not the startup settings snapshot.
            command = AudioBackend.detect().recording_command(
                operation.settings.get('audio_source'), operation.wav, 16000, 1)
            with LOG.open('a', encoding='utf-8') as logfile:
                operation.recorder = operation.spawn(
                    command, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=logfile)
            self.publish(operation, 'recording', waveform=[0.0] * 17)
            threading.Thread(target=self.monitor_waveform,
                             args=(operation,), daemon=True).start()
            log(f'recording started operation={operation.id} model={MODEL}')
        except Exception:
            self._finish(operation)
            raise

    def monitor_waveform(self, operation):
        offset = None
        while not operation.waveform_stop.wait(0.05):
            if not self.is_current(operation):
                return
            if operation.recorder.poll() is not None:
                with self._lock:
                    if not operation.waveform_stop.is_set():
                        self._complete(operation, error=RuntimeError(
                            f'Recorder exited before capture stopped; see {LOG}'))
                return
            try:
                with operation.wav.open('rb') as recording:
                    if offset is None:
                        offset = wav_data_offset(recording)
                    if offset is None:
                        continue
                    recording.seek(offset)
                    data = recording.read()
                offset += len(data)
                data = data[-3200:]
                usable = len(data) & ~1
                levels = pcm_waveform_levels(data[:usable]) if usable else [0.0] * 17
                # Serialize the final recording update with the transition to
                # transcribing, so a waveform update cannot revive the old phase.
                with self._lock:
                    if not operation.waveform_stop.is_set():
                        self.publish(operation, 'recording', waveform=levels)
            except FileNotFoundError:
                continue
            except OSError as exc:
                log(f'could not read live recording waveform: {exc!r}')

    def lock_recording(self):
        with self._lock:
            if self.pressed:
                self.active.locked = True
                self.publish(self.active, 'recording')

    def toggle_recording(self):
        try:
            if self.pressed:
                self.stop_and_transcribe()
            else:
                self.start()
        except Exception as exc:
            set_state('error', str(exc))

    def stop_and_transcribe(self):
        with self._lock:
            operation = self.active
            if operation is None or operation.stage != 'recording':
                return
            operation.stage = 'transcribing'
            operation.waveform_stop.set()
            self.publish(operation, 'transcribing')
        operation.worker = threading.Thread(
            target=self._transcribe, args=(operation,), daemon=True)
        operation.worker.start()

    def _transcription_command(self, operation):
        return [sys.executable, str(Path(__file__).resolve().with_name('providers.py')),
                'transcribe', str(operation.wav), LANGUAGE]

    def _run_provider(self, operation, command):
        process = operation.spawn(command, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        output, error = process.communicate()
        operation.check()
        if process.returncode:
            raise RuntimeError(error.strip() or 'The provider request failed.')
        return output.strip()

    def _transcribe(self, operation):
        try:
            operation.check()
            try:
                operation.recorder.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            operation.recorder.wait(timeout=8)
            operation.check()
            if not operation.wav.exists() or operation.wav.stat().st_size < 2048:
                self._complete(operation, error=RuntimeError('Recording too short. Hold the shortcut while speaking.'))
                return
            text = self._run_provider(operation, self._transcription_command(operation))
            if text and operation.settings.get('mode') == 'write':
                self.publish(operation, 'generating')
                instructions = operation.directory / 'instructions.txt'
                instructions.write_text(text, encoding='utf-8')
                try:
                    text = self._run_provider(operation, [sys.executable,
                        str(Path(__file__).resolve().with_name('providers.py')), 'write', str(instructions)])
                except OperationCancelled:
                    raise
                except Exception as exc:
                    self._complete(operation, text=text, error=exc)
                    return
            self._complete(operation, text=text)
        except OperationCancelled:
            return
        except Exception as exc:
            self._complete(operation, error=exc)

    def _complete(self, operation, text='', error=None):
        with self._lock:
            if self.is_current(operation):
                self._completed.put((operation, text, error))

    def poll(self):
        # Called by the input event loop, never by the inference thread. Signal
        # handlers only set the event, avoiding re-entrant subprocess/file work.
        if self.cancel_pending.is_set():
            self.cancel_current()
            return
        # Portal permission dialogs run a nested Qt event loop. It may process
        # cancellation and new recordings, but must not start nested delivery.
        if self._delivering:
            return
        while not self._completed.empty():
            operation, text, error = self._completed.get()
            if not self.is_current(operation):
                continue
            if self.cancel_pending.is_set():
                self.cancel_current()
                return
            if error is not None:
                if text:
                    try:
                        copied = delivery.deliver(text, True, lambda: self.cancel_pending.is_set() or not self.is_current(operation), clipboard_only=True)
                        if not self.is_current(operation):
                            return
                        error = RuntimeError(f'{error} Original transcription copied to clipboard.' if copied else str(error))
                    except Exception as copy_error:
                        error = RuntimeError(f'{error} Could not copy original transcription: {copy_error}')
                self._finish(operation)
                set_state('error', str(error))
                log(f'operation={operation.id} error: {error!r}')
                continue
            detail = ''
            try:
                if text:
                    self.publish(operation, 'delivering')
                    self._delivering = True
                    try:
                        detail = insert_transcription(text, self, operation)
                    finally:
                        self._delivering = False
                    if not self.is_current(operation):
                        return
                    if detail is None or self.cancel_pending.is_set():
                        self.cancel_current()
                        return
                    log(f'operation={operation.id} transcription delivered ({len(text)} characters)')
                else:
                    log(f'operation={operation.id} transcription completed with no text')
                self._finish(operation)
                set_state('success', detail)
            except Exception as exc:
                if not self.is_current(operation):
                    return
                if self.cancel_pending.is_set():
                    self.cancel_current()
                    return
                self._finish(operation)
                set_state('error', str(exc))
                log(f'operation={operation.id} delivery error: {exc!r}')

    def _finish(self, operation):
        with self._lock:
            if self.active is operation:
                self.active = None
            operation.close()

    def cancel_current(self):
        with self._lock:
            operation = self.active
            self.active = None
            if operation is not None:
                operation.close()
                log(f'operation={operation.id} cancelled; audio and output discarded')
            while not self._completed.empty():
                self._completed.get()
            self.cancel_pending.clear()
            set_state('listening', 'Cancelled; recording discarded.')

    def cancel(self):
        self.cancel_current()
        set_state('stopped')


def main():
    if os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland' or os.environ.get('WAYLAND_DISPLAY'):
        return main_wayland()
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    from Xlib import X, display, error
    dpy = display.Display()
    root = dpy.screen().root
    bindings = {}
    for mode, option in [('transcribe', 'shortcut'), ('write', 'write_shortcut')]:
        binding = shortcut_parts(SETTINGS[option], dpy)
        if binding in bindings:
            raise ValueError('Transcription and writing shortcuts must differ.')
        bindings[binding] = mode
    locks = (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask)
    for (keycode, mods), mode in bindings.items():
        catcher = error.CatchError(error.BadAccess)
        for lock in locks:
            root.grab_key(keycode, mods | lock, False, X.GrabModeAsync, X.GrabModeAsync,
                          onerror=catcher)
        dpy.sync()
        if catcher.get_error():
            raise RuntimeError(f'The {mode} shortcut is already in use. Choose another shortcut.')
    log(f'listening on {SETTINGS["shortcut"]} and {SETTINGS["write_shortcut"]}')
    PTT_PID.parent.mkdir(parents=True, exist_ok=True)
    PTT_PID.write_text(f'{os.getpid()}\n', encoding='ascii')
    set_state('listening')
    dictation = Dictation()
    shortcut_gate = PushToTalk(dictation)

    stopping = threading.Event()
    toggle = threading.Event()

    def handle_term(_signum, _frame):
        stopping.set()
        dictation.cancel_pending.set()

    def handle_cancel(_signum, _frame):
        dictation.cancel_pending.set()

    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGUSR1, handle_cancel)
    signal.signal(signal.SIGUSR2, lambda *_: toggle.set())
    try:
        while not stopping.is_set():
            if dictation.cancel_pending.is_set():
                shortcut_gate.cancel()
            dictation.poll()
            app.processEvents()
            if toggle.is_set():
                toggle.clear()
                dictation.toggle_recording()
            if not dpy.pending_events():
                select.select([dpy.fileno()], [], [], 0.02)
                continue
            event = dpy.next_event()
            if event.type not in (X.KeyPress, X.KeyRelease):
                continue
            keycode = event.detail
            keymap = dpy.query_keymap()
            physically_down = bool(keymap[keycode // 8] & (1 << (keycode % 8)))
            if event.type == X.KeyPress:
                mode = bindings.get((keycode, event.state & ~(X.LockMask | X.Mod2Mask)))
                if mode and physically_down:
                    try:
                        shortcut_gate.press(mode, event.time)
                    except Exception as exc:
                        set_state('error', str(exc))
            else:
                for (key, _mods), mode in bindings.items():
                    if keycode == key:
                        shortcut_gate.release(mode, physically_down, event.time)
    except KeyboardInterrupt:
        pass
    finally:
        dictation.cancel()
        for keycode, mods in bindings:
            for lock in locks:
                root.ungrab_key(keycode, mods | lock)
        dpy.sync()
        dpy.close()
        PTT_PID.unlink(missing_ok=True)

    return 0


def main_wayland():
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtCore import QTimer
    from wayland_portal import GlobalShortcutPortal

    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    app.setApplicationName('Not So Minimal Whisper')
    try:
        shortcuts = GlobalShortcutPortal(SETTINGS['shortcut'], SETTINGS['write_shortcut'])
    except Exception as exc:
        message = (f'Could not register the push-to-talk shortcut with the XDG Global '
                   f'Shortcuts portal: {exc}')
        print(message, file=sys.stderr)
        log(message)
        set_state('error', message)
        return 2
    dictation = Dictation()
    shortcut_gate = PushToTalk(dictation)

    def pressed(mode):
        tick()
        try:
            shortcut_gate.press(mode)
        except Exception as exc:
            set_state('error', str(exc))

    def released(mode):
        tick()
        shortcut_gate.release(mode)

    shortcuts.set_callbacks(pressed, released)
    PTT_PID.parent.mkdir(parents=True, exist_ok=True)
    PTT_PID.write_text(f'{os.getpid()}\n', encoding='ascii')
    set_state('listening', 'Wayland shortcut managed by XDG portal')
    log(f'listening through XDG Global Shortcuts portal: {SETTINGS["shortcut"]}')

    stopping = threading.Event()
    toggle = threading.Event()

    def handle_term(_signum, _frame):
        stopping.set()
        dictation.cancel_pending.set()

    def handle_cancel(_signum, _frame):
        dictation.cancel_pending.set()

    def tick():
        if dictation.cancel_pending.is_set():
            shortcut_gate.cancel()
        dictation.poll()
        if toggle.is_set():
            toggle.clear()
            dictation.toggle_recording()
        if stopping.is_set():
            app.quit()

    # Keep Python signal handling and result delivery responsive inside Qt.
    timer = QTimer(app)
    timer.timeout.connect(tick)
    timer.start(20)
    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGUSR1, handle_cancel)
    signal.signal(signal.SIGUSR2, lambda *_: toggle.set())
    try:
        return app.exec()
    finally:
        dictation.cancel()
        PTT_PID.unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f'fatal: {exc!r}')
        set_state('error', str(exc))
        raise
