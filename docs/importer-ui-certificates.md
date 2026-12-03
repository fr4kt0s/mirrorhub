# TLS certificates of the importer UI: renew, replace the CA, change the host name

For the Docker variant of the importer UI (`contrib/importer-ui/`, Caddy in front of
the UI, [importer-ui.md](importer-ui.md), "Docker instead of steps 1, 4 and 5").
Every step runs on the receiver host as root (or with `sudo`), in the directory of
the MirrorHub files (`contrib/importer-ui/` next to it).

## What depends on what

| Item | Where | Depends on |
| --- | --- | --- |
| server certificate + intermediate CA certificates | `$IMPORTER_UI_TLS_DIR/importer-ui.crt` (default `/etc/mirrorhub/tls`) | your CA; contains the host name (subjectAltName) |
| private key | `$IMPORTER_UI_TLS_DIR/importer-ui.key`, root, `0600` | – |
| root CA certificate | trust store of every admin computer and browser | your CA |
| host name | `IMPORTER_UI_HOSTNAME` in `contrib/importer-ui/.env` | DNS, certificate |
| security keys (FIDO2) | `<state_dir>/ui-auth/auth.json` | **the host name only** |

- A new server certificate or a **new CA** changes nothing for the security keys:
  they are bound to the host name, not to the certificate.
- A **new host name** invalidates every registered key (section 4).
- Caddy reads the certificate files when it starts: after replacing them, restart
  the `proxy` container. The UI container keeps running.

Shorthand used below:

```sh
cd <directory with contrib/importer-ui>
DC="docker compose -f contrib/importer-ui/compose.yml"
TLS=/etc/mirrorhub/tls                       # = IMPORTER_UI_TLS_DIR
HOST=importer.example.org                    # = IMPORTER_UI_HOSTNAME
PORT=8443                                    # = IMPORTER_UI_HTTPS_PORT
```

## 1. Look at the current state

```sh
openssl x509 -in $TLS/importer-ui.crt -noout -subject -issuer -enddate -ext subjectAltName
openssl x509 -in $TLS/importer-ui.crt -noout -checkend $((30*86400)) \
  && echo "valid for at least 30 more days" || echo "expires within 30 days"

# what clients get, checked against your root certificate
openssl s_client -connect $HOST:$PORT -servername $HOST -CAfile /path/to/root-ca.crt </dev/null 2>/dev/null \
  | grep -E 'subject=|issuer=|Verify return code'
```

`Verify return code: 0 (ok)` means a client that trusts `root-ca.crt` accepts the
page.

## 2. Renew the server certificate (same CA)

Before it expires; with a new key (recommended) or the old one.

**2.1 Key and request** (in a working directory, not yet in `$TLS`):

```sh
W=$(mktemp -d) && cd $W
openssl req -new -newkey rsa:3072 -nodes \
  -keyout importer-ui.key -out importer-ui.csr \
  -subj "/CN=$HOST" -addext "subjectAltName=DNS:$HOST"
openssl req -in importer-ui.csr -noout -text | grep -A1 "Subject Alternative Name"
```

Keep the old key instead: `openssl req -new -key $TLS/importer-ui.key -out
importer-ui.csr -subj "/CN=$HOST" -addext "subjectAltName=DNS:$HOST"` (then copy
`$TLS/importer-ui.key` to `$W` for step 2.3).

**2.2 Sign** `importer-ui.csr` with your CA as a TLS server certificate (extended key
usage `serverAuth`). You get the server certificate (`server.crt`) and the
intermediate CA certificate(s) (`intermediate.crt`); copy them to `$W`.

**2.3 Assemble and check**: server certificate first, then the intermediates, never
the root:

```sh
cat server.crt intermediate.crt > importer-ui.crt

openssl verify -CAfile /path/to/root-ca.crt -untrusted intermediate.crt server.crt    # server.crt: OK
openssl x509 -in importer-ui.crt -noout -pubkey | sha256sum                           # these two
openssl pkey -in importer-ui.key -pubout | sha256sum                                  # must agree
openssl x509 -in importer-ui.crt -noout -ext subjectAltName                           # DNS:$HOST
openssl x509 -in importer-ui.crt -noout -ext extendedKeyUsage                         # TLS Web Server Authentication
```

**2.4 Swap with a backup and restart Caddy**:

```sh
B=$TLS/backup-$(date +%Y%m%d-%H%M) && mkdir -p $B
cp -a $TLS/importer-ui.crt $TLS/importer-ui.key $B/
install -m 644 -o root -g root importer-ui.crt $TLS/importer-ui.crt
install -m 600 -o root -g root importer-ui.key $TLS/importer-ui.key
$DC restart proxy
$DC ps proxy                     # healthy
$DC logs --tail=30 proxy         # no "loading certificates" error
```

**2.5 Test** as in section 1 (new `notAfter`, `Verify return code: 0`), then log in
in the browser. Remove the working directory: `rm -rf $W`.

**Back** (if anything fails): `cp -a $B/importer-ui.crt $B/importer-ui.key $TLS/ &&
$DC restart proxy`.

