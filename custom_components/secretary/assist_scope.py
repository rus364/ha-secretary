"""Complete an Assist request from the caller's own grants.

A read without a selection covers every source the caller may read. A proposal takes
its target from a handle or from the only possible choice. Each source still goes
through a separate, fully checked call. Nothing here grants access or picks between
several targets.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import time
from zoneinfo import ZoneInfo

from . import _providers, accounts, meeting_api
from .assist import (
    _Call, _account_aliases, _arguments, _calendar_operations, _pick, _preview, current_service,
)
from .assist_args import InvalidArguments, normalize_arguments
from .calendar_api import CalendarRef
from .planner import Problem, instant
from .tasks import TaskList

# A voice client gives up after about twenty seconds. Report a slow account instead.
_SOURCE_SECONDS = 14
_MAX_CALENDARS = 20
_REUSE_SECONDS = 300
_OUTAGES = (
    "unavailable", "denied", "no_access", "rate_limited", "partial", "stale",
    "contact_server", "calendar_plan", "mail_error",
)


async def run(hass, context, tool, args):
    """Run one validated request. Return its data and feature like a plain call."""
    tz = ZoneInfo(hass.config.time_zone)
    args = normalize_arguments(tool, args, tz, datetime.now(tz).date())
    values = _arguments(tool, args)
    scope = _Scope(hass, context, tz)
    return await scope.run(tool, args, values)


class _Scope:
    """Resolve names and handles for one caller, then combine plain calls."""

    def __init__(self, hass, context, tz):
        self.hass, self.context, self.tz = hass, context, tz
        self.user = getattr(context, "user_id", None)
        self.service = current_service(hass)
        self.calls = []
        self.missing = {}

    async def run(self, tool, args, values):
        if self.service is None or type(self.user) is not str or not self.user:
            raise Problem("no_access")
        self.settings = self.service.runtime_data
        method = {
            ("search", "calendars"): self.calendars, ("search", "agenda"): self.agenda,
            ("search", "contact"): self.contact, ("search", "mail"): self.mail,
            ("search", "lists"): self.lists, ("search", "tasks"): self.tasks,
            ("availability", None): self.availability,
        }.get((tool, args.get("kind")))
        if tool == "prepare":
            result = await self.prepare(args, values)
        elif method:
            result = await method(args, values), None
        else:
            result = await self.plain(tool, values)
        # Slower sources can finish long after the first one was checked.
        for call in self.calls:
            call.check(recovery=True)
        return result

    async def plain(self, tool, args, **options):
        call = _Call(self.hass, self.context, tool, args, **options)
        result = await call.run(tool)
        call.check()
        self.calls.append(call)
        return result

    async def one(self, tool, args, **options):
        return (await self.plain(tool, args, **options))[0]

    async def each(self, jobs):
        """Read independent sources together and name those that failed."""
        async def read(args):
            async with asyncio.timeout(_SOURCE_SECONDS):
                return await self.one("search", args)

        found = await asyncio.gather(*(read(args) for args in jobs.values()), return_exceptions=True)
        done, failed = {}, {}
        for key, result in zip(jobs, found, strict=True):
            if isinstance(result, Problem):
                failed[key] = result
            elif isinstance(result, Exception):
                failed[key] = Problem("unavailable")
            elif isinstance(result, BaseException):
                raise result
            else:
                done[key] = result
        if not done and failed:
            raise next(iter(failed.values()))
        return done, failed

    def failures(self, failed):
        """Name every account that is absent from the answer."""
        missing = {**self.missing, **{alias: str(err) for alias, err in failed.items()}}
        return {"not_checked": missing} if missing else {}

    # Accounts and handles

    def aliases(self, feature, *operations, propose=False):
        """List connected accounts where this caller may use the feature now."""
        found = []
        for alias, name in _account_aliases(self.settings).items():
            profile = self.settings.accounts[name]
            users = profile.proposers(feature) if propose else profile.readers(feature)
            if feature not in profile.features or self.user not in users:
                continue
            try:
                _, entry = accounts.connection(self.hass, name)
                runtime = entry.runtime_data
                if runtime._invalid or runtime.status in accounts.RENEW:
                    raise Problem("detached")
            except Problem:
                # An answer without this account must say so.
                if not propose and profile.connection:
                    self.missing[alias] = "no_access"
                continue
            if not operations or any(
                accounts.operation_available(
                    entry, op, recovery=True, retry_carddav=op == "contacts_read",
                ) for op in operations
            ):
                found.append(alias)
        return found

    def selected(self, args, feature, *operations):
        """Keep a named account, even if it fails later with a precise reason."""
        if "account" in args:
            return [args["account"]]
        if not (found := self.aliases(feature, *operations)):
            raise Problem("no_access")
        return found

    def name(self, alias):
        if (name := _account_aliases(self.settings).get(alias)) is None:
            raise Problem("no_access")
        return name

    def owner(self, kind, key):
        """Find the account that issued this handle to this caller."""
        for entry in _providers(self.hass, self.service):
            choice = entry.runtime_data.assist_choices.get(key)
            if (
                choice and choice.user == self.user and choice.kind == kind
                and choice.expires > time.monotonic()
            ):
                return self.alias(entry.data["profile"]), choice.value
        raise Problem("select_again")

    def alias(self, name):
        for alias, account in _account_aliases(self.settings).items():
            if account == name:
                return alias
        raise Problem("no_access")

    def handle(self, alias, via):
        """Give a calendar the same short-lived handle that listing would give it."""
        call = _Call(self.hass, self.context, "search", {"kind": "calendars", "account": alias})
        now = time.monotonic()
        for key, choice in call.primary.runtime.assist_choices.items():
            if (
                choice.user == self.user and choice.kind == "calendar" and choice.value == via
                and not choice.contact_only and choice.expires > now + _REUSE_SECONDS
            ):
                return key
        return call.remember("calendar", via)

    def readable(self, alias, operation="calendar_read"):
        """List the allowed calendars of one account whose events this caller may read."""
        name = self.name(alias)
        _, entry = accounts.connection(self.hass, name)
        profile = self.settings.accounts[name]
        if operation not in _calendar_operations(entry, profile, self.user, recovery=True):
            raise Problem("no_access")
        return [CalendarRef(name, calendar) for calendar in profile.calendars]

    # Reads

    async def calendars(self, args, values):
        if "account" in args:
            return await self.one("search", values)
        names = self.selected(args, "calendars")
        jobs = {name: {"kind": "calendars", "account": name} for name in names}
        done, failed = await self.each(jobs)
        items = [{"account": name, **item} for name, page in done.items() for item in page["items"]]
        more = [name for name, page in done.items() if "next_offset" in page]
        return {"items": items, **({"more_in": more} if more else {}), **self.failures(failed)}

    def selection(self, args):
        """Turn an account or nothing into calendar handles, grouped by account."""
        if "calendars" in args or "calendar" in args:
            keys = args.get("calendars") or (args["calendar"],)
            groups = {}
            for key in keys:
                groups.setdefault(self.owner("calendar", key)[0], []).append(key)
            if "account" in args and list(groups) != [args["account"]]:
                raise Problem("select_again")
            return groups
        groups = {
            alias: [self.handle(alias, via) for via in self.readable(alias)]
            for alias in self.selected(args, "calendars", "calendar_read")
        }
        if sum(map(len, groups.values())) > _MAX_CALENDARS:
            raise Problem("choose_calendar")
        if not any(groups.values()):
            raise Problem("no_access")
        return {alias: keys for alias, keys in groups.items() if keys}

    async def agenda(self, args, values):
        groups = self.selection(args)
        chosen = "calendars" in args or "calendar" in args
        base = _pick(values, "kind start end")
        paging = _pick(values, "offset limit")
        keys = [key for group in groups.values() for key in group]
        failed = {}
        if len(keys) == 1:
            page = await self.one("search", {
                **base, **paging, "account": next(iter(groups)), "calendar": keys[0],
            })
        elif chosen or len(groups) == 1:
            page = await self.one("search", {**base, **paging, "calendars": tuple(keys)})
        else:
            # Read the accounts side by side, then merge copies from the fresh results.
            done, failed = await self.each({
                alias: {**base, "limit": 1, "calendars": tuple(group)}
                for alias, group in groups.items()
            })
            keys = tuple(key for alias in done for key in groups[alias])
            page = await self.one(
                "search", {**base, **paging, "calendars": keys}, refresh=False,
            )
        accounts_of = {key: alias for alias, group in groups.items() for key in group}
        for item in page["items"]:
            copies = item.get("calendars", keys[:1])
            item["accounts"] = list(dict.fromkeys(accounts_of[key] for key in copies))
            if not chosen and len(copies) == 1:
                item.pop("calendars", None)
        return {**page, **self.failures(failed)}

    async def availability(self, args, values):
        groups = self.selection(args)
        base = _pick(values, "start end minutes people time_zone first_hour last_hour limit")
        if "people" in args:
            # Only the account that found the guests can ask for their availability.
            hosts = {self.owner("person", key)[0] for key in args["people"]}
            if len(hosts) != 1:
                raise InvalidArguments("Find all people in one account")
            host, = hosts
            if host not in groups:
                raise InvalidArguments("Find the people in an account of the selected calendars")
            groups = {host: groups[host], **groups}
        chosen = "calendars" in args or "calendar" in args

        async def openings(selected):
            keys = tuple(key for alias in selected for key in groups[alias])
            single = {"account": selected[0], "calendar": keys[0]}
            result = await self.one("availability", {
                **base, **(single if len(keys) == 1 else {"calendars": keys}),
            })
            if "calendars" not in args:
                result.pop("calendars", None)
            return {**result, "accounts": list(selected)}

        try:
            return {**await openings(list(groups)), **self.failures({})}
        except Problem as err:
            if chosen or len(groups) == 1 or str(err) not in _OUTAGES:
                raise
        # Find out which account is missing. The rest still gives a useful answer.
        done, failed = await self.each({
            alias: {
                "kind": "agenda", "limit": 1, "calendars": tuple(group),
                **_pick(values, "start end"),
            } for alias, group in groups.items()
        })
        if not failed or "people" in args and next(iter(groups)) not in done:
            raise Problem("unavailable")
        return {**await openings(list(done)), **self.failures(failed)}

    async def contact(self, args, values):
        source = args.get("source")
        if source == "email" or "calendar" in args and source:
            return await self.one("search", self.contact_target(args, values))
        if "@" in args["query"]:
            raise Problem("clarify_address")
        jobs = {}
        for alias in self.selected(args, "contacts", "contacts_read", "directory_read"):
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            profile = self.settings.accounts[name]
            if self.user not in profile.readers("contacts") or not profile.calendars:
                continue
            books = [
                kind for kind, op in (("contacts", "contacts_read"), ("directory", "directory_read"))
                if accounts.operation_available(entry, op, recovery=True, retry_carddav=True)
            ]
            via = CalendarRef(name, profile.default_calendar or profile.calendars[0])
            for kind in books if source not in books else (source,):
                jobs[alias, kind] = {
                    "kind": "contact", "account": alias, "calendar": self.handle(alias, via),
                    "source": kind, "query": args["query"],
                }
        if not jobs:
            raise Problem("no_access")
        return await self.people(jobs)

    def contact_target(self, args, values):
        """A literal address or an explicit book still belongs to one account."""
        if "calendar" in args:
            return {**values, "account": self.owner("calendar", args["calendar"])[0]}
        names = self.selected(args, "calendars", "calendar_read")
        if len(names) != 1:
            raise Choose("choose_account", self.choices(names))
        name = self.name(names[0])
        profile = self.settings.accounts[name]
        if not profile.calendars:
            raise Problem("no_access")
        via = CalendarRef(name, profile.default_calendar or profile.calendars[0])
        return {**values, "account": names[0], "calendar": self.handle(names[0], via)}

    async def people(self, jobs):
        """Combine address books. One address in several books is still one person."""
        async def look(args):
            try:
                async with asyncio.timeout(_SOURCE_SECONDS):
                    return await self.one("search", args)
            except TimeoutError:
                return Problem("unavailable")
            except Problem as err:
                return err

        found = await asyncio.gather(*map(look, jobs.values()))
        matches, names, unclear, failed = [], {}, None, {}
        for (alias, _), result in zip(jobs, found, strict=True):
            if not isinstance(result, Problem):
                if not any(m["email"] == result["email"] and m["account"] == alias for m in matches):
                    matches.append({"account": alias, **_pick(result, "person email")})
            elif str(result) == "unknown_person":
                names.update(dict.fromkeys(map(_preview, getattr(result, "names", ()))))
            elif str(result) in ("clarify_person", "clarify_address"):
                unclear = result
            else:
                failed[alias] = result
        addresses = {match["email"].lower() for match in matches}
        if unclear or len(addresses) > 1:
            if not matches:
                raise unclear
            return {"status": "clarify_person", "matches": matches, **self.failures(failed)}
        if matches:
            rest = {"matches": matches} if len(matches) > 1 else {}
            return {**matches[0], **rest, **self.failures(failed)}
        if len(failed) == len(jobs):
            raise next(iter(failed.values()))
        similar = {"suggestions": list(names)[:5]} if names else {}
        return {"status": "unknown_person", **similar, **self.failures(failed)}

    async def mail(self, args, values):
        if "account" in args:
            return await self.one("search", values)
        names = self.selected(args, "mail", "mail_read")
        done, failed = await self.each({name: {**values, "account": name} for name in names})
        result = {
            "count": sum(page["count"] for page in done.values()), "sampled": True,
            "counts": {name: page["count"] for name, page in done.items()},
        }
        if args.get("details"):
            items = [
                {"account": name, **item} for name, page in done.items() for item in page["items"]
            ]
            items.sort(key=lambda item: item["received"], reverse=True)
            result["items"] = items[:args.get("limit", 5)]
        return {**result, **self.failures(failed)}

    def task_sources(self, args):
        found = []
        for alias in self.selected(args, "tasks"):
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            sources = ["google"] if accounts.operation_available(
                entry, "tasks_read", recovery=True
            ) else []
            if self.settings.accounts[name].local_tasks:
                sources.append("local")
            found.extend(
                (alias, source) for source in sources if args.get("source", source) == source
            )
        if not found:
            raise Problem("no_access")
        return found

    async def lists(self, args, values):
        paging = _pick(values, "offset limit")
        if {"account", "source"} <= args.keys():
            return await self.one("search", values)
        done, failed = await self.each({
            key: {"kind": "lists", "account": key[0], "source": key[1], **paging}
            for key in self.task_sources(args)
        })
        items = [
            {"account": alias, "source": source, **item}
            for (alias, source), page in done.items() for item in page["items"]
        ]
        more = max((page.get("next_offset", 0) for page in done.values()), default=0)
        return {
            "items": items, **({"next_offset": more} if more else {}),
            **self.failures({alias: err for (alias, _), err in failed.items()}),
        }

    def task_target(self, key):
        alias, value = self.owner("list", key)
        return {"account": alias, "source": value.source, "task_list": key}

    async def tasks(self, args, values):
        if "task_list" in args:
            target = _consistent(args, self.task_target(args["task_list"]))
            return await self.one("search", {**values, **target})
        if args.get("offset"):
            raise InvalidArguments("Give a task_list to continue its pages")
        found = await self.lists(
            {"kind": "lists", **_pick(args, "account source"), "limit": 10},
            {"kind": "lists", **_pick(args, "account source"), "limit": 10},
        )
        lists = {item["task_list"]: item for item in found["items"]}
        done, failed = await self.each({
            key: {**_pick(values, "kind query view on"), "limit": 10, **self.task_target(key)}
            for key in lists
        }) if lists else ({}, {})
        rows = [
            {**_pick({**lists[key], **self.task_target(key)}, "account untrusted_label"), **item}
            for key, page in done.items() for item in page["items"]
        ]
        rows.sort(key=lambda row: row["deadline"] or row["scheduled"] or "9")
        limit = args.get("limit", 5)
        more = len(rows) > limit or any("next_offset" in page for page in done.values())
        missing = {
            **found.get("not_checked", {}),
            **{self.task_target(key)["account"]: str(err) for key, err in failed.items()},
        }
        return {
            "items": rows[:limit], **({"more": True} if more else {}),
            **({"not_checked": missing} if missing else {}),
        }

    # Proposals

    def choices(self, names):
        found = []
        for alias in names:
            profile = self.settings.accounts[self.name(alias)]
            hint = _preview(profile.hint) if profile.hint else ""
            found.append({"account": alias, **({"hint": hint} if hint else {})})
        return found

    def proposer(self, args, feature, *operations):
        """Use the named account or the only one that accepts such proposals."""
        if "account" in args:
            return args["account"]
        names = self.aliases(feature, *operations, propose=True)
        if not names:
            raise Problem("no_access")
        if len(names) > 1:
            raise Choose("choose_account", self.choices(names))
        return names[0]

    async def prepare(self, args, values):
        action = args["action"]
        try:
            if action == "send":
                target = {"account": self.proposer(args, "mail", "mail_send")}
            elif action == "reply":
                target = {"account": self.owner("mail", args["message"])[0]}
            elif action.endswith("_task"):
                target = await self.task_proposal(args)
            else:
                target = await self.meeting(args, values)
        except Choose as choose:
            return {"status": str(choose), "choices": choose.choices}, None
        return await self.plain("prepare", {**values, **_consistent(args, target)})

    async def meeting(self, args, values):
        extra = {}
        if "event" in args:
            alias, (via, _, original, _) = self.owner("event", args["event"])
            extra["scope"] = args.get("scope", "instance" if original else "single")
            calendar = args.get("calendar") or self.handle(alias, via)
        elif "calendar" in args:
            calendar = args["calendar"]
            alias = self.owner("calendar", calendar)[0]
        else:
            if "people" in args:
                hosts = {self.owner("person", key)[0] for key in args["people"]}
                if len(hosts) != 1:
                    raise InvalidArguments("Find all people in one account")
                alias, = hosts
                if args.get("account", alias) != alias:
                    raise InvalidArguments("Find the people in the account of the calendar")
            else:
                alias = self.proposer(args, "calendars", "calendar_write")
            calendar = await self.calendar_for(alias)
        provider = self.settings.accounts[self.name(alias)].provider
        extra["notification"] = args.get(
            "notification", "all" if provider == "google" else "provider"
        )
        if "start" in args and "time_zone" not in args:
            zone = self.hass.config.time_zone
            extra["time_zone"] = zone
            extra["start"] = instant(values["start"]).astimezone(meeting_api.zone(zone))
        return {"account": alias, "calendar": calendar, **extra}

    async def calendar_for(self, alias):
        """Use the default calendar or the only one. Never guess between several."""
        refs = self.readable(alias)
        profile = self.settings.accounts[self.name(alias)]
        if profile.default_calendar:
            refs = [via for via in refs if via.calendar == profile.default_calendar]
        if len(refs) == 1:
            return self.handle(alias, refs[0])
        page = await self.one("search", {"kind": "calendars", "account": alias, "limit": 10})
        raise Choose("choose_calendar", [{"account": alias, **item} for item in page["items"]])

    async def task_proposal(self, args):
        if "task" in args:
            alias, (source, list_id, _, _) = self.owner("task", args["task"])
            if "task_list" in args:
                return self.task_target(args["task_list"])
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            call = _Call(self.hass, self.context, "search", {
                "kind": "lists", "account": alias, "source": source,
            })
            target = TaskList(name, entry.data["binding"], source, list_id, "")
            return {"account": alias, "source": source, "task_list": call.remember("list", target)}
        if "task_list" in args:
            return self.task_target(args["task_list"])
        alias = self.proposer(args, "tasks")
        found = await self.lists(
            {"kind": "lists", "account": alias, **_pick(args, "source"), "limit": 10},
            {"kind": "lists", "account": alias, **_pick(args, "source"), "limit": 10},
        )
        keys = [item["task_list"] for item in found["items"]]
        default = self.settings.accounts[self.name(alias)].default_task_list
        chosen = [key for key in keys if self.owner("list", key)[1].list_id == default]
        if len(chosen or keys) == 1 and "not_checked" not in found:
            return self.task_target((chosen or keys)[0])
        if not keys:
            raise Problem("unavailable")
        raise Choose("choose_list", [
            {"account": alias, **item} for item in found["items"]
        ])


class Choose(Problem):
    """Several targets fit. Return them, so the agent can ask one exact question."""

    def __init__(self, code, choices):
        super().__init__(code)
        self.choices = choices


def _consistent(args, target):
    """A handle already names its account. A different one in the request is a mistake."""
    if any(args.get(key, target[key]) != target[key] for key in ("account", "source") if key in target):
        raise Problem("select_again")
    return target
