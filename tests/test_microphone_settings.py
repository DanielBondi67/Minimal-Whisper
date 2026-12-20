"""Offscreen checks for live settings and content sizing."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication, QPushButton

spec = importlib.util.spec_from_file_location(
    'control', Path(__file__).resolve().parents[1] / 'src/minimal-whisper-control.py')
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'settings.json'
        for name, value in [('SETTINGS', self.path), ('service_running', lambda: True),
                            ('read_audio_sources', lambda: ('mic', [('Built-in', 'mic')])),
                            ('load_config', lambda: {'stt_model': 'speech', 'llm_model': 'gemma'})]:
            self.enterContext(patch.object(control, name, value))
        app = Mock(settings={**control.DEFAULTS, 'audio_source': 'disconnected'})
        self.window = control.MainWindow(app)
        app.refresh_theme.side_effect = self.window.apply_theme
        self.window.show()
        self.addCleanup(self.window.close)

    def test_microphone_and_mode_apply_to_next_recording(self):
        with patch.object(control, 'service_action') as action:
            self.window.audio_source.setCurrentIndex(1)
            self.window.modes[1].click()
            self.window.copy.click()
            action.assert_not_called()
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['audio_source'], 'mic')
        self.assertEqual(saved['mode'], 'write')
        self.assertTrue(saved['copy_to_clipboard'])

    def test_failed_save_can_retry(self):
        with patch.object(control, 'write_settings', side_effect=OSError()):
            self.window.audio_source.setCurrentIndex(1)
        self.assertEqual(self.window.settings['audio_source'], 'disconnected')
        self.window.save_settings()
        self.assertEqual(json.loads(self.path.read_text())['audio_source'], 'mic')

    def test_fixed_window_and_scale_down(self):
        w = self.window
        heights = []
        for percent in (150, 125, 100, 75):
            w.scale_selector.setCurrentIndex(w.scale_selector.findData(percent))
            self.assertEqual(w.minimumSize(), w.maximumSize())
            w.resize(100, 100)
            self.qt.processEvents()
            heights.append(w.height())
            width = w.width()
            w.resize(width + 200, 1500)
            self.assertEqual(w.height(), heights[-1])
            self.assertEqual(w.width(), width)
            self.assertEqual(width, round(760 * percent / 100))
            for btn in w.findChildren(QPushButton):
                self.assertLess(btn.fontMetrics().horizontalAdvance(btn.text()), btn.width())
        self.assertTrue(all(a > b for a, b in zip(heights, heights[1:])))

    def test_record_control_tracks_listener(self):
        for state, enabled in [('stopped', False), ('listening', True), ('recording', True),
                               ('generating', False), ('success', True), ('error', True)]:
            self.window.update_service_controls(state != 'stopped', state)
            self.assertEqual(self.window.record.isEnabled(), enabled)

    def test_conflict_rejected_and_separate_bindings_persist(self):
        w = self.window
        w.shortcuts['write_shortcut'].setKeySequence(w.shortcuts['shortcut'].keySequence())
        self.assertIn('different shortcuts', w.message.text())
        self.assertFalse(w._save_timer.isActive())
        w.shortcuts['write_shortcut'].setKeySequence(control.QKeySequence('Meta+Ctrl+J'))
        with patch.object(control, 'service_running', return_value=False):
            w.save_settings()
        saved = json.loads(self.path.read_text())
        self.assertEqual(control.QKeySequence(saved['write_shortcut']), control.QKeySequence('Meta+Ctrl+J'))
        self.assertEqual(control.QKeySequence(saved['shortcut']), control.QKeySequence('Meta+Ctrl+Y'))
