#!/usr/bin/env python3
import json
import math
import os
import signal
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_backend import AudioBackend, AudioBackendError
from providers import load_config, save_config

from PySide6.QtCore import Qt, QTimer, QRectF, QPoint, QPointF, QProcess, QUrl
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QComboBox, QLineEdit, QDialog, QFrame, QHBoxLayout, QLabel,
    QKeySequenceEdit, QMainWindow, QMenu, QPushButton, QSystemTrayIcon,
    QProgressBar, QSizePolicy, QVBoxLayout, QWidget,
)

HOME = Path.home()
CONFIG_HOME = Path(os.environ.get('XDG_CONFIG_HOME', HOME / '.config'))
STATE_HOME = Path(os.environ.get('XDG_STATE_HOME', HOME / '.local/state'))
SETTINGS = CONFIG_HOME / 'minimal-whisper/settings.json'
LEGACY_SETTINGS = CONFIG_HOME / 'openai-whisper/settings.json'
STATE = STATE_HOME / 'minimal-whisper/status.json'
PTT_PID = STATE_HOME / 'minimal-whisper/ptt.pid'
CONTROL_PID = STATE_HOME / 'minimal-whisper/control.pid'
LEGACY_STATE = STATE_HOME / 'openai-whisper/status.json'
LANGUAGE_CONFIG = CONFIG_HOME / 'minimal-whisper/languages.json'
LEGACY_LANGUAGE_CONFIG = CONFIG_HOME / 'openai-whisper/languages.json'
BUILTIN_LANGUAGE_CONFIG = Path(__file__).resolve().parent.parent / 'config/languages.json'
SERVICE = 'minimal-whisper-ptt.service'
DEFAULTS = {'mode': 'transcribe', 'copy_to_clipboard': False, 'language': 'auto', 'theme': 'dark',
            'shortcut': 'Meta+Ctrl+Y', 'write_shortcut': 'Meta+Ctrl+U', 'overlay_position': None,
            'scale_percent': 100, 'audio_source': ''}
SCALE_PRESETS = (75, 100, 125, 150)


def normalized_scale(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = 100
    return min(SCALE_PRESETS, key=lambda preset: abs(preset - value))

THEMES = {
    'dark': {
        'window': '#111111', 'panel': '#1c1c1c', 'raised': '#252525',
        'text': '#f4f4f4', 'muted': '#a1a1a1', 'line': '#353535',
        'accent': '#ffffff', 'accent_text': '#111111', 'good': '#e6e6e6',
    },
    'light': {
        'window': '#f5f5f5', 'panel': '#ffffff', 'raised': '#eeeeee',
        'text': '#151515', 'muted': '#686868', 'line': '#d7d7d7',
        'accent': '#171717', 'accent_text': '#ffffff', 'good': '#202020',
    },
}


def read_json(path, default):
    candidates = [path]
    if path == SETTINGS:
        candidates.append(LEGACY_SETTINGS)
    elif path == STATE:
        candidates.append(LEGACY_STATE)
    for candidate in candidates:
        try:
            values = json.loads(candidate.read_text(encoding='utf-8'))
            if (path == SETTINGS and 'write_shortcut' not in values
                    and values.get('shortcut') in ('Meta+Ctrl+U', 'Ctrl+Meta+U')):
                values['write_shortcut'] = 'Meta+Ctrl+Y'
            return {**default, **values}
        except (OSError, ValueError, TypeError):
            continue
    return dict(default)


def read_languages():
    """Load editable language choices, falling back to the bundled defaults."""
    for path in (LANGUAGE_CONFIG, LEGACY_LANGUAGE_CONFIG, BUILTIN_LANGUAGE_CONFIG):
        try:
            entries = json.loads(path.read_text(encoding='utf-8'))
            languages = [(str(item['label']), str(item['code'])) for item in entries
                         if isinstance(item, dict) and item.get('label') and item.get('code')]
            if languages and any(code == 'auto' for _, code in languages):
                return languages
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return [('Automatic', 'auto'), ('English', 'en'), ('German', 'de'),
            ('Japanese', 'ja'), ('Russian', 'ru')]


def read_audio_sources():
    try:
        return AudioBackend.detect().list_sources()
    except AudioBackendError:
        return '', []


def write_settings(data):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    temp = SETTINGS.with_suffix('.tmp')
    temp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temp.replace(SETTINGS)


def shortcut_label(sequence):
    label = QKeySequence.fromString(
        sequence, QKeySequence.SequenceFormat.PortableText
    ).toString(QKeySequence.SequenceFormat.NativeText)
    return label.replace('Meta', 'Super').replace('+', ' + ')


def valid_shortcut_sequence(sequence):
    parts = [part.strip().lower() for part in sequence.split('+') if part.strip()]
    modifiers = {'ctrl', 'control', 'meta', 'super', 'alt', 'shift'}
    return len(parts) >= 2 and all(part in modifiers for part in parts[:-1]) \
        and parts[-1] not in modifiers


def user_systemd_available():
    if not shutil.which('systemctl'):
        return False
    try:
        subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True,
                       text=True, timeout=2, check=True)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False
    except subprocess.CalledProcessError:
        return False


def fallback_listener_pid():
    try:
        pid = int(PTT_PID.read_text(encoding='ascii').strip())
        os.kill(pid, 0)
        command = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ').decode(
            'utf-8', errors='replace')
        if 'minimal-whisper-ptt' in command:
            return pid
    except (OSError, ValueError):
        pass
    return None


def service_state():
    if user_systemd_available():
        try:
            result = subprocess.run(['systemctl', '--user', 'is-active', SERVICE],
                                    capture_output=True, text=True, timeout=2)
            return result.stdout.strip() or 'stopped'
        except (OSError, subprocess.TimeoutExpired):
            return 'unknown'
    return 'active' if fallback_listener_pid() else 'stopped'


