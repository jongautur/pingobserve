## What and why

## Checklist

- [ ] The logic is in `app/services/`, and both the web interface and the JSON API use it
- [ ] New or changed API endpoints have a summary, the right scope and a test; `python scripts/api_docs.py update` was run
- [ ] New `.env` settings are in `.env.example`, `deploy/env.example` and AI-Setup.md
- [ ] User-visible text is translated (`python scripts/i18n.py check`)
- [ ] CHANGELOG.md has an entry under Unreleased
