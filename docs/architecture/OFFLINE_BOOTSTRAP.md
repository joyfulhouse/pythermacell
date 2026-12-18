# Offline Bootstrap Design (Proposed)

**Category**: Architecture
**Last Updated**: 2026-12-18
**Status**: Proposed design. **Not implemented**, except the device-independent
login error classification (0.4.0b1, see [Gates](#gates)). Everything else is
gated on hardware evidence.
**Related**: [Native services and local control](../api/NATIVE_SERVICES.md),
[Authentication](AUTHENTICATION.md), issue
[#76](https://github.com/joyfulhouse/pythermacell/issues/76), companion
integration [joyfulhouse/thermacell_liv](https://github.com/joyfulhouse/thermacell_liv)

This document covers the device-independent part of #76: the threat model,
credential storage, opt-in flow, startup and fallback behavior, and the tests
needed before a library or Home Assistant (HA) change can claim offline restart
support. It doesn't say that any Thermacell firmware supports LAN control.
The tested 5.4.7 hubs advertised no local-control service (see
[Live Result](../api/NATIVE_SERVICES.md#live-result-2026-10-18-through-2026-10-19)).

## Current Behavior (Baseline)

- `ThermacellClient` always authenticates to the cloud on startup and discovers
  nodes through `GET /v1/user/nodes`. Nothing local is persisted.
- `ThermacellAPI.configure_local()` registers a `LocalTransport` built from an
  mDNS address and `esp.service.local_control` metadata fetched from the
  authenticated cloud config (`DeviceServices.local_endpoint()`).
- During a cloud outage *in an existing session*, `_get_node_ids()` reuses
  cached membership only when local transports are registered **and** devices
  are already cached, and only for a non-authentication exception or an HTTP
  5xx from `GET /v1/user/nodes`. `AuthenticationError` is never masked (#77).
  Reads may fall back to cloud. An attempted local write is never replayed
  through the cloud.
- Since 0.4.0b1, `AuthenticationHandler.authenticate()` raises
  `CredentialsRejectedError` for a login HTTP 401 or an HTTP 400 with the
  documented invalid-credentials code (101009), and
  `TransientAuthenticationError` for 429, 5xx and a malformed JSON body. Any
  other failure (other 4xx, a 200 without usable tokens) stays a plain
  `AuthenticationError`. Both subclasses derive from `AuthenticationError`,
  and `handle_auth_retry()` keeps the class. Timeouts and connection errors
  raise `ThermacellTimeoutError` and `ThermacellConnectionError`. HA still
  maps every `AuthenticationError` to `ConfigEntryAuthFailed` and every other
  startup failure to `ConfigEntryNotReady`; it doesn't use the new classes yet.
  (Before 0.4.0b1, all of these raised a plain `AuthenticationError`.)
- The runtime transport accepts every advertised scheme (0, 1, or 2 with patch
  0 or 1). It reads the Security 2 patch version on every connect from the
  hub's unauthenticated `esp_local_ctrl/version` endpoint. Cloud config doesn't
  carry it.
- HA stores the cloud username and password in its config entry data, in
  plaintext under `.storage/`. The `prefer_local` option enables zeroconf
  discovery. Local endpoints exist only in memory.

The gap: after a restart with no cloud access, no PoP, security scheme or
endpoint is available, so no hub can be reached.

## Goals and Non-Goals

Goals:

- Restart and read state from previously verified hubs with no cloud access.
- Allow local writes only on an authenticated, identity-verified session.
- Report unavailable cloud-only operations explicitly. Never fake success.
- Reconcile with the account when the cloud comes back.

Non-goals:

- Provisioning or re-provisioning hubs, or rotating PoP locally.
- Cloud-free first-time setup. The first bootstrap always needs the cloud.
- Groups, OTA, firmware offers or account membership changes while offline.
- Making offline mode the default.

## Threat Model

Assets:

| Asset | Why it matters |
|---|---|
| Local PoP and username | Grants LAN control of the hub. A cloud password change does **not** revoke it. Rotation may require vendor reprovisioning. |
| Cloud username and password | Already stored by HA. It can fetch the PoP from cloud config, so it has the same or wider reach while cloud is up. |
| Node identity and endpoint hints | Low secrecy. Integrity matters: a wrong mapping sends commands to the wrong device. |
| Catalog integrity | A tampered catalog could downgrade security or add foreign nodes. |

Adversaries and mitigations:

1. **LAN attacker spoofing mDNS or answering at a saved address.**
   Treat addresses and TXT records as hints only. Trust a hub only after a
   **Security 2, patch 1** session (SRP6a mutual proof, AES-GCM with a counter
   nonce) returns a `config.node_id` equal to the catalog entry. Other schemes
   aren't eligible for the offline catalog (see
   [Eligibility](#catalog-eligibility)):
   - Security 0, and Security 1 with an empty PoP: no authentication at all, so
     a spoofer can return any `node_id`.
   - Security 1 with a PoP: AES-CTR with no MAC (`local.py`, `_control`), so an
     on-path attacker can flip bits in requests and responses without being
     detected. Worse, a spoofer answering at a stale saved address chooses
     `device_pubkey`, receives `client_verify_data`, and can test PoP guesses
     **offline** until the decryption matches. A short PoP falls quickly.
     SRP (Security 2) doesn't give an impersonating server this oracle.
   - Security 2, patch 0: the nonce never advances within a session
     (`_advance_nonce` only increments for patch 1). Reusing an AES-GCM nonce
     across messages breaks both confidentiality and integrity.
2. **Security downgrade.** Each entry records the scheme and the Security 2
   patch version observed during the verified bootstrap read. Phase 2 must
   **pin** that patch version: a connect whose unauthenticated `/version`
   reply reports anything else is refused. Today the transport doesn't check
   this. A rediscovered endpoint, a hub response or refreshed cloud metadata
   that offers a weaker scheme is rejected. Lowering it needs explicit user
   action (removing and re-enabling the hub).
3. **Disclosure of stored files** (backups, diagnostics, support bundles, a
   copied `.storage` directory). HA `Store` and config entries are plaintext
   JSON and are included in HA backups. Whether a backup is encrypted depends on
   the HA version and the user's backup settings, so the design must not rely
   on it. Storing the PoP adds one long-lived secret that survives
   cloud password rotation. The disclosure text says so. Diagnostics and repair
   output must redact PoP and username. The PoP must never appear in logs,
   exceptions, `repr()` or entity attributes (`LocalEndpoint` already hides it
   from `repr`).
4. **Revoked or rotated credentials.** Owners who change their cloud password
   to evict an HA instance would not expect that instance to keep LAN control.
   See [Authentication errors](#authentication-errors). **Revocation only takes
   effect when HA reaches the cloud.** A host that stays offline (or is cut off
   on purpose) keeps LAN control with the stored PoP until the catalog expires
   (see [Catalog age](#catalog-age)) or the hub is reprovisioned. The opt-in
   disclosure must say this.
5. **Foreign or removed nodes.** Only nodes in the account's membership at
   bootstrap may enter the catalog. Removed nodes are purged when the cloud
   comes back. The catalog never adds a node from discovery alone.
6. **Uncertain writes.** A local timeout can still mean the hub applied the
   command. Keep the current rule: never replay through cloud or another
   address. Writes stay on the endpoint that was just read.
7. **Unconfirmed shutdown.** Offline mode must not weaken the strict shutdown
   confirmation from
   [thermacell_liv#30](https://github.com/joyfulhouse/thermacell_liv/issues/30).
   "Off" is confirmed only by explicit operational-Off evidence read back over
   the authenticated local session. A local write acknowledgement, a timeout or
   missing data stays unconfirmed. With no cloud fallback there is less
   evidence, never more.

Out of scope: a compromised HA host (it already holds the cloud password),
physical hub tampering, and vendor cloud compromise.

## Catalog

### Catalog Eligibility

A node may enter the catalog only when all of these hold in the **current**
session:

- The cloud session is authenticated, and the node is in `GET /v1/user/nodes`.
- Cloud config advertises `esp.service.local_control` with Security 2 and a
  non-empty PoP.
- A `LocalTransport.read()` succeeded and verified `config.node_id`, and the
  hub reported Security 2 **patch 1** during that read. The patch version is
  then pinned in the entry.
- The user opted in for that config entry (see [Opt-In Flow](#opt-in-flow)).

Security 0, Security 1 and Security 2 patch 0 are excluded for the reasons
under [Threat Model](#threat-model). If supported hardware turns out to only
offer them, offline bootstrap stays unsupported for that hardware rather than
relaxing this rule. Whether the existing *runtime* LAN transport should keep
accepting them is a separate decision, tracked under
[Open Questions](#open-questions-for-the-maintainer).

### Schema (versioned)

The library defines and validates the data structure. The **caller** (HA)
persists it, and the library performs no file I/O. Sketch, not a committed API:

```json
{
  "version": 1,
  "account": "<custom:user_id from the authenticated ID token>",
  "nodes": {
    "<node_id>": {
      "security": 2,
      "sec_patch_ver": 1,
      "pop": "<secret>",
      "username": "wifiprov",
      "endpoints": [{"host": "192.0.2.10", "port": 8080}],
      "verified_at": "2026-12-17T00:00:00+00:00",
      "firmware": "x.y.z"
    }
  }
}
```

Rules:

- An unknown `version`, or a malformed or out-of-range field, rejects the
  **whole** catalog. Startup then falls back to cloud-only behavior. The
  catalog is never partially repaired.
- `account` binds the catalog to one account. A cloud login as another account
  deletes it.
- `endpoints` holds hints, ordered as HA's read failover orders them today:
  non-link-local IPv4, non-link-local IPv6, link-local IPv4, then scoped
  link-local IPv6.
- `firmware` is informational. `verified_at` records the last successful
  reconciliation with the cloud and drives [catalog age](#catalog-age). Neither
  relaxes any check.

### Catalog Age

Because revocation needs the cloud, the catalog expires. The recommended
default: an entry is **suspended** (kept, not used) once 30 days have passed
since its last successful cloud reconciliation (`verified_at`). The next
successful reconciliation reactivates it. Users may shorten this limit but not
remove it. Suspended entries show up in diagnostics and a repair issue.

A suspended entry doesn't keep its PoP forever. An entry that stays suspended
for a second full age period (60 days by default since `verified_at`), for any
reason including credential rejection, is **deleted**. A later bootstrap needs
the cloud anyway, so this costs nothing that reconciliation couldn't restore.

The age check uses the host's wall clock. An offline host without a reliable
clock (no RTC, no NTP) can't measure age accurately, so the limit is
best-effort. It bounds exposure on correctly configured hosts but isn't a
security guarantee. A clock that moves backwards never extends an entry past
its age as last measured. Implementations should persist the highest time
observed and measure from it.

### Storage, Backups and Deletion (HA)

- Store the catalog in the config entry's own `Store`
  (`thermacell_liv.<entry_id>.local_catalog`), separate from `entry.data`, so it
  can be deleted on its own. HA has no secret store, and encrypting with a key
  kept beside the ciphertext only obscures the secret. Don't claim encryption.
- The opt-in text states that the PoP is stored in plaintext in HA storage and
  backups, and that changing the Thermacell password does not revoke it.
- Delete the catalog when the option is turned off, the config entry is
  removed, the account changes, or the user runs a "forget local credentials"
  action. Delete one entry when its node leaves the account or the user
  disables it.
- Diagnostics report each entry's presence, scheme and `verified_at`, never
  the PoP, username or full addresses.

## Opt-In Flow

1. The feature is off by default. It is a separate option from `prefer_local`.
   `prefer_local` keeps its meaning: use LAN while the cloud session is up.
2. The option appears only after at least one hub meets
   [eligibility](#catalog-eligibility) in the current session. Before that,
   HA shows why: no local service advertised, unsupported scheme, no matching
   mDNS endpoint, or failed authenticated read.
3. Enabling it shows the storage disclosure and a per-hub selection. Each
   selected hub is written to the catalog only after a fresh authenticated read.
4. A repair issue or notification confirms which hubs can start offline. It
   never claims hubs that aren't in the catalog.

## Startup and Fallback

```
start
 ├─ cloud login OK ──────────────────► normal start; reconcile catalog (below)
 ├─ credentials rejected (see below) ─► reauth flow; catalog suspended (not used)
 └─ transient: timeout, connection, 429, 5xx, malformed response
     ├─ no valid, unexpired catalog or opt-in off ─► ConfigEntryNotReady (today)
     └─ valid, unexpired catalog ────► local-first start
```

**Prerequisite: classify credential rejection narrowly.** Before 0.4.0b1,
`AuthenticationError` covered both rejected credentials and transient login
failures (429, 5xx, malformed JSON). Used as-is, a cloud outage would land in
the "rejected" branch and suspend the catalog at exactly the moment it's
needed. 0.4.0b1 adds the distinct signals (see
[Authentication](AUTHENTICATION.md#login-failure-classification)):
`CredentialsRejectedError(AuthenticationError)` for login HTTP 401 and the
documented invalid-credentials response (HTTP 400, code 101009), and
`TransientAuthenticationError(AuthenticationError)` for 429, 5xx and a
malformed JSON body. The classification survives the authentication paths:
`handle_auth_retry()` keeps the class, backoff never retries a rejection (so a
later transient attempt can't replace it), and a rejection never counts
toward the circuit breaker (so it can't turn into the breaker's
`RuntimeError`, which cached membership could mask). It does **not** yet
survive `ThermacellDevice.refresh()`, `refresh_all()` or auto-refresh, which
collapse any exception (rejection included) to `False`; Phase 2 must not rely
on those paths for the rejection signal. Concurrent `authenticate()` callers
can each send a rejected password, because the lock doesn't re-check
`needs_reauthentication()`. These two gaps are open Phase 2 items. The new classes are subclasses of
`AuthenticationError`, so existing callers are unaffected. HA should then
raise `ConfigEntryAuthFailed` only for rejection (Phase 3). Anything unknown
(a plain `AuthenticationError`) is treated as transient for the catalog
decision but never as success.

Local-first start:

- Build devices only from catalog entries. For each one, try the endpoint
  hints, then mDNS rediscovery matched on TXT `node_id`. Accept an endpoint only
  after an authenticated read verifies `config.node_id`. A newly found address
  replaces the hint only after that verification.
- Hubs that can't be reached are created but unavailable. They are never
  dropped silently and never filled with fabricated state.
- Cloud-only operations (groups, OTA and firmware offers, account membership,
  cloud connectivity status) raise a dedicated error (proposed:
  `CloudUnavailableError`, a subclass of `ThermacellConnectionError`) that HA
  surfaces as unavailable. They never return empty results that look like
  success.
- Keep the existing read failover, bounded per address. Local writes need an
  authenticated, identity-verified session in the same operation
  (`LocalTransport.write` already re-authenticates per operation). They are
  never retried at another address or through the cloud.
- Retry cloud login in the background with the existing backoff. Startup must
  not block on it.

### Authentication Errors

"Rejected" below means the narrow credential-rejection signal from
[Startup and Fallback](#startup-and-fallback), not every `AuthenticationError`.

- Startup with rejected credentials: don't enter local-first mode. Start the
  HA reauth flow and leave entities unavailable. Keep the catalog suspended:
  stored, but not used, and deleted under the [catalog age](#catalog-age)
  rule if reauth doesn't succeed in time. A password change by the owner is an eviction signal,
  so the catalog must not keep LAN control alive.
- A rejected reauth mid-session unregisters the catalog-sourced transports for
  that session and starts reauth. This tightens today's behavior: nothing
  unregisters local transports after a rejected reauth, so local **reads and
  writes** can keep using them (`update_node_params` writes locally whenever a
  transport is registered and the last transport was local). Implementing it
  needs a library change and simulator tests.
- Reauth with the **same** account resumes the catalog after reconciliation.
  Reauth with a **different** account deletes it.
- Network failures during reauth don't count as rejection. They follow the
  network branch above.

### Reconciliation on Cloud Recovery

After any successful cloud login:

1. If the account doesn't match the catalog's `account`, delete the catalog.
2. Purge entries whose node is no longer in the account.
3. Refresh the scheme, PoP and username from cloud config. A changed PoP or
   username replaces the stored value only after an authenticated read with
   the new credentials succeeds. If that read fails, mark the entry
   unavailable and keep using the cloud.
4. A lower advertised scheme suspends the entry and opens a repair issue. It is
   never applied automatically.
5. Endpoint hints update only from verified reads.

## Gates

| Phase | Content | Gate |
|---|---|---|
| 0 | This document | None (docs only) |
| 1 | Hardware evidence | A redacted result from a supported physical hub showing: an authenticated node identity, local reads with cloud access denied after bootstrap (`python -m pythermacell.diagnostics --output DIR --deny-cloud`), and a reversible LED write, readback and confirmed restoration (`--output DIR --node-id NODE --write-led`). The report should also record the scheme and Security 2 patch version, since only Security 2 patch 1 is eligible. See [the LAN diagnostic spike](../api/NATIVE_SERVICES.md#lan-diagnostic-spike). |
| 2 | Library: credential-rejection classification (**landed early in 0.4.0b1**, see below), Security 2 patch pinning, catalog types, validation and age, export of verified entries, local-first init, `CloudUnavailableError`, suspension on rejection | Phase 1 evidence |
| 3 | HA: opt-in option, `Store`, disclosure, diagnostics redaction, reauth and reconciliation | Phase 2 released |

No phase after 0 starts without the preceding gate. One Phase 2 item, the
credential-rejection classification, was released early (0.4.0b1) because it
only classifies cloud login responses: hub evidence can't change it, it's
additive, and it changes no startup or local-control behavior. Nothing else in
Phase 2 has started, and the Phase 1 gate still applies to it. Simulator results never
substitute for Phase 1 evidence. They are reported separately.

## Test Plan (Phases 2-3)

Simulator (HTTP/protocol peers, as in `tests/test_local.py`):

- Restart with cloud denied and a valid catalog: reads succeed, cloud-only
  operations raise `CloudUnavailableError`.
- Stale address: the hint fails, mDNS rediscovery succeeds, `node_id` is
  verified and the hint is updated.
- Spoofed advertisement: wrong `config.node_id`, a failed proof, or a weaker
  scheme offered. All rejected, and the catalog is unchanged.
- Security 0, Security 1 (with or without a PoP) and Security 2 patch 0:
  never written to the catalog.
- Pinned patch: a hub whose `/version` reply changes from patch 1 to 0 after
  bootstrap is refused.
- Login 503, 429 and malformed JSON at startup with a valid catalog:
  local-first start, catalog **not** suspended. Login 401: reauth, catalog
  suspended.
- Login 503 during a mid-session refresh (the `handle_auth_retry()` path):
  surfaces as transient, transports and catalog stay active.
- Catalog age: an entry older than the limit is suspended and reactivates
  after a successful reconciliation. An entry suspended past twice the limit
  (including after credential rejection) is deleted. A clock moving backwards
  doesn't extend an entry.
- Offline shutdown: Off is confirmed only by operational-Off readback, never
  by a write acknowledgement or timeout.
- Catalog with an unknown version, malformed data or another account: rejected
  as a whole, and cloud-only start proceeds.
- Credential rejection at startup and mid-session: no local-first start,
  transports unregistered (no local reads **or** writes), catalog kept but
  unused.
- Recovery: removed node purged, rotated PoP replaced only after a verified
  read, downgrade suspended.
- Uncertain local write offline: no cloud or cross-address replay.

Hardware (Phase 1 and a repeat after Phase 3): isolated cloud-denied restart on
a supported hub, with a redacted artifact stored apart from simulator results.

## Open Questions for the Maintainer

- Should the existing *runtime* LAN transport keep accepting Security 1 and
  Security 2 patch 0, given the weaknesses under
  [Threat Model](#threat-model)? This design only restricts the offline
  catalog. Tightening runtime acceptance would be a separate, user-visible
  change.
- Should a mid-session credential rejection also suspend transports that were
  registered from live cloud metadata (not the catalog)? This design proposes
  yes, for consistency.
- Is 30 days the right default [catalog age](#catalog-age)?
