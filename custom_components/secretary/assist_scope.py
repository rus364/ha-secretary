"""Complete an Assist request from the caller's own grants.

A read without a selection covers every source the caller may read. A proposal
uses an explicit target or a calendar selected from eligible sources.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import json
import re
import time
from zoneinfo import ZoneInfo

from . import _providers, accounts, meeting_api, people, task_data, watch
from .assist import (
    _ERRORS, _Call, _account_aliases, _arguments, _calendar_operations, _page, _person_choice, _pick, _preview,
    _profile_features, current_service,
)
from .approvals import status_key
from .assist_args import (
    CONTACT_ACTIONS, CONTACT_ALIASES, HANDLES, REVIEW_ACTIONS, REVISION_FIELDS, InvalidArguments,
    _hinted, _localized, _timestamp,
    account_alias, normalize_arguments,
)
from .calendar_api import CalendarRef
from .contact_review import ENTRY_EDITS, revise_contact, visible_values
from .mail_model import MAIL_REPLY, Recipients, body, draft_targets, draft_values, subject
from .meetings import _duration
from .planner import Problem, address, folded, instant, literal_address, merge, provider_datetime
from .providers import organizer_key
from .review import request_action
from .tasks import TaskList
from .telegram import all_reviews, get_reviews

# A voice client gives up after about twenty seconds. Report a slow account instead.
_SOURCE_SECONDS = 14
_MAX_LISTS = 40
_ALL_SLOTS = 10000
_REUSE_SECONDS = 300
_OUTAGES = (
    "unavailable", "rate_limited", "partial", "stale", "denied", "no_access",
    "calendar_plan", "contact_server", "invalid_response",
)
_NOT_FOUND = ("unknown_person", "clarify_person", "clarify_address")
_PENDING_LIMIT = 5
_CONTACT_BYTES = 10000
_PUBLIC_MAIL = frozenset("""
    163.com aol.com gmail.com gmx.com googlemail.com hotmail.com icloud.com live.com
    mail.com mail.ru me.com msn.com outlook.com pm.me proton.me protonmail.com qq.com
    yahoo.com yandex.com yandex.ru ya.ru
