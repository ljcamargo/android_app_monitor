#!/usr/bin/env python3
"""
admob_oauth_setup.py — Get (or renew) an AdMob API refresh token, then write it
straight into .env.

AdMob does NOT support service accounts: the API requires user-based OAuth 2.0
authorized by a Google Account with access to the AdMob account.

What it does
------------
1. Finds the OAuth client credentials (`--client-json`, `ADMOB_CLIENT_CREDENTIALS`,
   a default client JSON in the project root, or `ADMOB_CLIENT_ID`/`ADMOB_CLIENT_SECRET`).
2. Opens the Google consent page in the *user's real browser* — including WSL,
   where the default Linux opener is usually a text browser nobody wants.
   The URL is always printed, so even headless/SSH users can copy it.
3. Verifies the new refresh token against the AdMob API before trusting it.
4. Writes `ADMOB_REFRESH_TOKEN` (plus `ADMOB_CLIENT_ID`/`ADMOB_CLIENT_SECRET` when
   needed) into `.env`, keeping a `.env.bak` backup. No manual copy-paste.

Usage
-----
  python3 admob_oauth_setup.py                       # interactive, writes .env
  python3 admob_oauth_setup.py --no-write-env        # just print the token
  python3 admob_oauth_setup.py --console             # headless: paste URL/code
  python3 admob_oauth_setup.py --no-verify           # skip the API check
  python3 admob_oauth_setup.py --client-json client_secret.json

Exit codes: 0 = token issued and written, 2 = setup failed / cancelled.

Why tokens seem to die every week
---------------------------------
If your OAuth consent screen is in **Testing** mode, Google expires refresh tokens
after **7 days** (and revokes them when the test-user list changes). Publish the
consent screen (Cloud Console > APIs & Services > OAuth consent screen >
Publishing status > Publish/In production) to get long-lived tokens. Until then,
`weekly_report.sh` re-runs this script automatically when the token is rejected.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import webbrowser
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

SCOPES = ["https://www.googleapis.com/auth/admob.readonly"]
DEFAULT_CLIENT_FILES = ["oauth_client.json", "admob_oauth_client.json",
                        "admob_oauth.json", "client_secret.json"]
# Environment keys this script owns.
ENV_KEYS = ("ADMOB_REFRESH_TOKEN", "ADMOB_CLIENT_ID", "ADMOB_CLIENT_SECRET")


def log(msg=""):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Browser launching (works on Linux, macOS, Windows and WSL)
# ---------------------------------------------------------------------------
def _is_wsl():
    """True on WSL, detected from the kernel string or the Windows mount."""
    try:
        with open("/proc/version") as f:
            if "microsoft" in f.read().lower():
                return True
    except OSError:
        pass
    return os.path.exists("/mnt/c/Windows/system32/cmd.exe")


def has_gui():
    """Rough check: can this machine show a browser we would actually want?"""
    if os.getenv("BROWSER"):
        return True
    if _is_wsl():
        # A Windows-side opener means a real GUI browser is reachable.
        return bool(shutil.which("powershell.exe") or shutil.which("wslview"))
    if sys.platform == "darwin":
        return True
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


def browser_commands(url):
    """Ordered list of *trusted* opener commands for this platform.

    Two classes of opener are deliberately excluded:

    * text browsers (`sensible-browser`, `www-browser`, `lynx`, `w3m`) — Python's
      `webbrowser` picks these on WSL, which is not what anyone wants;
    * `cmd.exe /c start "" <url>` — cmd.exe treats `&` as a command separator and
      silently truncates an OAuth URL at the first `&` (249 chars become 60), so
      Google answers "Missing required parameter: redirect_uri". Verified, hence
      PowerShell (which keeps the URL intact) is used instead.

    The URL is always printed too, so a failed auto-open is never a dead end.
    """
    commands = []
    explicit = os.getenv("BROWSER")
    if explicit:  # respect the user's own choice first
        commands.append(explicit.split())
    if _is_wsl():
        # PowerShell returns immediately (no -Wait) and hands the URL to the
        # Windows default browser; single quotes keep & and % literal.
        quoted = url.replace("'", "''")
        commands.append(["powershell.exe", "-NoProfile", "-Command",
                         f"Start-Process '{quoted}'"])
        commands.append(["wslview", url])          # wslu: also opens the Windows default
    elif sys.platform == "darwin":
        commands.append(["open", url])
    else:
        commands.append(["xdg-open", url])
        commands.append(["gio", "open", url])
    return [c for c in commands if c]


def open_browser(url, enabled=True):
    """Try to open `url` in the user's real browser. Returns True on success."""
    if not enabled:
        return False
    for command in browser_commands(url):
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=20)
            if result.returncode == 0:
                log(f"  (opened with {os.path.basename(command[0])})")
                return True
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            continue
    return False