def service_running():
    return service_state() in {'active', 'activating', 'reloading', 'deactivating'}


def service_action(action, background=False):
    if not user_systemd_available():
        pid = fallback_listener_pid()
        try:
            if action == 'start':
                if pid:
                    return subprocess.CompletedProcess([], 0, '', '')
                launcher = HOME / '.local/bin/minimal-whisper-ptt'
                if not launcher.is_file():
                    raise FileNotFoundError(f'Listener launcher not found: {launcher}')
                log_path = STATE_HOME / 'minimal-whisper/ptt.log'
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open('a', encoding='utf-8') as log_file:
                    process = subprocess.Popen([str(launcher)], stdin=subprocess.DEVNULL,
                                               stdout=log_file, stderr=log_file,
                                               start_new_session=True)
                PTT_PID.parent.mkdir(parents=True, exist_ok=True)
                PTT_PID.write_text(f'{process.pid}\n', encoding='ascii')
                return subprocess.CompletedProcess([], 0, '', '')
            if action == 'stop':
                if pid:
                    os.kill(pid, signal.SIGTERM)
                    if not background:
                        deadline = time.monotonic() + 3
                        while fallback_listener_pid() and time.monotonic() < deadline:
                            time.sleep(0.05)
                return subprocess.CompletedProcess([], 0, '', '')
            if action == 'restart':
                if pid:
                    os.kill(pid, signal.SIGTERM)
                    deadline = time.monotonic() + 3
                    while fallback_listener_pid() and time.monotonic() < deadline:
                        time.sleep(0.05)
                return service_action('start', background=background)
            raise ValueError(f'Unsupported listener action: {action}')
        except (OSError, ValueError) as exc:
            return exc
    try:
        command = ['systemctl', '--user']
        if background:
            command.append('--no-block')
        command.extend((action, SERVICE))
        return subprocess.run(command,
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return exc


def make_icon(theme='dark'):
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    bg = QColor('#111111' if theme == 'dark' else '#f2f2f2')
    fg = QColor('#ffffff' if theme == 'dark' else '#111111')
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(bg)
    p.drawRoundedRect(QRectF(2, 2, 60, 60), 18, 18)
    p.setPen(QPen(fg, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    for x, h in zip((18, 27, 36, 45), (13, 27, 19, 10)):
        p.drawLine(QPointF(x, 32-h/2), QPointF(x, 32+h/2))
    p.end()
    return QIcon(pix)


class Waveform(QWidget):
    def __init__(self, color, scale=1.0, parent=None):
        super().__init__(parent)
        self.color = color
        self.scale = scale
        self.phase = 0.0
        self.live_levels = None
        self.setMinimumSize(round(76 * scale), round(24 * scale))

    def advance(self):
        self.phase += 0.24
        self.update()

    def set_live_levels(self, levels):
        if not isinstance(levels, list) or not levels:
            normalized = None
        else:
            try:
                normalized = tuple(max(0.0, min(1.0, float(level))) for level in levels)
            except (TypeError, ValueError):
                normalized = None
        if normalized != self.live_levels:
            self.live_levels = normalized
            self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(self.color, 2.2 * self.scale, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap))
        mid = self.height() / 2
        levels = self.live_levels
        count = len(levels) if levels is not None else 17
        step = self.width() / (count + 1)
        for i in range(count):
            if levels is None:
                envelope = 0.28 + 0.72 * abs(math.sin(i * 0.39 + self.phase * 0.2))
                wave = abs(math.sin(i * 0.74 + self.phase))
                half = 2 + envelope * wave * (self.height() * 0.42)
            else:
                half = 2 + levels[i] * (self.height() * 0.42)
            x = step * (i + 1)
            p.drawLine(QPointF(x, mid - half), QPointF(x, mid + half))
        p.end()


class Overlay(QWidget):
    def __init__(self, theme, position=None, position_changed=None, scale_percent=100):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint |
                         Qt.WindowType.WindowDoesNotAcceptFocus)
        self.theme = theme
        self.positioning_supported = not (os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland'
                                           or bool(os.environ.get('WAYLAND_DISPLAY')))
        self.saved_position = position
        self.position_changed = position_changed
        self.scale = max(0.5, min(2.0, int(scale_percent) / 100))
        self.position_initialized = False
        self.drag_offset = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(round(236 * self.scale), round(54 * self.scale))
        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(*(round(n * self.scale) for n in (13, 7, 13, 7)))
        self.layout.setSpacing(round(8 * self.scale))
        self.dot = QLabel('●')
        self.label = QLabel('LISTENING')
        for child in (self.dot, self.label):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.label.setStyleSheet(
            f'font-size: {round(10 * self.scale)}px; font-weight: 700; '
            f'letter-spacing: {round(self.scale)}px;')
        self.wave = Waveform(QColor(THEMES[theme]['accent']), self.scale)
        self.wave.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.cancel_button = QPushButton('×')
        self.cancel_button.setObjectName('cancelRecording')
        self.cancel_button.setAccessibleName('Cancel recording or transcription')
        self.cancel_button.setToolTip('Cancel recording or transcription')
        self.cancel_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cancel_button.setFixedSize(round(22 * self.scale), round(22 * self.scale))
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.layout.addWidget(self.feedback, 1)
        self.feedback_timer = QTimer(self)
        self.feedback_timer.setSingleShot(True)
        self.feedback_timer.timeout.connect(self.hide)
        self.layout.addWidget(self.dot)
        self.layout.addWidget(self.label)
        self.layout.addWidget(self.wave, 1)
        self.layout.addWidget(self.cancel_button)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.wave.advance)
        self.timer.start(40)
        self.apply_theme(theme)

    def apply_theme(self, theme):
        self.theme = theme
        colors = THEMES[theme]
        foreground = colors['text']
        self.background_color = QColor(colors['panel'])
        self.setStyleSheet(f'QWidget {{ background: transparent; color: {foreground}; }}')
        self.dot.setStyleSheet(
            f'color: {foreground}; font-size: {round(10 * self.scale)}px;')
        self.label.setStyleSheet(
            f'color: {foreground}; font-size: {round(9 * self.scale)}px; '
            f'font-weight: 700; letter-spacing: {round(self.scale)}px;')
        self.feedback.setStyleSheet(f'font-size:{round(13*self.scale)}px; font-weight:600;')
        self.wave.color = QColor(colors['accent'])
        self.cancel_button.setStyleSheet(
            f'QPushButton {{ background: transparent; color: {foreground}; border: none; '
            f'border-radius: {round(11 * self.scale)}px; padding: 0; '
            f'font-size: {round(18 * self.scale)}px; font-weight: 400; }} '
            f'QPushButton:hover {{ background: {colors["raised"]}; }}')
        self.update()

    def apply_scale(self, scale_percent):
        position = self.pos() if self.position_initialized else self.saved_position
        self.scale = max(0.5, min(2.0, int(scale_percent) / 100))
        self.setFixedSize(round(236 * self.scale), round(54 * self.scale))
        self.layout.setContentsMargins(*(round(n * self.scale) for n in (13, 7, 13, 7)))
        self.layout.setSpacing(round(8 * self.scale))
        self.wave.scale = self.scale
        self.wave.setMinimumSize(round(76 * self.scale), round(24 * self.scale))
        self.cancel_button.setFixedSize(round(22 * self.scale), round(22 * self.scale))
        self.apply_theme(self.theme)
        if self.position_initialized and self.positioning_supported:
            clamped = self.clamp_position(position)
            self.move(clamped)
            if clamped != position:
                self.saved_position = {'x': clamped.x(), 'y': clamped.y()}
                if self.position_changed:
                    self.position_changed(self.saved_position)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.background_color)
        radius = 14 * self.scale
        painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
        painter.end()

    def set_feedback(self, text=''):
        self.feedback_timer.stop()
        for widget in (self.dot, self.wave, self.label, self.cancel_button):
            widget.setVisible(not text)
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def show_result(self, detail, error):
        text = detail
        if error:
            if detail.startswith('Set the '):
                text = 'Configure providers'
            elif 'Original transcription copied' in detail:
                text = 'Writing failed · Original copied'
            elif 'Authentication failed' in detail:
                text = 'Check your API key'
            elif 'unavailable' in detail.lower():
                text = 'Provider unavailable'
            elif 'model not found' in detail.lower():
                text = 'Check URL and model'
            elif len(detail) > 42:
                text = 'Error · See settings'
        self.set_feedback(text)
        self.show_bottom_center()
        self.feedback_timer.start(4500 if error else 2200)

    def show_bottom_center(self):
        if not self.positioning_supported:
            self.show()
            return
        if not self.position_initialized:
            position = self.saved_position
            if isinstance(position, dict) and all(k in position for k in ('x', 'y')):
                desired = QPoint(int(position['x']), int(position['y']))
            else:
                desired = self.bottom_center_position()
            self.position_initialized = True
        else:
            desired = self.pos()
        clamped = self.clamp_position(desired)
        if clamped != desired:
            self.saved_position = {'x': clamped.x(), 'y': clamped.y()}
            if self.position_changed:
                self.position_changed(self.saved_position)
        self.move(clamped)
        self.show()

    def bottom_center_position(self):
        screen = QApplication.primaryScreen()
        if screen is None:
            return QPoint(0, 0)
        area = screen.availableGeometry()
        return QPoint(area.x() + (area.width() - self.width()) // 2,
                      area.y() + area.height() - self.height() - round(26 * self.scale))

    def clamp_position(self, position):
        screens = QApplication.screens()
        if not screens:
            return position
        center = QPoint(position.x() + self.width() // 2,
                        position.y() + self.height() // 2)

        def distance_to_screen(screen):
            rect = screen.availableGeometry()
            dx = max(rect.left() - center.x(), 0, center.x() - rect.right())
            dy = max(rect.top() - center.y(), 0, center.y() - rect.bottom())
            return dx * dx + dy * dy

        area = min(screens, key=distance_to_screen).availableGeometry()
        max_x = max(area.left(), area.right() - self.width() + 1)
        max_y = max(area.top(), area.bottom() - self.height() + 1)
        return QPoint(max(area.left(), min(position.x(), max_x)),
                      max(area.top(), min(position.y(), max_y)))

    def keep_on_screen(self, *_args):
        if not self.positioning_supported or not self.position_initialized:
            return
        current = self.pos()
        clamped = self.clamp_position(current)
        if clamped != current:
            self.move(clamped)
            self.saved_position = {'x': clamped.x(), 'y': clamped.y()}
            if self.position_changed:
                self.position_changed(self.saved_position)

    def reset_position(self):
        if not self.positioning_supported:
            return
        self.saved_position = None
        self.position_initialized = True
        self.move(self.clamp_position(self.bottom_center_position()))
        if self.position_changed:
            self.position_changed(None)

    def mousePressEvent(self, event):
        if not self.positioning_supported:
            return super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not self.positioning_supported:
            return super().mouseMoveEvent(event)
        if self.drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            desired = event.globalPosition().toPoint() - self.drag_offset
            self.move(self.clamp_position(desired))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not self.positioning_supported:
            return super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self.drag_offset is not None:
            self.drag_offset = None
            self.position_initialized = True
            self.saved_position = {'x': self.x(), 'y': self.y()}
            if self.position_changed:
                self.position_changed(self.saved_position)
            event.accept()
            return
        super().mouseReleaseEvent(event)


def label(text, name=''):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(name)
    return widget


def button(text, slot, name=''):
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(slot)
    return widget


class ProviderDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('API providers')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        layout.addWidget(label('API providers', 'title'))
        layout.addWidget(label('Use an OpenAI-compatible base URL, including /v1.', 'muted'))
        columns = QHBoxLayout()
        layout.addLayout(columns)
        values = load_config()
        self.fields = {}
        for prefix, title in [('stt', 'Transcription'), ('llm', 'Writing')]:
            card = QFrame()
            card.setObjectName('card')
            form = QVBoxLayout(card)
            form.setContentsMargins(16, 16, 16, 16)
            form.addWidget(label(title, 'heading'))
            columns.addWidget(card)
            for key, caption in [('url', 'Base URL'), ('model', 'Model'), ('key', 'API key')]:
                name = prefix + '_' + key
                field = QLineEdit(values[name])
                field.setMinimumWidth(round(225 * parent.scale))
                field.setCursorPosition(0)
                if key == 'key':
                    field.setEchoMode(QLineEdit.EchoMode.Password)
                    field.setPlaceholderText('Optional')
                if name.upper() in os.environ:
                    field.setReadOnly(True)
                    caption += ' · environment'
                form.addWidget(label(caption, 'muted'))
                form.addWidget(field)
                self.fields[name] = field
        self.error = label('Keys are stored locally in your private .env file.', 'muted')
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('Cancel', self.reject))
        actions.addWidget(button('Save providers', self.save, 'primary'))
        layout.addLayout(actions)

    def save(self):
        values = {key: field.text().strip() for key, field in self.fields.items()}
        for prefix in ('stt', 'llm'):
            url = values[prefix + '_url']
            model = values[prefix + '_model']
            if prefix == 'llm' and not (url or model):
                continue
            parsed = QUrl(url)
            if (parsed.scheme() not in ('http', 'https') or not parsed.host()
                    or parsed.userInfo() or parsed.hasQuery() or parsed.hasFragment() or not model):
                self.error.setText('Enter a valid server URL and model for ' +
                                   ('transcription.' if prefix == 'stt' else 'writing.'))
                return
        try:
            save_config(values)
        except OSError:
            self.error.setText('Could not write the provider file. Check directory permissions.')
            return
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.settings = dict(app.settings)
        self.setWindowTitle('Not So Minimal Whisper')
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.save_settings)
        root = QWidget()
        self.setCentralWidget(root)
        self.layout_box = box = QVBoxLayout(root)
        header = QHBoxLayout()
        box.addLayout(header)
        self.logo = QLabel()
        header.addWidget(self.logo)
        header.addWidget(label('Not So Minimal Whisper', 'title'))
        header.addStretch()
        self.state_badge = label('Checking…', 'badge')
        header.addWidget(self.state_badge)
        self.providers = button('Providers', self.configure)
        header.addWidget(self.providers)

        hero = QFrame()
        hero.setObjectName('card')
        box.addWidget(hero)
        self.hero = row = QHBoxLayout(hero)
        self.record = button('●   Record', self.toggle_record, 'primary')
        row.addWidget(self.record)
        hints = QVBoxLayout()
        hints.setSpacing(3)
        self.hint = label('', 'heading')
        self.subtitle = label('', 'muted')
        hints.addWidget(self.hint)
        hints.addWidget(self.subtitle)
        row.addLayout(hints, 1)
        self.modes = []
        for mode, title in [('transcribe', 'Transcribe'), ('write', 'Write')]:
            choice = button(title, lambda checked, m=mode: self.change_mode(m), 'mode')
            choice.setCheckable(True)
            choice.setChecked(self.settings['mode'] == mode)
            row.addWidget(choice)
            self.modes.append(choice)

        self.columns = columns = QHBoxLayout()
        box.addLayout(columns)
        self.captions = []
        self.forms = []
        def panel(title):
            card = QFrame()
            card.setObjectName('card')
            columns.addWidget(card, 1)
            form = QVBoxLayout(card)
            self.forms.append(form)
            form.addWidget(label(title, 'section'))
            return form

        def setting(form, title, control):
            line = QHBoxLayout()
            caption = label(title)
            self.captions.append(caption)
            line.addWidget(caption)
            line.addWidget(control, 1)
            form.addLayout(line)

        audio = panel('VOICE INPUT')
        self.audio_source = QComboBox()
        self.audio_source.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.audio_source.setAccessibleName('Microphone')
        self.audio_source.showPopup = self.show_inputs
        audio.addWidget(self.audio_source)
        meter = QHBoxLayout()
        self.audio_meter_toggle = button('Monitor input', self.monitor_input_changed)
        self.audio_meter_toggle.setCheckable(True)
        self.audio_level = QProgressBar()
        self.audio_level.setTextVisible(False)
        self.audio_level.setValue(0)
        meter.addWidget(self.audio_meter_toggle)
        meter.addWidget(self.audio_level, 1)
        audio.addLayout(meter)
        self.message = label('', 'muted')
        self.audio_meter_buffer = bytearray()
        self.audio_meter_process = QProcess(self)
        self.audio_meter_process.readyReadStandardOutput.connect(self.read_audio_meter)
        self.audio_meter_process.errorOccurred.connect(self.audio_meter_error)
        self.refresh_audio_sources()
        self.audio_source.currentIndexChanged.connect(self.audio_source_changed)
        self.language = QComboBox()
        for title, code in read_languages():
            self.language.addItem(title, code)
        self.language.setCurrentIndex(max(0, self.language.findData(self.settings['language'])))
        self.language.currentIndexChanged.connect(lambda: self.schedule_save())
        setting(audio, 'Language', self.language)
        self.shortcuts = {}
        for key, title in [('shortcut', 'Transcribe'), ('write_shortcut', 'Write')]:
            editor = QKeySequenceEdit(QKeySequence(self.settings[key]))
            editor.setMaximumSequenceLength(1)
            editor.keySequenceChanged.connect(self.shortcut_changed)
            self.shortcuts[key] = editor
            setting(audio, title, editor)

        output = panel('OUTPUT & APPEARANCE')
        self.copy = button('', self.copy_changed)
        self.copy.setCheckable(True)
        self.copy.setChecked(self.settings['copy_to_clipboard'])
        self.copy.setToolTip('When off, text is still copied if insertion fails.')
        setting(output, 'Always copy', self.copy)
        self.theme_toggle = button('', self.toggle_theme)
        self.theme_toggle.setCheckable(True)
        self.theme_toggle.setChecked(self.settings['theme'] == 'dark')
        setting(output, 'Theme', self.theme_toggle)
        self.scale_selector = QComboBox()
        for percent in SCALE_PRESETS:
            self.scale_selector.addItem(f'{percent}%', percent)
        self.scale_selector.setCurrentIndex(SCALE_PRESETS.index(self.settings['scale_percent']))
        self.scale_selector.currentIndexChanged.connect(self.scale_changed)
        setting(output, 'Interface size', self.scale_selector)
        self.reset = button('Reset position', app.reset_overlay_position)
        self.reset.setDisabled(bool(os.environ.get('WAYLAND_DISPLAY')) or
                               os.environ.get('XDG_SESSION_TYPE') == 'wayland')
        setting(output, 'Indicator', self.reset)
        output.addStretch()
        footer = QHBoxLayout()
        box.addLayout(footer)
        self.message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        footer.addWidget(self.message, 1)
        self.toggle = button('Start Whisper', self.toggle_service)
        footer.addWidget(self.toggle)
        self.apply_theme()
        self.update_service_controls(False)

    def configure(self):
        if ProviderDialog(self).exec():
            self.message.setText('Providers saved')
            self.update_hint()

    def update_hint(self):
        config = load_config()
        model = config['llm_model' if self.modes[1].isChecked() else 'stt_model']
        key = 'write_shortcut' if self.modes[1].isChecked() else 'shortcut'
        self.hint.setText('Tap or hold ' + shortcut_label(self.settings[key]))
        self.subtitle.setText(model or 'Configure providers')
        self.subtitle.setToolTip(model)
        self.subtitle.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def change_mode(self, mode):
        self.modes[0].setChecked(mode == 'transcribe')
        self.modes[1].setChecked(mode == 'write')
        self.save_settings()

    def copy_changed(self, checked):
        self.copy.setText('On' if checked else 'Off')
        self.save_settings()

    def toggle_theme(self, _dark):
        self.save_settings()

    def scale_changed(self):
        self.save_settings()

    def schedule_save(self, delay=300):
        self.message.setText('Saving…')
        self._save_timer.start(delay)

    def shortcut_values(self):
        values = {key: editor.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
                  for key, editor in self.shortcuts.items()}
        if not all(map(valid_shortcut_sequence, values.values())):
            self.message.setText('Enter a complete shortcut to save.')
        elif len(set(values.values())) < 2:
            self.message.setText('Choose different shortcuts for Transcribe and Write.')
        else:
            return values
        return None

    def shortcut_changed(self, _sequence):
        self._save_timer.stop()
        if self.shortcut_values():
            self.schedule_save(650)

    def save_settings(self):
        self._save_timer.stop()
        shortcuts = self.shortcut_values()
        if shortcuts is None:
            for key, editor in self.shortcuts.items():
                editor.blockSignals(True)
                editor.setKeySequence(QKeySequence(self.settings[key]))
                editor.blockSignals(False)
            shortcuts = {key: self.settings[key] for key in self.shortcuts}
        updated = dict(**shortcuts, language=self.language.currentData(),
                       audio_source=self.audio_source.currentData() or '',
                       theme='dark' if self.theme_toggle.isChecked() else 'light',
                       mode='write' if self.modes[1].isChecked() else 'transcribe',
                       copy_to_clipboard=self.copy.isChecked(),
                       scale_percent=self.scale_selector.currentData(),
                       overlay_position=self.app.settings.get('overlay_position'))
        try:
            write_settings(updated)
        except OSError:
            self.message.setText('Could not save settings. Check file permissions.')
            return
        restart = any(updated[k] != self.settings[k] for k in ('shortcut', 'write_shortcut', 'language'))
        self.settings = updated
        self.app.settings = dict(updated)
        self.app.refresh_theme()
        self.message.setToolTip('')
        self.message.setText('Saved')
        if restart and service_running():
            result = service_action('restart', background=True)
            if isinstance(result, Exception) or result.returncode:
                self.message.setText('Saved, but Whisper could not restart.')
            else:
                self.message.setText('Restarting…')
        self.app.refresh_status()

    def toggle_service(self):
        result = service_action('stop' if service_running() else 'start')
        if isinstance(result, Exception) or result.returncode:
            self.message.setText('Could not change listener state. Check the service log.')
        self.app.refresh_status()

    def toggle_record(self):
        if self._save_timer.isActive():
            self.save_settings()
        try:
            pid = fallback_listener_pid()
            if not pid:
                raise RuntimeError
            os.kill(pid, signal.SIGUSR2)
        except (OSError, RuntimeError):
            self.message.setText('Start Whisper before recording.')

    def update_service_controls(self, running, state='stopped'):
        self.toggle.setText('Stop Whisper' if running else 'Start Whisper')
        if not running and self.message.text() == 'Ready to record':
            self.message.clear()
        self.record.setEnabled(running and state in ('recording', 'listening', 'success', 'error'))
        self.record.setText({'recording': '■   Finish', 'transcribing': 'Processing…',
                             'generating': 'Writing…', 'delivering': 'Inserting…'}.get(state, '●   Record'))
        if state == 'listening' and self.message.text() == 'Restarting…':
            self.message.setText('Saved')

    def apply_theme(self):
        c = THEMES[self.settings['theme']]
        self.scale = self.settings['scale_percent'] / 100
        px = lambda n: round(n * self.scale)
        self.logo.setPixmap(make_icon(self.settings['theme']).pixmap(px(36), px(36)))
        self.theme_toggle.setText(self.settings['theme'].title())
        self.copy.setText('On' if self.copy.isChecked() else 'Off')
        self.update_hint()
        self.layout_box.setContentsMargins(px(22), px(18), px(22), px(16))
        self.layout_box.setSpacing(px(16))
        self.columns.setSpacing(px(14))
        for layout in [self.hero, *self.forms]:
            layout.setContentsMargins(*[px(18)] * 4)
            layout.setSpacing(px(12))
        for caption in self.captions:
            caption.setFixedWidth(px(104))
        self.audio_level.setFixedHeight(px(6))
        self.record.setFixedSize(px(142), px(48))
        self.setStyleSheet(f"""
            QWidget {{ color:{c['text']}; background:transparent; font-size:{px(14)}px }}
            QMainWindow, QDialog, QComboBox QAbstractItemView, QMenu {{ background:{c['window']} }}
            QFrame#card {{ background:{c['panel']}; border:1px solid {c['line']}; border-radius:{px(14)}px }}
            QLabel#title {{ font-size:{px(21)}px; font-weight:700 }}
            QLabel#heading {{ font-size:{px(15)}px; font-weight:600 }}
            QLabel#muted, QLabel#section {{ color:{c['muted']}; font-size:{px(13)}px }}
            QLabel#section {{ font-size:{px(11)}px; font-weight:700; letter-spacing:1px }}
            QLabel#badge {{ background:{c['raised']}; padding:{px(6)}px {px(12)}px; border-radius:{px(13)}px; font-size:{px(12)}px }}
            QPushButton, QComboBox, QDialog QLineEdit {{
                background:{c['raised']}; border:1px solid {c['line']}; border-radius:{px(8)}px;
                padding:0 {px(13)}px; min-height:{px(36)}px }}
            QKeySequenceEdit QLineEdit {{ border:1px solid {c["line"]}; background:{c["raised"]}; border-radius:{px(8)}px; padding:0 {px(10)}px; min-height:{px(36)}px }}
            QComboBox::drop-down {{ width:0; border:none }}
            QComboBox QAbstractItemView {{ selection-background-color:{c['raised']}; selection-color:{c['text']} }}
            QPushButton:hover, QComboBox:hover, QLineEdit:focus, QKeySequenceEdit:focus, QPushButton:focus {{ border-color:{c['muted']} }}
            QPushButton#primary, QPushButton#mode:checked {{ background:{c['accent']}; color:{c['accent_text']}; font-weight:600 }}
            QPushButton:disabled {{ color:{c['muted']} }}
            QProgressBar {{ border:none; background:{c['line']}; border-radius:3px }}
            QProgressBar::chunk {{ background:{c['text']}; border-radius:3px }}
        """)
        self.ensurePolished()
        for layout in [self.hero, *self.forms, self.layout_box]:
            layout.invalidate()
            layout.activate()
        content = self.centralWidget()
        self.setFixedSize(max(px(760), content.minimumSizeHint().width()),
                          content.sizeHint().height())

    def show_inputs(self):
        self.refresh_audio_sources()
        QComboBox.showPopup(self.audio_source)

    def refresh_audio_sources(self):
        selected = self.audio_source.currentData()
        if selected is None:
            selected = self.settings.get('audio_source', '')
        default, devices = read_audio_sources()
        self.audio_source.blockSignals(True)
        self.audio_source.clear()
        self.audio_source.addItem('System default', '')
        for description, source_name in devices:
            label = description + (' · default' if source_name == default else '')
            self.audio_source.addItem(label, source_name)
        selected_index = self.audio_source.findData(selected)
        if selected and selected_index < 0:
            self.audio_source.addItem(f'Unavailable · {selected}', selected)
            selected_index = self.audio_source.count() - 1
        self.audio_source.setCurrentIndex(max(0, selected_index))
        self.audio_source.blockSignals(False)
        self.audio_source.setToolTip(self.audio_source.currentText())
        if not devices:
            self.message.setText('No inputs found. Check your audio server.')
        elif self.audio_meter_process.state() == QProcess.ProcessState.NotRunning:
            self.message.setText('Ready to record' if self.record.isEnabled() else '')

    def audio_source_changed(self, _index):
        # Keep the saved snapshot intact until save_settings compares it with
        # the selection. Mutating it here hides the change from the listener.
        self.audio_source.setToolTip(self.audio_source.currentText())
        self.save_settings()
        if self.audio_meter_toggle.isChecked():
            self.start_audio_meter()

    def monitor_input_changed(self, enabled):
        if enabled:
            self.audio_meter_toggle.setText('Stop monitoring')
            self.start_audio_meter()
        else:
            self.audio_meter_toggle.setText('Monitor input')
            self.stop_audio_meter()

    def start_audio_meter(self):
        if self.audio_meter_process.state() != QProcess.ProcessState.NotRunning:
            self.audio_meter_process.terminate()
            self.audio_meter_process.waitForFinished(500)
        source = self.audio_source.currentData()
        try:
            command = AudioBackend.detect().meter_command(source, 16000, 1)
        except AudioBackendError as exc:
            self.message.setText(str(exc))
            return
        self.audio_meter_buffer.clear()
        self.audio_level.setValue(0)
        self.message.setText('Listening for microphone level…')
        self.audio_meter_process.start(command[0], command[1:])

    def stop_audio_meter(self):
        if self.audio_meter_process.state() != QProcess.ProcessState.NotRunning:
            self.audio_meter_process.terminate()
            if not self.audio_meter_process.waitForFinished(1000):
                self.audio_meter_process.kill()
                self.audio_meter_process.waitForFinished(500)
        self.audio_level.setValue(0)
        self.message.setText('')

    def read_audio_meter(self):
        self.audio_meter_buffer.extend(bytes(self.audio_meter_process.readAllStandardOutput()))
        usable = len(self.audio_meter_buffer) & ~1
        if usable < 64:
            return
        data = bytes(self.audio_meter_buffer[:usable])
        del self.audio_meter_buffer[:usable]
        count = usable // 2
        samples = struct.unpack('<' + 'h' * count, data)
        rms = math.sqrt(sum(sample * sample for sample in samples) / count) / 32768
        decibels = 20 * math.log10(max(rms, 0.000001))
        self.audio_level.setValue(max(0, min(100, round((decibels + 60) * 100 / 60))))

    def audio_meter_error(self, _error):
        if self.isVisible():
            self.message.setText(
                'Microphone meter unavailable. Check PipeWire and the selected input source.')

    def showEvent(self, event):
        self.refresh_audio_sources()
        super().showEvent(event)

    def hideEvent(self, event):
        self.audio_meter_toggle.blockSignals(True)
        self.audio_meter_toggle.setChecked(False)
        self.audio_meter_toggle.setText('Monitor input')
        self.audio_meter_toggle.blockSignals(False)
        self.stop_audio_meter()
        super().hideEvent(event)

