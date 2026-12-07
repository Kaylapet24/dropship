"""Check eBay app keys and explain, in plain words, what's wrong with them.

eBay shows three keys per keyset:
  App ID  (Client ID)      e.g.  YourName-MyApp-PRD-1a2b3c4d5-6e7f8a9b
  Dev ID                   e.g.  1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d   (NOT used by this app)
  Cert ID (Client Secret)  e.g.  PRD-1a2b3c4d5e6f-7a8b-9c0d-1e2f-3a4b
"""
import re

import httpx

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
APP_ID = re.compile(r"^.+-(PRD|SBX)-[0-9a-z]+-[0-9a-z]+$", re.I)
CERT_ID = re.compile(r"^(PRD|SBX)-[0-9a-z-]+$", re.I)


def _env_tag(value: str) -> str | None:
    m = re.search(r"(?:^|-)(PRD|SBX)-", value, re.I)
    return m.group(1).upper() if m else None


def describe(value: str) -> str:
    if not value:
        return "empty"
    if UUID.match(value):
        return "a Dev ID"
    if CERT_ID.match(value):
        return f"a Cert ID ({'Production' if value.upper().startswith('PRD') else 'Sandbox'})"
    if APP_ID.match(value):
        return f"an App ID ({'Production' if _env_tag(value) == 'PRD' else 'Sandbox'})"
    return "unrecognised"


def format_problems(client_id: str, secret: str, env: str) -> list[str]:
    """Problems you can see from the key text alone, before asking eBay."""
    want = "SBX" if env == "sandbox" else "PRD"
    want_name = "Sandbox" if want == "SBX" else "Production"
    out = []
    for name, v in (("EBAY_CLIENT_ID", client_id), ("EBAY_CLIENT_SECRET", secret)):
        if v != v.strip() or any(c in v for c in "\"' \t"):
            out.append(f"{name} contains spaces or quotes. Paste only the key itself.")
    cid, sec = client_id.strip(), secret.strip()
    if not cid or not sec:
        return out + ["EBAY_CLIENT_ID and EBAY_CLIENT_SECRET must both be filled in."]

    if CERT_ID.match(cid) and APP_ID.match(sec):
        return out + ["The two keys are swapped. EBAY_CLIENT_ID must be the App ID, "
                      "and EBAY_CLIENT_SECRET must be the Cert ID."]
    if UUID.match(cid):
        out.append("EBAY_CLIENT_ID is your Dev ID. Replace it with the App ID (Client ID).")
    elif not APP_ID.match(cid):
        out.append(f"EBAY_CLIENT_ID doesn't look like an App ID (it looks like {describe(cid)}).")
    if UUID.match(sec):
        out.append("EBAY_CLIENT_SECRET is your Dev ID. Replace it with the Cert ID (Client Secret).")
    elif not CERT_ID.match(sec):
        out.append(f"EBAY_CLIENT_SECRET doesn't look like a Cert ID (it looks like {describe(sec)}).")

    tags = {"EBAY_CLIENT_ID": _env_tag(cid), "EBAY_CLIENT_SECRET": _env_tag(sec)}
    for name, tag in tags.items():
        if tag and tag != want:
            out.append(f"{name} is from the {'Sandbox' if tag == 'SBX' else 'Production'} keyset, but "
                       f"EBAY_ENV is {env}. Use both keys from the {want_name} column.")
    if tags["EBAY_CLIENT_ID"] and tags["EBAY_CLIENT_SECRET"] and tags["EBAY_CLIENT_ID"] != tags["EBAY_CLIENT_SECRET"]:
        out.append("The App ID and Cert ID come from different keysets (one Production, one Sandbox).")
    return out


def test_with_ebay(client_id: str, secret: str, env: str) -> str | None:
    """None if eBay accepts the pair, otherwise a plain-words explanation."""
    api = "https://api.sandbox.ebay.com" if env == "sandbox" else "https://api.ebay.com"
    try:
        r = httpx.post(f"{api}/identity/v1/oauth2/token", auth=(client_id.strip(), secret.strip()),
                       data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
                       timeout=30)
    except httpx.HTTPError as e:
        return f"Couldn't reach eBay: {e}"
    if r.status_code == 200:
        return None
    if "invalid_client" in r.text:
        return ("eBay rejected this App ID + Cert ID pair. The keys have the right shape, so either one of them "
                "was copied from a different app, or the keyset is disabled. On developer.ebay.com → "
                "Application Keys, check for a notice on your keyset. Production keysets stay disabled "
                "until the account-deletion notification endpoint is saved.")
    return f"eBay answered {r.status_code}: {r.text[:300]}"


def check_keys(client_id: str, secret: str, env: str) -> list[str]:
    problems = format_problems(client_id, secret, env)
    if problems:
        return problems
    err = test_with_ebay(client_id, secret, env)
    return [err] if err else []
