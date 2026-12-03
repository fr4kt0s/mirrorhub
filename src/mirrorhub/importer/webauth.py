"""Login of the importer web UI: password, sessions, lockout and FIDO2 security keys.

- Password: the scrypt hash in ``<state_dir>/ui-auth/auth.json`` (``ui-auth password``
  or the *Security* page); without it MIRRORHUB_IMPORTER_UI_PASSWORD (plain text). No
  password at all: no login (only safe on 127.0.0.1, see docs/importer-ui.md).
- Sessions: random tokens in memory, 12 hours without a request end them; a restart
  of the UI ends all.
- Lockout: after 5 failed logins (password or key) within 15 minutes, no login for 15
  minutes, for every client (behind a proxy every client has the proxy's address).
- Security keys (WebAuthn): only when ``cryptography`` is importable (Docker image, or
  python3-cryptography on the host) and MIRRORHUB_IMPORTER_UI_ORIGIN names the HTTPS
  address the browser uses. Login mode ``password-or-key`` (a key alone, with its
  PIN) or ``password-and-key`` (password, then touching a key).
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import threading
import time
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

from mirrorhub.importer.uiauth import MAX_KEYS, AuthData, AuthStore, Key, now, verify_password

ORIGIN_ENV = "MIRRORHUB_IMPORTER_UI_ORIGIN"
SESSION_IDLE = 12 * 3600
CHALLENGE_TTL = 300
FAILURE_WINDOW = 15 * 60
FAILURE_LIMIT = 5
LOCKOUT = 15 * 60
TIMEOUT_MS = 120_000
RP_NAME = "MirrorHub importer"


def load_fido2() -> ModuleType | None:
    """Return mirrorhub.security.fido2 if it and ``cryptography`` are importable."""
    try:
        from mirrorhub.security import fido2
    except ImportError:
        return None
    return fido2


def parse_origin(value: str) -> tuple[str, str]:
    """Return (normalized origin, relying party id) of MIRRORHUB_IMPORTER_UI_ORIGIN.

    ValueError if it is not https://<host name>[:port] (http only for localhost). The
    default port is dropped, as browsers do.
    """
    parts = urlsplit(value.strip())
    host = (parts.hostname or "").lower()
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise ValueError(f"{ORIGIN_ENV} must be scheme://host[:port], got {value!r}")
    if parts.scheme not in ("https", "http") or not host:
        raise ValueError(f"{ORIGIN_ENV} must start with https://, got {value!r}")
    if parts.scheme == "http" and host != "localhost":
        raise ValueError(f"{ORIGIN_ENV}: security keys need https (http only for localhost)")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError(f"{ORIGIN_ENV}: security keys need a host name, not an IP address")
    port = parts.port
    default = 443 if parts.scheme == "https" else 80
    netloc = host if port in (None, default) else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}", host


@dataclass
class Challenge:
    """A WebAuthn challenge waiting for the browser's answer (single use)."""

    kind: str  # login | second | register
    challenge: bytes
    expires: float
    name: str = ""  # register: the key's name


