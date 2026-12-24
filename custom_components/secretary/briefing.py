"""A summary of the day for scripts, limited to what their caller may read."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import assist
from .planner import DOMAIN

ACTION = "briefing"
SECTIONS = ("agenda", "tasks", "mail")
MAX_DAYS = 7
# Voice clients give up after about twenty seconds, and the script has other steps.
_SECONDS = 14


def async_register(hass) -> None:
    """Offer one read-only action that always returns its answer."""
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import config_validation as cv
    import probatio as vol

    async def briefing(call):
        if not call.context.user_id:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="briefing_user",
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

    async def read(args, shape):
        try:
            async with asyncio.timeout(_SECONDS):
                data, failed = await assist.async_call(hass, context, "search", args)
        except TimeoutError:
            return {"status": "unavailable"}
        if failed:
            return {"status": data["status"]}
        rest = {"not_checked": data["not_checked"]} if "not_checked" in data else {}
        return {"status": "ok", **shape(data), **rest}

    readers = {
        "agenda": ({
            "kind": "agenda", "limit": 10,
            **{
                key: datetime.combine(day, time(), tz).isoformat()
                for key, day in (("start", today), ("end", end))
            },
        }, _agenda),
        "tasks": (
            {"kind": "tasks", "view": "open", "limit": 10},
            lambda data: _tasks(data, today, end),
        ),
        "mail": ({
            "kind": "mail", "unread": True, "details": True, "limit": 10,
            "since": (today - timedelta(days=1)).isoformat(),
        }, _mail),
    }
    chosen = [name for name in SECTIONS if name in sections]
    found = await asyncio.gather(*(read(*readers[name]) for name in chosen))
    return {"date": today.isoformat(), "days": days, **dict(zip(chosen, found, strict=True))}


def _agenda(data):
    items = []
    for row in data["items"]:
        item = {"start": row["start"], "end": row["end"], "all_day": "T" not in row["start"]}
        # An event without a title is hidden by its owner. The time is still taken.
        if "untrusted_title" in row:
            item["title"] = row["untrusted_title"]
        items.append({**item, "accounts": row["accounts"]})
    return {"items": items, "more": "next_offset" in data}


def _tasks(data, today, end):
    items = []
    for row in data["items"]:
        due = row["deadline"] or row["scheduled"]
        if due and date.fromisoformat(due) < end:
            items.append({
                "title": row["untrusted_title"], "due": due,
                "overdue": date.fromisoformat(due) < today,
                "list": row["untrusted_label"], "account": row["account"],
            })
    # The rows come sorted by date, so a later one means that nothing is left out.
    return {"items": items, "more": bool(data.get("more")) and len(items) == len(data["items"])}


def _mail(data):
    return {
        "unread": data["counts"],
        "items": [{
            "sender": row["untrusted_sender"], "subject": row["untrusted_subject"],
            "received": row["received"], "account": row["account"],
        } for row in data["items"]],
    }
