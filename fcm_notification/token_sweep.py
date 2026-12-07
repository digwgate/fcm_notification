"""Daily ``User Device`` token-staleness sweep.

Hard-deletes long-disabled rows + soft-disables long-inactive ones so the
table stays lean and FCM dispatch fan-out doesn't waste RPC on dead
devices. The backend owns this lifecycle: mobile clients always send the
latest token, and the backend deals with cleanup.

Two cleanup passes per run:

1. **Soft-disable** rows where ``enabled=1`` AND
   ``COALESCE(last_seen_at, modified) < now() - token_staleness_days``
   (default 90 days), stamping ``disabled_reason = "Stale"`` in the same
   UPDATE. Mirrors the FCM Flutter doc's recommended staleness window for
   tokens that haven't seen any feedback in a while.

   ``last_seen_at`` is the fact that matters — the client bumps it on every
   registration — and ``modified`` is the fallback for rows that predate the
   field or were written by the legacy path, so there is ONE staleness fact
   rather than two.

2. **Hard-delete** rows where ``enabled=0`` AND
   ``modified < now() - disabled_token_retention_days`` (default 30
   days). The grace period gives a temporarily-offline device a chance
   to come back before its row is permanently dropped.

   Deliberately **no** ``disabled_reason`` clause: retention applies to
   every disabled row whatever disabled it — a dead token, this sweep, or
   ``disable_user_devices``. So a row soft-disabled by an account disable
   is still hard-deleted once retention passes, and the device simply
   re-registers on the client's next launch.

Order doesn't matter for correctness (a just-soft-disabled row has
``modified=now`` so it can't satisfy the hard-delete cutoff in the same
run), but soft-first keeps the log line's recent-action ordering
predictable.

Each pass handles at most ``_MAX_ROWS_PER_RUN`` rows, oldest first; a
backlog drains over consecutive runs.

Registered via ``hooks.py`` ``scheduler_events.daily``. Honors
``FCM Notification Settings.token_sweep_disabled`` as a kill switch.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from fcm_notification.send_notification import (
    invalidate_guest_devices_cache,
    invalidate_user_devices_cache,
)

_DEFAULT_RETENTION_DAYS = 30
_DEFAULT_STALENESS_DAYS = 90

# ponytail: per-run cap instead of batching-with-commits. A "Daily" job runs on
# the `default` queue, whose RQ timeout is 300s — an uncapped first run against
# a large backlog would be killed mid-loop and, with no commit inside the loop,
# roll back entirely: zero progress, repeated every night. Capped, each run
# makes durable progress and the backlog drains over days, which is harmless
# because the rows involved are already disabled and excluded from sends.
# Upgrade path if draining is too slow: raise this, or move the job to a
# "Daily Long" frequency (1500s queue) and batch with a commit per batch.
_MAX_ROWS_PER_RUN = 5000


def _read_settings() -> tuple[bool, int, int]:
    """Return ``(enabled, retention_days, staleness_days)`` from FCM Notification Settings.

    Every field falls back to its documented default when unset, which is
    the normal state on a site whose Single was last saved before these
    fields existed: Frappe reads a missing ``tabSingles`` row as ``0``, so a
    DocField ``default`` never reaches it.

    That is also why the kill switch is stored opt-*out*
    (``token_sweep_disabled``) rather than ``..._enabled`` — an unset field
    reads falsy, so the sweep keeps running instead of silently switching
    itself off the first time the app is upgraded.
    """
    settings = frappe.get_cached_doc("FCM Notification Settings")
    enabled = not cint(settings.get("token_sweep_disabled"))
    retention_days = (
        cint(settings.get("disabled_token_retention_days")) or _DEFAULT_RETENTION_DAYS
    )
    staleness_days = (
        cint(settings.get("token_staleness_days")) or _DEFAULT_STALENESS_DAYS
    )
    return enabled, retention_days, staleness_days


def _stale_candidates(cutoff, limit: int) -> list[dict]:
    """Enabled rows whose last activity — ``COALESCE(last_seen_at, modified)`` —
    predates ``cutoff``, oldest first.

    Raw SQL, deliberately. This was two ``get_all`` passes emulating the
    COALESCE, and the emulation was WRONG in the one direction that matters:
    Frappe wraps a nullable comparison as ``IFNULL(col, '')``, so the
    ``last_seen_at < cutoff`` pass matched every row whose ``last_seen_at`` is
    NULL — `'' < '2026-05-22'` is true — regardless of ``modified``. Every row
    predating 0.1.0 has a NULL ``last_seen_at``, so the first sweep after the
    upgrade would have soft-disabled the entire live fleet, a batch per day.
    The ORM filter grammar cannot express this predicate; pretending otherwise
    is what produced a silent mass-disable, so the query says what it means.
    """
    rows = frappe.db.sql(
        """
        SELECT name, user, guest_id
        FROM `tabUser Device`
        WHERE enabled = 1
          AND COALESCE(last_seen_at, modified) < %(cutoff)s
        ORDER BY COALESCE(last_seen_at, modified) ASC
        LIMIT %(limit)s
        """,
        {"cutoff": cutoff, "limit": limit},
        as_dict=True,
    )
    return rows


def _soft_disable_stale_tokens(staleness_days: int) -> int:
    """Flip ``enabled=0`` on rows that have been silent past the staleness window.

    Stamps ``disabled_reason = "Stale"`` in the same UPDATE, so every row
    this pass disables carries the reason it was disabled for.

    Touches ``modified`` so the row enters the retention window for the
    next sweep's hard-delete pass. Issues a single bulk ``frappe.db.set_value``
    call (filter-dict form) instead of one call per row, reducing N+1 DB
    round-trips to 1. After the bulk update the device cache is explicitly
    invalidated for every affected subject — ``user`` AND ``guest_id`` — because
    ``db.set_value`` does not fire document hooks (including the ``User Device``
    cache invalidation hooks).

    Capped at ``_MAX_ROWS_PER_RUN``, oldest first — which also keeps the
    ``IN`` list of the bulk UPDATE to a sane size.
    """
    cutoff = add_to_date(now_datetime(), days=-staleness_days)
    candidates = _stale_candidates(cutoff, _MAX_ROWS_PER_RUN)
    if not candidates:
        return 0

    stale_names = [row["name"] for row in candidates]
    # Single bulk UPDATE — replaces N individual set_value calls. Both
    # columns go in the one call; a second set_value for the reason would
    # reintroduce the round-trip this form exists to remove.
    frappe.db.set_value(
        "User Device",
        {"name": ["in", stale_names]},
        {"enabled": 0, "disabled_reason": "Stale"},
    )

    # Invalidate the device cache for every affected SUBJECT — user AND guest.
    # db.set_value fires no document hooks, so invalidation must be explicit, and
    # a row is reachable by `user` OR by `guest_id`: a pre-login handset has no
    # `user` at all. Invalidating only the user side left a guest's cached list
    # holding a row this pass had just disabled, and `get_devices` would keep
    # serving it as sendable until the entry expired on its own.
    # Deduped as (user, guest_id) pairs so one subject is invalidated once, not
    # once per device row. Both invalidators ignore a falsy subject.
    subjects: set[tuple[str | None, str | None]] = {
        (row.get("user"), row.get("guest_id")) for row in candidates
    }
    for user, guest_id in subjects:
        invalidate_user_devices_cache(user)
        invalidate_guest_devices_cache(guest_id)

    return len(candidates)


def _hard_delete_disabled_tokens(retention_days: int) -> int:
    """Hard-delete rows that have been disabled past the retention window.

    Measured on ``modified``, NOT on ``COALESCE(last_seen_at, modified)``: for a
    disabled row ``modified`` is when it was disabled, which is exactly what the
    retention grace period is counting from. ``last_seen_at`` is older by
    definition and would delete the row early.

    One bulk ``DELETE``, deliberately not ``frappe.delete_doc`` per row. Each
    ``delete_doc`` queues a ``delete_dynamic_links`` job after commit and writes
    a ``Deleted`` feed Comment. At 5000 rows a run that pushed 5000 jobs onto
    ``default`` the moment this job committed — past Frappe's 550-job ceiling,
    so every other ``frappe.enqueue`` on the site raised ``QueueOverloaded``
    until the workers drained them (production, 2026-12-06/07) — and grew
    ``tabComment`` by 5000 rows a night. ``User Device`` has nothing those
    steps would clean: no attachments, passwords, versions, child tables or
    links to it. The bulk delete also leaves no ``Deleted Document`` blob.

    A bulk delete fires no ``on_trash``, so both subject caches — ``user`` and
    ``guest_id`` — are invalidated here, once per distinct pair, after the
    delete so a concurrent read can't repopulate them with a deleted row.

    Capped at ``_MAX_ROWS_PER_RUN``, oldest first.
    """
    cutoff = add_to_date(now_datetime(), days=-retention_days)
    candidates = frappe.get_all(
        "User Device",
        filters={"enabled": 0, "modified": ["<", cutoff]},
        fields=["name", "user", "guest_id"],
        order_by="modified asc",
        limit=_MAX_ROWS_PER_RUN,
    )
    if not candidates:
        return 0

    frappe.db.delete(
        "User Device", {"name": ("in", [row["name"] for row in candidates])}
    )

    subjects: set[tuple[str | None, str | None]] = {
        (row.get("user"), row.get("guest_id")) for row in candidates
    }
    for user, guest_id in subjects:
        invalidate_user_devices_cache(user)
        invalidate_guest_devices_cache(guest_id)

    return len(candidates)


def run() -> dict[str, int | bool]:
    """Daily scheduler entry point.

    Returns a small summary dict for tests + observability; the cron caller
    discards the return value. Counts are also logged via
    ``frappe.logger().info``::

        FCM token sweep: hard-deleted N, soft-disabled M

    Honors ``FCM Notification Settings.token_sweep_disabled``: when checked,
    the function logs a "skipped" line and returns without touching any rows.
    """
    enabled, retention_days, staleness_days = _read_settings()
    if not enabled:
        frappe.logger().info(
            "FCM token sweep: skipped (disabled in FCM Notification Settings)"
        )
        return {"hard_deleted": 0, "soft_disabled": 0, "skipped": True}

    soft_count = _soft_disable_stale_tokens(staleness_days)
    hard_count = _hard_delete_disabled_tokens(retention_days)

    frappe.logger().info(
        f"FCM token sweep: hard-deleted {hard_count}, soft-disabled {soft_count}"
    )
    return {"hard_deleted": hard_count, "soft_disabled": soft_count, "skipped": False}
