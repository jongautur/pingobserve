# Security policy

## Reporting a vulnerability

Please **don't** report security problems in public issues.

Use GitHub's private reporting instead: go to [**Security → Report a vulnerability**](https://github.com/jongautur/pingobserve/security/advisories/new) in this repository.

Include what's affected, how to reproduce it, and what impact you expect.
You'll get a reply within a week. A fix and disclosure will be coordinated with you.

## Supported versions

Ping Observe is pre-1.0. Only the latest release on `main` gets security fixes.

## Hardening checklist for deployments

- Set a long random `SECRET_KEY` and a strong `POSTGRES_PASSWORD`. With an `https://` `BASE_URL` the web role
  refuses to start without `SECRET_KEY`.
- Leave `DEFAULT_ADMIN_PASSWORD` empty (the first admin gets a random password, printed once in the web log) or
  set a strong one. Either way it must be changed at first login.
- Serve over HTTPS behind a reverse proxy with an `https://` `BASE_URL`; the session cookie is then `Secure`.
- Don't expose the database port. The default compose file doesn't publish it.
- With OIDC, set `OIDC_ALLOWED_GROUPS` so that only the intended people can log in, and once it works consider
  `LOCAL_LOGIN_ENABLED=false`.
- Set `REQUIRE_TWO_FACTOR=true` if local accounts can log in from the internet.
- To remove someone's access, **disable** them on the Users page. That takes effect immediately, even for open
  sessions and API tokens.
- On shared or public installs, set `BLOCK_PRIVATE_TARGETS=true` (see below).
- With `MCP_ENABLED`, start assistants on **read** access. Set `MCP_OAUTH=false` if only API tokens should work.
- For remote probes in pull mode, bind `PROBE_LISTEN` to the interface the server reaches rather than all of them.

## What is in place

- **Passwords** are hashed with scrypt; API, probe, push and share tokens are long random values stored as SHA-256.
- **Login rate limiting**: after 5 failed passwords or codes for a username (or 20 from one address) within an
  hour, logins are refused for 1 minute, then 2, 4, 8 … up to an hour. The lockout is checked before the
  password, and the first lockout is in the audit log.
- **Two-factor login** for local users: an authenticator app (TOTP, each code usable once) and/or passkeys
  (WebAuthn, with user verification, which can also log in without a password), plus ten one-time recovery
  codes. Admins can turn it off for a user who lost everything; `REQUIRE_TWO_FACTOR` makes it mandatory.
- **Sessions** last 12 hours at most, optionally less with `SESSION_IDLE_MINUTES`. "Log out everywhere" on the
  Security page, a password change and a password reset by an admin end the user's other sessions.
- **Cross-site requests**: state-changing requests must come from this site, checked with `Sec-Fetch-Site`
  (or `Origin`) on top of `SameSite=Lax` session cookies. The JSON API uses bearer tokens instead of cookies.
- **OAuth for the MCP server** (with `MCP_ENABLED`): authorization code with PKCE (S256 only), single-use codes
  valid 5 minutes, a consent page that can't be framed, access tokens valid an hour that work only on `/mcp`,
  and rotating refresh tokens. Each approval is an API token of that user, revocable under Settings → API
  tokens. Client registration needs no login, so unapproved registrations expire after a day and are capped.
- **Request size** is capped (`MAX_BODY_MB`, default 10).
- **Internal addresses**: link-local addresses (`169.254.0.0/16`, `fe80::/10`, so cloud metadata) are never
  connected to by HTTP, TCP, TLS or DNS checks or webhooks. With `BLOCK_PRIVATE_TARGETS=true`, private and
  loopback addresses are refused too. Addresses typed in are refused when saved; names are checked each time
  they are resolved. Ping and MTR are not limited: they only send packets and read nothing back.

Without `BLOCK_PRIVATE_TARGETS`, any logged-in user can make the server open TCP connections and send HTTP
requests to internal addresses it can reach. That's the point of a monitoring tool, but it means you should
only give accounts to people you trust with that access.

Known limitations: there is no self-service password reset (an admin resets it, and recovery codes cover a lost
second factor). A name can in theory resolve to a refused address between the check and the connection (DNS
rebinding); the check is repeated on every round.
