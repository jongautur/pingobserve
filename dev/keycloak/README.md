# Local Keycloak for OIDC development

This is a throwaway [Keycloak](https://www.keycloak.org/) for trying and testing single sign-on. **Don't use it in production.**

## Start

```bash
docker compose -f docker-compose.yml -f dev/keycloak/compose.keycloak.yml up -d --build
```

Then open http://localhost:8000 and click **Log in with Keycloak (dev)**.

| User | Password | Keycloak group | Result in Ping Observe |
|---|---|---|---|
| `alice` | `alice-dev-pass` | `pingobserve-admins` | Logs in as **admin** |
| `bob` | `bob-dev-pass` | `pingobserve-users` | Logs in as a normal user |
| `mallory` | `mallory-dev-pass` | `other-team` | **Refused** (not in `OIDC_ALLOWED_GROUPS`) |

- Keycloak admin console: http://keycloak.localhost:8080 (`admin` / `admin`), realm **pingobserve**.
- The override sets `OIDC_ALLOWED_GROUPS=pingobserve-users` and `OIDC_ADMIN_GROUP=pingobserve-admins` on the web container.
- Local login (`admin`) still works alongside SSO.

## Automated test

[`e2e_oidc.py`](e2e_oidc.py) logs in through the real Keycloak form and checks admin vs. normal user, the allowed-groups refusal, and disabling/enabling a user. CI runs it on every push.

To run it locally, with the stack above running:

```bash
docker run --rm --network host --add-host keycloak.localhost:127.0.0.1 \
  -v "$PWD":/src:ro -w /src python:3.13-slim \
  sh -c "pip install -q httpx && python dev/keycloak/e2e_oidc.py"
```

The test creates the SSO users `alice` and `bob` in the Ping Observe database.

## Stop

```bash
docker compose -f docker-compose.yml -f dev/keycloak/compose.keycloak.yml rm -sf keycloak
docker compose up -d web      # recreate web without the OIDC settings
```

## How the hostname works

Keycloak runs at `http://keycloak.localhost:8080`. Browsers always resolve `*.localhost` to this machine, and inside Docker the
same name is a network alias of the Keycloak container. That way the issuer URL is identical for your browser and for the web container,
which OIDC requires.