## 3. Replace the CA (new root or new intermediate)

The order matters: clients must trust the new root **before** the UI presents a
certificate from it, otherwise every browser shows a warning and security key logins
stop.

**3.1 Distribute the new root certificate** to every computer that opens the UI (and
keep the old one for now):

```sh
# Debian/Ubuntu (system store; Chrome/Chromium use it, curl too)
sudo cp new-root-ca.crt /usr/local/share/ca-certificates/mirrorhub-new-root.crt
sudo update-ca-certificates

# RHEL/Fedora
sudo cp new-root-ca.crt /etc/pki/ca-trust/source/anchors/ && sudo update-ca-trust

# Windows (administrator PowerShell; or by group policy)
certutil -addstore -f Root new-root-ca.crt

# macOS
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain new-root-ca.crt
```

Firefox has its own store: either import the root there (*Settings → Privacy &
Security → Certificates → View Certificates → Authorities → Import*, "trust this CA
to identify websites") or set the enterprise policy `ImportEnterpriseRoots` so it
uses the system store. Restart the browsers.

Check on one client: `curl -sS https://$HOST:$PORT/health` (without `--cacert`)
must answer `ok` **after** step 3.3; before it, the certificate still comes from the
old CA.

**3.2 Issue the server certificate from the new CA**: steps 2.1–2.3, with the new
intermediate certificate(s) and `-CAfile new-root-ca.crt` in the `openssl verify`.

**3.3 Swap and test**: steps 2.4 and 2.5 (`s_client … -CAfile new-root-ca.crt`).

**3.4 Security keys**: nothing to do (same host name). Log in once with a key to be
sure.

**3.5 Later**, when every client trusts the new root: remove the old root from the
clients (`/usr/local/share/ca-certificates/…` + `update-ca-certificates --fresh`,
`certutil -delstore Root <serial>`, Keychain Access) and revoke the old server
certificate at the old CA if your CA requires it.

**ACME instead of certificate files** (Caddyfile alternative): replace
`$TLS/root-ca.crt` (the file `ca_root` names) with the new root and, if the ACME
URL changed, the `ca` line in `contrib/importer-ui/Caddyfile`; then
`$DC restart proxy`. With the tmpfs for `/data` (default in `compose.yml`) Caddy
requests a new certificate at every start; with a volume, delete
`/data/caddy/certificates` in it to force a new one now.

## 4. Change the host name

Security keys are bound to the host name: after the change they no longer work.

1. Make sure the password logs in alone (mode *password or security key*):
   `$DC run --rm importer-ui ui-auth status` → `mode: password-or-key`; else
   `$DC run --rm importer-ui ui-auth mode password-or-key`.
2. New DNS name, new certificate for it (section 2, `HOST=<new name>`).
3. `contrib/importer-ui/.env`: `IMPORTER_UI_HOSTNAME=<new name>` (this also sets
   `MIRRORHUB_IMPORTER_UI_ORIGIN` and the allowed host name).
4. `$DC up -d` (recreates both containers with the new settings).
5. Log in with the password at `https://<new name>:$PORT/`; *Security* → remove the
   old keys, register them again (each key can be registered again; the browser asks
   for its PIN).
6. Optionally `ui-auth mode password-and-key` again.

## 5. Change the port

`IMPORTER_UI_HTTPS_PORT` in `.env`, `$DC up -d`, firewall rule for the new port. The
certificate stays (it does not contain the port). Security keys keep working (same
host name); bookmarks change.

## 6. Problems

| Symptom | Cause | Fix |
| --- | --- | --- |
| `proxy` restarts, log: `loading certificates` / `no such file` | file missing or wrong name in `$TLS` | names exactly `importer-ui.crt`, `importer-ui.key`; `IMPORTER_UI_TLS_DIR` |
| log: `permission denied` on the key | key not owned by root or not readable by it | `chown root:root`, `chmod 600` |
| log: `private key does not match` | certificate from another request | section 2.3 check; key and certificate from the same 2.1 |
| browser: "issuer unknown" / `Verify return code: 20` or `21` | intermediate missing in `importer-ui.crt` | `cat server.crt intermediate.crt > importer-ui.crt` |
| browser warning on every client after a CA change | new root not distributed yet | section 3.1, or swap back (2.4 *Back*) |
| browser: "name does not match" | `subjectAltName` lacks the host name | new request with `-addext "subjectAltName=DNS:$HOST"` |
| security key: "The browser refused" | certificate warning, or address ≠ `MIRRORHUB_IMPORTER_UI_ORIGIN` | open exactly `https://$HOST:$PORT/` without warning |
| security key: "not registered" after a host name change | keys are bound to the host name | section 4, step 5 |

## 7. Monitoring the expiry date

```sh
openssl x509 -in /etc/mirrorhub/tls/importer-ui.crt -noout -checkend $((30*86400)) \
  || echo "importer UI certificate expires within 30 days"
```

as a daily cron job or in your monitoring (Checkmk: a local check with this command).