class Controller:
    def __init__(self, app, open_settings=False):
        self.app = app
        self.settings = read_json(SETTINGS, DEFAULTS)
        self.settings['scale_percent'] = normalized_scale(
            self.settings.get('scale_percent', 100))
        self.window = MainWindow(self)
        self.window.setWindowIcon(make_icon(self.settings['theme']))
        self.overlay = Overlay(self.settings['theme'], self.settings.get('overlay_position'),
                               self.overlay_position_changed,
                               self.settings.get('scale_percent', 100))
        self.overlay.cancel_button.clicked.connect(self.cancel_active_operation)
        for screen in app.screens():
            screen.geometryChanged.connect(self.overlay.keep_on_screen)
            screen.availableGeometryChanged.connect(self.overlay.keep_on_screen)
        app.screenAdded.connect(self.screen_added)
        app.screenRemoved.connect(self.overlay.keep_on_screen)
        self.tray = (QSystemTrayIcon(make_icon(self.settings['theme']), app)
                     if QSystemTrayIcon.isSystemTrayAvailable() else None)
        self.menu = QMenu()
        self.status_action = self.menu.addAction('Not So Minimal Whisper: checking…')
        self.status_action.setEnabled(False)
        self.menu.addSeparator()
        self.settings_action = self.menu.addAction('Settings')
        self.toggle_action = self.menu.addAction('Stop Whisper')
        self.menu.addSeparator()
        self.quit_action = self.menu.addAction('Quit tray app')
        if self.tray:
            self.tray.setContextMenu(self.menu)
            self.tray.setToolTip('Not So Minimal Whisper · checking status')
            self.tray.activated.connect(self.tray_activated)
        self.settings_action.triggered.connect(self.show_settings)
        self.toggle_action.triggered.connect(self.toggle_service)
        self.quit_action.triggered.connect(app.quit)
        if self.tray:
            self.tray.show()
        self.last_notice = time.time()
        self.last_phase = None
        self.dismissed_operation_id = None
        self.overlay_operation_id = None
        self.cancel_waiting = False
        self.listener_running = False
        self.timer = QTimer(app)
        self.timer.timeout.connect(self.refresh_status)
        self.timer.start(1000)
        self.waveform_timer = QTimer(app)
        self.waveform_timer.timeout.connect(self.refresh_waveform)
        self.waveform_timer.start(60)
        self.refresh_status()
        if open_settings:
            self.show_settings()

    def screen_added(self, screen):
        screen.geometryChanged.connect(self.overlay.keep_on_screen)
        screen.availableGeometryChanged.connect(self.overlay.keep_on_screen)
        QTimer.singleShot(0, self.overlay.keep_on_screen)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_settings()

    def show_settings(self):
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def toggle_service(self):
        action = 'stop' if service_running() else 'start'
        service_action(action)
        QTimer.singleShot(600, self.refresh_status)

    def overlay_position_changed(self, position):
        self.settings['overlay_position'] = position
        self.window.settings['overlay_position'] = position
        self.window.schedule_save(300)

    def reset_overlay_position(self):
        self.overlay.reset_position()

    def cancel_active_operation(self):
        try:
            pid = int(PTT_PID.read_text(encoding='ascii').strip())
            command = Path('/proc', str(pid), 'cmdline').read_bytes()
            if b'minimal-whisper-ptt.py' not in command:
                raise RuntimeError('The listener process could not be verified.')
            os.kill(pid, signal.SIGUSR1)
        except (OSError, ValueError, RuntimeError) as exc:
            self.window.message.setText(f'Could not cancel the current task: {exc}')
            return
        self.dismissed_operation_id = self.overlay_operation_id
        self.cancel_waiting = True
        self.window.message.setText('Cancelling…')
        self.overlay.wave.set_live_levels(None)
        self.overlay.hide()

    def refresh_waveform(self):
        current = read_json(STATE, {'state': 'stopped'})
        if (current.get('state'), current.get('detail') == 'locked') != self.last_phase or (
                current.get('updated', 0) > self.last_notice and current.get('state') in ('error', 'success')):
            self.refresh_status()
        else:
            self.refresh_overlay(current)

    def refresh_overlay(self, current):
        state = current.get('state', 'stopped')
        operation_id = current.get('operation_id')
        visible = (self.listener_running and state in ('recording', 'generating', 'transcribing', 'delivering')
                   and (self.dismissed_operation_id is None
                        or operation_id != self.dismissed_operation_id))
        if self.cancel_waiting and (operation_id != self.dismissed_operation_id
                                    or state not in ('recording', 'generating', 'transcribing', 'delivering')):
            self.cancel_waiting = False
            self.window.message.setText('Cancelled; ready for the next recording.')
        if visible:
            if not self.overlay.feedback.isHidden():
                self.overlay.set_feedback()
            self.overlay_operation_id = operation_id
            label = {'delivering': 'INSERTING', 'transcribing': 'PROCESSING', 'generating': 'GENERATING'}.get(state, 'LISTENING')
            if state == 'recording' and current.get('detail') == 'locked':
                label = 'LOCKED'
            if self.overlay.label.text() != label:
                self.overlay.label.setText(label)
            self.overlay.wave.set_live_levels(
                current.get('waveform') if state == 'recording' else None)
            if not self.overlay.isVisible():
                self.overlay.show_bottom_center()
        elif state not in ('success', 'error') or not self.overlay.feedback_timer.isActive():
            if state in ('success', 'error') and current.get('updated', 0) > self.last_notice:
                return
            self.overlay.wave.set_live_levels(None)
            self.overlay.hide()

    def refresh_theme(self):
        if self.tray:
            self.tray.setIcon(make_icon(self.settings['theme']))
        self.overlay.apply_scale(self.settings["scale_percent"])
        self.window.setWindowIcon(make_icon(self.settings['theme']))
        self.window.apply_theme()
        self.overlay.apply_theme(self.settings['theme'])

    def refresh_status(self):
        current = read_json(STATE, {'state': 'stopped'})
        state = current.get('state', 'stopped')
        running = service_running()
        if not running and state not in ('stopped', 'error'):
            state = 'stopped'
        elif running and state == 'stopped':
            state = 'listening'
        self.last_phase = (current.get('state'), current.get('detail') == 'locked')
        self.listener_running = running
        self.refresh_overlay({**current, 'state': state})

        status = {'recording': 'Recording', 'transcribing': 'Processing',
                  'generating': 'Generating', 'delivering': 'Inserting',
                  'listening': 'Ready', 'success': 'Done', 'error': 'Needs attention',
                  'stopped': 'Stopped'}.get(state, state.title())
        if state == 'success' and time.time() - current.get('updated', 0) > 4:
            status = 'Ready'
        self.window.state_badge.setText('●  ' + status)
        self.window.update_service_controls(running, state)
        if state in ('recording', 'transcribing', 'generating', 'delivering'):
            self.window.message.setText({
                'recording': ('Recording locked · Press the same shortcut to finish'
                              if current.get('detail') == 'locked' else 'Listening…'),
                'transcribing': 'Transcribing speech…',
                'generating': 'Writing from your instructions…', 'delivering': 'Inserting text…'
            }[state])
        self.status_action.setText('Not So Minimal Whisper · ' + status)
        self.toggle_action.setText('Stop Whisper' if running else 'Start Whisper')
        if self.tray:
            self.tray.setToolTip('Not So Minimal Whisper · ' + status)
        if current.get('state') in ('success', 'error') and current.get('updated', 0) > self.last_notice:
            self.last_notice = current['updated']
            detail = current.get('detail') or status
            metrics = self.window.message.fontMetrics()
            summary = metrics.elidedText(detail, Qt.TextElideMode.ElideRight,
                                         max(100, self.window.message.width()))
            self.window.message.setText(summary)
            self.window.message.setToolTip(detail)
            self.overlay.show_result(detail, current['state'] == 'error')


