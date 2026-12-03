import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import secrets
import threading
import time
from typing import Optional, Tuple
import urllib.parse
import webbrowser

import requests

from config import USER_AGENT, WatcherConfig, save_config

EVE_AUTH_URL = "https://login.eveonline.com/v2/oauth/authorize"
EVE_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"
EVE_VERIFY_URL = "https://esi.evetech.net/verify/"
ESI_OPEN_MARKET_URL = "https://esi.evetech.net/latest/ui/openwindow/marketdetails/"


def _pkce_pair() -> Tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def start_sso_pkce_login(
    client_id: str,
    callback_port: int = 13370,
    on_done=None,
) -> None:
    """
    Runs EVE SSO OAuth2 PKCE flow in a background thread using a temporary localhost HTTP server.
    Requires no Client Secret (public PKCE client with callback http://localhost:13370/callback).
    """
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    callback_url = f"http://localhost:{callback_port}/callback"

    params = {
        "response_type": "code",
        "redirect_uri": callback_url,
        "client_id": client_id.strip(),
        "scope": "esi-ui.open_window.v1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    auth_url = f"{EVE_AUTH_URL}?{urllib.parse.urlencode(params)}"

    result = {"ok": False, "msg": "Timed out waiting for EVE SSO login."}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [""])[0]
            got_state = (qs.get("state") or [""])[0]
            if not code or got_state != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid state or missing code. You can close this tab.")
                result["msg"] = "Invalid SSO callback state."
                return

            try:
                resp = requests.post(
                    EVE_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": client_id.strip(),
                        "code_verifier": verifier,
                    },
                    headers={"User-Agent": USER_AGENT},
                    timeout=15,
                )
                resp.raise_for_status()
                tok = resp.json()
                access_token = tok["access_token"]
                refresh_token = tok.get("refresh_token", "")
                expires_in = int(tok.get("expires_in", 1199))

                char_name = "EVE Pilot"
                try:
                    vr = requests.get(
                        EVE_VERIFY_URL,
                        headers={"Authorization": f"Bearer {access_token}", "User-Agent": USER_AGENT},
                        timeout=10,
                    )
                    if vr.status_code == 200:
                        char_name = vr.json().get("CharacterName", char_name)
                except Exception:
                    pass

                result["ok"] = True
                result["access_token"] = access_token
                result["refresh_token"] = refresh_token
                result["expires_at"] = int(time.time()) + expires_in - 30
                result["character_name"] = char_name
                result["msg"] = f"Logged in as {char_name}"

                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<html><body style='font-family:sans-serif;background:#11161d;color:#e6edf3;padding:30px'>"
                    b"<h2>EVE Route Watcher</h2><p>SSO Login successful! You can close this tab.</p>"
                    b"</body></html>"
                )
            except Exception as e:
                result["msg"] = f"Token exchange failed: {e}"
                self.send_response(500)
                self.end_headers()
                self.wfile.write(f"Error: {e}".encode("utf-8"))

        def log_message(self, format, *args):
            pass

    def _worker():
        srv = HTTPServer(("127.0.0.1", callback_port), CallbackHandler)
        srv.timeout = 120.0
        webbrowser.open(auth_url)
        try:
            srv.handle_request()
        finally:
            srv.server_close()
        if on_done:
            on_done(result)

    threading.Thread(target=_worker, daemon=True).start()


def ensure_valid_token(cfg: WatcherConfig) -> Optional[str]:
    if not cfg.sso_access_token:
        return None
    if time.time() < cfg.sso_expires_at:
        return cfg.sso_access_token
    if not cfg.sso_refresh_token or not cfg.sso_client_id:
        return None
    try:
        resp = requests.post(
            EVE_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": cfg.sso_refresh_token,
                "client_id": cfg.sso_client_id,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=15,
        )
        resp.raise_for_status()
        tok = resp.json()
        cfg.sso_access_token = tok["access_token"]
        if tok.get("refresh_token"):
            cfg.sso_refresh_token = tok["refresh_token"]
        cfg.sso_expires_at = int(time.time()) + int(tok.get("expires_in", 1199)) - 30
        save_config(cfg)
        return cfg.sso_access_token
    except Exception:
        return None


def open_market_in_eve(type_id: int, cfg: WatcherConfig) -> Tuple[bool, str]:
    token = ensure_valid_token(cfg)
    if not token:
        return False, "not_logged_in"
    try:
        resp = requests.post(
            f"{ESI_OPEN_MARKET_URL}?type_id={int(type_id)}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
            timeout=8,
        )
        if resp.status_code == 204:
            return True, "Opened market in EVE"
        if resp.status_code == 401:
            return False, "SSO token expired or missing esi-ui.open_window.v1 scope"
        return False, f"ESI returned {resp.status_code}: {resp.text[:120]}"
    except Exception as e:
        return False, f"ESI request failed: {e}"