""".split())


async def run(
    hass, context, tool, args, *, seconds=None, calls=None, watch_read=False, watch_edit=None,
    watch_handoff=None, replied_request=None, revision_saved=None, today=None,
):
    """Run one validated request. Return its data and feature like a plain call.

    A caller that holds the answer back can shorten the time for each source and
    collect the finished calls to check them again. The Watch snapshot accepts
    an empty section without grants and keeps private identities for digests.
    Assist and Telegram turns can require confirmation for validated notebook edits.
    A queued chat turn passes the local date of its message as today.
    """
    tz = ZoneInfo(hass.config.time_zone)
    if tool == "watch":
        return await _watch(hass, context, args, tz, watch_edit, watch_handoff), "watch"
    args = normalize_arguments(tool, args, tz, today or datetime.now(tz).date())
    values = _arguments(tool, args)
    scope = _Scope(hass, context, tz, seconds or _SOURCE_SECONDS, watch_read=watch_read)
    result = await scope.run(tool, args, values, replied_request=replied_request, revision_saved=revision_saved)
    if calls is not None:
        calls.extend(scope.calls)
    return result


async def replied_review(hass, context, message_id=None, *, handle=None):
    """Resolve the card, edit prompt or previous turn to the current private draft."""
    reviews = get_reviews(hass, owner_id=context.user_id)
    if reviews is None:
        return {}, None
    tz = ZoneInfo(hass.config.time_zone)
    scope = _Scope(hass, context, tz, _SOURCE_SECONDS)
    if scope.service is None:
        return {}, None
    linked = await reviews.replied_request(context.user_id, message_id, handle=handle)
    if linked is None:
        return {}, None
    status, request, field = linked
    if request is None or current_service(hass) is not scope.service:
        return {"replied_request": {"status": "revision_stale"}}, None
    scope.settings = scope.service.runtime_data
    linked = scope.describe_review(request, status)
    # The status already tells whether the request is current. A date invites the model to judge it again.
    linked.pop("expires")
    payload = {"replied_request": linked}
    if field is not None:
        payload["prompt_field"] = field
    return payload, request


async def _watch(hass, context, args, tz, watch_edit, watch_handoff):
    user = getattr(context, "user_id", None)
    service = current_service(hass)
    runtime = watch.get_runtime(hass)
    if not service or not runtime or runtime.entry is not service:
        raise Problem("no_access")
    book = await runtime.async_notebook_for(user)
    if current_service(hass) is not service:
        raise Problem("no_access")
    values = _arguments("watch", normalize_arguments("watch", args, tz, datetime.now(tz).date()))
    operation = values.pop("operation")
    if operation == "handoff":
        if watch_handoff is None:
            raise Problem("no_access")
        return await watch_handoff(book, **values)
    if operation == "list":
        data = await book.async_read(caller=user)
        return {"wishes": data["wishes"], "tasks": data["tasks"]}
    if operation == "recent":
        if user != book.owner:
            raise Problem("no_access")
        data = await book.async_read(caller=user)
        return {"reports": runtime.runner.recent(user, data["state"], 20)}
    if watch_edit is not None:
        return await watch_edit(book, operation, **values)
    return await book.async_edit(operation, caller=user, **values)


class _Scope:
    """Resolve names and handles for one caller, then combine plain calls."""

    def __init__(self, hass, context, tz, seconds, *, watch_read=False):
        self.hass, self.context, self.tz = hass, context, tz
        # All steps of a request share the time that a voice client waits.
        self.deadline = asyncio.get_running_loop().time() + seconds
        self.user = getattr(context, "user_id", None)
        self.service = current_service(hass)
        self.calls = []
        self.missing = {}
        self.watch_read = watch_read

    async def run(self, tool, args, values, *, replied_request=None, revision_saved=None):
        if self.service is None or type(self.user) is not str or not self.user:
            raise Problem("no_access")
        await accounts.active_user(self.hass, self.user)
        if current_service(self.hass) is not self.service:
            raise Problem("no_access")
        self.settings = self.service.runtime_data
        if "account" in args:
            contact = args.get("action") in CONTACT_ACTIONS or (
                args.get("kind") == "contact" and args.get("source") != "email"
            )
            account = self.resolve_account(
                args["account"], has_selection=bool(args.keys() & HANDLES),
                feature="contacts" if contact else None,
            )
            args, values = {**args, "account": account}, {**values, "account": account}
        method = {
            ("search", "calendars"): self.calendars, ("search", "agenda"): self.agenda,
            ("search", "contact"): self.contact, ("search", "mail"): self.mail,
            ("search", "message"): self.message,
            ("search", "lists"): self.lists, ("search", "tasks"): self.tasks,
            ("availability", None): self.availability,
        }.get((tool, args.get("kind")))
        try:
            if tool == "prepare" and values["action"] in REVIEW_ACTIONS:
                result = await self.change_review(values, replied_request, revision_saved)
            elif tool == "prepare":
                result = await self.prepare(args, values)
            elif tool == "status" and "request" not in values:
                result = await self.pending_reviews(values.get("offset", 0)), "pending_reviews"
            elif method:
                result = await method(args, values), None
            else:
                result = await self.plain(tool, values)
        except Choose as choose:
            result = {
                "status": str(choose), "choices": choose.choices, **self.failures(choose.failed), **choose.notes,
            }, None
        # Slower sources can finish long after the first one was checked.
        for call in self.calls:
            call.check(recovery=True)
        return result

    async def perform(self, tool, args, **options):
        call = _Call(self.hass, self.context, tool, args, watch_read=self.watch_read, **options)
        try:
            result = await call.run(tool)
        except Problem as err:
            if str(err) in _NOT_FOUND:
                # Even a miss tells something about the address book.
                self.calls.append(call)
            raise
        call.check()
        self.calls.append(call)
        return call, result

    async def plain(self, tool, args, **options):
        return (await self.perform(tool, args, **options))[1]

    async def one(self, tool, args, **options):
        return (await self.plain(tool, args, **options))[0]

    async def each(self, jobs, *, strict=False, partial=False):
        """Read independent sources together and name those that failed.

        An error is raised for any failure if strict, for none if partial and
        otherwise only if nothing succeeded.
        """
        async def read(job):
            tool, args, options = job if type(job) is tuple else ("search", job, {})
            async with asyncio.timeout_at(self.deadline):
                return await self.perform(tool, args, **options)

        found = await asyncio.gather(*map(read, jobs.values()), return_exceptions=True)
        done, failed = {}, {}
        for key, result in zip(jobs, found, strict=True):
            if isinstance(result, Problem):
                failed[key] = result
            elif isinstance(result, Exception):
                failed[key] = Problem("unavailable")
            elif isinstance(result, BaseException):
                raise result
            else:
                call, (data, _) = result
                try:
                    # This account may have lost its access while a slower one was read.
                    call.check(recovery=True)
                except Problem as err:
                    self.calls.remove(call)
                    failed[key] = err
                else:
                    done[key] = data
        if failed and not partial and (strict or not done):
            raise next(iter(failed.values()))
        return done, failed

    def lost(self):
        """Forget task sources that lost access since. Their rows must go too."""
        names = set()
        for call in self.calls:
            try:
                call.check(recovery=True)
            except Problem:
                names.add((call.args["account"], call.args["source"]))
        self.calls = [
            call for call in self.calls
            if (call.args["account"], call.args["source"]) not in names
        ]
        return names

    def failures(self, failed):
        """Name every account that is absent from the answer."""
        missing = dict(self.missing)
        for alias, err in failed.items():
            code = str(err)
            missing[alias] = code if code in _ERRORS else "unavailable"
        return {"not_checked": missing} if missing else {}

    # Accounts and handles

    def resolve_account(self, requested, *, has_selection, feature=None):
        """Prefer exact names, then look for a unique inflection or profile hint."""
        aliases = _account_aliases(self.settings)
        if requested in aliases:
            return requested

        normalized = folded(requested)
        exact = [alias for alias in aliases if folded(alias) == normalized]
        if len(exact) == 1:
            return exact[0]

        visible, hints = [], {}
        for alias, name in aliases.items():
            try:
                _, entry = accounts.connection(self.hass, name)
            except Problem:
                continue
            features = _profile_features(self.settings, name, entry, self.user)
            if features and (feature is None or feature in features):
                visible.append(alias)
                hints[alias] = folded(self.settings.accounts[name].hint)

        words = normalized.split()

        def matches(alias):
            parts = folded(alias).split()
            if len(words) != len(parts):
                return False
            for word, part in zip(words, parts, strict=True):
                length = max(3, max(len(word), len(part)) - 3)
                if word[:length] != part[:length]:
                    return False
            return True

        found = [alias for alias in visible if alias in exact] if exact else [
            alias for alias in visible if matches(alias)
        ]
        if not found:
            found = [
                alias for alias, hint in hints.items()
                if normalized == hint or (len(words) == 1 and normalized in re.findall(r"\w+", hint))
            ]
        if len(found) == 1:
            return found[0]
        known = found or any(requested == account_alias(name) for name in self.settings.accounts)
        code = ("select_again" if has_selection else "no_access") if known else "unknown_account"
        err = _hinted(code, "Available accounts: " + (", ".join(visible) or "none"))
        if not known:
            err.choices = self.choices(visible)
        raise err

    def aliases(self, feature, *operations, propose=False, proposer=None, owner=None):
        """List connected accounts where this caller may use the feature now.

        A read needs any of the operations, a proposal needs all of them.
        """
        found = []
        for alias, name in _account_aliases(self.settings).items():
            profile = self.settings.accounts[name]
            if owner is not None and profile.owner_id != owner:
                continue
            users = profile.proposers(feature) if propose else profile.readers(feature)
            if feature not in profile.features or (proposer or self.user) not in users:
                continue
            # Only a new message can be proposed without reading anything first.
            if propose and feature != "mail" and (
                self.user not in profile.readers(feature) or (proposer and proposer not in profile.readers(feature))
            ):
                continue
            if feature == "calendars" and not profile.calendars:
                continue
            if propose and not self.reviewed(name, feature):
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
            if not operations or (all if propose else any)(
                accounts.operation_available(
                    entry, op, recovery=True, retry_carddav=op in ("contacts_read", "contacts_write"),
                ) for op in operations
            ):
                found.append(alias)
            elif not propose and any(op in entry.data["operations"] for op in operations):
                # The user chose this operation, but its last check failed.
                self.missing[alias] = "no_access"
        return found

    def reviewed(self, name, feature):
        """A proposal needs an owner who can read it in a paired private chat."""
        owner = self.settings.owner_for(name)
        reviews = get_reviews(self.hass, account=name)
        return bool(
            reviews and self.settings.telegram_for(owner)
            and owner in self.settings.accounts[name].readers(feature)
            and reviews.serving(name, feature, builtin=True, owner=owner)
        )

    def selected(self, args, feature, *operations):
        """Keep a named account, even if it fails later with a precise reason."""
        if "account" in args:
            return [args["account"]]
        if not (found := self.aliases(feature, *operations)):
            if self.watch_read:
                return []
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
                # Handles issued for this request push out the oldest ones, never this one.
                entry.runtime_data.assist_choices[key] = entry.runtime_data.assist_choices.pop(key)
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

    def remember(self, alias, kind, value):
        """Issue a task or list handle in the account that owns it."""
        fields = {"kind": "lists", "account": alias}
        return _Call(self.hass, self.context, "search", fields).remember(kind, value)

    def position(self, alias):
        """Any allowed calendar gives access to the address books of its account."""
        name = self.name(alias)
        profile = self.settings.accounts[name]
        if not profile.calendars:
            raise Problem("no_access")
        return self.handle(
            alias, CalendarRef(name, profile.default_calendar or profile.calendars[0])
        )

    def reads_calendars(self, alias):
        profile = self.settings.accounts[self.name(alias)]
        return bool(profile.calendars) and self.user in profile.readers("calendars")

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
        if keys := args.get("people"):
            return await self.invitation_calendars(args, self.guest_sources(keys))
        if "account" in args:
            return await self.one("search", values)
        names = dict.fromkeys((
            *self.aliases("calendars", "calendar_list", "calendar_read"),
            *self.aliases("contacts", "contacts_read", "directory_read"),
        ))
        if not names:
            raise Problem("no_access")
        paging = {"offset": args.get("offset", 0), "limit": args.get("limit", 3)}
        done, failed = await self.each({
            name: {"kind": "calendars", "account": name, **paging} for name in names
        })
        items = []
        for name, page in done.items():
            items.extend({"account": name, **item} for item in page["items"])
        return {"items": items, **_continuation(done), **self.failures(failed)}

    def filter_invites(self, alias, items, guests):
        name = self.name(alias)
        _, entry = accounts.connection(self.hass, name)
        can_read = self.can_read_guest_books(self.settings.owner_for(name), guests)
        for item in items:
            if item.get("can_invite") and (
                not can_read or self.guest_is_organizer(entry, item, guests)
            ):
                del item["can_invite"]

    def person(self, key):
        return _person_choice(_providers(self.hass, self.service), key, self.user)

    def guest_sources(self, keys, *, proposer=None):
        guests = {}
        for key in keys:
            if "@" in key:
                guests.setdefault(literal_address(key), set())
                continue
            person = self.person(key)
            # A revision looks the guest up again, so an old outage does not block it.
            copies = person.available(
                self.hass, self.settings, self.user, proposer or self.user, recovery=proposer is not None,
            )
            if not copies:
                raise Problem("no_access")
            # Other spellings can guide routing. Only the selected spelling can prove access.
            guests.setdefault(person.email, set()).update(
                (copy.via.account, copy.email == person.email) for copy in copies if copy.source != "email"
            )
        return guests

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
        if not any(groups.values()):
            if self.watch_read:
                return {}
            raise Problem("no_access")
        return {alias: keys for alias, keys in groups.items() if keys}

    @staticmethod
    def parts(groups, chosen):
        """Chosen calendars stand or fall together. Otherwise a lost one hides no others."""
        if chosen:
            return [tuple(group) for group in groups.values()]
        return [(key,) for group in groups.values() for key in group]

    async def agenda(self, args, values):
        groups = self.selection(args)
        if not groups:
            return {"items": [], **self.failures({})}
        chosen = "calendars" in args or "calendar" in args
        base = _pick(values, "kind start end query")
        paging = _pick(values, "offset limit")
        keys = [key for group in groups.values() for key in group]
        accounts_of = {key: alias for alias, group in groups.items() for key in group}
        failed = {}
        if len(keys) == 1 and "calendars" not in args:
            page = await self.one("search", {
                **base, **paging, "account": next(iter(groups)), "calendar": keys[0],
            })
        elif chosen and len(groups) == 1:
            page = await self.one("search", {**base, **paging, "calendars": tuple(keys)})
        else:
            # Accounts are read side by side. Copies merge without another request.
            parts = self.parts(groups, chosen)
            done, failed = await self.each({
                part[0]: ("search", {**base, "calendars": part}, {"raw": True}) for part in parts
            })
            if chosen and failed:
                raise next(iter(failed.values()))
            keys = tuple(key for part in parts if part[0] in done for key in part)
            events = merge([
                copy for page in done.values() for row in page["events"] for copy in row["sources"]
            ], self.tz)
            page = await self.one(
                "search", {**base, **paging, "calendars": keys}, events=events,
            )
        for item in page["items"]:
            copies = item.get("calendars", keys[:1])
            item["accounts"] = list(dict.fromkeys(accounts_of[key] for key in copies))
            if not chosen and len(copies) == 1:
                item.pop("calendars", None)
        return {**page, **self.failures({accounts_of[key]: err for key, err in failed.items()})}

    async def availability(self, args, values):
        groups = self.selection(args)
        chosen = "calendars" in args or "calendar" in args
        base = {
            **_pick(values, "start end minutes time_zone first_hour last_hour"),
            "limit": _ALL_SLOTS,
        }
        jobs = {
            part[0]: ("availability", {**base, "calendars": part}, {})
            for part in self.parts(groups, chosen)
        }
        guest_keys = args.get("people", ())
        hosts = {}
        # Keep contact sources independent even when they share a free/busy account.
        for key in guest_keys:
            if "@" in key:
                hosts.setdefault((None, False), []).append(key)
                continue
            person = self.person(key)
            copies = person.available(self.hass, self.settings, self.user, recovery=True)
            person = next((copy for copy in copies if copy.email == person.email), person)
            host = self.alias(person.via.account)
            prefer_source = host in groups or person.source != "email"
            hosts.setdefault((host, prefer_source), []).append(key)
        busy_accounts = {}
        if hosts:
            source_accounts = dict.fromkeys(host for host, prefer_source in hosts if prefer_source)
            for alias in groups | source_accounts:
                try:
                    account = self.name(alias)
                    _, entry = accounts.connection(self.hass, account)
                except Problem:
                    continue
                if alias not in groups and not self.reads_calendars(alias):
                    continue
                if accounts.operation_available(entry, "free_busy", recovery=True):
                    busy_accounts[alias] = groups[alias][0] if alias in groups else self.position(alias)
        fallback = next((alias for alias in groups if alias in busy_accounts), None)
        for route, keys in hosts.items():
            host, prefer_source = route
            query_account = host if prefer_source and host in busy_accounts else fallback
            if query_account is None and host is not None and self.reads_calendars(host):
                query_account = host
            if query_account is None:
                # The user's own calendar still answers and reports these guests as unchecked.
                query_account = next(iter(groups), None)
                if query_account is None:
                    raise Problem("no_access")
            jobs["guests", route] = ("availability", {
                **base, "account": query_account,
                "calendar": busy_accounts.get(query_account) or self.position(query_account),
                "people": keys,
            }, {"guests_only": True})
        done, failed = await self.each(jobs, partial=True)
        guest_schedules, unchecked, people_status = [], set(), None
        for route, keys in hosts.items():
            job = ("guests", route)
            if lost := failed.pop(job, None):
                if str(lost) not in _OUTAGES:
                    raise lost
                people_status = people_status or str(lost)
                unchecked.update(keys)
            else:
                guests = done.pop(job)
                guest_schedules.append(guests)
                unchecked.update(guests.get("unchecked", ()))
        if not done or chosen and failed:
            raise next(iter(failed.values()), Problem("no_access"))
        limit = args.get("limit", 5)
        parts = [*done.values(), *guest_schedules]
        slots = _common([part["slots"] for part in parts], args["minutes"])
        result = {
            "slots": slots[:limit], "more": len(slots) > limit,
            "accounts": [
                alias for alias, group in groups.items() if chosen or done.keys() >= set(group)
            ],
            "checked_at": min(part["checked_at"] for part in parts),
        }
        if "calendars" in args:
            result["calendars"] = args["calendars"]
        if unchecked:
            result["unchecked"] = [key for key in args["people"] if key in unchecked]
        if people_status:
            result["people_status"] = people_status
        if hosts and len(unchecked) < len(args["people"]):
            result["people_slots"] = _common(
                [part["slots"] for part in guest_schedules], args["minutes"],
            )[:limit]
        return {**result, **self.failures({
            alias: failed[key] for alias, group in groups.items() for key in group if key in failed
        })}

    async def contact(self, args, values):
        source = args.get("source")
        if "calendar" in args:
            # A calendar handle selects its account and nothing else.
            target = {"account": self.owner("calendar", args["calendar"])[0]}
            args, values = ({**fields, **_consistent(args, target)} for fields in (args, values))
        if source == "email":
            target = self.contact_target(args, values)
            return {"account": target["account"], **await self.one("search", target)}
        if "@" in args["query"]:
            raise Problem("clarify_address")
        jobs = {}
        for alias in self.selected(args, "contacts", "contacts_read", "directory_read"):
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            profile = self.settings.accounts[name]
            if self.user not in profile.readers("contacts"):
                continue
            # The Yandex address book already includes the company directory.
            wanted = "contacts" if source and profile.provider == "yandex" else source
            for kind, op in (("contacts", "contacts_read"), ("directory", "directory_read")):
                if wanted not in (None, kind):
                    continue
                if not accounts.operation_available(entry, op, recovery=True, retry_carddav=True):
                    if op in entry.data["operations"]:
                        self.missing[alias] = "no_access"
                else:
                    jobs[alias, kind] = {
                        "kind": "contact", "account": alias, "source": kind, "query": args["query"],
                        **_pick(args, "calendar details"),
                    }
        if not jobs:
            raise Problem("no_access")
        return await self.people(jobs)

    def contact_target(self, args, values):
        """Find a connection to issue a handle for a literal address."""
        if "calendar" in args:
            return values
        if "account" in args:
            alias = args["account"]
        else:
            names = self.aliases("calendars", "calendar_read") or self.aliases(
                "calendars", "calendar_write", propose=True,
            )
            if not names:
                raise Problem("no_access")
            alias = names[0]
        return {**values, "account": alias, "calendar": self.position(alias)}

    async def people(self, jobs):
        """Combine address books. One address in several books is still one person."""
        async def look(args):
            try:
                async with asyncio.timeout_at(self.deadline):
                    return await self.one("search", args)
            except TimeoutError:
                return Problem("unavailable")
            except Problem as err:
                return err

        found = await asyncio.gather(*map(look, jobs.values()))
        matches, choices, cards, failed = [], [], [], {}
        address_sets = set()
        exact_names, similar_names = {}, {}
        unclear, missed, no_email, incomplete = None, False, False, False
        lost = {}
        for call in self.calls:
            try:
                call.check(recovery=True)
            except Problem as err:
                lost[call.args["account"], call.args["source"]] = err
        # A successful lookup in another book can still supply the contact.
        if lost and any(
            key not in lost and not isinstance(result, Problem)
            for key, result in zip(jobs, found, strict=True)
        ):
            self.calls = [call for call in self.calls if (call.args["account"], call.args["source"]) not in lost]
        else:
            lost.clear()
        seen = set()
        for (alias, source), result in zip(jobs, found, strict=True):
            result = lost.get((alias, source), result)
            if not isinstance(result, Problem):
                cards.extend({"account": alias, "source": source, **row} for row in result.get("contacts", ()))
                incomplete |= result.get("contact_partial", False)
                if offered := result.get("choices"):
                    if result["status"] == "clarify_person":
                        exact_names.update(dict.fromkeys(result["suggestions"]))
                    else:
                        address_sets.add(frozenset(choice["email"].casefold() for choice in offered))
                    choices.extend({"account": alias, "source": source, **choice} for choice in offered)
                elif "person" in result:
                    matches.append(
                        {"account": alias, "source": source, **_pick(
                            result, "person email untrusted_name contact editable reason",
                        )}
                    )
                elif result["status"] == "unknown_person":
                    missed = True
                    no_email |= result.get("no_email", False)
                    similar_names.update(dict.fromkeys(result.get("suggestions", ())))
                else:
                    unclear = Problem(result["status"])
                    exact_names.update(dict.fromkeys(result.get("suggestions", ())))
            elif str(result) == "unknown_person":
                missed = True
                no_email |= getattr(result, "no_email", False)
                similar_names.update(dict.fromkeys(map(_preview, getattr(result, "names", ()))))
            elif str(result) in ("clarify_person", "clarify_address"):
                unclear = result
                incomplete |= getattr(result, "incomplete", False)
                exact_names.update(dict.fromkeys(map(_preview, getattr(result, "names", ()))))
            else:
                failed[alias] = result
        self.merge_people([*matches, *choices])
        unique = []
        for row in matches:
            key = row["email"], row["account"]
            if key not in seen:
                seen.add(key)
                unique.append(row)
        matches = unique
        names = exact_names | similar_names
        suggestions = {"suggestions": list(names)[:people.SUGGESTIONS]} if names else {}
        cards.sort(key=lambda row: not row["exact"])
        while len(cards) > 1 and len(
            json.dumps([cards, matches, choices], ensure_ascii=False).encode()
        ) > _CONTACT_BYTES:
            cards.pop()
            incomplete = True
        extras = {
            **({"contacts": cards} if cards else {}), **self.failures(failed),
            **({"contact_partial": True} if incomplete else {}),
        }
        # Books of one person often differ in capitals. The owner reviews the exact address.
        addresses = {match["email"].lower() for match in matches}
        if unclear or exact_names or len(addresses) > 1 or len(address_sets) > 1 or matches and choices:
            if not (matches or choices or suggestions or cards):
                raise unclear
            return {
                "status": str(unclear) if unclear and not (matches or choices or exact_names) else "clarify_person",
                **({"matches": matches} if matches else {}),
                **({"choices": choices} if choices else {}), **suggestions, **extras,
            }
        if choices:
            return {"status": "clarify_address", "choices": choices, **extras}
        if matches:
            rest = {"matches": matches} if len(matches) > 1 else {}
            return {**matches[0], **rest, **extras}
        if not missed:
            raise next(iter(failed.values()))
        return {
            "status": "unknown_person", **({"no_email": True} if no_email else {}),
            **suggestions, **extras,
        }

    def merge_people(self, rows):
        """Make any handle for an address usable through its other current books."""
        grouped = {}
        for row in rows:
            grouped.setdefault(row["email"].casefold(), []).append((row, self.person(row["person"])))
        for copies in grouped.values():
            by_book = {person.via.account for _, person in copies}
            if len(copies) == 1:
                continue
            calls = {
                account: _Call(self.hass, self.context, "status", {"account": self.alias(account)})
                for account in by_book
            }
            for row, person in copies:
                merged = person.with_copies(copy for _, copy in copies)
                if len(calls) > 1:
                    row["accounts"] = list(dict.fromkeys(
                        self.alias(copy.via.account) for copy in merged.copies()
                    ))
                for call in calls.values():
                    call.remember("person", merged, key=row["person"])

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
            if self.watch_read:
                for item in items:
                    item["_watch_identity"] = self.owner("mail", item["message"])
            result["items"] = items if self.watch_read else items[:args.get("limit", 5)]
        return {**result, **self.failures(failed)}

    async def message(self, args, values):
        alias, _ = self.owner("mail", args["message"])
        target = _consistent(args, {"account": alias})
        return await self.one("search", {**values, **target})

    def task_sources(self, args, *, propose=False):
        """List the accounts and sources that can serve this read or proposal."""
        names = [args["account"]] if "account" in args else self.aliases("tasks", propose=propose)
        found = []
        for alias in names:
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            wanted = ("tasks_read", "tasks_write") if propose else ("tasks_read",)
            sources = []
            if all(accounts.operation_available(entry, op, recovery=True) for op in wanted):
                sources.append("google")
            elif "tasks_read" in entry.data["operations"] and args.get("source") != "local":
                self.missing[alias] = "no_access"
            if self.settings.accounts[name].local_tasks:
                sources.append("local")
            found.extend(
                (alias, source) for source in sources if args.get("source", source) == source
            )
        if not found and not self.watch_read:
            raise Problem("no_access")
        return found

    async def list_page(self, sources, paging, *, partial=False):
        done, failed = await self.each({
            key: {"kind": "lists", "account": key[0], "source": key[1], **paging}
            for key in sources
        }, partial=partial)
        items = [
            {"account": alias, "source": source, **item}
            for (alias, source), page in done.items() for item in page["items"]
        ]
        return items, done, {alias: err for (alias, _), err in failed.items()}

    async def lists(self, args, values):
        if {"account", "source"} <= args.keys():
            return await self.one("search", values)
        items, done, failed = await self.list_page(
            self.task_sources(args), _pick(values, "offset limit")
        )
        return {"items": items, **_continuation(done), **self.failures(failed)}

    async def all_lists(self, sources):
        """Follow the pages of every source. Tell whether some lists are left out."""
        lists, missing, offset = {}, {}, 0
        while sources:
            # A failure on a later page must not discard the accounts already read.
            items, done, failed = await self.list_page(
                sources, {"offset": offset, "limit": 10}, partial=offset > 0,
            )
            lists.update((item["task_list"], item) for item in items)
            missing.update(failed)
            offset += 10
            sources = [key for key, page in done.items() if "next_offset" in page]
            if len(lists) >= _MAX_LISTS:
                break
        return lists, missing, bool(sources)

    def task_target(self, key):
        alias, value = self.owner("list", key)
        return {"account": alias, "source": value.source, "task_list": key}

    async def tasks(self, args, values):
        if "task_list" in args:
            target = _consistent(args, self.task_target(args["task_list"]))
            return await self.one("search", {**values, **target})
        if args.get("offset"):
            raise InvalidArguments("Give a task_list to continue its pages")

        async def read(source):
            # A source reads its tasks as soon as its lists are known.
            lists, missing, more = await self.all_lists([source])
            done, failed = await self.each({
                key: ("search", {
                    **_pick(values, "kind query view on"), "limit": 10, **self.task_target(key),
                }, {"raw": True}) for key in lists
            }) if lists else ({}, {})
            missing.update((lists[key]["account"], err) for key, err in failed.items())
            return lists, missing, more, done

        sources = self.task_sources(args)
        found = await asyncio.gather(*map(read, sources), return_exceptions=True)
        lists, missing, more, done = {}, {}, False, {}
        for (alias, _), result in zip(sources, found, strict=True):
            if isinstance(result, Problem):
                missing[alias] = result
            elif isinstance(result, BaseException):
                raise result
            else:
                lists.update(result[0])
                missing.update(result[1])
                more = more or result[2]
                done.update(result[3])
        if found and all(isinstance(result, Problem) for result in found):
            raise found[0]
        rows = [
            (key, {**_pick(lists[key], "account untrusted_label"), **item})
            for key, page in done.items() for item in page["items"]
        ]
        if lost := self.lost():
            missing.update((alias, Problem("no_access")) for alias, _ in lost)
            kept = {key for key, item in lists.items() if (item["account"], item["source"]) not in lost}
            if not kept:
                raise Problem("no_access")
            rows = [row for key, row in rows if key in kept]
        else:
            rows = [row for _, row in rows]
        rows.sort(key=lambda row: row["deadline"] or row["scheduled"] or "9")
        limit = args.get("limit", 5)
        more = more or len(rows) > limit or any("next_offset" in page for page in done.values())
        if not self.watch_read:
            rows = rows[:limit]
        for row in rows:
            # Many lists would push the handles of the first ones out of the store.
            if "task" in row:
                if self.watch_read:
                    row["_watch_identity"] = row.pop("task")[:3]
                else:
                    row["task"] = self.remember(row["account"], "task", row["task"])
        return {
            "items": rows, **({"more": True} if more else {}), **self.failures(missing),
        }

    # Proposals

    def choices(self, names):
        found = []
        for alias in names:
            profile = self.settings.accounts[self.name(alias)]
            hint = _preview(profile.hint) if profile.hint else ""
            found.append({"account": alias, **({"hint": hint} if hint else {})})
        return found

    def describe_review(self, request, status="pending"):
        p = request.proposal
        action = request_action(p)
        owner = self.user == self.settings.owner_for(p.account)
        result = {
            "request": status_key(request.id), "action": action, "account": self.alias(p.account),
            "status": status, "expires": datetime.fromtimestamp(request.expires, self.tz).isoformat(),
        }
        if status == "withdraw_only":
            result["message"] = self.settings.message(status, getattr(self.hass.config, "language", "en"))
            return result
        fields = REVISION_FIELDS.get(action, {}) if status == "pending" else {}
        values = {field: getattr(p, attr) for field, attr in fields.items() if attr}
        if fields and p.meeting:
            values["minutes"] = _duration(provider_datetime(p.start), provider_datetime(p.end))
            values["notification"] = p.meeting.notification
            if "calendar" in fields:
                values["calendar"] = self.handle(self.alias(p.account), CalendarRef(p.account, p.destination))
            if "people" in fields:
                values["people"] = list(p.attendees)
        elif fields and p.feature == "mail":
            values = {
                name: value for name, value in draft_values(p).items()
                if name in fields and (owner or name in (request.requester_mail_fields or ()))
            }
            if p.action == MAIL_REPLY and (owner or p.readable(self.settings, self.user)):
                result["untrusted_subject"] = p.title if owner else _preview(p.title)
        elif fields and p.feature == "tasks" and not owner:
            supplied = request.requester_task_fields or ()
            if "notes" not in supplied:
                values.pop("notes", None)
            if "title" not in supplied:
                values["title"] = _preview(p.title)
        elif p.contact and status == "pending":
            values = visible_values(
                p.contact.change, None if owner else request.requester_contact_fields,
            )
            name = p.contact.name if owner else p.contact.selected_name
            if name:
                result["untrusted_title"] = _preview(name)
        result["untrusted_values"] = values
        if status == "pending" and p.builtin and p.feature not in ("mail", "contacts") and "title" not in values:
            result["untrusted_title"] = _preview(p.title)
        if status == "pending" and action == "custom":
            result["untrusted_action"] = _preview(p.action)
        return result

    async def pending_reviews(self, offset):
        visible_accounts = set(_account_aliases(self.settings).values())
        batches = await asyncio.gather(*(reviews.pending_for(self.user) for reviews in all_reviews(self.hass)))
        pending = [
            (status, request) for batch in batches for status, request in batch
            if request.proposal.account in visible_accounts
        ]
        if current_service(self.hass) is not self.service:
            raise Problem("no_access")
        pending.sort(key=lambda item: item[1].expires, reverse=True)
        stop = offset + _PENDING_LIMIT
        items = [self.describe_review(request, status) for status, request in pending[offset:stop]]
        page = _page(items, offset, len(pending) > stop)
        if "next_offset" in page:
            page["more"] = True
        return page

    async def change_review(self, values, replied_request, revision_saved):
        key, action = values["request"], values["action"]
        for reviews in all_reviews(self.hass):
            selected = await reviews.find_pending(self.user, key, withdrawing=action == "withdraw")
            if selected:
                break
        else:
            raise Problem("revision_stale")
        request, registration = selected
        if (
            replied_request is not None and status_key(replied_request.id) == key
            and replied_request is not request
        ):
            raise Problem("revision_stale")
        p = request.proposal
        if action == "withdraw":
            await reviews.withdraw(self.user, request, registration)
            return {"status": "rejected", "request": key, "withdrawn": True}, p.feature
        fields = REVISION_FIELDS.get(request_action(p), {})
        changes = {name: value for name, value in values.items() if name not in ("request", "action")}
        if p.meeting and p.action != "create" and changes.keys() & {"calendar", "account"}:
            raise Problem("meeting_fixed_account")
        if p.contact and fields:
            for synonym in changes.keys() & {"title", "notes"}:
                field = CONTACT_ALIASES[synonym]
                raise InvalidArguments(f"Use {field} for this contact field")
            for singular, plural in ENTRY_EDITS.items():
                if plural in changes:
                    if singular in changes:
                        raise InvalidArguments(f"Use only {plural} for this contact field")
                    changes[singular] = changes.pop(plural)
        if extra := sorted(changes.keys() - fields.keys()):
            raise InvalidArguments("Not used here: " + ", ".join(extra))

        if p.meeting:
            result = await self.change_meeting_review(reviews, request, registration, changes, key, revision_saved)
            return result, p.feature

        def on_saved():
            if revision_saved is not None:
                revision_saved(_revision_result(key, False), p.feature)

        draft = replace(p, **{fields[name]: value for name, value in changes.items() if fields[name]})
        if p.feature == "tasks":
            task_data.validate_fields(draft.title, draft.content, draft.scheduled, draft.deadline)
            _, entry = accounts.connection(self.hass, p.account)
            await entry.runtime_data.tasks.can_propose(request.proposer, p.source)
        elif p.contact:
            draft = replace(p, contact=revise_contact(p.contact, changes))
            if not draft.dispatchable():
                raise Problem("invalid_contact")
        else:
            targets = draft_targets(p)
            to = (changes["recipient"],) if "recipient" in changes else changes.get("to", targets.to)
            targets = Recipients.make(to, changes.get("cc", targets.cc), changes.get("bcc", targets.bcc))
            draft = replace(draft, destination=targets.display(), title=subject(draft.title), content=body(draft.content))
        delivered = await reviews.revise(self.user, request, registration, draft, changes=changes, on_saved=on_saved)
        return _revision_result(key, delivered), p.feature

    async def change_meeting_review(self, reviews, request, registration, changes, key, revision_saved):
        draft, adapter, notes = await self.meeting_draft(reviews, request.proposer, request.proposal, changes)
        draft, *snapshot = await adapter.prepare_snapshot(request.proposer, draft)
        via = CalendarRef(draft.account, draft.destination)
        call = _Call(self.hass, self.context, "status", {"account": self.alias(via.account)})
        destination = call.meeting_destination(via, draft.meeting.calendar_name)

        def on_saved():
            if revision_saved is not None:
                revision_saved({**_revision_result(key, False), **destination, **notes}, draft.feature)

        conflict = await adapter.prepare_availability(request.proposer, draft, *snapshot)
        if conflict is None:
            try:
                delivered = await reviews.revise(self.user, request, registration, draft, on_saved=on_saved)
            except Problem as err:
                if str(err) != "meeting_conflict":
                    raise
                # The owner's final refresh can find a conflict after the requester's check.
                draft, *snapshot = await adapter.prepare_snapshot(adapter.owner, draft)
                conflict = await adapter.prepare_availability(adapter.owner, draft, *snapshot)
                if conflict is None:
                    return {"status": "meeting_conflict", "alternatives": []}
            else:
                result = {**_revision_result(key, delivered), **destination, **notes}
                if unchecked := reviews.unchecked_guests(request.id):
                    result["unchecked_guests"] = len(unchecked)
                return result
        await reviews.check_current_pending(self.user, request, registration)
        return {
            "status": "meeting_conflict",
            "alternatives": [list(pair) for pair in conflict.alternatives],
            **({"unchecked_guests": len(conflict.unchecked)} if conflict.unchecked else {}),
            **notes,
        }

    def draft_guest_sources(self, p, proofs, proposer):
        """Use the kept guests' saved book associations when resetting the target."""
        guests = {}
        for proof in proofs:
            book = proof[4] if len(proof) == 5 else p.account
            guests[proof[0]] = {(book, True)} if proof[1] != "email" else set()
        for email, account, binding, source in p.meeting.contact_candidates:
            if email in guests and people.book_available(
                self.hass, self.settings, account, binding, source, self.user, proposer, recovery=True,
            ):
                guests[email].add((account, False))
        return guests

    async def meeting_draft(self, reviews, proposer, p, changes):
        via = CalendarRef(p.account, p.destination)
        named = changes.get("account")
        notes = {}
        current_owner = self.settings.owner_for(p.account)
        if named and self.settings.owner_for(self.name(named)) != current_owner:
            raise Problem("meeting_other_owner")
        if handle := changes.get("calendar"):
            alias, via = self.owner("calendar", handle)
            if named and alias != named:
                raise Problem("select_again")
        name = changes.get("time_zone", p.time_zone) or str(self.tz.key)
        zone = meeting_api.zone(name)
        start = provider_datetime(p.start)
        minutes = changes.get("minutes", _duration(start, provider_datetime(p.end)))
        if "start" in changes:
            value = _localized(changes["start"], name, self.tz, "start")
            start = _timestamp(value, zone if changes.get("time_zone") else None, "start")
        proofs, new = p.meeting.proofs, []
        if "people" in changes:
            existing = {proof[0]: proof for proof in proofs}
            proofs = [existing[key] for key in changes["people"] if key in existing]
            new = [key for key in changes["people"] if key not in existing]
            if len(new) > 5:
                raise InvalidArguments("Use at most five new guests")
        if not changes.get("calendar") and (named or changes.get("calendar") == ""):
            guests = self.draft_guest_sources(p, proofs, proposer) | self.guest_sources(new, proposer=proposer)
            _, handle, notes = await self.meeting_calendar(
                named or (None if guests else self.alias(p.account)), guests, proposer=proposer, owner=current_owner,
            )
            via = self.owner("calendar", handle)[1]
        owner = self.settings.owner_for(via.account)
        if owner != current_owner:
            raise Problem("meeting_other_owner")
        if get_reviews(self.hass, account=via.account) is not reviews:
            raise Problem("no_access")
        call = _Call(self.hass, self.context, "status", {"account": self.alias(via.account)})
        if handle := changes.get("calendar"):
            call.selected("calendar", handle)
        adapter = call.primary.runtime.meetings
        if adapter is None:
            raise Problem("no_access")
        # A saved local proof follows its address book when the calendar moves.
        kept = [_move_contact_proof(proof, p.account, via.account) for proof in proofs]
        kept_emails = {proof[0] for proof in proofs}
        candidates = [row for row in p.meeting.contact_candidates if row[0] in kept_emails]
        guests = await call.guests(via, keys=new, bind_email=True, proof_users=(proposer, owner))
        proofs = tuple(sorted(
            [*kept, *(guest.proof_for(via.account) for guest in guests)],
            key=lambda proof: address(proof[0]),
        ))
        if not replace(p.meeting, proofs=proofs).guest_books_readable(self.settings, via.account, proposer, owner):
            raise Problem("no_access")
        candidates.extend(row for guest in guests for row in guest.candidate_rows())
        notification = p.meeting.notification if via.account == p.account else ""
        draft = await adapter.revision_draft(
            proposer, p, via, start=start, minutes=minutes, time_zone=name,
            notification=changes.get("notification", notification)
            or ("all" if adapter.google else "provider"),
            title=changes.get("title", p.title), location=changes.get("location", p.content), proofs=proofs,
            contact_candidates=tuple(candidates),
        )
        return draft, adapter, notes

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
        notes = {}
        if action in CONTACT_ACTIONS:
            return await self.contact_proposal(args, values)
        if action == "send":
            target = {"account": self.proposer(args, "mail", "mail_read", "mail_send")}
        elif action == "reply":
            target = {"account": self.owner("mail", args["message"])[0]}
        elif action.endswith("_task"):
            target = await self.task_proposal(args)
        else:
            target, notes = await self.meeting(args, values)
        data, feature = await self.plain("prepare", {**values, **_consistent(args, target)})
        if data["status"] == "pending" and (hint := await self.save_contact_hint(args)):
            data["save_contact"] = hint
        return {**data, **notes}, feature

    async def contact_proposal(self, args, values):
        action = args["action"]
        if action == "create_contact":
            alias, target = await self.contact_destination(args)
        else:
            alias, selected = self.owner("contact", args["contact"])
            _consistent(args, {"account": alias})
            fields = {"account": alias, "kind": "contact", "source": selected.source}
            call = _Call(self.hass, self.context, "search", fields)
            target = await call.contact_selection(args["contact"], delete=action == "delete_contact")
            self.calls.append(call)
            if isinstance(target, dict):
                return target, "contacts"
        return await self.plain("prepare", {**values, "account": alias}, contact_target=target)

    async def contact_destination(self, args):
        if key := args.get("address_book"):
            alias, book = self.owner("address_book", key)
            _consistent(args, {"account": alias})
            return alias, book
        names = (
            [args["account"]] if "account" in args
            else self.aliases("contacts", "contacts_read", "contacts_write", propose=True)
        )
        if not names:
            raise Problem("no_access")

        async def books(alias):
            call = _Call(self.hass, self.context, "search", {
                "account": alias, "kind": "contact", "source": "contacts",
            })
            async with asyncio.timeout_at(self.deadline):
                found = await call.contact_books()
            self.calls.append(call)
            return found

        results = await asyncio.gather(*map(books, names), return_exceptions=True)
        found = {alias: books for alias, books in zip(names, results, strict=True) if isinstance(books, tuple) and books}
        if len(found) > 1:
            raise Choose("choose_account", self.choices(found))
        if not found:
            if len(names) == 1 and isinstance(results[0], Problem):
                raise results[0]
            if any(isinstance(result, Exception) for result in results):
                raise Problem("unavailable")
            raise Problem("contact_read_only")
        alias, books = next(iter(found.items()))
        if len(books) == 1:
            return alias, books[0]
        raise Choose("choose_address_book", [
            {"account": alias, "address_book": self.remember(alias, "address_book", book),
             "untrusted_name": _preview(book.name), "position": position,
             **({"editable": "unknown"} if book.editable == "unknown" else {})}
            for position, book in enumerate(books, 1)
        ])

    async def save_contact_hint(self, args):
        name = args.get("guest_name")
        if not name:
            return None
        recipients = args.get("people", args.get("to", (args.get("recipient", ""),)))
        addresses = [literal_address(value) for value in recipients if "@" in value]
        if len(addresses) != 1:
            return None
        hint = {
            "name": name, "email": addresses[0],
            "message": self.settings.message("save_contact_hint", getattr(self.hass.config, "language", "en")),
        }
        # The card is already queued. An optional lookup cannot change its result.
        if self.deadline - asyncio.get_running_loop().time() < 1:
            return hint
        try:
            async with asyncio.timeout_at(self.deadline):
                scope = _Scope(self.hass, self.context, self.tz, _SOURCE_SECONDS)
                fields = {"kind": "contact", "query": name}
                result, _ = await scope.run("search", fields, fields)
        except (Problem, TimeoutError):
            return hint
        exact = [row for row in result.get("contacts", ()) if row["exact"]]
        if len(exact) == 1 and not (result.get("not_checked") or result.get("contact_partial")):
            match = exact[0]
            if any(email.casefold() == hint["email"].casefold() for email in match["emails"]):
                return None
            hint.update(_pick(match, "contact editable reason"))
        return hint

    async def meeting(self, args, values):
        extra = {}
        notes = {}
        if "event" in args:
            alias, (via, _, original, _) = self.owner("event", args["event"])
            extra["scope"] = args.get("scope", "instance" if original else "single")
            calendar = args.get("calendar") or self.handle(alias, via)
        elif "calendar" in args:
            calendar = args["calendar"]
            alias = self.owner("calendar", calendar)[0]
        else:
            alias, calendar, notes = await self.meeting_calendar(
                args.get("account"), self.guest_sources(args.get("people", ())),
            )
        provider = self.settings.accounts[self.name(alias)].provider
        extra["notification"] = args.get(
            "notification", "all" if provider == "google" else "provider"
        )
        if "start" in args and "time_zone" not in args:
            zone = str(self.tz.key)
            extra["time_zone"] = zone
            extra["start"] = instant(values["start"]).astimezone(meeting_api.zone(zone))
        return {"account": alias, "calendar": calendar, **extra}, notes

    def can_read_guest_books(self, user, guests):
        return all(
            not books or any(exact and self.settings.can_read(book, user, "contacts") for book, exact in books)
            for books in guests.values()
        )

    def guest_is_organizer(self, entry, item, guest_emails):
        if entry.data["provider"] == "google":
            target = self.owner("calendar", item["calendar"])[1].calendar
            return any(target.lower() == email.lower() for email in guest_emails)
        return any(
            entry.runtime_data.calendar_organizer == organizer_key(entry.data["binding"], email)
            for email in guest_emails
        )

    def rank_invites(self, guests, targets, named, *, owner=None):
        """Rank eligible accounts and report preferred accounts that cannot invite."""
        if named:
            return list(targets), "only" if targets else None, {}
        books = [{account for account, _ in books} for books in guests.values() if books]
        shared = set.intersection(*books) if books else set()
        domains = {_organization_domain(email) for email in guests} - {None}
        scores = {}
        for alias, name in _account_aliases(self.settings).items():
            if owner is not None and self.settings.owner_for(name) != owner:
                continue
            try:
                _, entry = accounts.connection(self.hass, name)
            except Problem:
                if name in shared:
                    scores[alias] = (True, False)
                continue
            if alias not in targets and name not in shared and not _profile_features(
                self.settings, name, entry, self.user,
            ):
                continue
            runtime = entry.runtime_data
            own_email = runtime.account_email or runtime.calendar_primary or entry.data.get("login")
            scores[alias] = (name in shared, _organization_domain(own_email) in domains)

        preferred = max(scores.values(), default=(False, False))
        skipped = {
            alias: "cannot_invite" for alias, score in scores.items()
            if any(preferred) and score == preferred and alias not in targets
        }
        best = max((scores[alias] for alias in targets), default=(False, False))
        candidates = [alias for alias in targets if scores[alias] == best]
        peers = [alias for alias in targets if scores[alias][0] == best[0]]
        reason = (
            "only" if len(targets) == 1
            else "domain" if best[1] and (not best[0] or len(candidates) < len(peers))
            else "contact" if best[0] else None
        )
        return candidates, reason, ({"invitation_skipped": skipped} if skipped else {})

    async def invitation_pages(self, names, guests, *, partial=False, proposer=None):
        pages, failed = await self.each({
            alias: ("search", {
                "kind": "calendars", "account": alias,
                "limit": len(self.settings.accounts[self.name(alias)].calendars),
            }, {"proposal_user": proposer}) for alias in names
        }, partial=partial)
        targets = {}
        for alias, page in pages.items():
            self.filter_invites(alias, page["items"], guests)
            if items := [item for item in page["items"] if item.get("can_invite")]:
                targets[alias] = items
        return pages, failed, targets

    def calendar_default(self, alias, items):
        """Pick the configured calendar, the account's primary, or its sole writable one."""
        name = self.name(alias)
        profile = self.settings.accounts[name]
        _, entry = accounts.connection(self.hass, name)
        runtime = entry.runtime_data
        by_id = {profile.calendars[item["position"] - 1]: item for item in items}
        for calendar in (profile.default_calendar, runtime.calendar_primary):
            if calendar in by_id:
                return by_id[calendar]
        if runtime.account_email:
            for calendar, item in by_id.items():
                if calendar.casefold() == runtime.account_email.casefold():
                    return item
        return items[0] if len(items) == 1 else None

    async def invitation_calendars(self, args, guests):
        named = args.get("account")
        names = [named] if named else list(dict.fromkeys((
            *self.aliases("calendars", "calendar_list", "calendar_read"),
            *self.aliases("contacts", "contacts_read", "directory_read"),
        )))
        if not names:
            raise Problem("no_access")
        pages, failed, targets = await self.invitation_pages(names, guests)
        candidates, reason, notes = self.rank_invites(guests, targets, named)
        offset, limit = args.get("offset", 0), args.get("limit", 3)
        suggested = self.calendar_default(candidates[0], targets[candidates[0]]) if len(candidates) == 1 else None
        items, continuation = [], {}
        for alias, page in pages.items():
            rows = page["items"]
            for row in rows[offset:offset + limit]:
                item = {"account": alias, **row}
                if row is suggested:
                    item.update(suggested=True, suggested_by=reason)
                items.append(item)
            if len(rows) > offset + limit:
                continuation["next_offset"] = offset + limit
        if suggested is not None and not any(item.get("suggested") for item in items):
            notes["suggestion"] = {
                "account": candidates[0], **suggested, "suggested": True, "suggested_by": reason,
            }
        if len(candidates) > 1:
            notes["choices"] = self.invitation_choices(targets, candidates)
        elif candidates and suggested is None:
            notes["choices"] = [{"account": candidates[0], **item} for item in targets[candidates[0]]]
        return {"items": items, **continuation, **self.failures(failed), **notes}

    def invitation_choices(self, targets, candidates):
        choices = self.choices([*candidates, *(alias for alias in targets if alias not in candidates)])
        for choice in choices:
            alias = choice["account"]
            if alias in candidates:
                choice["candidate"] = True
            if len(targets[alias]) > 1:
                default = self.calendar_default(alias, targets[alias])
                choice["calendars"] = [
                    {**item, "default": True} if item is default else item
                    for item in targets[alias]
                ]
        return choices

    async def meeting_calendar(self, named, guests, *, proposer=None, owner=None):
        if not guests:
            if named:
                self.readable(named)
            names = [named] if named else self.aliases(
                "calendars", "calendar_list", "calendar_read", "calendar_write", propose=True,
                proposer=proposer, owner=owner,
            )
            if not names:
                raise Problem("no_access")
            alias, calendar = await self.calendar_for(names)
            return alias, calendar, {}
        names = self.aliases(
            "calendars", "calendar_list", "calendar_read", "calendar_write", "free_busy", propose=True,
            proposer=proposer, owner=owner,
        )
        eligible = [
            alias for alias in names
            if self.can_read_guest_books(self.settings.owner_for(self.name(alias)), guests)
        ]
        selected = eligible if named is None else [named] if named in eligible else []
        pages, failed, targets = await self.invitation_pages(
            selected, guests, partial=True, proposer=proposer,
        )
        candidates, _, notes = self.rank_invites(guests, targets, named, owner=owner)
        notes.update(self.failures(failed))
        if not candidates:
            book_denied = (named in names if named else bool(names)) and not selected
            entries = [accounts.connection(self.hass, self.name(alias))[1] for alias in eligible]
            missing_organizer = any(
                not accounts.can_organize_invitation(entry, allow_unverified=True) for entry in entries
            )
            err = failed.get(named) or next(iter(failed.values()), None)
            if err is None:
                err = Problem(
                    "no_access" if book_denied or named and named not in eligible
                    else "yandex_organizer" if missing_organizer
                    else "clarify_person" if any(
                        item.get("can_propose") for page in pages.values() for item in page["items"]
                    )
                    else "denied" if names else "no_access"
                )
            if book_denied:
                err.hint = "The calendar owner needs read access to each guest's address book."
            elif named and named not in eligible:
                err.hint = "The selected account needs calendar proposal access and Check availability."
            if named and any(alias != named for alias in eligible):
                err.hint = (
                    f"{getattr(err, 'hint', '')} Search for another account that can accept the invitation."
                ).strip()
            err.invitation_skipped = notes.get("invitation_skipped")
            raise err
        if len(candidates) > 1:
            raise Choose("choose_account", self.invitation_choices(targets, candidates), notes=notes)
        alias = candidates[0]
        if item := self.calendar_default(alias, targets[alias]):
            return alias, item["calendar"], notes
        raise Choose("choose_calendar", [{"account": alias, **item} for item in targets[alias]], notes=notes)

    async def calendar_for(self, names):
        """Ask about the account when needed, then apply the common calendar defaults."""
        done, failed = await self.each({
            alias: {
                "kind": "calendars", "account": alias,
                "limit": len(self.settings.accounts[self.name(alias)].calendars),
            } for alias in names
        })
        targets = {
            alias: items for alias, page in done.items()
            if (items := [item for item in page["items"] if _writable(item)])
        }
        if not targets:
            raise next(iter(failed.values()), Problem("denied"))
        if len(targets) > 1 or failed:
            choices = self.choices(targets)
            for choice in choices:
                alias = choice["account"]
                if len(targets[alias]) > 1:
                    default = self.calendar_default(alias, targets[alias])
                    choice["calendars"] = [
                        {**item, "default": True} if item is default else item
                        for item in targets[alias]
                    ]
            raise Choose("choose_account", choices, failed)
        (alias, items), = targets.items()
        if default := self.calendar_default(alias, items):
            return alias, default["calendar"]
        raise Choose("choose_calendar", [{"account": alias, **item} for item in items])

    async def task_proposal(self, args):
        if "task" in args:
            alias, (source, list_id, _, _) = self.owner("task", args["task"])
            if "task_list" in args:
                return self.task_target(args["task_list"])
            name = self.name(alias)
            _, entry = accounts.connection(self.hass, name)
            target = TaskList(name, entry.data["binding"], source, list_id, "")
            return {
                "account": alias, "source": source,
                "task_list": self.remember(alias, "list", target),
            }
        if "task_list" in args:
            return self.task_target(args["task_list"])
        sources = self.task_sources(args, propose=True)
        names = list(dict.fromkeys(alias for alias, _ in sources))
        if len(names) > 1:
            raise Choose("choose_account", self.choices(names))
        lists, failed, more = await self.all_lists(sources)
        default = self.settings.accounts[self.name(names[0])].default_task_list
        chosen = [key for key in lists if self.owner("list", key)[1].list_id == default]
        # Another list never replaces a default that is gone.
        if len(chosen) == 1 or len(lists) == 1 and not (default or failed or more):
            return self.task_target((chosen or list(lists))[0])
        if not lists:
            raise Problem("unavailable")
        raise Choose("choose_list", list(lists.values()), failed)


