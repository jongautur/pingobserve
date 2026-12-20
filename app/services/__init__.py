# SPDX-License-Identifier: AGPL-3.0-or-later
"""The operations Ping Observe offers, in one place for every way in.

The web interface, the JSON API (and later the MCP server) are thin layers over these functions:
they turn their input into a call here and the result (or a ServiceError) into a page or a JSON
response. A service function:

- takes an open connection ``c`` and the ``actor`` (a user row, or an API token as returned by
  ``api.token_auth``), plus plain values;
- validates, writes in one transaction, records the change in the audit log, and returns the result;
- raises a ServiceError subclass instead of returning error codes or flashing messages.

So a rule (what deleting a monitor removes, when its state resets, what is audited) lives here once.
"""

from datetime import datetime

from starlette.datastructures import FormData


class ServiceError(Exception):
    """Something the caller asked for can't be done. ``status`` is the matching HTTP status."""

    status = 400

    def __init__(self, message: str = "", errors: list[str] | None = None):
        super().__init__(message or "; ".join(errors or []))
        self.message = message
        self.errors = errors or ([message] if message else [])


class NotFound(ServiceError):
    status = 404


class Invalid(ServiceError):
    """The input doesn't validate; ``errors`` holds one readable message per problem."""

    status = 422


class Forbidden(ServiceError):
    status = 403


def as_form(data: dict) -> FormData:
    """Plain values (a JSON body, keyword arguments) shaped like the web form, which is what the form
    validators read: True becomes "on", lists repeat the key, tags are joined with commas."""
    items = []
    for k, v in data.items():
        if v is None or v is False:
            continue
        if v is True:
            items.append((k, "on"))
        elif k == "tags" and isinstance(v, list):
            items.append((k, ",".join(map(str, v))))
        elif isinstance(v, list):
            items += [(k, str(x)) for x in v]
        elif isinstance(v, datetime):
            items.append((k, v.isoformat()))
        else:
            items.append((k, str(v)))
    return FormData(items)
