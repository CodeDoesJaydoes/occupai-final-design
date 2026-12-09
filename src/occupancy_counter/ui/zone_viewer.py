"""Fixed loopback relay for the bounded live zone viewer.

The workspace handler enforces authentication, origin and loopback access.
This module never opens USB or forwards workspace credentials.
"""
from http.client import HTTPConnection, HTTPException
import json

GET_PATHS = {
    '/zones/view': '/', '/zones/app.js': '/app.js',
    '/zones/style.css': '/style.css',
    '/zones/api/config': '/api/config', '/zones/api/state': '/api/state',
}
POST_PATHS = {f'/zones/api/{name}': f'/api/{name}'
              for name in ('start', 'stop', 'heartbeat', 'check')}
MAX_RESPONSE = 2 * 1024 * 1024


class ViewerUnavailable(Exception):
    pass


def relay(path, payload=None, token='', *, port=8770):
    """Relay allowlisted paths without redirects, ambient proxies or auth cookies."""
    routes = GET_PATHS if payload is None else POST_PATHS
    if path not in routes:
        raise ValueError('Unknown zone viewer endpoint.')
    body = None if payload is None else json.dumps(payload, allow_nan=False).encode()
    if body is not None and len(body) > 1024:
        raise ValueError('Zone viewer request is too large.')
    headers = {}
    if body is not None:
        headers = {'Content-Type': 'application/json',
                   'Origin': f'http://127.0.0.1:{port}', 'X-Viewer-Token': token}
    connection = HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        connection.request('GET' if body is None else 'POST', routes[path], body, headers)
        response = connection.getresponse()
        content_type = response.getheader('Content-Type', 'application/json')
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE or 300 <= response.status < 400:
            raise ViewerUnavailable('Unexpected viewer response.')
        if path == '/zones/view' and response.status == 200:
            if not content_type.startswith('text/html') or b'Live zone view' not in data:
                raise ViewerUnavailable('The zone viewer is not available on its local port.')
            text = data.decode('utf-8')
            text = text.replace('<html lang="en">', '<html lang="en" data-api-prefix="/zones">')
            text = text.replace('href="/style.css"', 'href="/zones/style.css"')
            text = text.replace('src="/app.js"', 'src="/zones/app.js"')
            data = text.encode('utf-8')
        return response.status, data, content_type
    except (OSError, HTTPException, UnicodeError) as exc:
        raise ViewerUnavailable('Live zone viewer unavailable. Run OccupAI from its workspace launcher, then reload this page.') from exc
    finally:
        connection.close()
