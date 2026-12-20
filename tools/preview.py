"""Render real widgets with synthetic status and no access to the user's settings."""
import importlib.util
import os
from pathlib import Path
import time
from unittest.mock import Mock

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
source = Path(__file__).resolve().parents[1] / 'src/minimal-whisper-control.py'
spec = importlib.util.spec_from_file_location('control', source)
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


def preview(directory):
    directory.mkdir(exist_ok=True, parents=True)
    app = ui.QApplication([])
    ui.service_running = lambda: True
    ui.read_audio_sources = lambda: ('mic', [('Built-in microphone', 'mic')])
    ui.load_config = lambda: dict(stt_url='https://example.org/v1', stt_model='speech-model',
                                  llm_url='https://example.org/v1', llm_model='writing-model', stt_key='', llm_key='')
    status = dict(state='listening')
    ui.read_json = lambda path, defaults: dict(status if path == ui.STATE else defaults)
    ui.write_settings = Mock()
    ctl = ui.Controller(app, True)
    window = ctl.window
    def snap(widget, name):
        app.processEvents()
        widget.grab().save(str(directory / (name + '.png')))
    for width, phase in [(660, 'listening'), (920, 'recording'), (660, 'transcribing'), (760, 'generating'),
                         (760, 'error'), (760, 'success')]:
        if phase == 'generating':
            window.modes[1].click()
            window.theme_toggle.click()
        status.update(state=phase, updated=time.time(), detail={
            'error': 'Authentication failed. Check the API key and permissions.',
            'success': 'Inserted and copied'}.get(phase, ''))
        ctl.refresh_status()
        window.resize(width, 800)
        snap(window, phase)
        if ctl.overlay.isVisible():
            snap(ctl.overlay, phase + '-overlay')
        if phase == 'recording':
            ctl.refresh_overlay({**status, 'detail': 'locked'})
            snap(ctl.overlay, 'locked-overlay')
        if phase in ('success', 'error'):
            if phase == 'success':
                ctl.overlay.show_result('Copied', False)
                snap(ctl.overlay, 'clipboard-overlay')
    dialog = ui.ProviderDialog(window)
    dialog.show()
    snap(dialog, 'providers')
    for percent in ui.SCALE_PRESETS[::-1]:
        window.scale_selector.setCurrentIndex(window.scale_selector.findData(percent))
        snap(window, f'scale-{percent}')


if __name__ == '__main__':
    preview(Path('/tmp/minimal-whisper-preview'))
