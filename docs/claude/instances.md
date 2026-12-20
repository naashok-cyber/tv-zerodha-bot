# Instances and people (Aegis item 12)

One VM, several **instances**. An instance is one bot container with its own
`.env`, its own `data/` volume (database, Kite token, override file) and its
own people. Instance A is the original account; B is a second person's.
Nothing is shared but the image, so B's rows, hedges and logins can never mix
with A's.

| Piece | Where |
|---|---|
| Which instance am I, which others exist | `app/instance.py` (`INSTANCE_ID`, `INSTANCE_LABEL`, `AEGIS_INSTANCES`) |
| People who may sign in | `app/users.py` + `app_users` table (per instance) |
| Sign-in page, throttle | `app/webauthn_routes.py` |
| Picker / broker checklist | `GET /instances`, `GET /setup` (`templates/aegis_page.html`) |
| Who is signed in | `GET /api/me`; the app header pill links to `/instances` |

## Paper-only lock — `INSTANCE_LIVE_ALLOWED`

Env-only, like `STRADDLE_DEFENSE_AUTO_EXECUTE`: **never a UI toggle**. When
false:

- `state.is_paper_mode()` returns True whatever the override file or DRY_RUN says;
- `POST /control/paper-mode/toggle` 409s with `paper_only_instance`;
- `gateway.submit` (the only `place_order` caller) writes `PAPER_LOCK_BLOCK` to the
  ledger and raises `instance.PaperOnlyInstance`;
- `orders.place_gtt_oco` (the only `place_gtt` caller) raises the same.

A new broker write path must go through one of those or call
`instance.assert_live_allowed()` itself.

## Sign-in

- `python -m app.users add NAME --display "Name"` (password via getpass, ≥10
  chars, scrypt-hashed). Also `passwd`, `disable`, `enable`, `list`; `passwd` and
  `disable` delete that person's sessions.
- The env owner login (`DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD`) still works.
- Dev mode (no login) only when there is no env password **and** no person —
  adding a person closes an instance that had no env password.
- 5 failed sign-ins per client IP per 10 minutes → refused for the window
  (in-memory; a restart clears it).
- `next=` only accepts same-site paths.
- Sessions carry `web_sessions.username` (NULL = owner/dev/basic auth).

## Bringing up instance B on the VM

All of these need the owner's go-ahead: they change the server.

1. B's own Kite Connect app on the second Zerodha account (an app only works
   for the account that owns it), redirect
   `https://b.naashshla.duckdns.org/kite/callback`.
2. `cp instance-b.env.example .env.b`, then fill in the blanks on the VM, including a fresh
   `SECRET_KEY` (`python -c "import secrets;print(secrets.token_hex(32))"`).
   Never commit it (`.env.b` and `data-b/` are git-ignored).
3. `mkdir -p data-b && sudo chown 924011989:924011989 data-b`
4. `sudo docker compose build bot` (B runs A's image), then
   `sudo docker compose --profile instance-b up -d bot-b`
5. `sudo docker compose exec bot-b python -m app.users add NAME`
6. Uncomment the `b.naashshla.duckdns.org` block in `Caddyfile`, then
   `sudo docker compose restart caddy` (Caddy fetches the certificate itself).
7. Add `AEGIS_INSTANCES=A|Main|https://naashshla.duckdns.org;B|Second|https://b.naashshla.duckdns.org`
   to A's `.env` and rebuild A so its picker lists B.
8. Sign in at `https://b.naashshla.duckdns.org/login`, open `/setup`, press
   "Log in to Zerodha now".

B then runs paper-only with every automation off. Its scheduler still runs
its read-only jobs (session check, IV samples) on its own Kite API key, so they
draw on B's own rate limit, not A's.

Not yet: shared market data between instances (each samples its own), and
Upstox (item 13).
