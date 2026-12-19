import unittest
from unittest.mock import patch
from src import delivery


class DeliveryTests(unittest.TestCase):
    def test_delivery_paths(self):
        for target, copy, fails, expected, copies in [
            (object(), False, False, 'Inserted into focused field', 0),
            (object(), True, False, 'Inserted and copied', 1),
            (None, False, False, 'Copied', 1),
            (object(), False, True, 'Copied', 1),
        ]:
            with self.subTest(expected=expected), \
                 patch.object(delivery, 'focused_editable', return_value=target), \
                 patch.object(delivery, 'insert_text', side_effect=RuntimeError() if fails else None), \
                 patch.object(delivery, 'copy_text') as clipboard:
                self.assertEqual(delivery.deliver('hello', copy, lambda: False), expected)
                self.assertEqual(clipboard.call_count, copies)

    def test_browser_without_accessibility_uses_paste_before_copy_fallback(self):
        for success in (True, False):
            with patch.object(delivery, '_x11_target', return_value=(42, 'ctrl+v')), \
                 patch.object(delivery, 'focused_editable', return_value=None), \
                 patch.object(delivery, '_paste_x11', return_value=success) as paste, \
                 patch.object(delivery, 'copy_text') as clipboard:
                status = delivery.deliver('draft', False, lambda: False)
                paste.assert_called_once()
                self.assertEqual(status, 'Inserted into focused field' if success else 'Copied')
                self.assertEqual(clipboard.called, not success)

    def test_cancel_prevents_delivery(self):
        with patch.object(delivery, 'copy_text') as clipboard:
            self.assertIsNone(delivery.deliver('hello', True, lambda: True))
            clipboard.assert_not_called()

class AccessibilityTests(unittest.TestCase):
    def test_only_active_window_and_not_password(self):
        from types import SimpleNamespace
        state = SimpleNamespace(ACTIVE='active', FOCUSED='focused', EDITABLE='editable')
        api = SimpleNamespace(StateType=state, Role=SimpleNamespace(PASSWORD_TEXT='password'))
        class Node:
            def __init__(self, states=(), role='', children=()):
                self.states, self.role, self.children = states, role, children
            def get_state_set(self):
                return SimpleNamespace(contains=lambda state: state in self.states)
            def get_role(self): return self.role
            def get_child_count(self): return len(self.children)
            def get_child_at_index(self, index): return self.children[index]
        old = Node(('focused', 'editable'))
        password = Node(('focused', 'editable'), 'password')
        root = Node(children=[Node(children=[Node(children=[old]), Node(('active',), children=[password])])])
        self.assertIs(delivery._find_focused(root, api), delivery.BLOCKED)
        password.role = 'text'
        self.assertIs(delivery._find_focused(root, api), password)

    def test_unicode_length_is_utf8_bytes(self):
        from unittest.mock import Mock
        editable = Mock()
        editable.insert_text.return_value = True
        target = Mock()
        target.get_editable_text_iface.return_value = editable
        target.get_text_iface.return_value.get_caret_offset.return_value = 4
        delivery.insert_text(target, 'Grüße')
        editable.insert_text.assert_called_once_with(4, 'Grüße', len('Grüße'.encode()))

    def test_clipboard_failure_is_reported_without_claiming_copy(self):
        with patch.object(delivery, 'focused_editable', return_value=object()), \
             patch.object(delivery, 'insert_text'), \
             patch.object(delivery, 'copy_text', side_effect=RuntimeError()):
            self.assertIn('clipboard unavailable', delivery.deliver('hello', True, lambda: False))


class ClipboardTests(unittest.TestCase):
    def test_offscreen_clipboard_preserved_then_replaced(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        if app.platformName() != 'offscreen':
            self.skipTest('Requires an isolated clipboard')
        clipboard = app.clipboard()
        clipboard.setText('previous')
        self.addCleanup(clipboard.clear)
        with patch.object(delivery, 'focused_editable', return_value=object()), \
             patch.object(delivery, 'insert_text'):
            delivery.deliver('speech', False, lambda: False)
            self.assertEqual(clipboard.text(), 'previous')
            delivery.deliver('speech', True, lambda: False)
            self.assertEqual(clipboard.text(), 'speech')
        with patch.object(delivery, 'focused_editable', return_value=None):
            delivery.deliver('draft', False, lambda: False)
            self.assertEqual(clipboard.text(), 'draft')
