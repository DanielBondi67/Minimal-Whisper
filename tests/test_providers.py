import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from src import providers


class Handler(BaseHTTPRequestHandler):
    status = 200
    calls = []

    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        self.calls.append((self.path, dict(self.headers), data))
        self.send_response(self.status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        result = ({'text': 'spoken words'} if self.path.endswith('/transcriptions') else
                  {'choices': [{'message': {'content': 'written response'}}]})
        self.wfile.write(json.dumps(result).encode())

    def log_message(self, *args):
        pass


class ProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        Handler.status = 200
        Handler.calls.clear()
        self.config = {'stt_model': 'test-speech', 'llm_model': 'test-writing', 'stt_url': f'http://127.0.0.1:{self.server.server_port}/v1',
                       'llm_url': f'http://127.0.0.1:{self.server.server_port}/v1',
                       'stt_key': 'speech-secret', 'llm_key': 'writing-secret'}

    def test_transcription_multipart_and_language(self):
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / 'test.wav'
            wav.write_bytes(b'example wav bytes')
            self.assertEqual(providers.transcribe(wav, 'de', self.config), 'spoken words')
        path, headers, body = Handler.calls[-1]
        self.assertEqual(path, '/v1/audio/transcriptions')
        self.assertEqual(headers['Authorization'], 'Bearer speech-secret')
        self.assertIn(b'example wav bytes', body)
        self.assertIn(b'name="language"\r\n\r\nde', body)
        self.assertIn(b'test-speech', body)

    def test_writing_uses_separate_provider_configuration(self):
        self.assertEqual(providers.write('Write an email', self.config), 'written response')
        path, headers, body = Handler.calls[-1]
        self.assertEqual(path, '/v1/chat/completions')
        self.assertEqual(headers['Authorization'], 'Bearer writing-secret')
        payload = json.loads(body)
        self.assertEqual(payload['model'], 'test-writing')
        self.assertEqual(payload['messages'][1]['content'], 'Write an email')

    def test_http_errors_are_actionable_and_do_not_leak_secrets(self):
        for status, expected in ((401, 'API key'), (404, 'model'), (500, 'HTTP 500')):
            Handler.status = status
            with self.assertRaises(providers.ProviderError) as error:
                providers.write('instruction', self.config)
            self.assertIn(expected, str(error.exception))
            self.assertNotIn('writing-secret', str(error.exception))

    def test_unconfigured_never_sends_requests(self):
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError), patch.dict('os.environ', {}, clear=True):
            config = providers.load_config()
        self.assertFalse(any(config.values()))
        with self.assertRaisesRegex(providers.ProviderError, 'transcription URL'):
            providers.transcribe('missing.wav', 'auto', config)
        with self.assertRaisesRegex(providers.ProviderError, 'writing URL'):
            providers.write('hello', config)
        self.assertFalse(Handler.calls)

    def test_unavailable_server(self):
        self.config['llm_url'] = 'http://127.0.0.1:1/v1'
        with self.assertRaisesRegex(providers.ProviderError, 'unavailable'):
            providers.write('instruction', self.config)

    def test_config_escaping_precedence_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', {'XDG_CONFIG_HOME': directory}, clear=True):
            config = {**self.config, 'stt_key': 'quoted secret # token'}
            providers.save_config(config)
            self.assertEqual(providers.config_path().stat().st_mode & 0o777, 0o600)
            self.assertEqual(providers.load_config()['stt_key'], config['stt_key'])
            with patch.dict('os.environ', {'STT_KEY': 'environment-key'}):
                self.assertEqual(providers.load_config()['stt_key'], 'environment-key')


if __name__ == '__main__':
    unittest.main()
