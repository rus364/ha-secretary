"""Google Tasks wire format and private, connection-scoped HA task storage."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
import re
from urllib.parse import quote

from .bounded import read_json, single_attempt
from .planner import DOMAIN, Problem
from .providers import digest

_ROOT = "https://tasks.googleapis.com/tasks/v1"
# A page can hold 100 tasks with 8,192-character notes, including JSON-escaped emoji.
_RESPONSE_LIMIT = 12 * 1024 * 1024


def identifier(value: str) -> str:
    """Keep opaque IDs verbatim. Never accept aliases or URL dot segments."""
    if (
        not isinstance(value, str) or not 1 <= len(value) <= 1024
        or value != value.strip() or not value.isprintable()
        or value in (".", "..", "@default")
    ):
        raise Problem("invalid_task")
    return value


def day(value: str) -> date | None:
    if value == "":
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise Problem("invalid_task")


def validate_fields(title, notes, scheduled, deadline, *, allow_blank_title=False):
    if (
        not isinstance(title, str) or (not allow_blank_title and not title.strip())
        or len(title) > 1024
        or not isinstance(notes, str) or len(notes) > 8192
    ):
        raise Problem("invalid_task")
    day(scheduled)
    day(deadline)


def etag(value: str) -> str:
    revision = identifier(value)
    if "*" in revision or "," in revision or revision.startswith("W/"):
        raise Problem("invalid_response")
    return revision


def local_list_id(binding: str) -> str:
    return "ha-" + binding


def _timestamp(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None and value[10] == "T":
            return stamp
    except (TypeError, ValueError, IndexError):
        pass
    raise Problem("invalid_response")


@dataclass(frozen=True, repr=False)
class Task:
    id: str
    revision: str
    title: str
    notes: str
    scheduled: str
    deadline: str
    done: bool
    completed: str = ""
    assigned: bool = False

    @property
    def due(self) -> str:
        return self.deadline or self.scheduled

    @classmethod
    def parse(cls, row: dict) -> Task:
        try:
            status = row["status"]
            title = row.get("title", "")
            notes = row.get("notes", "")
            if (
                status not in ("needsAction", "completed") or row.get("deleted")
                or not isinstance(title, str) or not isinstance(notes, str)
            ):
                raise Problem("invalid_response")
            scheduled = ""
            if row.get("due") is not None:
                # The wire timestamp names a day. Never convert it to HA time.
                scheduled = _timestamp(row["due"]).date().isoformat()
            deadline = ""
            if row.get("deadline") is not None:
                fields = row["deadline"]["date"]
                deadline = date(fields["year"], fields["month"], fields["day"]).isoformat()
            completed = row.get("completed") or ""
            if completed:
                _timestamp(completed)
                if status != "completed":
                    raise Problem("invalid_response")
            revision = etag(row["etag"])
            return cls(
                identifier(row["id"]), revision, title, notes,
                scheduled, deadline, status == "completed", completed,
                "assignmentInfo" in row,
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            raise Problem("invalid_response") from None

    def fields(self) -> dict:
        """Only fields shown on the review. PATCH sends just the differences."""
        end = day(self.deadline)
        return {
            "title": self.title,
            "notes": self.notes,
            "status": "completed" if self.done else "needsAction",
            "due": self.scheduled + "T00:00:00.000Z" if self.scheduled else None,
            "deadline": {
                "date": {"year": end.year, "month": end.month, "day": end.day}
            } if end else None,
        }


def _session(hass):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    return async_get_clientsession(hass)


async def request(hass, token, path, *, params=None, body=None, revision=None, delete=False):
    """One authenticated call, with no redirect, replay or provider error text."""
    headers = {"Authorization": "Bearer " + token}
    method = "GET"
    if delete:
        method = "DELETE"
        headers["If-Match"] = etag(revision)
    elif body is not None:
        method = "POST"
        if revision:
            method = "PATCH"
            headers["If-Match"] = revision
    options = single_attempt() if delete else {}
    failure = "unavailable"
    try:
        async with _session(hass).request(
            method, _ROOT + path, headers=headers, params=params,
            json=body, allow_redirects=False, timeout=12, **options,
        ) as response:
            status = response.status
            if status == 412 and "If-Match" in headers:
                failure = "precondition_failed"
            elif delete and status == 204:
                return None
            elif not delete and (status == 200 or (method == "POST" and status == 201)):
                result = await read_json(response, limit=_RESPONSE_LIMIT)
                if isinstance(result, dict) and "error" not in result:
                    return result
                failure = "invalid_response"
    except Exception:
        raise Problem(failure) from None
    raise Problem(failure)


def path(list_id: str, task_id: str = "") -> str:
    result = "/lists/" + quote(identifier(list_id), safe="") + "/tasks"
    if task_id:
        result += "/" + quote(identifier(task_id), safe="")
    return result


async def pages(get, list_id: str = "") -> list[dict]:
    """Fail closed on ambiguous IDs, paging loops and incomplete inventories."""
    endpoint = path(list_id) if list_id else "/users/@me/lists"
    params = {"maxResults": "100"}
    if list_id:
        params.update(showCompleted="true", showHidden="true", showAssigned="true")
    tokens = set()
    seen = set()
    rows = []
    for _ in range(100):
        page = await get(endpoint, params)
        items = page.get("items", [])
        if not isinstance(items, list) or len(items) > 100:
            raise Problem("invalid_response")
        for item in items:
            if not isinstance(item, dict) or identifier(item.get("id")) in seen:
                raise Problem("invalid_response")
            seen.add(item["id"])
            rows.append(item)
        token = page.get("nextPageToken")
        if token is None or token == "":
            return rows
        if not isinstance(token, str) or token in tokens:
            break
        tokens.add(token)
        params = {**params, "pageToken": token}
    raise Problem("invalid_response")


def has_receipt(data: dict, key: str, proposal) -> bool:
    """Match the original connection and exact target of a recorded operation."""
    return (
        data["identity"] == proposal.identity and data["binding"] == proposal.binding
        and data["receipts"].get(key) == [
            proposal.source, proposal.destination, proposal.resource,
        ]
    )


def rejection_signature(proposal) -> str:
    """Bind a confirmed precondition failure to the reviewed snapshot."""
    return digest(json.dumps(asdict(proposal), sort_keys=True))


def store(hass, entry):
    from homeassistant.helpers.storage import Store

    return Store(
        hass, 1, f"{DOMAIN}.tasks.{entry.entry_id}", private=True, atomic_writes=True
    )


def _validate(entry, data) -> None:
    if (
        not isinstance(data, dict)
        or data.get("identity") != entry.unique_id
        or data.get("binding") != entry.data["binding"]
        or not isinstance(data.get("items"), dict)
        or not isinstance(data.get("receipts"), dict)
        or not isinstance(data.get("rejections", {}), dict)
    ):
        raise Problem("unavailable")


async def load(hass, entry) -> dict:
    try:
        data = await store(hass, entry).async_load()
    except Exception:
        raise Problem("unavailable") from None
    if data is None:
        return {
            "identity": entry.unique_id, "binding": entry.data["binding"],
            "items": {}, "receipts": {},
        }
    _validate(entry, data)
    return data


async def save(hass, entry, data) -> None:
    _validate(entry, data)
    try:
        await store(hass, entry).async_save(data)
    except Exception:
        raise Problem("unavailable") from None
    if await load(hass, entry) != data:
        raise Problem("unavailable")
