"""A summary of the day for scripts, limited to what their caller may read."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from itertools import count
from zoneinfo import ZoneInfo

from . import accounts, assist
from .messages import message
from .planner import DOMAIN, Problem

ACTION = "briefing"
SECTIONS = ("agenda", "tasks", "mail")
MAX_DAYS = 7
# Voice clients give up after about twenty seconds, and the script has other steps.
# A slow source ends first, so its section can still name it and return the rest.
_SOURCE_SECONDS = 11
_SECONDS = 15


def async_register(hass) -> None:
    """Offer one read-only action that always returns its answer."""
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import config_validation as cv
    import probatio as vol

    async def briefing(call):
        if not call.context.user_id:
            service = assist.current_service(hass)
            preference = service.runtime_data.language if service else "follow"
            raise ServiceValidationError(
                message("briefing_user", preference, hass.config.language)
            )
        return await async_briefing(hass, call.context, **call.data)

    hass.services.async_register(
        DOMAIN, ACTION, briefing, supports_response=SupportsResponse.ONLY,
        schema=vol.Schema({
            vol.Optional("days", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=MAX_DAYS)
            ),
            vol.Optional("sections", default=list(SECTIONS)): vol.All(
                cv.ensure_list, [vol.In(SECTIONS)]
            ),
        }),
    )


async def async_briefing(hass, context, days=1, sections=SECTIONS) -> dict:
    """Read the sections side by side. A failed one never hides the others."""
    tz = ZoneInfo(hass.config.time_zone)
    today = datetime.now(tz).date()
    end = today + timedelta(days=days)

    label = _labels(hass)

    async def read(args, shape, calls):
        try:
            async with asyncio.timeout(_SECONDS):
                data, failed = await assist.async_call(
                    hass, context, "search", args, seconds=_SOURCE_SECONDS, calls=calls,
                )
        except TimeoutError:
            return {"status": "unavailable"}
        if failed:
            return {"status": data["status"]}
        rest = {
            "not_checked": {label(name): code for name, code in data["not_checked"].items()},
        } if "not_checked" in data else {}
        return {"status": "ok", **shape(data, label), **rest}

    readers = {
        "agenda": ({
            "kind": "agenda", "limit": 10,
            **{
                key: datetime.combine(day, time(), tz).isoformat()
                for key, day in (("start", today), ("end", end))
            },
        }, _agenda),
        "tasks": (
            # Everything before the end of the period is due by then.
            {"kind": "tasks", "view": "overdue", "on": end.isoformat(), "limit": 10},
            partial(_tasks, today),
        ),
        "mail": ({
            "kind": "mail", "unread": True, "details": True, "limit": 10,
            # Mail searches count days in UTC.
            "since": (datetime.now(UTC).date() - timedelta(days=1)).isoformat(),
        }, _mail),
    }
    chosen = [name for name in SECTIONS if name in sections]
    calls = {name: [] for name in chosen}
    found = dict(zip(chosen, await asyncio.gather(
        *(read(*readers[name], calls[name]) for name in chosen)
    ), strict=True))
    try:
        await accounts.active_user(hass, context.user_id)
    except Problem:
        return {
            "date": today.isoformat(), "days": days,
            **{name: {"status": "no_access"} for name in chosen},
        }
    for name in chosen:
        try:
            # Access can end while a slower section is still being read.
            for call in calls[name]:
                call.check(recovery=True)
        except Problem:
            # Scripts skip no_access. This section exists but was not checked.
            found[name] = {"status": "unavailable"}
    return {"date": today.isoformat(), "days": days, **found}


def _labels(hass):
    """An account can be named after its address, which a briefing never repeats."""
    service = assist.current_service(hass)
    names = list(assist._account_aliases(service.runtime_data)) if service else []
    shown = {name: assist._preview(name) for name in names}
    # Masked names can be equal. A number tells such accounts apart.
    used = {name for name in names if shown[name] == name}
    for name in names:
        if name not in used:
            shown[name] = next(
                text for n in count(1) if (text := f"{shown[name]} {n}") not in used
            )
            used.add(shown[name])
    return lambda name: shown.get(name) or assist._preview(name)


def _agenda(data, label):
    items = []
    for row in data["items"]:
        item = {"start": row["start"], "end": row["end"], "all_day": "T" not in row["start"]}
        # An event without a title is hidden by its owner. The time is still taken.
        if "untrusted_title" in row:
            item["title"] = row["untrusted_title"]
        items.append({**item, "accounts": [label(name) for name in row["accounts"]]})
    return {"items": items, "more": "next_offset" in data}


def _tasks(today, data, label):
    items = []
    for row in data["items"]:
        due = row["deadline"] or row["scheduled"]
        items.append({
            "title": row["untrusted_title"], "due": due,
            "overdue": date.fromisoformat(due) < today,
            "list": row["untrusted_label"], "account": label(row["account"]),
        })
    return {"items": items, "more": bool(data.get("more"))}


def _mail(data, label):
    return {
        "unread": {label(name): count for name, count in data["counts"].items()},
        "items": [{
            "sender": row["untrusted_sender"], "subject": row["untrusted_subject"],
            "received": row["received"], "account": label(row["account"]),
        } for row in data["items"]],
    }