class Security:
    """Login state of one UI process (thread safe)."""

    def __init__(self, store: AuthStore, env_password: str | None, origin: str | None) -> None:
        self.store = store
        self.env_password = env_password or None
        self.fido2 = load_fido2()
        self.origin: str | None = None
        self.rp_id = ""
        self.origin_error = ""
        if origin:
            try:
                self.origin, self.rp_id = parse_origin(origin)
            except ValueError as exc:
                self.origin_error = str(exc)
        self.lock = threading.RLock()
        self.sessions: dict[str, float] = {}
        self.challenges: dict[str, Challenge] = {}
        self.failures: list[float] = []

    # -- configuration
    @property
    def secure_cookie(self) -> bool:
        """True if the UI is used over HTTPS (Secure flag on the session cookie)."""
        return bool(self.origin and self.origin.startswith("https://"))

    def data(self) -> AuthData:
        """Login data as stored now (re-read for every decision)."""
        return self.store.load()

    def login_required(self, data: AuthData | None = None) -> bool:
        """Return True if a password is set (stored hash or environment variable)."""
        data = data or self.data()
        return data.password is not None or self.env_password is not None

    def password_source(self, data: AuthData | None = None) -> str:
        """Where the password comes from: "stored", "environment" or "" (none)."""
        data = data or self.data()
        if data.password is not None:
            return "stored"
        return "environment" if self.env_password is not None else ""

    def keys_unavailable(self) -> str:
        """Why security keys cannot be used here; "" if they can."""
        if self.fido2 is None:
            return (
                "Security keys need the Python package cryptography: use the Docker image "
                "(contrib/importer-ui) or install python3-cryptography on this host."
            )
        if self.origin_error:
            return self.origin_error
        if self.origin is None:
            return (
                f"Set {ORIGIN_ENV} to the HTTPS address of this UI as the browser shows it "
                "(e.g. https://importer.example.org:8443)."
            )
        return ""

    def check_password(self, password: str, data: AuthData | None = None) -> bool:
        """Compare with the stored hash, else the environment variable."""
        data = data or self.data()
        if data.password is not None:
            return verify_password(data.password, password)
        if self.env_password is not None:
            given = hashlib.sha256(password.encode()).digest()
            return secrets.compare_digest(
                given, hashlib.sha256(self.env_password.encode()).digest()
            )
        return False

    # -- lockout
    def locked_for(self) -> int:
        """Seconds until logins are possible again; 0 if not locked."""
        with self.lock:
            moment = time.monotonic()
            self.failures = [t for t in self.failures if moment - t < FAILURE_WINDOW]
            if len(self.failures) < FAILURE_LIMIT:
                return 0
            return max(0, int(self.failures[-1] + LOCKOUT - moment) + 1)

    def failed(self) -> None:
        """Count a failed login."""
        with self.lock:
            self.failures.append(time.monotonic())

    # -- sessions
    def new_session(self) -> str:
        """Start a session; return its token (cookie value)."""
        with self.lock:
            self.failures.clear()
            token = secrets.token_urlsafe(32)
            self.sessions[token] = time.monotonic()
            return token

    def session_valid(self, token: str) -> bool:
        """Return True for a known token used within SESSION_IDLE; refresh it."""
        with self.lock:
            moment = time.monotonic()
            for known, used in list(self.sessions.items()):
                if moment - used > SESSION_IDLE:
                    del self.sessions[known]
            if token not in self.sessions:
                return False
            self.sessions[token] = moment
            return True

    def end_session(self, token: str) -> None:
        """Log out one session."""
        with self.lock:
            self.sessions.pop(token, None)

    def end_all_sessions(self) -> None:
        """Log out every session (after a change of password, keys or mode)."""
        with self.lock:
            self.sessions.clear()

    # -- WebAuthn
    def _challenge(self, kind: str, name: str = "") -> tuple[str, bytes]:
        assert self.fido2 is not None
        with self.lock:
            moment = time.monotonic()
            for known, entry in list(self.challenges.items()):
                if entry.expires < moment:
                    del self.challenges[known]
            challenge = self.fido2.new_challenge()
            token = secrets.token_urlsafe(24)
            self.challenges[token] = Challenge(kind, challenge, moment + CHALLENGE_TTL, name)
            return token, challenge

    def take_challenge(self, token: str, kinds: tuple[str, ...]) -> Challenge | None:
        """Remove and return a pending challenge of one of these kinds, if still valid."""
        with self.lock:
            entry = self.challenges.pop(token, None)
        if entry is None or entry.kind not in kinds or entry.expires < time.monotonic():
            return None
        return entry

    @staticmethod
    def _descriptors(keys: list[Key]) -> list[tuple[str, list[str]]]:
        return [(key.id, list(key.transports)) for key in keys]

    def login_options(self, kind: str, data: AuthData) -> tuple[str, dict[str, Any]]:
        """Return options for navigator.credentials.get().

        Kind "login": the key alone, its PIN required; "second": after the password, a
        touch is enough.
        """
        assert self.fido2 is not None
        token, challenge = self._challenge(kind)
        options = self.fido2.authentication_options(
            rp_id=self.rp_id,
            challenge=challenge,
            allow=self._descriptors(data.keys),
            user_verification=kind == "login",
            timeout_ms=TIMEOUT_MS,
        )
        return token, options

    def registration_options(self, name: str, data: AuthData) -> tuple[str, dict[str, Any]]:
        """Options for navigator.credentials.create() (PIN required)."""
        assert self.fido2 is not None
        if not data.user_id:
            data.user_id = self.store_user_id(data)
        token, challenge = self._challenge("register", name)
        options = self.fido2.registration_options(
            rp_id=self.rp_id,
            rp_name=RP_NAME,
            user_id=self.fido2.unb64url(data.user_id),
            user_name="admin",
            challenge=challenge,
            exclude=self._descriptors(data.keys),
            timeout_ms=TIMEOUT_MS,
        )
        return token, options

    def store_user_id(self, data: AuthData) -> str:
        """Give the login data a WebAuthn user handle and save it."""
        with self.lock:
            self.store.save(data)  # save() creates the user id
            return data.user_id

    def register(self, entry: Challenge, credential: dict[str, Any]) -> Key:
        """Verify a new key and store it; WebAuthnError/ValueError if refused."""
        assert self.fido2 is not None and self.origin is not None
        registered = self.fido2.verify_registration(
            credential, challenge=entry.challenge, rp_id=self.rp_id, origin=self.origin
        )
        response = credential.get("response") or {}
        transports = response.get("transports") if isinstance(response, dict) else None
        key = Key(
            id=self.fido2.b64url(registered.credential_id),
            name=entry.name,
            public_key=self.fido2.b64url(registered.public_key),
            sign_count=registered.sign_count,
            algorithm=registered.algorithm,
            aaguid=registered.aaguid,
            transports=[t for t in transports or [] if isinstance(t, str)][:8],
            created=now(),
        )
        with self.lock:
            data = self.data()
            if data.key(key.id) is not None:
                raise ValueError("This key is already registered.")
            if len(data.keys) >= MAX_KEYS:
                raise ValueError(f"At most {MAX_KEYS} keys can be registered.")
            data.keys.append(key)
            self.store.save(data)
        return key

    def authenticate(self, entry: Challenge, credential: dict[str, Any]) -> Key:
        """Verify a key login and update its counter; WebAuthnError/ValueError if refused."""
        assert self.fido2 is not None and self.origin is not None
        raw_id = credential.get("rawId")
        if not isinstance(raw_id, str):
            raise ValueError("The answer names no key.")
        with self.lock:
            data = self.data()
            key = data.key(raw_id)
            if key is None:
                raise ValueError("This key is not registered.")
            key.sign_count = self.fido2.verify_authentication(
                credential,
                challenge=entry.challenge,
                rp_id=self.rp_id,
                origin=self.origin,
                public_key=self.fido2.unb64url(key.public_key),
                sign_count=key.sign_count,
                user_verification=entry.kind == "login",
            )
            key.last_used = now()
            self.store.save(data)
            return key


