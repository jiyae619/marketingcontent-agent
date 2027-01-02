"""The app's local backend. Run: python3 server.py

This file starts the server and sends each address to its function in routes/.
"""

import json
import os
import re
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

load_dotenv()   # before the imports below: several read their settings as they load

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, 'testing/core'), HERE, os.path.join(HERE, 'scripts')]

import feedback_db  # noqa: E402
from routes import accounts, generate, judging, prompts, publishing, reviews  # noqa: E402

feedback_db.init_db()

# The address must match the whole pattern. First match wins.
ROUTES = {
    'GET': [
        (r'/api/prompts/.*', prompts.show),
        (r'/api/generator/models', generate.models),
        (r'/api/brief/fields', generate.form_spec),
        (r'/api/judge/models', judging.models),
        (r'/api/judge/result.*', judging.result),
        (r'/api/flags', reviews.flags),
        (r'/api/learning', reviews.learning_state),
        (r'/api/admin/stats', reviews.stats),
        (r'/api/oauth/accounts', accounts.accounts),
        (r'/api/oauth/.*/authorize', accounts.authorize),
        (r'/api/oauth/.*/callback.*', accounts.callback),
        (r'/api/publish/log.*', publishing.log),
    ],
    'POST': [
        (r'/api/generate/fields', generate.from_form),
        (r'/api/gemini', generate.from_text),
        (r'/api/compare', generate.compare),
        (r'/api/judge', judging.grade),
        (r'/api/agreement/(check|rewrite)', judging.agree),
        (r'/api/copies', reviews.save),
        (r'/api/learning/.*', reviews.learning_action),
        (r'/api/oauth/.*/disconnect', accounts.disconnect),
        (r'/api/publish', publishing.enqueue),
        (r'/api/publish/cancel', publishing.cancel),
    ],
}


class CORSRequestHandler(SimpleHTTPRequestHandler):
    # Localhost only, any port — not a single hardcoded origin, so this survives
    # Vite picking a different port when 5173 is taken. The property that matters
    # for security is "localhost", not "5173": a remote page's browser-set Origin
    # header can never read as localhost/127.0.0.1, so this can't be spoofed by an
    # actual attacker the way a wildcard could.
    _LOCAL_ORIGIN_RE = re.compile(r'^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$')

    def end_headers(self):
        # CORS used to be wildcard-open with no auth behind it — meaning any
        # website you had open in another tab could fetch() this API directly
        # and it would just work. Restricting to localhost origins closes that:
        # a non-matching Origin gets no Allow-Origin header at all, so the
        # browser blocks the response from being read by that page's JS.
        # Costs nothing for real usage — the dev flow (`npm run dev`) never
        # makes a genuinely cross-origin browser request to this port at all:
        # the browser only ever talks to Vite's own origin, and Vite's dev
        # proxy forwards server-side (Node-to-Node), which browser CORS does
        # not apply to.
        origin = self.headers.get('Origin', '')
        if self._LOCAL_ORIGIN_RE.match(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, x-api-key')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def _route(self):
        return next((run for pattern, run in ROUTES[self.command]
                     if re.fullmatch(pattern, self.path)), None)

    def do_GET(self):
        run = self._route()
        if run:
            run(self)
        else:
            super().do_GET()   # a file from this folder

    def do_POST(self):
        if self._refused_post():
            return
        run = self._route()
        if run:
            run(self)
        else:
            self.send_json(404, {'error': f'unknown address: {self.path}'})

    def send_json(self, status, body):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def read_json(self):
        length = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(length).decode('utf-8') or '{}')

    def query(self, name):
        """One value from the part of the address after the ?, or None."""
        return parse_qs(urlparse(self.path).query).get(name, [None])[0]

    def _refused_post(self):
        """Refuse a POST sent by another website. The CORS headers only stop that page
        READING the reply; without this the action still happened. A browser always
        sends Origin on a cross-site POST, and a JSON body needs a preflight that
        end_headers() does not grant. Tools without an Origin (curl) still work."""
        origin = self.headers.get('Origin')
        if origin and not self._LOCAL_ORIGIN_RE.match(origin):
            self.send_json(403, {'error': 'requests from other websites are not allowed'})
            return True
        if (self.headers.get('Content-Type') or '').split(';')[0].strip().lower() != 'application/json':
            self.send_json(415, {'error': 'Content-Type must be application/json'})
            return True
        return False


if __name__ == '__main__':
    api_port = os.getenv('API_PORT')
    if not api_port:
        sys.exit('API_PORT not set. Add it to .env (see .env.example).')
    PORT = int(api_port)
    server = ThreadingHTTPServer(('localhost', PORT), CORSRequestHandler)
    threading.Thread(target=publishing.scheduler_loop, daemon=True).start()
    print(f'Server running on http://localhost:{PORT}')
    print(f'Publish scheduler polling every {publishing.PUBLISH_POLL_SECONDS}s')
    print('Press Ctrl+C to stop')
    server.serve_forever()
