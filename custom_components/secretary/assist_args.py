"""The flat Assist/MCP fields and the stricter per-operation contracts."""

from __future__ import annotations

from datetime import date, datetime
import re
from unicodedata import normalize

from . import meeting_api
from .planner import Problem, window
from .task_data import day

# Common fields are required by the transport. Additional requirements depend
# on the selected operation and are enforced even for direct Tool calls.
COMMON = {
    "search": "kind",
    "availability": "start end minutes",
    "prepare": "account action",
    "status": "request",
}
_SEARCH = {
    "profiles": ("", "offset limit"),
    "calendars": ("account", "offset limit"),
    "contact": ("account calendar source query", "confirmed_email"),
    "agenda": ("start end", "account calendar calendars offset limit"),
    "lists": ("account source", "offset limit"),
    "tasks": ("account source task_list", "query view on offset limit"),
    "mail": ("account", "sender topic since before unread limit details"),
}
_PREPARE = {
    "create": ("calendar notification title start minutes time_zone", "location people"),
    "reschedule": ("calendar notification event scope start minutes time_zone", ""),
    **{action: ("calendar notification event scope", "")
       for action in ("cancel", *meeting_api.RESPONSES)},
    "send": ("to subject body", "cc bcc"),
    "reply": ("message recipient body", "cc bcc"),
    "create_task": ("source task_list title", "notes scheduled deadline"),
    "edit_task": ("source task_list task", "title notes scheduled deadline"),
    "complete_task": ("source task_list task", ""),
}
VARIANTS = {
    "search": _SEARCH,
    "availability": {None: (
        "", "account calendar calendars people time_zone first_hour last_hour limit"
    )},
    "prepare": _PREPARE,
    "status": {None: ("", "")},
}
CHOICES = {
    "kind": tuple(_SEARCH),
    "action": tuple(_PREPARE),
    "source": ("google", "local", "contacts", "directory", "email"),
    "view": ("open", "done", "all", "due", "overdue"),
    "scope": ("single", "instance"),
    "notification": ("all", "provider"),
}
NUMBERS = {
    "offset": (0, 10000), "limit": (1, 10), "minutes": (1, 1440),
    "first_hour": (0, 23), "last_hour": (1, 24),
}
FLAGS = ("details", "unread")
HANDLE_LISTS = ("people", "calendars")
ARRAYS = ("to", "cc", "bcc", *HANDLE_LISTS)
HANDLES = ("calendar", "event", "task_list", "task", "message", "request")
LENGTHS = {
    "account": 128, "query": 254, "topic": 80, "subject": 200,
    "body": 3200, "title": 1024, "notes": 8192, "location": 1024,
    "time_zone": 128, "start": 25, "end": 25,
}


def valid_account(name: str) -> bool:
    """Keep profile creation and discovery within the Assist string contract."""
    try:
        _string("account", name)
    except Problem:
        return False
    return True


def account_alias(name: str) -> str | None:
    """Preserve valid nicknames and normalize only legacy names for Assist."""
    if valid_account(name):
        return name
    alias = " ".join(normalize("NFKC", name).split())
    return alias if valid_account(alias) else None


def fields(tool):
    names = set(COMMON[tool].split())
    for required, optional in VARIANTS[tool].values():
        names.update(required.split(), optional.split())
    return sorted(names)


def _require(condition):
    if not condition:
        raise Problem("invalid_arguments")


def _string(name, value):
    _require(type(value) is str and len(value) <= LENGTHS.get(name, 254))
    if name in HANDLES or name in HANDLE_LISTS:
        _require(re.fullmatch("[0-9a-f]{32}", value))
    elif name in CHOICES:
        _require(value in CHOICES[name])
    elif name in ("body", "notes"):
        _require(value.replace("\r\n", "").replace("\n", "").isprintable())
    else:
        _require(value == value.strip() and value.isprintable())
        _require(value or name in ("scheduled", "deadline", "location"))


def _timestamp(value, zone):
    _require(re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ))
    stamp = datetime.fromisoformat(value)
    if zone:
        here = stamp.astimezone(zone)
        if here.utcoffset() != stamp.utcoffset():
            raise Problem("bad_interval")
        return here
    return stamp


def validate(tool: str, args: dict) -> dict:
    """Bound depth, width and scalar sizes before parsing or calling an adapter."""
    _require(tool in COMMON and type(args) is dict and len(args) <= 16)
    _require(all(type(key) is str and len(key) <= 32 for key in args))
    selector = {"search": "kind", "prepare": "action"}.get(tool)
    variant = args.get(selector)
    if selector:
        _string(selector, variant)
    required, optional = VARIANTS[tool][variant]
    required = set(required.split() + COMMON[tool].split())
    _require(required <= args.keys() <= required.union(optional.split()))
    values = {}
    for name, value in args.items():
        if name in FLAGS:
            _require(type(value) is bool)
        elif name in NUMBERS:
            low, high = NUMBERS[name]
            _require(type(value) is int and low <= value <= high)
        elif name in ARRAYS:
            minimum = 0 if name == "people" and variant == "create" else 1
            maximum = 5 if name in HANDLE_LISTS else 10
            _require(type(value) is list and minimum <= len(value) <= maximum)
            for item in value:
                _string(name, item)
            _require(len(set(value)) == len(value))
            value = tuple(value)
        else:
            _string(name, value)
        values[name] = value

    if variant == "agenda" or tool == "availability":
        selection = args.keys() & {"account", "calendar", "calendars"}
        _require(selection in ({"account", "calendar"}, {"calendars"}))
    if variant == "contact":
        _require(args["source"] in ("contacts", "directory", "email"))
        _require(("confirmed_email" in args) == (args["source"] == "email"))
    elif "source" in args:
        _require(args["source"] in ("google", "local"))
    if variant == "tasks":
        _require(len(args.get("query", "")) <= 200)
        _require(("on" in args) == (args.get("view") in ("due", "overdue")))
    if variant == "edit_task":
        _require(args.keys() & {"title", "notes", "scheduled", "deadline"})
    if variant == "calendars":
        _require(args.get("limit", 3) <= 3)
    try:
        for key in ("since", "before"):
            if key in args:
                values[key] = date.fromisoformat(args[key])
                _require(values[key].isoformat() == args[key])
        for key in ("on", "scheduled", "deadline"):
            if key in args:
                day(args[key])
        if "start" in args:
            zone = meeting_api.zone(args["time_zone"]) if "time_zone" in args else None
            values["start"] = _timestamp(args["start"], zone)
            if "end" in args:
                values["end"] = _timestamp(args["end"], zone)
                window(values, values["start"])
        if "first_hour" in args or "last_hour" in args:
            _require(args.get("first_hour", 24) < args.get("last_hour", 0))
    except (ValueError, OverflowError):
        raise Problem("invalid_arguments") from None
    return values
