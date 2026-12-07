"""Get an eBay user refresh token (valid ~18 months) and save it to .env.

Needs in .env:  EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, EBAY_RUNAME   (optional: EBAY_ENV=sandbox)

Run from the dropship folder:   python get_ebay_refresh_token.py
"""
import base64
import re
import sys
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import httpx

ENV_FILE = Path(__file__).resolve().parent / ".env"
SCOPES = "https://api.ebay.com/oauth/api_scope https://api.ebay.com/oauth/api_scope/sell.fulfillment"


def read_env() -> dict:
    if not ENV_FILE.exists():
        sys.exit(f"No .env file found at {ENV_FILE}")
    env = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def save_to_env(key: str, value: str) -> None:
    text = ENV_FILE.read_text(encoding="utf-8")
    line = f"{key}={value}"
    if re.search(rf"^{key}=.*$", text, flags=re.M):
        text = re.sub(rf"^{key}=.*$", lambda _: line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{line}\n"
    ENV_FILE.write_text(text, encoding="utf-8")


def extract_code(pasted: str) -> str:
    pasted = pasted.strip()
    if "code=" in pasted:
        code = parse_qs(urlparse(pasted).query).get("code", [""])[0]
        if not code:  # pasted only the "code=..." part
            code = pasted.split("code=", 1)[1].split("&", 1)[0]
        pasted = code
    return unquote(pasted) if "%" in pasted else pasted


def main() -> None:
    env = read_env()
    client_id, secret, runame = (env.get(k, "") for k in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "EBAY_RUNAME"))
    missing = [k for k, v in [("EBAY_CLIENT_ID", client_id), ("EBAY_CLIENT_SECRET", secret),
                              ("EBAY_RUNAME", runame)] if not v]
    if missing:
        sys.exit(f"Add these to .env first: {', '.join(missing)}")

    sandbox = env.get("EBAY_ENV", "production").lower() == "sandbox"
    auth_host = "https://auth.sandbox.ebay.com" if sandbox else "https://auth.ebay.com"
    api_host = "https://api.sandbox.ebay.com" if sandbox else "https://api.ebay.com"

    # Check the App ID / Cert ID pair first and explain exactly what's wrong.
    from app.integrations.ebay_keys import check_keys
    problems = check_keys(client_id, secret, "sandbox" if sandbox else "production")
    if problems:
        sys.exit("\nYour eBay app keys need fixing:\n  - " + "\n  - ".join(problems))
    print("App keys OK.")

    consent_url = f"{auth_host}/oauth2/authorize?" + urlencode({
        "client_id": client_id, "redirect_uri": runame, "response_type": "code",
        "scope": SCOPES, "prompt": "login"})

    print("\n1) Sign in to eBay with your SELLER account and click 'Agree'.")
    print("   Opening your browser... if it doesn't open, copy this URL:\n")
    print(consent_url + "\n")
    webbrowser.open(consent_url)
    print("2) After agreeing, eBay sends you to your 'auth accepted' page.")
    print("   Copy the FULL address from the browser's address bar (it contains code=...).")
    print("   The page itself may show an error; that's fine. Be quick: the code expires in 5 minutes.\n")

    code = extract_code(input("Paste the address here: "))
    if not code:
        sys.exit("No code found in what you pasted.")

    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    r = httpx.post(f"{api_host}/identity/v1/oauth2/token",
                   headers={"Authorization": f"Basic {basic}",
                            "Content-Type": "application/x-www-form-urlencoded"},
                   data={"grant_type": "authorization_code", "code": code, "redirect_uri": runame},
                   timeout=30)
    if r.status_code != 200:
        sys.exit(f"\neBay refused the code ({r.status_code}): {r.text}\n"
                 "Common causes: code expired (>5 min) or already used, wrong RuName, "
                 "or production keys used with EBAY_ENV=sandbox (or the reverse). Run the script again.")

    data = r.json()
    refresh = data["refresh_token"]
    days = int(data.get("refresh_token_expires_in", 0)) // 86400
    save_to_env("EBAY_REFRESH_TOKEN", refresh)
    print(f"\nDone. Refresh token saved to {ENV_FILE} (valid about {days} days).")
    print("Restart the server so it picks up the new token.")


if __name__ == "__main__":
    main()
