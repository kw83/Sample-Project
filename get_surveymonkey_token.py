#!/usr/bin/env python3
"""
Obtain a SurveyMonkey OAuth 2.0 Access Token using Client ID + Client Secret.

Reads SURVEYMONKEY_CLIENT_ID, SURVEYMONKEY_CLIENT_SECRET, and SURVEYMONKEY_REDIRECT_URI
from environment variables or a local .env file, walks through the OAuth 2.0
Authorization Code flow, and saves SURVEYMONKEY_ACCESS_TOKEN to .env.

Usage:
  # Using local callback server (set your app's OAuth Redirect URI to http://localhost:8080/callback):
  python get_surveymonkey_token.py

  # Or if your app uses a different Redirect URI (e.g. https://example.com/callback):
  python get_surveymonkey_token.py --redirect-uri https://example.com/callback --manual

  # For EU or Canada data centers:
  python get_surveymonkey_token.py --region eu
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

OAUTH_HOSTS = {
    "us": "https://api.surveymonkey.com",
    "eu": "https://api.eu.surveymonkey.com",
    "ca": "https://api.surveymonkey.ca",
}

ENV_PATH = Path(__file__).resolve().parent / ".env"


def load_dotenv(path: Path = ENV_PATH) -> None:
    """Populate os.environ from a local .env file without overriding existing vars."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def save_token_to_dotenv(token: str, path: Path = ENV_PATH) -> None:
    """Update or append SURVEYMONKEY_ACCESS_TOKEN in .env."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith("SURVEYMONKEY_ACCESS_TOKEN="):
            new_lines.append(f"SURVEYMONKEY_ACCESS_TOKEN={token}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"SURVEYMONKEY_ACCESS_TOKEN={token}")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def capture_code_via_local_server(redirect_uri: str, expected_state: str) -> str:
    """Run a one-shot local HTTP server to capture the OAuth ?code=... callback."""
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or 8080
    expected_path = parsed.path or "/"

    captured: dict[str, str | None] = {"code": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req = urllib.parse.urlparse(self.path)
            if req.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return

            params = urllib.parse.parse_qs(req.query)
            state = (params.get("state") or [None])[0]
            error = (params.get("error") or [None])[0]
            code = (params.get("code") or [None])[0]

            if error:
                captured["error"] = f"{error}: {(params.get('error_description') or [''])[0]}"
                body = b"<h1>Authorization failed</h1><p>Check your terminal for details.</p>"
            elif state != expected_state:
                captured["error"] = "OAuth state mismatch."
                body = b"<h1>Invalid state</h1><p>Please retry from the terminal.</p>"
            elif not code:
                captured["error"] = "No authorization code returned."
                body = b"<h1>Missing code</h1><p>Check your terminal for details.</p>"
            else:
                captured["code"] = code
                body = b"<h1>Authorization received!</h1><p>You can close this tab and return to your terminal.</p>"

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer((host, port), CallbackHandler)
    print(f"Listening for SurveyMonkey OAuth callback on {redirect_uri} ...")
    try:
        while captured["code"] is None and captured["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if captured["error"]:
        raise RuntimeError(f"OAuth callback error: {captured['error']}")
    assert captured["code"] is not None
    return captured["code"]


def extract_code_from_user_input(raw: str) -> str:
    """Accept either a bare authorization code or the full redirected callback URL."""
    raw = raw.strip()
    if "code=" in raw:
        parsed = urllib.parse.urlparse(raw)
        params = urllib.parse.parse_qs(parsed.query)
        code = (params.get("code") or [None])[0]
        if code:
            return code
    return raw


def exchange_code_for_token(
    oauth_host: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
) -> str:
    """Exchange the temporary authorization code for a SurveyMonkey access token."""
    token_url = f"{oauth_host}/oauth/token"
    response = requests.post(
        token_url,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    if not response.ok:
        raise RuntimeError(
            f"Token exchange failed (HTTP {response.status_code}): {response.text}"
        )
    payload = response.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError(f"No access_token in response: {payload}")
    return str(token)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run SurveyMonkey OAuth 2.0 authorization to get an access token."
    )
    parser.add_argument(
        "--client-id",
        default=None,
        help="SurveyMonkey Client ID (default: SURVEYMONKEY_CLIENT_ID env/.env).",
    )
    parser.add_argument(
        "--client-secret",
        default=None,
        help="SurveyMonkey Client Secret (default: SURVEYMONKEY_CLIENT_SECRET env/.env).",
    )
    parser.add_argument(
        "--redirect-uri",
        default=None,
        help="Registered OAuth Redirect URI (default: SURVEYMONKEY_REDIRECT_URI or http://localhost:8080/callback).",
    )
    parser.add_argument(
        "--region",
        choices=sorted(OAUTH_HOSTS.keys()),
        default="us",
        help="SurveyMonkey data center region (default: us).",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Skip starting a local server; paste the redirected URL or code manually.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the authorization URL instead of opening the browser automatically.",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    client_id = args.client_id or os.environ.get("SURVEYMONKEY_CLIENT_ID")
    client_secret = args.client_secret or os.environ.get("SURVEYMONKEY_CLIENT_SECRET")
    redirect_uri = (
        args.redirect_uri
        or os.environ.get("SURVEYMONKEY_REDIRECT_URI")
        or "http://localhost:8080/callback"
    )

    if not client_id or not client_secret:
        print(
            "Error: SURVEYMONKEY_CLIENT_ID and SURVEYMONKEY_CLIENT_SECRET are required "
            "(via .env, environment variables, or CLI flags).",
            file=sys.stderr,
        )
        return 1

    oauth_host = OAUTH_HOSTS[args.region]
    state = secrets.token_urlsafe(24)
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    auth_url = f"{oauth_host}/oauth/authorize?{query}"

    print("\n1. Authorize the app in your browser:")
    print(f"   {auth_url}\n")

    if not args.no_browser:
        webbrowser.open(auth_url)

    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    use_manual = args.manual or parsed_redirect.hostname not in ("localhost", "127.0.0.1")

    try:
        if use_manual:
            raw = input("2. Paste the full redirected URL (or just the 'code' value): ")
            code = extract_code_from_user_input(raw)
        else:
            code = capture_code_via_local_server(redirect_uri, expected_state=state)

        print("\nExchanging authorization code for access token...")
        token = exchange_code_for_token(
            oauth_host=oauth_host,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            code=code,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    save_token_to_dotenv(token)
    print(f"\nSuccess! Access token saved to {ENV_PATH} (gitignored).")
    print("You can now run:")
    print("  python clear_surveymonkey_contacts.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

