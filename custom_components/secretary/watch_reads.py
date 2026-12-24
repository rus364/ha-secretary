"""Collect a bounded account snapshot using the same reads and grants as Assist."""

import asyncio
from collections import Counter
from datetime import datetime, time, timedelta
import json

from . import accounts, assist, assist_scope
from .planner import Problem
from .providers import digest

_READ_FAILURES = {
    "partial", "unavailable", "rate_limited", "no_access", "denied",
    "invalid_response", "calendar_plan", "contact_server",
}
_SOURCES = {
    "agenda", "availability", "calendars", "contact", "lists", "mail",
    "message", "profiles", "tasks",
}


class Evidence:
    """Keep live Assist authorization proofs until a result can be delivered."""

    def __init__(self):
        self.calls = []
        self.grants = {}
        self.sources = set()
        self.failed = False

    def pin(self, calls):
        for call in calls:
            for source in call.sources:
                self.grants.setdefault(source.entry.entry_id, (source.entry, source.entry.data))
        self.calls.extend(calls)

    def check(self):
        for call in self.calls:
            call.check(recovery=True)
        if any(not accounts.same_grant(data, entry.data) for entry, data in self.grants.values()):
            raise Problem("no_access")

    def tool_result(self, operation, args, data):
        if (
            data.get("not_checked") or data.get("status") in _READ_FAILURES
            or operation == "availability" and (data.get("people_status", "ok") != "ok" or data.get("unchecked"))
        ):
            self.failed = True
        elif data.get("status") == "ok":
            source = operation if operation == "availability" else (args or {}).get("kind")
            if source in _SOURCES:
                self.sources.add(source)


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False))


async def collect(hass, owner, now, zone, evidence):
    """Read the home-local two-day agenda, due tasks and unread inbox sample."""
    from homeassistant.core import Context

    context = Context(user_id=owner)
    today = now.astimezone(zone).date()
    tomorrow = today + timedelta(days=1)
    end = today + timedelta(days=2)
    reads = (
        {"kind": "agenda", "start": datetime.combine(today, time(), zone).isoformat(),
         "end": datetime.combine(end, time(), zone).isoformat()},
        {"kind": "tasks", "view": "overdue", "on": tomorrow.isoformat()},
        {"kind": "mail", "unread": True, "details": True},
    )

    async def read(query):
        calls = []
        data, _ = await assist_scope.run(
            hass, context, "search", {"limit": 10, **query},
            watch_read=True, calls=calls,
        )
        evidence.pin(calls)
        if data.get("not_checked"):
            raise Problem("unavailable")
        return data

    async def inbox():
        page = await read(reads[2])
        for row in page["items"]:
            if row.pop("text"):
                try:
                    text = await read({"kind": "message", "message": row["message"]})
                except Problem as err:
                    if str(err) != "mail_text_too_large":
                        raise
                    row["text_unavailable"] = "too_large"
                    continue
                row["untrusted_text"] = text["untrusted_text"]
                if text.get("truncated"):
                    row["truncated"] = True
        return page["items"]

    # Apps can have multiple sources. Wait for all results before checking coverage.
    async with asyncio.timeout(90):
        found = await asyncio.gather(read(reads[0]), read(reads[1]), inbox(), return_exceptions=True)
    for result in found:
        if isinstance(result, BaseException):
            raise result
    await accounts.active_user(hass, owner)
    evidence.check()
    rows = {}
    occurrences = Counter()
    for kind, items in zip(("agenda", "tasks", "mail"), (found[0]["items"], found[1]["items"], found[2]), strict=True):
        for row in items:
            key = row.pop("_watch_identity", None)
            display = {
                field: value for field, value in row.items()
                if field not in ("message", "event", "task", "calendars")
            }
            if "account" in display:
                display["account"] = assist._preview(display["account"])
            if "accounts" in display:
                display["accounts"] = sorted(map(assist._preview, display["accounts"]))
            item = {"kind": kind, **display}
            base = fingerprint([key, item])
            occurrences[base] += 1
            # Keep the first occurrence compatible with existing notebooks.
            digest_key = base if occurrences[base] == 1 else fingerprint([base, occurrences[base]])
            rows[digest_key] = item
    return rows
