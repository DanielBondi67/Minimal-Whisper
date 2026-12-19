"""Insert text through the desktop accessibility interface or copy it."""


import shutil
import subprocess
import time

BLOCKED = object()


def _find_focused(desktop, atspi, limit=2000, seconds=0.5):
    deadline = time.monotonic() + seconds
    remaining = limit
    def children(node):
        try:
            for i in range(min(node.get_child_count(), limit)):
                yield node.get_child_at_index(i)
        except Exception:
            return
    windows = []
    for application in children(desktop):
        for window in children(application):
            if time.monotonic() >= deadline:
                return None
            try:
                if window.get_state_set().contains(atspi.StateType.ACTIVE):
                    windows.append(window)
            except Exception:
                continue
    stack = windows
    while stack and remaining > 0 and time.monotonic() < deadline:
        node = stack.pop()
        remaining -= 1
        try:
            states = node.get_state_set()
            if states.contains(atspi.StateType.FOCUSED):
                if (states.contains(atspi.StateType.EDITABLE) and
                        node.get_role() != atspi.Role.PASSWORD_TEXT):
                    return node
                if node.get_role() == atspi.Role.PASSWORD_TEXT:
                    return BLOCKED
                if node.get_role() == atspi.Role.TERMINAL:
                    return None
                if not node.get_child_count():
                    return BLOCKED
            stack.extend(children(node))
        except Exception:
            continue
    return None


def focused_editable():
    try:
        import gi
        gi.require_version('Atspi', '2.0')
        from gi.repository import Atspi
        Atspi.init()
        desktop = Atspi.get_desktop(0)
        return _find_focused(desktop, Atspi)
    except Exception:
        # Accessibility services may disappear while an app is closing.
        return None


def insert_text(target, text):
    editable = target.get_editable_text_iface()
    position = target.get_text_iface().get_caret_offset()
    if position < 0:
        raise RuntimeError('No insertion point is available.')
    if not editable.insert_text(position, text, len(text.encode('utf-8'))):
        raise RuntimeError('The focused field rejected the text.')


def copy_text(text):
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication.instance()
    if app is None:
        raise RuntimeError('Clipboard is unavailable.')
    app.clipboard().setText(text)


def _x11_target():
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication.instance()
    if not app or app.platformName() != 'xcb' or not shutil.which('xdotool'):
        return None
    # Some browsers and terminals expose no editable node at all.
    from Xlib import display
    connection = display.Display()
    try:
        window = connection.get_input_focus().focus
        focus = window.id
        while window:
            names = window.get_wm_class()
            if names:
                classes = {name.lower() for name in names}
                if classes.intersection({'kitty', 'alacritty', 'konsole', 'xfce4-terminal',
                                         'gnome-terminal-server', 'wezterm', 'foot'}):
                    return focus, 'ctrl+shift+v'
                if classes.intersection({'brave-browser', 'chromium', 'google-chrome', 'firefox',
                                         'code', 'vscodium', 'codium', 'electron', 'microsoft-edge'}):
                    return focus, 'ctrl+v'
            window = window.query_tree().parent
    finally:
        connection.close()
    return None


def _paste_x11(text, copy, cancelled, destination):
    from PySide6.QtCore import QMimeData
    from PySide6.QtGui import QGuiApplication

    class PasteData(QMimeData):
        requested = False

        def retrieveData(self, mime, preferred):
            if mime.startswith('text/plain'):
                self.requested = True
            return super().retrieveData(mime, preferred)

    clipboard = QGuiApplication.clipboard()
    previous = QMimeData()
    if not copy:
        original = clipboard.mimeData()
        if original:
            for fmt in original.formats():
                previous.setData(fmt, original.data(fmt))
    if cancelled() or destination != _x11_target():
        return False
    data = PasteData()
    # A terminal may interpret line breaks as submitted commands.
    data.setText(' '.join(text.splitlines()) if destination[1] == 'ctrl+shift+v' else text)
    clipboard.setMimeData(data)
    try:
        if cancelled():
            return False
        subprocess.run(['xdotool', 'key', '--clearmodifiers', destination[1]],
                       check=True, timeout=1, stderr=subprocess.DEVNULL)
        # X11 transfers the data asynchronously when the receiving app requests it.
        # A clipboard manager may request the text before the destination does.
        # Keep serving requests while the destination negotiates its format.
        start = time.monotonic()
        while time.monotonic() - start < 0.65 and not cancelled():
            if data.requested and time.monotonic() - start >= 0.25:
                break
            QGuiApplication.processEvents()
            time.sleep(.005)
        if copy and data.requested and destination[1] == 'ctrl+shift+v':
            clipboard.setText(text)
        return data.requested
    finally:
        if not copy and (cancelled() or data.requested) and clipboard.mimeData() is data:
            clipboard.setMimeData(previous)


def deliver(text, copy, cancelled, clipboard_only=False):
    if cancelled():
        return None
    if clipboard_only:
        copy_text(text)
        return 'Copied'
    try:
        destination = _x11_target()
    except Exception:
        destination = None
    target = focused_editable()
    if cancelled():
        return None
    inserted = False
    if target is not None and target is not BLOCKED:
        try:
            insert_text(target, text)
            inserted = True
        except Exception:
            pass
    if cancelled():
        return None
    if not inserted and destination and target is not BLOCKED:
        try:
            inserted = _paste_x11(text, copy, cancelled, destination)
        except Exception:
            inserted = False
        if cancelled():
            return None
        if inserted:
            return 'Inserted and copied' if copy else 'Inserted into focused field'
    if copy or not inserted:
        try:
            copy_text(text)
        except Exception as exc:
            if inserted:
                return 'Inserted into focused field; clipboard unavailable'
            raise RuntimeError('Could not insert or copy text. Check clipboard access.') from exc
    if inserted:
        return 'Inserted and copied' if copy else 'Inserted into focused field'
    return 'Copied'
