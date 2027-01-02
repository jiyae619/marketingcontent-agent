"""Connecting and disconnecting LinkedIn and Instagram."""

import os
import secrets
import threading
import time

import feedback_db
import oauth_providers

PUBLISHABLE_PLATFORMS = ('linkedin', 'instagram')  # the only two with a real publish API

_CALLBACK_PAGE = '<!doctype html><meta charset="utf-8">\n<body style="font:15px system-ui;max-width:32rem;margin:15vh auto;text-align:center">\n<h2>{title}</h2><p>{message}</p>\n<p><a href="{front}">Return to the app</a></p>\n<script>setTimeout(()=>{{try{{window.close()}}catch(e){{}}}},1200)</script>\n</body>'

# In-memory CSRF state for the OAuth handshake: {state: (platform, created_at)}.
# Five-minute secrets that die with the process, not account data, so a plain
# dict (not the DB) is the right amount of durability — surviving a server
# restart mid-handshake just means the user clicks "Connect" again.
_OAUTH_STATE_TTL = 300
_oauth_states = {}
_oauth_states_lock = threading.Lock()


def _new_oauth_state(platform):
    with _oauth_states_lock:
        now = time.time()
        for k, (_, ts) in list(_oauth_states.items()):
            if now - ts > _OAUTH_STATE_TTL:
                del _oauth_states[k]
        state = secrets.token_urlsafe(24)
        _oauth_states[state] = (platform, now)
        return state


def _consume_oauth_state(state):
    """Returns the platform for a valid, unexpired, UNUSED state, or None.
    Deletes it either way — a state is single-use, so a replayed callback
    (browser back button, a retried request) fails closed instead of
    re-running the token exchange a second time."""
    with _oauth_states_lock:
        entry = _oauth_states.pop(state, None)
    if not entry:
        return None
    platform, ts = entry
    if time.time() - ts > _OAUTH_STATE_TTL:
        return None
    return platform


def _page(req, title, message):
    """A real page, not JSON: the browser lands here directly, outside the app."""
    front = os.getenv('FRONTEND_ORIGIN', 'http://localhost:5173')
    safe = message.replace('<', '&lt;').replace('>', '&gt;')
    req.send_response(200)
    req.send_header('Content-Type', 'text/html; charset=utf-8')
    req.end_headers()
    req.wfile.write(_CALLBACK_PAGE.format(title=title, message=safe, front=front).encode())


def authorize(req):
    """GET /api/oauth/<platform>/authorize: send the browser to the consent screen.
    GET, not POST, so the platform's own login page can render."""
    platform = req.path.split('/')[3]
    if platform not in PUBLISHABLE_PLATFORMS:
        req.send_json(404, {'error': f'unknown platform: {platform}'})
        return
    state = _new_oauth_state(platform)
    try:
        url = (oauth_providers.linkedin_authorize_url(state) if platform == 'linkedin'
              else oauth_providers.instagram_authorize_url(state))
    except oauth_providers.OAuthError as e:
        # This is a browser navigation (the Connect button sets
        # window.location.href), not a fetch the frontend can catch —
        # a JSON body would render as a bare blob with no way back.
        # Same friendly page the callback route uses.
        _page(req, 'Not configured yet', str(e))
        return
    req.send_response(302)
    req.send_header('Location', url)
    req.end_headers()


def callback(req):
    """GET /api/oauth/<platform>/callback: the platform sends the browser back here.
    `state` is checked before `code` is touched (see _consume_oauth_state)."""
    platform = req.path.split('?')[0].split('/')[3]
    code = req.query('code')
    err = req.query('error_description') or req.query('error')

    if not _consume_oauth_state(req.query('state')):
        _page(req, 'Could not connect', 'This link has expired or was already used. Go back and click Connect again.')
        return
    if err:
        _page(req, 'Could not connect', f'{platform} declined: {err}')
        return
    if not code:
        _page(req, 'Could not connect', 'No authorization code returned.')
        return
    try:
        if platform == 'linkedin':
            tok = oauth_providers.linkedin_exchange_code(code)
            access = tok.get('access_token')
            if not access:
                raise oauth_providers.OAuthError(f'no access_token in response: {tok}')
            info = oauth_providers.linkedin_userinfo(access)
            member_urn = f"urn:li:person:{info['sub']}"
            expires_at = time.time() + float(tok.get('expires_in', 0)) if tok.get('expires_in') else None
            feedback_db.save_oauth_account(
                platform='linkedin', external_id=member_urn,
                label=info.get('name') or info.get('email'),
                access_token=access, refresh_token=tok.get('refresh_token'),
                scope=os.environ.get('LINKEDIN_SCOPES', ''), expires_at=expires_at)
            _page(req, 'Connected', f"LinkedIn connected as {info.get('name') or member_urn}.")
        else:
            # Instagram API with Instagram Login: the token exchange
            # itself returns the Instagram-scoped user_id — there is
            # no Facebook Page to walk through to find it.
            tok = oauth_providers.instagram_exchange_code(code)
            short_lived = tok.get('access_token')
            ig_user_id = tok.get('user_id')
            if not short_lived or not ig_user_id:
                raise oauth_providers.OAuthError(f'no access_token/user_id in response: {tok}')
            long_lived = oauth_providers.instagram_long_lived_token(short_lived)
            access_token = long_lived.get('access_token', short_lived)
            username = oauth_providers.instagram_username(access_token, ig_user_id)
            expires_in = long_lived.get('expires_in')
            expires_at = time.time() + float(expires_in) if expires_in else None
            feedback_db.save_oauth_account(
                platform='instagram', external_id=str(ig_user_id),
                label=f"@{username}" if username else str(ig_user_id),
                access_token=access_token,
                scope=os.environ.get('INSTAGRAM_SCOPES', ''), expires_at=expires_at)
            _page(req, 'Connected', f"Instagram connected as @{username or ig_user_id}.")
    except oauth_providers.OAuthError as e:
        _page(req, 'Could not connect', str(e))
    except Exception as e:
        _page(req, 'Could not connect', f'Unexpected error: {e}')


def accounts(req):
    """GET /api/oauth/accounts. Tokens are never in this reply: the query does not
    select those columns."""
    req.send_json(200, {'accounts': feedback_db.list_oauth_accounts()})


def disconnect(req):
    """POST /api/oauth/<platform>/disconnect: wipes the tokens, keeps the history."""
    payload = req.read_json()
    account_id = payload.get('account_id')
    if not isinstance(account_id, int):
        req.send_json(400, {'error': 'account_id (int) required'})
        return
    ok = feedback_db.disconnect_oauth_account(account_id)
    if not ok:
        req.send_json(404, {'error': 'no connected account with that id'})
        return
    req.send_json(200, {'disconnected': account_id})
