"""OpenAI-compatible speech and writing providers."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

FIELDS = ('stt_url', 'stt_key', 'stt_model', 'llm_url', 'llm_key', 'llm_model')


def config_path():
    return Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'minimal-whisper/.env'


def load_config(include_environment=True):
    values = dict.fromkeys(FIELDS, '')
    for path in (Path(__file__).resolve().parent.parent / '.env', config_path()):
        try:
            for line in path.read_text().splitlines():
                key, sep, value = line.partition('=')
                key = key.strip().lower()
                if sep and key in values:
                    try:
                        parts = shlex.split(value, comments=True)
                        values[key] = parts[0] if parts else ''
                    except ValueError:
                        continue
        except OSError:
            pass
    if not include_environment:
        return values
    for key in values:
        if key.upper() in os.environ:
            values[key] = os.environ[key.upper()]
    return values


def save_config(values):
    stored = load_config(include_environment=False)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.env-')
    try:
        with os.fdopen(fd, 'w') as stream:
            for key in FIELDS:
                value = stored[key] if key.upper() in os.environ else values[key]
                stream.write(f'{key.upper()}={shlex.quote(str(value))}\n')
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class ProviderError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # A configured endpoint must never forward credentials to a redirect target.
    def redirect_request(self, *args):
        return None


def request(url, key, body, content_type):
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or
                parts.username is not None or parts.query or parts.fragment):
            raise ValueError
    except ValueError:
        raise ProviderError('Check the provider base URL. Use http:// or https:// and include /v1.') from None
    if key and (not key.isascii() or not key.isprintable()):
        raise ProviderError('Check the API key for invalid characters.')
    headers = {'Content-Type': content_type}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(urllib.request.Request(url, body, headers), timeout=180) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise ProviderError('Authentication failed. Check the API key and permissions.') from None
        if code == 404:
            raise ProviderError('Endpoint or model not found. Check the base URL and model name.') from None
        raise ProviderError(f'Provider returned HTTP {code}. Check the endpoint and model configuration.') from None
    except (OSError, ValueError):
        raise ProviderError('Provider unavailable or returned invalid data. Check the server and base URL.') from None


def require_config(config, prefix):
    if not all(config.get(prefix + suffix, '').strip() for suffix in ('_url', '_model')):
        service = 'transcription' if prefix == 'stt' else 'writing'
        raise ProviderError(f'Set the {service} URL and model in Providers or .env.')


def transcribe(path, language, config):
    require_config(config, 'stt')
    boundary = 'minimal-whisper-' + uuid.uuid4().hex
    parts = []
    def field(name, value):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    field('model', config['stt_model'])
    if language and language != 'auto':
        field('language', language)
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="recording.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode() + Path(path).read_bytes() + b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode())
    result = request(config['stt_url'].rstrip('/') + '/audio/transcriptions', config['stt_key'], b''.join(parts), 'multipart/form-data; boundary=' + boundary)
    try:
        return result['text']
    except (KeyError, TypeError):
        raise ProviderError('Transcription provider returned an invalid response.') from None


def write(instruction, config):
    require_config(config, 'llm')
    body = json.dumps({'model': config['llm_model'], 'messages': [{'role': 'system', 'content': 'Write the requested text directly. Do not include conversational preambles.'}, {'role': 'user', 'content': instruction}]}).encode()
    result = request(config['llm_url'].rstrip('/') + '/chat/completions', config['llm_key'], body, 'application/json')
    try:
        return result['choices'][0]['message']['content']
    except (KeyError, TypeError, IndexError):
        raise ProviderError('Writing provider returned an invalid response.') from None


def main():
    try:
        if sys.argv[1] == 'transcribe':
            result = transcribe(sys.argv[2], sys.argv[3], load_config())
        elif sys.argv[1] == 'write':
            result = write(Path(sys.argv[2]).read_text(), load_config())
        else:
            raise ProviderError('Unknown provider operation.')
        if not isinstance(result, str) or not result.strip():
            raise ProviderError('Provider returned empty text.')
        print(result, end='')
    except ProviderError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('Provider request failed. Check the URL, model and server.', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
