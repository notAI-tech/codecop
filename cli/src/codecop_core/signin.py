"""One device request per invocation. No browser or polling required."""
import http.client
import json
import os
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .home import save_text


class ConsoleError(Exception):
    pass


def config():
    return Path(os.getenv("CODECOP_CONFIG_DIR") or Path.home() / ".config/codecop")


def settings():
    path = config() / "config.toml"
    return tomllib.loads(path.read_text()) if path.exists() else {}


def server(override=None):
    address = (override or os.getenv("CODECOP_SERVER") or settings().get("server") or "https://app.codecop.dev").rstrip("/")
    url = urlsplit(address)
    if (not url.hostname or url.username is not None or url.query or url.fragment or
            not (url.scheme == "https" or url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ConsoleError("Use an HTTPS console address.")
    return address


def _read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def token(address):
    if value := os.getenv("CODECOP_TOKEN"):
        return value
    try:
        import keyring
        if value := keyring.get_password("codecop", address):
            return value
    except Exception:
        pass
    return _read(config() / "credentials.json").get(address)


def _store(address, value):
    path = config() / "credentials.json"
    values = _read(path)
    previous = values.pop(address, None)
    try:
        import keyring
        if value:
            keyring.set_password("codecop", address, value)
        elif keyring.get_password("codecop", address):
            keyring.delete_password("codecop", address)
        stored = keyring.get_password("codecop", address)
    except Exception:
        if not value and not previous:
            raise ConsoleError("No accessible sign-in. Check the keyring or run codecop login.") from None
        stored = None
    if stored and stored != value:
        raise ConsoleError("Unlock the keyring and retry.")
    if value and not stored:
        values[address] = value
    if values or path.exists():
        save_text(path, json.dumps(values))


def request(destination, payload=None, bearer=None):
    url = urlsplit(destination)
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    try:
        if payload is None:
            conn.request("GET", url.path, headers=headers)
        else:
            conn.request("POST", url.path, json.dumps(payload).encode(), headers)
        response = conn.getresponse()
        if payload is None:
            if response.status == 401:
                source = "Replace CODECOP_TOKEN." if os.getenv("CODECOP_TOKEN") else "Run codecop login."
                raise ConsoleError("Sign-in is no longer valid. " + source)
            if response.status in (404, 405):
                raise ConsoleError("Cannot verify sign-in. This console does not support whoami yet.")
            if response.status != 200:
                raise ConsoleError(f"Cannot verify sign-in. Console returned HTTP {response.status}.")
        if response.status in (401, 403):
            raise ConsoleError("Console refused access. Run codecop login.")
        data = json.loads(response.read(32 << 20))
        if response.status >= 300:
            if data.get("error") in ("authorization_pending", "slow_down"):
                raise ConsoleError("Wait for approval and retry codecop login --finish.")
            raise ConsoleError("Console refused the request. Check the project or sign in again.")
        return data
    except (OSError, http.client.HTTPException, ValueError):
        raise ConsoleError("Console unreachable. Check the connection and retry.") from None
    finally:
        conn.close()


def whoami():
    from . import home
    from .publish import console_page

    address = server()
    print("Console:", address)
    org = None
    try:
        root = home.checkout()
    except ValueError:
        print("Outside a Git checkout.")
    else:
        project = home.repository(root)
        dest = home.destination(project)
        if dest == "local":
            print("Project: local only")
            print("Sync: learnings=off testing=off")
        else:
            page = console_page(dest)
            print("Project:", page or "unknown")
            path = home.Store.path_for(home.state_dir(), project, dest)
            if path.is_file():
                sharing = home.Store.sharing_at(path)
                print("Sync settings:", "learnings=" + ("on" if sharing.learnings else "off"),
                      "testing=" + ("on" if sharing.testing else "off"))
            else:
                print("Sync settings unavailable. No local project record.")
            if not dest.startswith(address + "/api/v1/orgs/"):
                print("This checkout is connected to a different console.")
            else:
                org = dest[len(address + "/api/v1/orgs/"):].split("/")[0]
    bearer = token(address)
    if not bearer:
        print("Not signed in. Run codecop login.")
        return 1
    identity = request(address + "/api/v1/me", bearer=bearer)
    email = identity.get("email") if isinstance(identity, dict) else None
    orgs = identity.get("organizations") if email else None
    if not (isinstance(email, str) and email.isprintable() and isinstance(orgs, list)
            and all(isinstance(o, str) and o.isprintable() for o in orgs)):
        raise ConsoleError("Cannot verify sign-in. Unexpected console response.")
    print("Signed in as", email)
    print("Organizations:", ", ".join(orgs) or "none")
    if org and org not in orgs:
        print("This account has no access to the connected organization.")
    return 0


def account(args):
    pending = config() / "device.json"
    if args.command == "logout":
        address = server(args.server)
        _store(address, None)
        if _read(pending).get("server") == address:
            pending.unlink()
        print("Stored sign-in removed." + (" Unset CODECOP_TOKEN to finish." if os.getenv("CODECOP_TOKEN") else ""))
    elif args.finish:
        state = _read(pending)
        if not state or (args.server and server(args.server) != state["server"]):
            raise ConsoleError("Start sign-in with codecop login.")
        address = server(state["server"])
        grant = request(address + "/api/v1/device/token", {"device_code": state["code"]})
        _store(address, grant["access_token"])
        saved = dict(settings(), server=address)
        save_text(config() / "config.toml", "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in saved.items()))
        pending.unlink()
        print("Signed in. Run codecop sync connect ORGANIZATION/PROJECT.")
    else:
        address = server(args.server)
        start = request(address + "/api/v1/device/code", {"client_name": f"CodeCop {__version__}"})
        save_text(pending, json.dumps(dict(server=address, code=start["device_code"])))
        print(f"Open {start['verification_uri']} and enter {start['user_code']}. Then run codecop login --finish.")