def origin_from_env() -> str | None:
    """MIRRORHUB_IMPORTER_UI_ORIGIN, if set."""
    return os.environ.get(ORIGIN_ENV) or None


# Browser side of the security keys: login, second step and registration. Read by the
# pages as an inline script with the page's CSP nonce; the CSRF token comes from the
# data-csrf attribute of <main>.
SCRIPT = r"""
(function () {
  "use strict";
  function toBytes(value) {
    var base64 = value.replace(/-/g, "+").replace(/_/g, "/");
    while (base64.length % 4) { base64 += "="; }
    var binary = window.atob(base64), bytes = new Uint8Array(binary.length);
    for (var i = 0; i < binary.length; i += 1) { bytes[i] = binary.charCodeAt(i); }
    return bytes.buffer;
  }
  function toText(buffer) {
    var bytes = new Uint8Array(buffer), binary = "";
    for (var i = 0; i < bytes.length; i += 1) { binary += String.fromCharCode(bytes[i]); }
    return window.btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function csrf() {
    var element = document.querySelector("[data-csrf]");
    return element ? element.getAttribute("data-csrf") : "";
  }
  function post(url, body) {
    return window.fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf()},
      body: JSON.stringify(body)
    }).then(function (response) {
      return response.json().catch(function () {
        return {error: "Unexpected answer from the server (HTTP " + response.status + ")"};
      }).then(function (data) {
        if (!response.ok) { throw new Error(data.error || "HTTP " + response.status); }
        return data;
      });
    });
  }
  function creation(options) {
    options.challenge = toBytes(options.challenge);
    options.user.id = toBytes(options.user.id);
    (options.excludeCredentials || []).forEach(function (item) { item.id = toBytes(item.id); });
    return options;
  }
  function request(options) {
    options.challenge = toBytes(options.challenge);
    (options.allowCredentials || []).forEach(function (item) { item.id = toBytes(item.id); });
    return options;
  }
  function asJson(credential) {
    var response = credential.response, out = {
      id: credential.id, rawId: toText(credential.rawId), type: credential.type,
      response: {clientDataJSON: toText(response.clientDataJSON)},
      clientExtensionResults: credential.getClientExtensionResults
        ? credential.getClientExtensionResults() : {}
    };
    if (response.attestationObject) {
      out.response.attestationObject = toText(response.attestationObject);
      if (response.getTransports) { out.response.transports = response.getTransports(); }
    } else {
      out.response.authenticatorData = toText(response.authenticatorData);
      out.response.signature = toText(response.signature);
      out.response.userHandle = response.userHandle ? toText(response.userHandle) : null;
    }
    return out;
  }
  function say(message) {
    var element = document.querySelector("[data-webauthn-status]");
    if (element) { element.textContent = message || ""; element.hidden = !message; }
  }
  function explain(error) {
    if (error && error.name === "NotAllowedError") {
      return "Cancelled or timed out (no touch, wrong PIN, or the key is not registered).";
    }
    if (error && error.name === "SecurityError") {
      return "The browser refused: open the UI by its host name over HTTPS " +
        "with a trusted certificate.";
    }
    if (error && error.name === "InvalidStateError") { return "This key is already registered."; }
    return (error && error.message) || String(error);
  }
  function supported() {
    if (window.PublicKeyCredential && navigator.credentials) { return true; }
    say("This browser or connection does not support security keys " +
      "(HTTPS with a trusted certificate is required).");
    return false;
  }
  function sign(options, token, button) {
    say("");
    button.disabled = true;
    return navigator.credentials.get({publicKey: request(options)})
      .then(function (credential) {
        return post("/login/key", {credential: asJson(credential), token: token});
      })
      .then(function (data) { window.location.assign(data.redirect || "/"); })
      .catch(function (error) { say(explain(error)); button.disabled = false; });
  }
  document.querySelectorAll("[data-webauthn-login]").forEach(function (button) {
    button.addEventListener("click", function () {
      if (!supported()) { return; }
      button.disabled = true;
      post("/login/key/options", {})
        .then(function (data) { return sign(data.options, data.token, button); })
        .catch(function (error) { say(explain(error)); button.disabled = false; });
    });
  });
  document.querySelectorAll("[data-webauthn-second]").forEach(function (button) {
    var used = false;
    function start() {
      if (used || !supported()) { return; }
      used = true;  // the challenge is single-use; after a failure log in again
      var options = JSON.parse(button.getAttribute("data-options"));
      sign(options, button.getAttribute("data-token"), button)
        .then(function () { button.disabled = true; });
    }
    button.addEventListener("click", start);
  });
  document.querySelectorAll("form[data-webauthn-register]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!supported()) { return; }
      var button = form.querySelector("button[type=submit]");
      var password = form.querySelector("input[name=password]");
      say("");
      button.disabled = true;
      var name = form.querySelector("input[name=name]").value;
      post("/security/keys/options", {name: name, password: password.value})
        .then(function (data) {
          password.value = "";
          return navigator.credentials.create({publicKey: creation(data.options)})
            .then(function (credential) {
              return post("/security/keys", {credential: asJson(credential), token: data.token});
            });
        })
        .then(function (data) { window.location.assign(data.redirect || "/security"); })
        .catch(function (error) { say(explain(error)); button.disabled = false; });
    });
  });
})();
"""
