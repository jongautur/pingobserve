# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notification outbox.

Whatever raises a notification (an alert, a recovery, a quick-watch summary) writes it to the
``outbox`` table in the same transaction as the event itself. The core process delivers it
afterwards and retries with backoff, so a restart or a mail-server outage loses nothing.

Each delivery attempt first *leases* a batch of rows (pushes their next attempt a few minutes
out), then sends without holding a transaction open. If the process dies mid-send the lease
expires and the row is picked up again: a notification can, rarely, arrive twice, never zero times.
"""

import logging
from collections.abc import Callable
from datetime import timedelta

from psycopg.types.json import Jsonb

from . import channels, mailer

log = logging.getLogger(__name__)

LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 12  # backoff 1, 2, 4 … 60 min: about 8 hours before giving up
BATCH = 20
KEEP_DAYS = 30  # delivered or failed rows are deleted after this


def enqueue(
    c,
    recipients: list[str],
    subject: str,
    body: str,
    event_id: int | None = None,
    channel: dict | None = None,
    payload: dict | None = None,
):
    """Queue a notification inside the caller's transaction.

    Without ``channel`` it is an email to ``recipients`` (nothing is queued if that list is empty);
    with one, it goes to that channel (see app/channels.py)."""
    if channel is None and not recipients:
        return
    c.execute(
        """INSERT INTO outbox (channel, channel_id, recipients, subject, body, event_id, payload)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (
            channel["kind"] if channel else "email",
            channel["id"] if channel else None,
            recipients if channel is None else [],
            subject,
            body,
            event_id,
            Jsonb(payload) if payload is not None else None,
        ),
    )


def backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2 ** (attempts - 1), 60))


Sender = Callable[[dict], None]


def deliver_due(pool_conn, senders: dict[str, Sender] | None = None) -> int:
    """Deliver one batch of due notifications. Returns how many rows were handled."""
    senders = channels.SENDERS if senders is None else senders
    with pool_conn() as c:
        rows = c.execute(
            """WITH leased AS (
                   UPDATE outbox SET next_attempt_at = now() + %s
                   WHERE id IN (SELECT id FROM outbox
                                WHERE status = 'pending' AND next_attempt_at <= now()
                                ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)
                   RETURNING *)
               SELECT leased.*, ch.config, ch.enabled AS channel_enabled
               FROM leased LEFT JOIN channels ch ON ch.id = leased.channel_id""",
            (LEASE, BATCH),
        ).fetchall()

    for row in sorted(rows, key=lambda r: r["id"]):
        attempts = row["attempts"] + 1
        try:
            if row["channel_id"] is not None and not row["channel_enabled"]:
                _finish(pool_conn, row, "skipped", attempts, "channel is disabled")
                continue
            sender = senders.get(row["channel"])
            if sender is None:
                raise ValueError(f"unknown channel {row['channel']!r}")
            sender(row)
        except mailer.MailNotConfigured as e:
            _finish(pool_conn, row, "skipped", attempts, str(e))
            log.info("Not sending '%s': %s", row["subject"], e)
        except Exception as e:  # noqa: BLE001 – any failure is retried, and recorded on the row
            error = f"{type(e).__name__}: {e}"[:500]
            if attempts >= MAX_ATTEMPTS:
                _finish(pool_conn, row, "failed", attempts, error)
                log.error("Giving up on '%s' after %d attempts: %s", row["subject"], attempts, error)
            else:
                with pool_conn() as c:
                    c.execute(
                        """UPDATE outbox SET attempts = %s, last_error = %s, next_attempt_at = now() + %s
                           WHERE id = %s""",
                        (attempts, error, backoff(attempts), row["id"]),
                    )
                log.warning("Sending '%s' failed (attempt %d), will retry: %s", row["subject"], attempts, error)
        else:
            _finish(pool_conn, row, "sent", attempts, None)
    return len(rows)


def _finish(pool_conn, row: dict, status: str, attempts: int, error: str | None) -> None:
    with pool_conn() as c:
        with c.transaction():
            c.execute(
                """UPDATE outbox SET status = %s, attempts = %s, last_error = %s,
                          sent_at = CASE WHEN %s = 'sent' THEN now() END
                   WHERE id = %s""",
                (status, attempts, error, status, row["id"]),
            )
            if status == "sent" and row["event_id"]:
                c.execute("UPDATE events SET emailed = TRUE WHERE id = %s", (row["event_id"],))


def cleanup(pool_conn) -> int:
    with pool_conn() as c:
        return c.execute(
            "DELETE FROM outbox WHERE status <> 'pending' AND created_at < now() - make_interval(days => %s)",
            (KEEP_DAYS,),
        ).rowcount
