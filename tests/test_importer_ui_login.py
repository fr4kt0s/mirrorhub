"""Importer web UI login: stored password, sessions, lockout, ui-auth, security keys."""

from __future__ import annotations

import http.client
import io
import json
import re
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mirrorhub.importer import uiauth, webauth, webui
from mirrorhub.importer.cli import main
from mirrorhub.importer.config import Config
from test_importer_webui import Client

PASSWORD = "correct horse battery"
ORIGIN = "https://importer.example.org:8443"


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Config, Path]:
    for name in ("inbox", "mirror", "state"):
        (tmp_path / name).mkdir()
    settings = tmp_path / "importer.toml"
    settings.write_text(
        f'export_dir = "{tmp_path / "inbox"}"\nmirror_root = "{tmp_path / "mirror"}"\n'
        f'state_dir = "{tmp_path / "state"}"\n'
    )
    config = Config(
        export_dir=tmp_path / "inbox",
        mirror_root=tmp_path / "mirror",
        state_dir=tmp_path / "state",
        staging_dir=tmp_path / "mirror" / ".mirrorhub-import",
    )
    return config, settings


class JsonClient(Client):
    def json(self, path: str, body: dict[str, Any], csrf: str) -> tuple[int, dict[str, Any]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {
            "Host": f"localhost:{self.port}",
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf,
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        connection.request("POST", path, body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read() or b"{}")
        cookie = response.getheader("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";")[0]
        connection.close()
        return response.status, data

    def token(self, path: str = "/") -> str:
        match = re.search(r"name='csrf' value='([0-9a-f]{64})'", self.request("GET", path)[2])
        assert match
        return match.group(1)

    def login(self, password: str = PASSWORD) -> tuple[int, dict[str, str], str]:
        return self.request("POST", "/login", {"csrf": self.token(), "password": password})


@pytest.fixture
def server(setup: tuple[Config, Path], monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr("mirrorhub.importer.webui.time.sleep", lambda _seconds: None)
    servers: list[Any] = []

    def start(
        password: str | None = None, origin: str | None = None
    ) -> tuple[webui.WebUI, JsonClient]:
        config, settings = setup
        ui = webui.WebUI(config, settings, password, (), origin)
        httpd = webui.make_server(ui, "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return ui, JsonClient(httpd.server_address[1])

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def _store_password(config: Config, password: str = PASSWORD) -> None:
    store = uiauth.AuthStore(config.state_dir)
    data = store.load()
    data.password = uiauth.hash_password(password)
    store.save(data)


# ---- password storage --------------------------------------------------------------


def test_hash_and_store(setup: tuple[Config, Path]) -> None:
    config, _ = setup
    stored = uiauth.hash_password(PASSWORD)
    assert PASSWORD not in json.dumps(stored)
    assert uiauth.verify_password(stored, PASSWORD)
    assert not uiauth.verify_password(stored, PASSWORD + "x")
    assert not uiauth.verify_password({**stored, "n": 2**30}, PASSWORD)
    with pytest.raises(uiauth.AuthError, match="at least 12"):
        uiauth.hash_password("short")

    store = uiauth.AuthStore(config.state_dir)
    assert store.load() == uiauth.AuthData()
    data = store.load()
    data.password = stored
    store.save(data)
    assert store.path == config.state_dir / "ui-auth" / "auth.json"
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert list(config.state_dir.glob("*.json")) == []  # not taken for a repository state
    again = store.load()
    assert again.password == stored and again.user_id and again.mode == "password-or-key"

    store.path.write_text("[1]")
    with pytest.raises(uiauth.AuthError):
        store.load()


def test_origin_parsing() -> None:
    assert webauth.parse_origin("https://Importer.Example.org:8443/") == (
        ORIGIN,
        "importer.example.org",
    )
    assert webauth.parse_origin("https://importer.example.org:443")[0] == (
        "https://importer.example.org"
    )
    assert webauth.parse_origin("http://localhost:8080")[1] == "localhost"
    for bad in ("http://importer.example.org", "https://10.0.0.5:8443", "https://x/path", "x"):
        with pytest.raises(ValueError):
            webauth.parse_origin(bad)


# ---- command line ----------------------------------------------------------------------


def test_ui_auth_command(
    setup: tuple[Config, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, settings = setup
    base = ["--config", str(settings), "ui-auth"]
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert main([*base, "password", "--stdin"]) == 2
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert main([*base, "password", "--stdin"]) == 0
    data = uiauth.AuthStore(config.state_dir).load()
    assert data.password is not None and uiauth.verify_password(data.password, PASSWORD)

    capsys.readouterr()
    assert main([*base, "status"]) == 0
    output = capsys.readouterr().out
    assert "password: stored hash" in output and "mode: password-or-key" in output
    assert PASSWORD not in output

    assert main([*base, "mode", "password-and-key"]) == 2  # no key yet
    assert main([*base, "remove-key", "--id", "nope"]) == 2
    assert main([*base, "remove-key", "--all"]) == 0


# ---- web UI: password -------------------------------------------------------------------


def test_stored_password_wins_over_the_environment(server: Any, setup: tuple[Config, Path]) -> None:
    config, _ = setup
    _store_password(config)
    _, client = server("environment-password")
    assert client.login("environment-password")[0] == 401
    status, headers, _ = client.login()
    assert status == 303 and "HttpOnly" in headers["set-cookie"]
    assert "Secure" not in headers["set-cookie"]  # no HTTPS origin configured
    page = client.request("GET", "/")[2]
    assert "Repositories" in page and "Log out" in page

    client.request("POST", "/logout", {"csrf": client.token("/security")})
    assert "type='password'" in client.request("GET", "/")[2]


def test_sessions_are_random_and_end_with_a_password_change(server: Any) -> None:
    _, first = server("environment-password")
    second = JsonClient(first.port)
    first.login("environment-password")
    second.login("environment-password")
    assert first.cookie and second.cookie and first.cookie != second.cookie

    token = first.token("/security")
    page = first.request(
        "POST",
        "/security/password",
        {"csrf": token, "current": "wrong", "new": PASSWORD, "repeat": PASSWORD},
    )[2]
    assert "Wrong current password" in page
    status = first.request(
        "POST",
        "/security/password",
        {"csrf": token, "current": "environment-password", "new": PASSWORD, "repeat": PASSWORD},
    )[0]
    assert status == 303
    assert "type='password'" in second.request("GET", "/")[2]  # logged out too
    assert first.login("environment-password")[0] == 401
    assert first.login()[0] == 303


def test_lockout_after_failed_logins(server: Any) -> None:
    ui, client = server("environment-password")
    for _ in range(webauth.FAILURE_LIMIT):
        assert client.login("wrong")[0] == 401
    status, _, page = client.login("environment-password")
    assert status == 429 and "Too many failed logins" in page
    ui.security.failures.clear()
    assert client.login("environment-password")[0] == 303


def test_security_page_without_cryptography_or_origin(server: Any) -> None:
    ui, client = server("environment-password")
    client.login("environment-password")
    page = client.request("GET", "/security")[2]
    assert "MIRRORHUB_IMPORTER_UI_PASSWORD" in page
    assert webauth.ORIGIN_ENV in page  # keys need the origin
    ui.security.fido2 = None
    assert "python3-cryptography" in client.request("GET", "/security")[2]


# ---- web UI: security keys -------------------------------------------------------------

softkey = pytest.importorskip("softkey")


def _register(client: JsonClient, key: Any, name: str = "YubiKey") -> tuple[int, dict[str, Any]]:
    token = client.token("/security")
    status, started = client.json(
        "/security/keys/options", {"name": name, "password": PASSWORD}, token
    )
    assert status == 200, started
    credential = key.create(started["options"], origin=ORIGIN)
    return client.json(
        "/security/keys", {"credential": credential, "token": started["token"]}, token
    )


def test_register_and_log_in_with_a_key(server: Any, setup: tuple[Config, Path]) -> None:
    pytest.importorskip("cryptography")
    config, _ = setup
    _store_password(config)
    _, client = server(None, ORIGIN)
    status, _, _ = client.login()
    assert status == 303
    token = client.token("/security")
    wrong = client.json("/security/keys/options", {"name": "x", "password": "nope"}, token)
    assert wrong[0] == 403

    key = softkey.SoftKey(rp_id="importer.example.org")
    assert _register(client, key) == (200, {"redirect": "/security"})
    again = _register(client, key, "same")
    assert again[0] == 400 and "already registered" in again[1]["error"]
    stored = uiauth.AuthStore(config.state_dir).load()
    assert [k.name for k in stored.keys] == ["YubiKey"] and stored.keys[0].transports == ["usb"]

    anonymous = JsonClient(client.port)
    assert "Sign in with security key" in anonymous.request("GET", "/")[2]
    token = anonymous.token()
    status, started = anonymous.json("/login/key/options", {}, token)
    assert status == 200 and started["options"]["userVerification"] == "required"
    answer = key.get(started["options"], origin=ORIGIN)
    status, result = anonymous.json(
        "/login/key", {"credential": answer, "token": started["token"]}, token
    )
    assert (status, result) == (200, {"redirect": "/"})
    assert "Repositories" in anonymous.request("GET", "/")[2]
    assert uiauth.AuthStore(config.state_dir).load().keys[0].last_used

    replay = anonymous.json("/login/key", {"credential": answer, "token": started["token"]}, token)
    assert replay[0] == 400  # single-use challenge

    other = JsonClient(client.port)
    token = other.token()
    started = other.json("/login/key/options", {}, token)[1]
    pinless = key.get(started["options"], origin=ORIGIN, uv=False)
    assert (
        other.json("/login/key", {"credential": pinless, "token": started["token"]}, token)[0]
        == 400
    )


def test_password_and_key(server: Any, setup: tuple[Config, Path]) -> None:
    pytest.importorskip("cryptography")
    config, _ = setup
    _store_password(config)
    ui, client = server(None, ORIGIN)
    client.login()
    key = softkey.SoftKey(rp_id="importer.example.org")
    _register(client, key)
    token = client.token("/security")
    page = client.request(
        "POST", "/security/mode", {"csrf": token, "mode": "password-and-key", "password": PASSWORD}
    )[2]
    assert "Login mode: password-and-key" in page

    fresh = JsonClient(client.port)
    assert "Sign in with security key" not in fresh.request("GET", "/")[2]
    token = fresh.token()
    assert fresh.json("/login/key/options", {}, token)[0] == 400  # key alone not allowed
    status, headers, page = fresh.login()
    assert status == 200 and "set-cookie" not in headers and "Use security key" in page
    match = re.search(r"data-token='([^']+)' data-options='([^']+)'", page)
    assert match
    options = json.loads(match.group(2).replace("&quot;", '"'))
    assert options["userVerification"] == "discouraged"
    answer = key.get(options, origin=ORIGIN, uv=False)
    assert (
        fresh.json("/login/key", {"credential": answer, "token": match.group(1)}, token)[0] == 200
    )
    assert "Repositories" in fresh.request("GET", "/")[2]

    # without cryptography the second step cannot happen: refuse, do not fall back
    ui.security.fido2 = None
    blocked = JsonClient(client.port)
    status, _, page = blocked.login()
    assert status == 503 and "ui-auth mode password-or-key" in page


def test_removing_the_last_key_resets_the_mode(server: Any, setup: tuple[Config, Path]) -> None:
    pytest.importorskip("cryptography")
    config, _ = setup
    _store_password(config)
    _, client = server(None, ORIGIN)
    client.login()
    _register(client, softkey.SoftKey(rp_id="importer.example.org"))
    data = uiauth.AuthStore(config.state_dir).load()
    data.mode = "password-and-key"
    uiauth.AuthStore(config.state_dir).save(data)
    token = client.token("/security")
    page = client.request(
        "POST",
        "/security/keys/remove",
        {"csrf": token, "id": data.keys[0].id, "password": PASSWORD},
    )[2]
    assert "removed" in page
    after = uiauth.AuthStore(config.state_dir).load()
    assert after.keys == [] and after.mode == "password-or-key"


def test_serve_refuses_to_start_without_a_password_when_required(
    setup: tuple[Config, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, settings = setup
    monkeypatch.setenv(webui.REQUIRE_LOGIN_ENV, "1")
    monkeypatch.delenv(webui.PASSWORD_ENV, raising=False)
    assert main(["--config", str(settings), "serve", "--listen", "127.0.0.1:0"]) == 2
