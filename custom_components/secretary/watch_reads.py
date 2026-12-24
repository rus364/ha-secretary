"""Collect a bounded account snapshot using the same reads and grants as Assist."""

import asyncio
from collections import Counter
from datetime import datetime, time, timedelta
import json

from . import accounts, assist, assist_scope
from .planner import Problem
from .providers import OPERATIONS, digest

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
        self._retry = None

    def pin(self, calls):
        for call in calls:
            for source, _ in call.read_sources():
                self.grants.setdefault(source.entry.entry_id, (source.entry, source.entry.data))
        self.calls.extend(calls)

    def check(self):
        for call in self.calls:
            call.check(recovery=True)
        if any(not accounts.same_grant(data, entry.data) for entry, data in self.grants.values()):
            raise Problem("no_access")
        if self._retry is not None:
            _check_snapshot(*self._retry)

    def snapshot(self):
        """Persist only the bindings and local read requirements for a retry."""
        return {"reads": [
            {
                "account": source.account,
                "entry_id": source.entry.entry_id,
                "binding": source.profile.binding,
                "identity": source.profile.identity,
                "feature": feature,
                "operations": sorted(source.required),
                "positions": [list(position) for position in sorted(source.positions)],
                "mail_text": call.args.get("kind") == "message",
                "local_tasks": feature == "tasks" and call.args.get("source") == "local",
                "retry_carddav": call.args.get("kind") == "contact",
                **({"profile_features": sorted(source.profile_features)} if feature == "profiles" else {}),
            }
            for call in self.calls for source, feature in call.read_sources()
        ]}

    @classmethod
    def restore(cls, hass, owner, snapshot, *, sources):
        evidence = cls()
        if isinstance(snapshot, dict):
            snapshot = snapshot.get("reads")
        elif "profiles" in sources:
            # Older snapshots did not record which profile rows were exposed.
            snapshot = None
        evidence._retry = hass, owner, snapshot
        return evidence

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


def _check_snapshot(hass, owner, snapshot):
    # Empty evidence is valid for reports that needed no account reads.
    if not isinstance(snapshot, list) or (service := assist.current_service(hass)) is None:
        raise Problem("no_access")
    settings = service.runtime_data
    for proof in snapshot:
        if not isinstance(proof, dict) or any(
            not isinstance(proof.get(key), str) or not proof[key]
            for key in ("account", "entry_id", "binding", "identity", "feature")
        ) or any(type(proof.get(key)) is not bool for key in ("mail_text", "local_tasks", "retry_carddav")):
            raise Problem("no_access")
        name, feature = proof["account"], proof["feature"]
        _, entry = accounts.connection(hass, name)
        profile = settings.accounts[name]
        runtime = entry.runtime_data
        if (
            entry.entry_id != proof["entry_id"] or profile.binding != proof["binding"]
            or profile.identity != proof["identity"]
            or runtime._invalid or runtime.status in accounts.RENEW
        ):
            raise Problem("no_access")
        if feature == "profiles":
            features = proof.get("profile_features")
            if (
                not isinstance(features, list) or not features
                or any(not isinstance(value, str) for value in features)
                or name not in assist._account_aliases(settings).values()
                or not set(features) <= assist._profile_features(settings, name, entry, owner)
            ):
                raise Problem("no_access")
            continue
        if (
            feature not in profile.features or owner not in profile.readers(feature)
            or proof["mail_text"] and not settings.can_read_text(name, owner)
            or proof["local_tasks"] and not profile.local_tasks
        ):
            raise Problem("no_access")
        operations, positions = proof.get("operations"), proof.get("positions")
        if not isinstance(operations, list) or not isinstance(positions, list):
            raise Problem("no_access")
        for op in operations:
            if (
                not isinstance(op, str) or op not in OPERATIONS or OPERATIONS[op].write
                or not accounts.operation_available(
                    entry, op, recovery=True, retry_carddav=proof["retry_carddav"] and op == "contacts_read",
                )
            ):
                raise Problem("no_access")
        for position in positions:
            if (
                not isinstance(position, list) or len(position) != 2
                or not isinstance(position[0], str) or position[1] not in ("calendars", "contacts")
            ):
                raise Problem("no_access")
            calendar, access = position
            if calendar not in profile.calendars or not settings.can_read(
                name, owner, access, calendar=calendar if access == "calendars" else None,
            ):
                raise Problem("no_access")
            if "calendar_read" in operations and (role := runtime.calendar_roles.get(calendar)):
                if role.denied or profile.provider == "google" and not role.readable:
                    raise Problem("no_access")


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
