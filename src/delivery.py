"""Insert text through the desktop accessibility interface or copy it."""


import time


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
                return None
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


def deliver(text, copy, cancelled, clipboard_only=False):
    if cancelled():
        return None
    if clipboard_only:
        copy_text(text)
        return 'Copied to clipboard'
    target = focused_editable()
    if cancelled():
        return None
    inserted = False
    if target is not None:
        try:
            insert_text(target, text)
            inserted = True
        except Exception:
            pass
    if cancelled():
        return None
    if copy or not inserted:
        try:
            copy_text(text)
        except Exception as exc:
            if inserted:
                return 'Inserted into focused field; clipboard unavailable'
            raise RuntimeError('Could not insert or copy text. Check clipboard access.') from exc
    if inserted:
        return 'Inserted and copied to clipboard' if copy else 'Inserted into focused field'
    return 'Copied to clipboard'
