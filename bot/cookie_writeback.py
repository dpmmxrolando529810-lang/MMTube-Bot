"""MMTube #3 Cookie Auto Write-Back — Persist yt-dlp refreshed YouTube cookies to GitHub Secret."""
from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from pathlib import Path

import requests


def _has_valid_yt_auth(text: str) -> bool:
    auth_keys = {"SAPISID", "SID", "__Secure-3PSID", "__Secure-1PSID", "LOGIN_INFO"}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] in auth_keys and parts[6].strip():
            return True
    return False


def _encrypt_secret(public_key_b64: str, secret_value: str) -> str:
    from nacl import encoding, public  # type: ignore[import-not-found]

    pk = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed = public.SealedBox(pk).encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(sealed).decode("utf-8")


def main() -> int:
    pat = os.environ.get("MMTube_COOKIE_SYNC_PAT", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not pat or not repo:
        print("Cookie write-back skipped (MMTube_COOKIE_SYNC_PAT not configured).")
        return 0

    tmp_dir = Path(tempfile.gettempdir())
    ck_file = tmp_dir / "mmtube_cookies.txt"
    hash_file = tmp_dir / "mmtube_cookies.sha256"
    if not ck_file.is_file() or not hash_file.is_file():
        print("Cookie write-back skipped (no YouTube cookies file used in this run).")
        return 0

    raw_bytes = ck_file.read_bytes()
    new_hash = hashlib.sha256(raw_bytes).hexdigest()
    old_hash = hash_file.read_text(encoding="utf-8").strip()
    if new_hash == old_hash:
        print("Cookie write-back skipped (cookies unchanged during this run).")
        return 0

    text = raw_bytes.decode("utf-8", errors="ignore")
    if not _has_valid_yt_auth(text):
        print("Cookie write-back aborted (refreshed file missing YouTube auth tokens).")
        return 0

    b64_val = base64.b64encode(raw_bytes).decode("ascii")
    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        key_resp = requests.get(
            f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
            headers=headers,
            timeout=15,
        )
        key_resp.raise_for_status()
        key_data = key_resp.json()
        encrypted = _encrypt_secret(key_data["key"], b64_val)

        put_resp = requests.put(
            f"https://api.github.com/repos/{repo}/actions/secrets/MMTube_COOKIES_B64",
            headers=headers,
            json={"encrypted_value": encrypted, "key_id": key_data["key_id"]},
            timeout=15,
        )
        put_resp.raise_for_status()
        print("Cookie write-back succeeded: MMTube_COOKIES_B64 updated with refreshed cookies.")
    except Exception as exc:  # noqa: BLE001
        print(f"Cookie write-back skipped due to error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