class _BrowserController:
    """Minimal stand-in for a webbrowser controller.

    google_auth_oauthlib calls `webbrowser.get(...).open(url, new=1, autoraise=True)`,
    so patching `webbrowser.get` is the only reliable hook — patching
    `webbrowser.open` (as this script used to) has no effect, and the library then
    picks whatever browser Python resolves, which on WSL is often a text browser.
    """

    def open(self, url, new=1, autoraise=True):  # noqa: A003 - match the API
        return _BROWSER_STATE.setdefault("opened", open_browser(url, _BROWSER_STATE["enabled"]))

    def open_new(self, url):
        return self.open(url)

    def open_new_tab(self, url):
        return self.open(url)


_BROWSER_STATE = {"enabled": True, "opened": False}


# ---------------------------------------------------------------------------
# Client configuration
# ---------------------------------------------------------------------------
def resolve_client_config(client_json):
    """Returns (client_id, client_secret, client_config_dict_or_None)."""
    if client_json and not os.path.exists(client_json):
        raise ValueError(
            f"--client-json {client_json!r} does not exist. Download the OAuth client JSON "
            "from Cloud Console > APIs & Services > Credentials (Desktop app) first."
        )
    path = client_json or os.getenv("ADMOB_CLIENT_CREDENTIALS")
    if not path:
        for candidate in DEFAULT_CLIENT_FILES:
            if os.path.exists(candidate):
                path = candidate
                break
    if path and os.path.exists(path):
        with open(path) as f:
            config = json.load(f)
        oauth = config.get("installed") or config.get("web") or {}
        if oauth.get("client_id") and oauth.get("client_secret"):
            return oauth["client_id"], oauth["client_secret"], config

    client_id = os.getenv("ADMOB_CLIENT_ID")
    client_secret = os.getenv("ADMOB_CLIENT_SECRET")
    if client_id and client_secret:
        return client_id, client_secret, None

    raise ValueError(
        "No OAuth client credentials found.\n"
        "  Create one: Cloud Console > APIs & Services > Credentials > Create credentials\n"
        "  > OAuth client ID > Desktop app, download the JSON, then either\n"
        "    ADMOB_CLIENT_CREDENTIALS=path/to/client_secret.json   in .env, or\n"
        "    python3 admob_oauth_setup.py --client-json path/to/client_secret.json"
    )


# ---------------------------------------------------------------------------
# .env writing
# ---------------------------------------------------------------------------
def write_env(values, env_path=".env"):
    """Update or append keys in .env, keeping comments and ordering intact."""
    if not os.path.exists(env_path):
        raise FileNotFoundError(f"{env_path} not found (copy .env.example to .env first)")

    with open(env_path) as f:
        lines = f.read().splitlines()

    remaining = dict(values)
    updated = []
    changed = False
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith("#") else None
        if key in remaining:
            new_line = f"{key}={remaining.pop(key)}"
            if new_line != line:
                changed = True
            updated.append(new_line)
        else:
            updated.append(line)

    for key, value in remaining.items():
        updated.append(f"{key}={value}")
        changed = True

    if not changed:
        log("  .env already up to date.")
        return False

    shutil.copyfile(env_path, f"{env_path}.bak")
    with open(env_path, "w") as f:
        f.write("\n".join(updated) + "\n")
    log(f"  Wrote {', '.join(values)} to {env_path} (backup: {env_path}.bak)")
    return True


