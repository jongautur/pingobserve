# Contributing to Ping Observe

Thanks for your interest! Bug reports, translations and pull requests are all welcome.

## Reporting bugs and ideas

Open an issue at https://github.com/jongautur/pingobserve/issues. For bugs, include:
- what you did, what you expected, and what happened instead
- relevant lines from `docker compose logs web worker`
- your version (shown in the page footer)

**Security problems:** don't open a public issue. See [SECURITY.md](SECURITY.md).

## Development setup

```bash
git clone git@github.com:jongautur/pingobserve.git
cd pingobserve
cp .env.example .env
docker compose up -d --build        # UI on http://localhost:8000, test inbox on http://localhost:8025
```

After changing Python code or templates, run `docker compose up -d --build web worker`.

To work on SSO, start the dev Keycloak too; see [`dev/keycloak/README.md`](dev/keycloak/README.md).

For linting and tests you don't need a database:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
ruff format .           # format
ruff check .            # lint
pytest                  # tests
python scripts/i18n.py check
```

CI runs the same checks on every pull request.

## Code layout

| Path | What lives there |
|---|---|
| `app/main.py` | Web routes (UI pages + JSON graph API) |
| `app/auth.py` | Local login, OIDC, password change |
| `app/worker.py` | Background scheduler: probes, alert state machine, summary emails |
| `app/probes.py` | fping wrapper and statistics |
| `app/db.py` | Database schema (created automatically on startup) |
| `app/i18n.py`, `app/locales/` | Translations |
| `app/templates/` | Jinja2 HTML templates |
| `app/static/` | CSS, small JS files, and vendored libraries (`vendor/`) |

Design principles:
- **Server-rendered HTML first.** Use htmx or a small script for interactivity, and don't add a JS build step.
- **No restarts needed.** Anything a user can configure in the UI is read from the database by the worker.
- **Few dependencies.** Think twice before adding a new package.

## Pull requests

1. Fork the repo and create a branch from `main`.
2. Keep each PR focused on one thing. Add or update tests where it makes sense.
3. Make sure `ruff check .`, `ruff format --check .` and `pytest` pass.
4. Put any user-visible text in `_()` (see below), then run `python scripts/i18n.py update`.
5. Describe *why* the change is needed in the PR description.

By submitting a contribution you agree that it's licensed under the project's license, [AGPL-3.0-or-later](LICENSE).

## Translations

All user-facing text is in English in the source code and wrapped in `_()`:

```python
flash(request, _("Deleted '{name}'.", name=row["name"]))
```
```jinja
<h1>{{ _("Monitors") }}</h1>
```

Translations live in `app/locales/<code>.json` as `"English text": "translation"`. An empty value falls back to English.

- **Improve a translation:** edit the JSON file.
- **Add a language:**
  1. Add the code and its native name to `LANGUAGES` in `app/i18n.py`.
  2. Create `app/locales/<code>.json` containing `{}`.
  3. Run `python scripts/i18n.py update` to fill in all keys, then translate them.
- **After adding or changing text in the code:** run `python scripts/i18n.py update`. CI fails if the catalogs are out of sync.
