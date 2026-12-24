"""The flat Assist/MCP fields and the stricter per-operation contracts."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import re
from unicodedata import normalize

from . import meeting_api, schedule, watch
from .contact_fields import MAX_ENTRIES, NAMES, SINGLE, entry_value, note_text, text
from .contact_review import EDIT_FIELDS, ENTRY_EDITS
from .mail_model import mailbox
from .planner import Problem, literal_address, window
from .task_data import day

# Common fields are required by the transport. Additional requirements depend
# on the selected operation and are enforced even for direct Tool calls.
COMMON = {
    "search": "kind",
    "availability": "start end minutes",
    "prepare": "action",
    "status": "",
    "watch": "operation",
}
_SEARCH = {
    "profiles": ("", "offset limit"),
    "calendars": ("", "account offset limit people"),
    "contact": ("query", "account calendar source confirmed_email details"),
    "agenda": ("start end", "account calendar calendars query offset limit"),
    "lists": ("", "account source offset limit"),
    "tasks": ("", "account source task_list query view on offset limit"),
    "mail": ("", "account sender topic since before unread limit details"),
    "message": ("message", "account"),
}
# Public draft fields and their stored counterparts. Computed values use None.
_MEETING_FIELDS = {
    "start": "start", "minutes": None, "time_zone": "time_zone", "notification": None,
}
_TASK_FIELDS = {"title": "title", "notes": "content", "scheduled": "scheduled", "deadline": "deadline"}
CONTACT_ARRAYS = tuple(ENTRY_EDITS.values())
CONTACT_ADD = tuple(name for name in CONTACT_ARRAYS if name.startswith("add_"))
CONTACT_FIELDS = (*SINGLE, *CONTACT_ARRAYS)
CONTACT_ALIASES = {
    **ENTRY_EDITS, "name": "display_name", "company": "organization",
    "email": "add_emails", "emails": "add_emails", "phone": "add_phones", "phones": "add_phones",
    "first_name": "given_name", "last_name": "family_name", "title": "job_title", "notes": "note",
}
CONTACT_ACTIONS = ("create_contact", "edit_contact", "delete_contact")
REVISION_FIELDS = {
    "create": {
        **_MEETING_FIELDS, "title": "title", "location": "content",
        "people": "attendees", "calendar": None, "account": None,
    },
    "reschedule": _MEETING_FIELDS,
    "send": {"to": None, "cc": None, "bcc": None, "subject": "title", "body": "content"},
    "reply": {"recipient": None, "cc": None, "bcc": None, "body": "content"},
    "create_task": _TASK_FIELDS,
    "edit_task": _TASK_FIELDS,
    "create_contact": dict.fromkeys(EDIT_FIELDS),
    "edit_contact": dict.fromkeys(EDIT_FIELDS),
}
_REVISABLE = frozenset().union(*REVISION_FIELDS.values())
REVIEW_ACTIONS = ("revise", "withdraw")
_PREPARE = {
    "create": (
        "title start minutes", "account calendar notification time_zone location people guest_name",
    ),
    "reschedule": (
        "event start minutes", "account calendar notification scope time_zone",
    ),
    **{action: ("event", "account calendar notification scope")
       for action in ("cancel", *meeting_api.RESPONSES)},
    "send": ("to subject body", "account cc bcc guest_name"),
    "reply": ("message recipient body", "account cc bcc guest_name"),
    "create_task": ("title", "account source task_list notes scheduled deadline"),
    "edit_task": ("task", "account source task_list title notes scheduled deadline"),
    "complete_task": ("task", "account source task_list"),
    "delete_task": ("task", "account source task_list"),
    "create_contact": ("", " ".join(("account", "address_book", *SINGLE, *CONTACT_ADD))),
    "edit_contact": ("contact", " ".join(("account", *CONTACT_FIELDS))),
    "delete_contact": ("contact", "account"),
    "revise": ("request", " ".join(sorted(_REVISABLE.union(CONTACT_ARRAYS)))),
    "withdraw": ("request", ""),
}
_WATCH = {
    "list": ("", ""),
    "recent": ("", ""),
    "handoff": ("text", ""),
    "add": ("text schedule", "paused"),
    "change": ("task", "text schedule paused"),
    "remove": ("task", ""),
    "set_wishes": ("wishes", ""),
    "undo": ("", ""),
}
_SELECTORS = {"search": "kind", "prepare": "action", "watch": "operation"}
VARIANTS = {
    "search": _SEARCH,
    "availability": {None: (
        "", "account calendar calendars people time_zone first_hour last_hour limit"
    )},
    "prepare": _PREPARE,
    "status": {None: ("", "request offset")},
    "watch": _WATCH,
}
CHOICES = {
    "kind": tuple(_SEARCH),
    "action": tuple(_PREPARE),
    "operation": tuple(_WATCH),
    "source": ("google", "local", "contacts", "directory", "email"),
    "view": ("open", "done", "all", "due", "overdue"),
    "scope": ("single", "instance"),
    "notification": ("all", "provider"),
}
NUMBERS = {
    "offset": (0, 10000), "limit": (1, 10), "minutes": (1, 1440),
    "first_hour": (0, 23), "last_hour": (1, 24),
}
FLAGS = ("details", "unread", "paused")
HANDLE_LISTS = ("people", "calendars")
ARRAYS = ("to", "cc", "bcc", *HANDLE_LISTS)
HANDLES = ("calendar", "event", "task_list", "task", "message", "request", "contact", "address_book")
LENGTHS = {
    "account": 128, "query": 254, "topic": 80, "subject": 200,
    "body": 3200, "title": 1024, "notes": 8192, "location": 1024,
    "time_zone": 128, "start": 25, "end": 25,
    "wishes": watch.MAX_WISHES, "text": watch.MAX_TEXT, "schedule": schedule.MAX_LENGTH,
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
    if tool == "prepare":
        names.update(CONTACT_ALIASES)
    return sorted(names)


# Paging and preview switches never change what a request means.
_IGNORABLE = ("limit", "offset", "details", "time_zone")
_CLEARABLE = ("location", "notes", "scheduled", "deadline", *SINGLE)
_REVISION_DEFAULTS = ("calendar", "time_zone", "notification")


class InvalidArguments(Problem):
    """Name the fields to fix. The hint never repeats a supplied value."""

    def __init__(self, hint=""):
        super().__init__("invalid_arguments")
        self.hint = hint


def _require(condition, hint=""):
    if not condition:
        raise InvalidArguments(hint)


def normalize_arguments(tool, args, tz, today):
    """Drop fields that say nothing and give local times their zone.

    Agents fill optional fields with blanks and send paging everywhere. Anything that
    could change the meaning of a request still fails validation.
    """
    if type(args) is not dict:
        return args
    selector = _SELECTORS.get(tool)
    variant = args.get(selector) if selector else None
    known = VARIANTS.get(tool, {}).get(variant) if type(variant) in (str, type(None)) else None
    if known is None:
        return args
    allowed = {selector, *COMMON[tool].split(), *known[0].split(), *known[1].split()}
    fields = {}
    for name, value in args.items():
        if variant in CONTACT_ACTIONS or variant == "revise" and name not in _REVISABLE:
            canonical = CONTACT_ALIASES.get(name, name)
            if canonical != name and canonical in args and value is not None:
                raise InvalidArguments(f"Use only {canonical} for this contact field")
            if canonical in fields and value is not None:
                raise InvalidArguments(f"Use only {canonical} for this contact field")
            name = canonical
        if value is None or variant not in REVIEW_ACTIONS and name not in allowed and (
            name in _IGNORABLE or name == "query" and variant in ("profiles", "calendars", "lists")
        ):
            continue
        if tool == "status" and name == "offset" and args.get("request"):
            continue
        if name in ("body", "notes", "wishes", "text", "schedule", *EDIT_FIELDS, *CONTACT_ARRAYS):
            pass
        elif type(value) is str:
            value = value.strip()
        if variant in REVIEW_ACTIONS:
            if value == "" and variant == "revise" and name in ("cc", "bcc", "people"):
                value = []
        elif value == "" and not (
            tool == "prepare" and name in _CLEARABLE
            or tool == "watch" and name in ("wishes", "text", "schedule") and name in allowed
        ):
            continue
        if value == [] and name in (*ARRAYS, *CONTACT_ARRAYS) and variant not in REVIEW_ACTIONS:
            continue
        if name == "limit" and type(value) is int and value > 0:
            value = min(value, 3 if variant == "calendars" else NUMBERS["limit"][1])
        fields[name] = value
    if variant in REVIEW_ACTIONS:
        return fields
    if variant == "contact" and "confirmed_email" in fields:
        fields.setdefault("source", "email")
    zone = args.get("time_zone")
    zone = zone.strip() if type(zone) is str else zone
    local = 0
    for name in ("start", "end"):
        if type(value := fields.get(name)) is str and name in allowed:
            fields[name] = _localized(value, zone or None, tz, name)
            local += fields[name] != value and not re.search(r"(?:Z|[+-][0-9]{2}:[0-9]{2})$", value)
    if fields.get("start") == fields.get("end") and re.fullmatch(_DATE, str(args.get("end"))):
        # One plain day given as both ends means that whole day.
        end = datetime.fromisoformat(fields["end"]).replace(tzinfo=None) + timedelta(days=1)
        fields["end"] = _localized(end.isoformat(), zone or None, tz, "end")
    if tool == "availability" and local == 2 and "time_zone" not in fields:
        # Working hours follow the local clock even if it changes within the range.
        # A zone from YAML settings has its own string type.
        fields["time_zone"] = str(tz.key)
    if variant == "tasks" and fields.get("view") in ("due", "overdue"):
        fields.setdefault("on", today.isoformat())
    return fields


_DATE = "[0-9]{4}-[0-9]{2}-[0-9]{2}"


def _localized(value, name, tz, field):
    """Read a date or a time without an offset as local time."""
    if re.fullmatch(_DATE + " [0-9]{2}:.*", value):
        value = value.replace(" ", "T", 1)
    if not re.fullmatch(_DATE + r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?", value):
        return value
    try:
        zone = meeting_api.zone(name) if type(name) is str else tz
        stamp = datetime.fromisoformat(value).replace(tzinfo=zone)
        actual = stamp.astimezone(UTC).astimezone(zone)
    except (Problem, ValueError, OverflowError):
        return value
    if "T" in value and actual.replace(tzinfo=None) != stamp.replace(tzinfo=None):
        raise _hinted("bad_interval", f"The clock skips this time: {field}")
    return stamp.isoformat()


def _hinted(code, hint):
    err = Problem(code)
    err.hint = hint
    return err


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


def _value(name, value, variant):
    """Check one field alone and return its immutable form."""
    if (variant == "revise" and name in EDIT_FIELDS) or (variant in CONTACT_ACTIONS and name in SINGLE):
        if name == "note":
            return note_text(value)
        value = text(value)
        _require(name in SINGLE or bool(value.strip()))
        return value
    if name in CONTACT_ARRAYS:
        items = [value] if type(value) is str else value
        _require(type(items) is list and 1 <= len(items) <= MAX_ENTRIES)
        field = name.split("_", 1)[1]
        entries = []
        for item in items:
            item = text(item)
            _require(bool(item.strip()))
            entries.append(entry_value(field, item) if name.startswith("add_") else item)
        _require(len(set(entries)) == len(entries))
        return tuple(entries)
    if variant == "revise" and value == "" and name in (*_CLEARABLE, *_REVISION_DEFAULTS):
        return value
    if name in ("wishes", "text"):
        return watch.checked_text(name, value)
    if name == "schedule":
        # Notebook edits parse and canonicalize the schedule before saving.
        if type(value) is not str or len(value) > LENGTHS[name]:
            raise _hinted("invalid_schedule", "Use a schedule of at most 254 characters")
    elif name in FLAGS:
        _require(type(value) is bool)
    elif name in NUMBERS:
        low, high = NUMBERS[name]
        _require(type(value) is int and low <= value <= high)
    elif name in ARRAYS:
        minimum = 0 if (
            name == "people" and variant == "create"
            or variant == "revise" and name in ("people", "cc", "bcc")
        ) else 1
        maximum = 25 if variant == "revise" and name == "people" else 5 if name in HANDLE_LISTS else 10
        _require(type(value) is list and minimum <= len(value) <= maximum)
        for item in value:
            if name == "people" and type(item) is str and "@" in item:
                try:
                    literal_address(item)
                except Problem as err:
                    raise _hinted(str(err), "Invalid value: people") from None
            else:
                _string(name, item)
            if name not in HANDLE_LISTS:
                _mailbox(name, item)
        _require(len(set(value)) == len(value))
        return tuple(value)
    else:
        _string(name, value)
        if name == "recipient":
            _mailbox(name, value)
    return value


def _mailbox(name, value):
    try:
        mailbox(value)
    except Problem as err:
        raise _hinted(str(err), f"Invalid value: {name}") from None


def _timestamp(value, zone, field):
    hint = f"Invalid value: {field}, use an ISO date or time"
    _require(re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ), hint)
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidArguments(hint) from None
    if zone:
        here = stamp.astimezone(zone)
        if here.utcoffset() != stamp.utcoffset():
            raise Problem("bad_interval")
        return here
    return stamp


def named_zone(name):
    hint = "Invalid value: time_zone, use an IANA name such as Europe/Paris"
    try:
        _string("time_zone", name)
        return meeting_api.zone(name)
    except Problem as err:
        raise _hinted(str(err), hint) from None


def validate(tool: str, args: dict) -> dict:
    """Bound depth, width and scalar sizes before parsing or calling an adapter."""
    _require(tool in COMMON and type(args) is dict and len(args) <= 16)
    _require(all(type(key) is str and len(key) <= 32 for key in args))
    selector = _SELECTORS.get(tool)
    variant = args.get(selector)
    if selector:
        _require(selector in args, f"Missing: {selector}")
        _require(type(variant) is str and variant in CHOICES[selector], f"Invalid value: {selector}")
    required, optional = VARIANTS[tool][variant]
    required = set(required.split() + COMMON[tool].split())
    allowed = required.union(optional.split())
    problems = []
    if missing := sorted(required - args.keys()):
        problems.append("Missing: " + ", ".join(missing))
    if extra := sorted(args.keys() - allowed):
        known = set(fields(tool))
        problems.append("Not used here: " + ", ".join(
            name if name in known or re.fullmatch("[A-Za-z][A-Za-z0-9_]*", name) else "unknown field"
            for name in extra
        ))
        if variant == "create" and args.keys() & {"to", "cc", "query", "email", "confirmed_email"}:
            problems.append("Put guest addresses or person handles in people")
        if variant in CONTACT_ACTIONS:
            if variant == "create_contact" and any(name.startswith("remove_") for name in extra):
                problems.append("Use add_emails or add_phones to put entries on a new contact")
            elif variant == "delete_contact":
                problems.append("Use contact to select the card, or edit_contact to change fields")
            else:
                problems.append("Use given_name, family_name, display_name, nickname, organization, "
                                "job_title, note, add_emails, add_phones, remove_emails or remove_phones")
    _require(not problems, ". ".join(problems))
    values = {}
    for name, value in args.items():
        try:
            values[name] = _value(name, value, variant)
        except Problem as err:
            if str(err) != "invalid_arguments" and name not in CONTACT_FIELDS:
                raise
            hint = f"Invalid value: {name}"
            if name in CONTACT_ARRAYS:
                hint += f". Use {name} with one value or a list of valid values"
            raise InvalidArguments(hint) from None

    if variant == "agenda" or tool == "availability":
        _require(
            "calendars" not in args or not args.keys() & {"account", "calendar"},
            "Use calendars without account and calendar",
        )
    if variant == "contact":
        source = args.get("source")
        _require(source in (None, "contacts", "directory", "email"), "Invalid value: source")
        _require(
            ("confirmed_email" in args) == (source == "email"),
            "confirmed_email goes with source email only",
        )
    elif "source" in args:
        _require(args["source"] in ("google", "local"), "Invalid value: source")
    if variant in ("tasks", "agenda"):
        _require(len(args.get("query", "")) <= 200, "Invalid value: query")
    if variant == "tasks":
        _require(
            ("on" in args) == (args.get("view") in ("due", "overdue")),
            "on goes with view due or overdue only",
        )
    if variant == "edit_task":
        _require(
            args.keys() & {"title", "notes", "scheduled", "deadline"},
            "Missing: title, notes, scheduled or deadline",
        )
    if variant in ("create_contact", "edit_contact"):
        _require(args.keys() & set(CONTACT_FIELDS),
                 "Supply contact fields such as display_name, add_emails or add_phones")
    if variant == "create_contact":
        _require(any(args.get(name) for name in NAMES),
                 "Supply display_name or given_name. For a company use its name as display_name")
    if variant == "revise":
        _require(args.keys() & _REVISABLE.union(CONTACT_ARRAYS), "Supply at least one field to change")
        if args.get("time_zone"):
            named_zone(args["time_zone"])
    if tool == "watch" and variant == "change":
        _require(args.keys() & {"text", "schedule", "paused"}, "Missing: text, schedule or paused")
    if variant == "calendars":
        _require(args.get("limit", 3) <= 3, "Invalid value: limit")
    for key in ("since", "before"):
        if key in args:
            try:
                values[key] = date.fromisoformat(args[key])
            except ValueError:
                values[key] = None
            _require(
                values[key] and values[key].isoformat() == args[key],
                f"Invalid value: {key}, use YYYY-MM-DD",
            )
    for key in ("on", "scheduled", "deadline"):
        if key in args:
            try:
                day(args[key])
            except Problem as err:
                err.hint = f"Invalid value: {key}, use YYYY-MM-DD"
                raise
    try:
        if "start" in args and variant != "revise":
            zone = named_zone(args["time_zone"]) if "time_zone" in args else None
            values["start"] = _timestamp(args["start"], zone, "start")
            if "end" in args:
                values["end"] = _timestamp(args["end"], zone, "end")
                window(values, values["start"])
        if "first_hour" in args or "last_hour" in args:
            _require(
                args.get("first_hour", 24) < args.get("last_hour", 0),
                "Give first_hour and a later last_hour together",
            )
    except (ValueError, OverflowError):
        raise InvalidArguments("Invalid date or time") from None
    return values