def main():
    open_settings = '--background' not in sys.argv
    app = QApplication(sys.argv)
    app.setApplicationName('Not So Minimal Whisper')
    app.setQuitOnLastWindowClosed(False)
    socket = QLocalSocket()
    socket.connectToServer('minimal-whisper-control')
    if socket.waitForConnected(1000):
        if open_settings:
            socket.write(b'show')
            socket.waitForBytesWritten(500)
        return 0
    QLocalServer.removeServer('minimal-whisper-control')
    server = QLocalServer()
    if not server.listen('minimal-whisper-control'):
        print(f'Could not create the Not So Minimal Whisper instance socket: {server.errorString()}',
              file=sys.stderr)
        return 1
    controller = Controller(app, open_settings)
    CONTROL_PID.parent.mkdir(parents=True, exist_ok=True)
    CONTROL_PID.write_text(f'{os.getpid()}\n', encoding='ascii')

    def remove_pidfile():
        try:
            if int(CONTROL_PID.read_text(encoding='ascii').strip()) == os.getpid():
                CONTROL_PID.unlink()
        except (OSError, ValueError):
            pass

    app.aboutToQuit.connect(remove_pidfile)

    def receive_request():
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            if client.waitForReadyRead(500):
                request = bytes(client.readAll()).decode('utf-8', errors='replace')
                if request == 'show':
                    controller.show_settings()
            client.disconnectFromServer()

    server.newConnection.connect(receive_request)
    app._whisper_instance_server = server
    app._whisper_controller = controller
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