class Choose(Problem):
    """Several targets fit. Return them, so the agent can ask one exact question."""

    def __init__(self, code, choices, failed=(), *, notes=None):
        super().__init__(code)
        self.choices = choices
        self.failed = dict(failed)
        self.notes = notes or {}


def _organization_domain(email):
    try:
        domain = address(email).split("@")[1]
    except Problem:
        return None
    return None if domain in _PUBLIC_MAIL else domain


def _move_contact_proof(proof, previous, target):
    if proof[1] == "email":
        return proof
    book = proof[4] if len(proof) == 5 else previous
    return proof[:4] if book == target else (*proof[:4], book)


def _writable(item):
    return "calendar" in item and not item.keys() & {"read_only", "contact_only"}


def _continuation(pages):
    """Sources advance together, so the same offset continues all of them."""
    offset = max((page.get("next_offset", 0) for page in pages.values()), default=0)
    return {"next_offset": offset} if offset else {}


def _common(schedules, minutes):
    """Intersect sorted openings. Keep those that still fit the meeting."""
    first, *rest = (
        [tuple(map(datetime.fromisoformat, pair)) for pair in slots] for slots in schedules
    )
    for other in rest:
        found, i, j = [], 0, 0
        while i < len(first) and j < len(other):
            start = max(first[i][0], other[j][0])
            end = min(first[i][1], other[j][1])
            if end - start >= timedelta(minutes=minutes):
                found.append((start, end))
            if first[i][1] <= other[j][1]:
                i += 1
            else:
                j += 1
        first = found
    return [[start.isoformat(), end.isoformat()] for start, end in first]


def _revision_result(key, delivered):
    result = {"status": "pending", "request": key, "revised": True}
    if not delivered:
        result["card_delivered"] = False
    return result


def _consistent(args, target):
    """A handle already names its account. A different one in the request is a mistake."""
    if any(args.get(key, target[key]) != target[key] for key in ("account", "source") if key in target):
        raise Problem("select_again")
    return target
