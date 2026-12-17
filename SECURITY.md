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
- Once OIDC works, consider setting `LOCAL_LOGIN_ENABLED=false`.

Known limitations (planned improvements): there is no CSRF token on forms yet (the session cookie is `SameSite=Lax`), and logins aren't rate-limited.
