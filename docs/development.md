# Development

How the code is laid out, and the few rules that keep the web interface consistent as it grows.

## Running the tests

The tests need PostgreSQL with TimescaleDB. Start a throwaway one and point `TEST_DATABASE_URL` at it:

```sh
docker run -d --rm --name po-testdb -e POSTGRES_PASSWORD=ci -p 127.0.0.1:55433:5432 timescale/timescaledb:latest-pg17
pip install -r requirements.txt -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:ci@127.0.0.1:55433/postgres pytest -q
ruff check . && ruff format --check .
python scripts/i18n.py check
```

Browser tests (`tests/browser`) drive Chromium through the main flows: the monitor form, tabs, bulk
actions, the status page editor, themes and the small-screen menu. They are skipped unless Playwright
is installed:

```sh
pip install -r requirements-browser.txt && playwright install chromium
TEST_DATABASE_URL=… pytest -q tests/browser
```

## The web interface

Pages are rendered on the server with Jinja templates; htmx swaps parts of a page (the monitor list
refresh, the monitor tabs) without a build step or a JavaScript framework. Graphs are drawn in the
browser by uPlot from the JSON API.

### Templates

- `base.html` is the shell: the sidebar, flash messages and the content block. Add a page to the
  sidebar there, in the group it belongs to.
- Admin pages extend `settings_base.html`, which adds the Settings heading and tabs: set
  `{% block settings_tab %}` to the page's tab and put the page in `{% block settings_content %}`.
  A new admin area is a tab there, not a sidebar link.
- `_ui.html` holds the components. Use them instead of writing the markup again:

  | Macro | For |
  |---|---|
  | `ui.page_header(title, subtitle)` | page title; a `{% call %}` block holds the action buttons |
  | `ui.card(title, id, class)` | a panel; the `{% call %}` block is its body |
  | `ui.empty(message, href, label)` | nothing to show yet, with the next step |
  | `ui.badge(kind, label)` | status labels (`ok`, `alert`, `paused`, `ev-alert` …) |
  | `ui.secret(message, value)` | a token or link shown once, with a Copy button |
  | `ui.post_button(action, label, confirm)` | a single POST button, optionally asking first |
  | `ui.tabs(items, active, target)` | a tab bar; with `target`, tabs load through htmx |

  Import them with `{% import "_ui.html" as ui with context %}`.
- Partials that htmx loads on their own start with `_` (`_monitor_table.html`, `monitor/_tabs.html`).

### Behaviour: `static/app.js`

Templates carry no inline `<script>`. Behaviour is declared with `data-` attributes, and `app.js`
(documented at its top) does the rest, including on content htmx swaps in:

```html
<select name="kind">…</select>
<label data-show-when="kind=webhook,slack">Webhook URL <input name="url"></label>  <!-- shown for those kinds -->
<form method="post" action="/x/delete" data-confirm="Delete it?">…</form>        <!-- asks first -->
<tr data-href="/monitors/3">…</tr>                                                <!-- whole row is a link -->
```

Hidden `data-show-when` fields are disabled so they are not submitted; add `data-show-keep` to keep them.
If a page needs something new, add a general attribute to `app.js` rather than a page script.
Larger interactive pieces (a graph, an editor) belong in their own file under `static/`, like `chart.js`.

### Styles: `static/css/`

| File | Holds |
|---|---|
| `tokens.css` | colours, radii, fonts as variables, for the dark and light themes |
| `base.css` | elements: type, form controls, buttons |
| `layout.css` | the shell, sidebar, page header, grids |
| `components.css` | cards, tables, badges, tabs, secrets … (one section per `_ui.html` macro) |
| `pages.css` | rules for a single page; keep it small |

Use the variables, never a raw colour, so both themes keep working. Static files are cache-busted by a
hash of their content, so there is nothing to bump after a change.

### Text

Every user-visible string goes through `_()` in templates and Python, or `N_()` for strings defined
before they are shown. Keep each string a single literal so `scripts/i18n.py` finds it, then add the
Icelandic text to `app/locales/is.json` (`python scripts/i18n.py check` lists what is missing).

## Adding a monitor type

1. Describe it in `app/monitor_types.py`: label, what it measures (`host`, `host_port`, `url` or
   `none`), default attempts, and whether it has a timeout or settings of its own.
2. Write the probe in `app/probes.py` as an async function decorated with `@register("name")`.
3. If it has its own fields: add the columns in a new migration, the inputs in
   `templates/monitor/types/<name>.html`, and their validation in `parse_monitor_form`.

The form, its defaults and the list of valid types follow from the table; `tests/test_monitor_types.py`
checks that the table, the probes and the partials agree.
