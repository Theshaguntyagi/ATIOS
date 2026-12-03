"""Get MS_REFRESH_TOKEN for NOTIFY_BACKEND=teams_dm (one-time, device-code sign-in).

    uv run python -m scripts.ms_token

Needs MS_TENANT_ID, MS_CLIENT_ID and MS_CLIENT_SECRET in .env, and on the Entra app:
Authentication > "Allow public client flows" = Yes, plus the delegated permissions
Chat.Create, ChatMessage.Send, User.ReadBasic.All (admin consent granted).
Sign in as the account ATIOS should send messages from (e.g. atios@yourcompany.com).
The token is printed, never written to disk: paste it into .env yourself.
"""

import time

import httpx2 as httpx

from app.config import get_settings
from app.notify import GRAPH_SCOPES


def main() -> None:
    s = get_settings()
    if not (s.ms_tenant_id and s.ms_client_id and s.ms_client_secret):
        raise SystemExit("set MS_TENANT_ID, MS_CLIENT_ID and MS_CLIENT_SECRET in .env first")
    base = f"https://login.microsoftonline.com/{s.ms_tenant_id}/oauth2/v2.0"
    code = httpx.post(f"{base}/devicecode", data={"client_id": s.ms_client_id,
                                                  "scope": GRAPH_SCOPES}, timeout=30)
    code.raise_for_status()
    flow = code.json()
    print(flow["message"])  # "To sign in, use a web browser to open ... and enter the code ..."
    deadline = time.monotonic() + int(flow.get("expires_in", 900))
    while time.monotonic() < deadline:
        time.sleep(int(flow.get("interval", 5)))
        r = httpx.post(f"{base}/token", timeout=30, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": s.ms_client_id, "client_secret": s.ms_client_secret,
            "device_code": flow["device_code"]})
        body = r.json()
        if r.status_code == 200:
            print("\nAdd this line to .env (keep it secret):\n")
            print(f"MS_REFRESH_TOKEN={body['refresh_token']}")
            return
        if body.get("error") not in ("authorization_pending", "slow_down"):
            raise SystemExit(f"sign-in failed: {body.get('error_description', body)}")
    raise SystemExit("the code expired; run again")


if __name__ == "__main__":
    main()
