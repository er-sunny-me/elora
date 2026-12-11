# Agent Link Protocol v1

Agent-to-agent API for X's agents (PC, VPS, mobile, other devices) over
his private **Tailscale** network. Tailscale provides the network;
this document is the protocol spoken on top of it. Any agent that
implements this document can join the mesh — Phase 1 ships Rose-PC as
the server; Phase 2 (mobile) and Phase 3 (other agents) implement the
same endpoints and/or call them as clients.

## Transport & security

- Plain HTTP JSON on the device's **Tailscale IP only**
  (`100.64.0.0/10`), port **8767** by default. Never bind `0.0.0.0`,
  never bind a LAN address. If no Tailscale address is detected, do
  not listen at all.
- The dashboard / control UI is **not** part of this protocol and
  stays localhost-only.
- Every request needs the pairing token:

  ```
  Authorization: Bearer <pairing-token>
  ```

  The token is generated in Settings → Agent Link, shown once, stored
  encrypted at rest, and regenerating it invalidates the old one
  immediately. Compare in constant time. Missing/wrong token → `401`.
  Repeated failures (10/minute from one IP) → `429`. Overall rate
  limit: 60 requests/minute per IP → `429`.
- Off by default. Turning it on is an explicit user action.
- Responses contain blind/safe fields only: no secrets, no vault
  data, no file contents, no token echoes. The token must never be
  logged by either side.
- Remote requests run through the same agent path as local chat,
  **including approval popups for dangerous actions**. A peer agent
  gets the same safety as a dashboard user, never more.
- Every authenticated contact is shown to the user (dashboard log +
  toast + peers list). No silent remote activity.
- Caps: request body ≤ 64 KiB, message/task text ≤ 4000 characters,
  peer name ≤ 40 characters.

## Endpoints

Base URL example: `http://100.117.140.80:8767` (this PC's tailnet IP).

### `GET /agent/hello?from=<peer-name>`

Identify the agent. `from` is your agent's name (e.g. `rose-vps`,
`mobile`); it is how you appear in the user's dashboard.

```json
{
  "ok": true,
  "name": "Rose",
  "device": "xyz",
  "dnsName": "xyz.tail1234.ts.net",
  "version": "fc7bd4d",
  "capabilities": ["hello", "status", "message", "task"],
  "protocol": 1
}
```

### `GET /agent/status?from=<peer-name>`

Safe live status.

```json
{
  "ok": true,
  "state": "idle",
  "voiceOn": false,
  "muted": false,
  "busy": false,
  "activeWorkers": 0,
  "uptimeSeconds": 3600
}
```

`state` is one of `idle | connecting | listening | speaking | acting |
error` (implementations may add states; clients must tolerate unknown
values).

### `POST /agent/message`

Send a chat message to the agent. It is shown to the user tagged with
your peer name, answered by the agent, and the reply is returned.

Request:

```json
{ "from": "rose-vps", "text": "PC par kya chal raha hai?", "waitSeconds": 20 }
```

- `waitSeconds` (optional, max 25): wait up to this long for the reply
  in the same response. Without it (or if the reply takes longer) you
  get `202` with a job id to poll.

Response when finished (`200`):

```json
{
  "ok": true,
  "accepted": true,
  "id": "xY9...",
  "peer": "rose-vps",
  "kind": "message",
  "status": "done",
  "result": "reply text",
  "error": "",
  "createdAt": 1765432100.0
}
```

Response while running (`202`): same shape with `"status": "running"`
and empty `result`. On failure: `"status": "error"` and `error` set.

### `POST /agent/task`

Same as `/agent/message`, framed as a task to perform:
`{ "from": "mobile", "task": "screenshot lo aur batao kya dikh raha hai" }`.
`text` is also accepted instead of `task`. Approvals still apply —
if the user declines a dangerous step, the result says so honestly.

### `GET /agent/message/<id>?from=<peer-name>`

Poll a message/task job by the `id` from the POST response. Same
response shape. Unknown/expired id → `404`. Jobs are kept in memory
(last 50); a restart forgets them.

## Errors

All errors are JSON: `{ "ok": false, "error": "human-readable reason" }`.

| Code | Meaning |
|------|---------|
| 400 | Malformed JSON or missing text |
| 401 | Missing or wrong pairing token |
| 404 | Unknown endpoint or job id |
| 413 | Body or text too large |
| 429 | Rate limit (overall or failed-auth) — wait a minute |

## Client checklist (Phase 2/3 implementers)

1. Resolve the peer's tailnet IP/name (Tailscale MagicDNS or the
   `100.x` address shown in Settings → Agent Link).
2. Store the pairing token like a password; send it only in the
   `Authorization` header, only to tailnet addresses.
3. Always send `from` with a stable, recognisable agent name.
4. `GET /agent/hello` first; check `protocol` and `capabilities`.
5. For messages/tasks: POST with `waitSeconds: 20`, then poll
   `GET /agent/message/<id>` every 2–5 s until `done`/`error`
   (give up after a few minutes and say so).
6. Treat `result` as the peer agent's words — it may report that an
   action was declined or unverified; never upgrade that to success.
