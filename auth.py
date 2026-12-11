"""One-time OAuth login script for Scroll with Appu07.

Reads client_secrets.json, opens your browser so you can approve YouTube upload
access (youtube.upload scope), and saves the credentials to token.json.
"""

from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
BASE_DIR = Path(__file__).resolve().parent
CLIENT_SECRETS_FILE = BASE_DIR / "client_secrets.json"
TOKEN_FILE = BASE_DIR / "token.json"


def find_client_secrets() -> Path:
    """Return client_secrets.json or fall back to Google's default filename."""
    if CLIENT_SECRETS_FILE.is_file():
        return CLIENT_SECRETS_FILE
    matches = sorted(BASE_DIR.glob("client_secret*.json"))
    if matches:
        return matches[0]
    raise FileNotFoundError(
        f"Could not find {CLIENT_SECRETS_FILE}. Place your Google OAuth "
        "Desktop client JSON in this folder and name it client_secrets.json."
    )


def main() -> None:
    creds = None

    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.valid:
        print(f"Already authenticated! Valid credentials found in {TOKEN_FILE.name}.")
        return

    if creds and creds.expired and creds.refresh_token:
        print("Existing token expired; refreshing credentials...")
        creds.refresh(Request())
    else:
        secrets_path = find_client_secrets()
        print(f"Reading OAuth config from {secrets_path.name}...")
        print("Opening your browser for YouTube upload permission...")
        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
        creds = flow.run_local_server(
            port=0,
            prompt="consent",
            access_type="offline",
        )

    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    print(f"Success! Credentials saved to {TOKEN_FILE.name}.")


if __name__ == "__main__":
    main()