# ---------------------------------------------------------------------------
# Token verification
# ---------------------------------------------------------------------------
def verify_refresh_token(refresh_token, client_id, client_secret):
    """Make one real AdMob call. Returns (ok, message)."""
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        credentials = Credentials(
            token=None, refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id, client_secret=client_secret,
        )
        service = build("admob", "v1", credentials=credentials)
        accounts = service.accounts().list().execute().get("account", [])
        if not accounts:
            return False, ("the token works but no AdMob account is visible — invite this Google "
                           "Account in apps.admob.com > Settings > Users and accept it")
        ids = [a.get("publisherId") for a in accounts]
        return True, f"token works, AdMob account(s) visible: {', '.join(filter(None, ids))}"
    except Exception as exc:  # noqa: BLE001 - vendor errors vary
        return False, str(exc)[:300]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Get (or renew) an AdMob refresh token and write it to .env.")
    parser.add_argument("--client-json", default=None,
                        help="OAuth client JSON downloaded from Cloud Console (Desktop app)")
    parser.add_argument("--console", action="store_true",
                        help="Manual flow: print the URL, paste the code back (headless/SSH)")
    parser.add_argument("--no-browser", action="store_true",
                        help="Never try to open a browser; just print the URL and wait")
    parser.add_argument("--timeout", type=int, default=None,
                        help="Seconds to wait for the browser to come back (default: OAUTH_TIMEOUT "
                             "env or 300; 0 = wait forever)")
    parser.add_argument("--no-write-env", action="store_true", help="Only print the token")
    parser.add_argument("--no-verify", action="store_true",
                        help="Skip the test call against the AdMob API")
    parser.add_argument("--env-file", default=".env", help="Path to the env file to update")
    parser.add_argument("--out", default=None, help="Also write the refresh token to this file")
    args = parser.parse_args()

    try:
        client_id, client_secret, client_config = resolve_client_config(args.client_json)
    except ValueError as exc:
        log(f"ERROR: {exc}")
        return 2

    from google_auth_oauthlib.flow import InstalledAppFlow

    if client_config is not None:
        flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
        app_type = "installed" if "installed" in client_config else (
            "web" if "web" in client_config else "unknown")
        log(f"Using OAuth client file (type: {app_type})")
        if app_type == "web":
            log("  NOTE: 'Web application' clients need a registered redirect URI.")
            log("        A 'Desktop app' client is simpler for a local tool.")
    else:
        flow = InstalledAppFlow.from_client_config(
            {
                "installed": {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            },
            SCOPES,
        )
        log("Using ADMOB_CLIENT_ID / ADMOB_CLIENT_SECRET from .env")

    log()
    log("You will be asked to sign in with the Google Account that was invited to your")
    log("AdMob account (apps.admob.com > Settings > Users) and to accept the read-only scope.")
    log()

    wait_seconds = args.timeout if args.timeout is not None else int(os.getenv("OAUTH_TIMEOUT", "300"))
    auto_open = not args.no_browser
    _BROWSER_STATE["enabled"] = auto_open

    try:
        if args.console:
            credentials = flow.run_console()
        else:
            import webbrowser

            original_get = webbrowser.get

            def _get(*a, **k):  # noqa: ANN001 - hooks the library's controller lookup
                return _BrowserController()

            webbrowser.get = _get
            try:
                credentials = flow.run_local_server(
                    port=0,
                    access_type="offline",           # ask for a refresh token
                    prompt="consent",                # force a fresh token even on re-auth
                    open_browser=True,               # routed through _BrowserController
                    timeout_seconds=wait_seconds or None,
                    authorization_prompt_message=(
                        "\nOpen this URL in your browser to authorize AdMob access:\n\n"
                        "    {url}\n"),
                    success_message="Authorization received — you can close that tab.",
                )
            finally:
                webbrowser.get = original_get

            if not _BROWSER_STATE.get("opened"):
                log()
                log("  (could not launch a browser automatically — that is fine, the URL above")
                log("   works: paste it into Firefox/Chrome/Edge, then come back here.)")
                log("   Copy the WHOLE line (it is long and contains '&' separators).")
    except Exception as exc:  # noqa: BLE001 - cancellation, timeout, port issues, ...
        text = str(exc)
        log(f"\nERROR: authorization failed: {text[:400]}")
        if "timeout" in text.lower() or "timed out" in text.lower():
            log(f"The redirect never came back within {wait_seconds}s.")
            log("Hints:")
            log("  * make sure the browser reaches http://localhost (on WSL, keep "
                "localhostForwarding enabled)")
            log("  * if the browser said \"Missing required parameter: redirect_uri\", it was")
            log("    opened with a truncated URL — copy the FULL URL printed above instead")
            log("  * or use the manual flow:  python3 admob_oauth_setup.py --console")
        else:
            log("Try the manual flow:  python3 admob_oauth_setup.py --console")
        return 2

    refresh_token = credentials.refresh_token
    if not refresh_token:
        log("\nERROR: Google did not return a refresh token.")
        log("Re-run with --console (and make sure you are not reusing a cached consent), or")
        log("set the OAuth consent screen to 'In production' so tokens are long-lived.")
        return 2

    if not args.no_verify:
        log("\nVerifying the new token against the AdMob API...")
        ok, message = verify_refresh_token(refresh_token, client_id, client_secret)
        if not ok:
            log(f"  FAILED: {message}")
            log("  Not writing it to .env. Common causes:")
            log("   * the Google Account has not accepted the AdMob invitation")
            log("     (apps.admob.com > Settings > Users)")
            log("   * the AdMob API is not enabled in this Cloud project")
            log("   * the OAuth client belongs to a different project than the API")
            return 2
        log(f"  OK: {message}")

    if args.no_write_env:
        log()
        log("=" * 72)
        log("Add these to your .env:")
        log(f"ADMOB_REFRESH_TOKEN={refresh_token}")
        log(f"ADMOB_CLIENT_ID={client_id}")
        log(f"ADMOB_CLIENT_SECRET={client_secret}")
        log("=" * 72)
    else:
        try:
            write_env({
                "ADMOB_REFRESH_TOKEN": refresh_token,
                "ADMOB_CLIENT_ID": client_id,
                "ADMOB_CLIENT_SECRET": client_secret,
            }, args.env_file)
        except OSError as exc:
            log(f"ERROR: could not update {args.env_file}: {exc}")
            log(f"Add this line manually: ADMOB_REFRESH_TOKEN={refresh_token}")
            return 2

    if args.out:
        with open(args.out, "w") as f:
            f.write(refresh_token + "\n")
        log(f"Refresh token also saved to {args.out}")

    log()
    log(f"Done ({datetime.now().strftime('%Y-%m-%d %H:%M')}). Next: ./weekly_report.sh")
    log("Reminder: while the OAuth consent screen is in 'Testing' mode Google expires")
    log("refresh tokens after 7 days, so this prompt may reappear weekly. Publishing the")
    log("consent screen (Publishing status > In production) makes tokens long-lived.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
