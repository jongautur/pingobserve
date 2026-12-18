# Security policy

## Reporting a vulnerability

Please **don't** report security problems in public issues.

Use GitHub's private reporting instead: go to [**Security → Report a vulnerability**](https://github.com/jongautur/pingobserve/security/advisories/new) in this repository.

Include what's affected, how to reproduce it, and what impact you expect.
You'll get a reply within a week. A fix and disclosure will be coordinated with you.

## Supported versions

Ping Observe is pre-1.0. Only the latest release on `main` gets security fixes.

## Hardening checklist for deployments

- Set a long random `SECRET_KEY` and a strong `POSTGRES_PASSWORD`.
- Change the default `admin` / `admin` password; the app forces this on first login.
- Serve over HTTPS behind a reverse proxy and set `SECURE_COOKIES=true`.
- Don't expose the database port. The default compose file doesn't publish it.
- With OIDC, set `OIDC_ALLOWED_GROUPS` so that only the intended people can log in.
- Once OIDC works, consider setting `LOCAL_LOGIN_ENABLED=false`.
- To remove someone's access, **disable** them on the Users page. That takes effect immediately, even for open sessions.

Note that any logged-in user can make the server open TCP connections and send HTTP requests to any address it can reach,
including internal networks. That's the point of a monitoring tool, but it means you should only give accounts to people you trust with that access.

Known limitations (planned improvements): there is no CSRF token on forms yet (the session cookie is `SameSite=Lax`), and logins aren't rate-limited.
