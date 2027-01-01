"""Send email through the Gmail API with the send-only scope.

The token can send mail as you and nothing else: it cannot read, search or delete.
Authorisation is a one-time browser approval (see authorize()).
"""
from __future__ import annotations

import base64
import json
import os
import time
from email.message import EmailMessage
from pathlib import Path

import requests

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]


class GmailError(RuntimeError):
    pass


def _save(creds, token_file: str) -> None:
    p = Path(token_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    os.chmod(p, 0o600)


def authorize(client_file: str, token_file: str, port: int = 8765) -> None:
    """One-time consent on a headless server.

    From your laptop:   ssh -L {port}:localhost:{port} <user>@<server>
    Then run this on the server and open the printed URL in your laptop's browser.
    Google redirects to localhost:{port}, which the tunnel carries back to the server.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(client_file, SCOPES)
    creds = flow.run_local_server(
        host="localhost", port=port, open_browser=False,
        authorization_prompt_message=(
            "\nWith the SSH tunnel open, visit this URL in your laptop's browser and\n"
            "sign in with the mailbox the brief should come from:\n\n{url}\n"),
        success_message="Correspondent can now send email. You can close this tab.",
        access_type="offline", prompt="consent",
    )
    if not creds.refresh_token:
        raise GmailError("Google returned no refresh token; re-run with the same command.")
    _save(creds, token_file)


def load(token_file: str):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not Path(token_file).exists():
        raise GmailError(f"no Gmail token at {token_file}; run: run.py --authorize-gmail")
    creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds.valid:
        if not creds.refresh_token:
            raise GmailError("Gmail token expired and has no refresh token; re-authorise")
        try:
            creds.refresh(Request())
        except Exception as e:
            raise GmailError(f"Gmail token refresh failed ({type(e).__name__}); "
                             "re-run: run.py --authorize-gmail") from e
        _save(creds, token_file)
    return creds


def build_message(to: str, subject: str, text: str, html: str,
                  attachments: list[tuple[str, bytes, str]] = ()) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    for filename, data, mimetype in attachments:
        maintype, subtype = mimetype.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg


def send(creds, msg: EmailMessage, api_base: str = "https://gmail.googleapis.com",
         retries: int = 4) -> str:
    """Send and return the Gmail message id. Gmail fills in From as the authorised account."""
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    url = f"{api_base.rstrip('/')}/gmail/v1/users/me/messages/send"
    for attempt in range(retries + 1):
        r = requests.post(url, headers={"Authorization": f"Bearer {creds.token}"},
                          json={"raw": raw}, timeout=60)
        if r.status_code == 200:
            return r.json().get("id", "")
        if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
            time.sleep(2 ** attempt)
            continue
        try:
            detail = r.json().get("error", {}).get("message", "")
        except (ValueError, json.JSONDecodeError):
            detail = r.text[:200]
        raise GmailError(f"Gmail send failed ({r.status_code}): {detail}")
    raise GmailError("Gmail send failed after retries")
