"""Per-operation access checks between the HA account layer and mail protocols."""

from __future__ import annotations

from dataclasses import replace

from . import accounts
from .mail_google import Gmail
from .mail_model import mailbox
from .mail_yandex import YandexMail
from .planner import Problem
from .providers import mail_credential, permissions, uses_passwords
from .settings import Settings
from .telegram import get_reviews


class Gate:
    """Pin this call to one loaded profile, even across authorization awaits."""

    def __init__(
        self, hass, name, *, reader=None, proposer=None, reply=False, text=False, adapter=None
    ):
        self.hass, self.name = hass, name
        self.service, self.entry = accounts.connection(hass, name)
        self.options = self.service.options
        self.runtime = self.entry.runtime_data
        settings = Settings.from_options(self.options)
        self.profile = settings.accounts[name]
        self.proposer = proposer
        self.reply = reply
        self.text = text
        self.handler = adapter.handler if adapter else None
        self.reviews = None
        self.guard = None
        self.write_pending = False
        self.email = None
        self._token_data = self._data = None
        if adapter and (
            adapter.runtime is not self.runtime
            or adapter.connection != self.profile.connection
        ):
            raise Problem("detached")
        if reader is None:
            self.reviews = get_reviews(hass, account=name)
            binding = settings.telegram_for(settings.owner_for(name))
            if self.reviews is None or binding is None:
                raise Problem("unavailable")
            reader = binding.owner_id
        self.reader = reader

    @property
    def client(self):
        return Gmail(self) if self.profile.provider == "google" else YandexMail(self)

    @property
    def password(self) -> bool:
        """Whether the credential is a Yandex app password instead of an OAuth token."""
        return uses_passwords(self.entry.data)

    async def parse(self, function, *args):
        """Decode provider-controlled MIME in the executor, then recheck access."""
        result = await self.hass.async_add_executor_job(function, *args)
        await self.check_token(mail_credential(self._data or self.entry.data))
        return result

    def check_local(self):
        if self.text and not Settings.from_options(self.service.options).can_read_text(
            self.name, self.reader
        ):
            raise Problem("no_access")
        service, entry = accounts.connection(self.hass, self.name)
        settings = Settings.from_options(service.options)
        if self.text and not settings.can_read_text(self.name, self.reader):
            raise Problem("no_access")
        if (
            service is not self.service or entry is not self.entry
            or entry.runtime_data is not self.runtime or service.options is not self.options
        ):
            raise Problem("detached")
        operations = entry.data.get("operations")
        if (
            settings.accounts.get(self.name) != self.profile
            or not isinstance(operations, list) or "mail_read" not in operations
            or not settings.can_read(self.name, self.reader, "mail")
        ):
            raise Problem("no_access")
        if self.reviews and (
            get_reviews(self.hass, account=self.name) is not self.reviews
            or not self.reviews.serving(
                self.name, "mail", self.handler, owner=self.reader, builtin=True
            )
            or settings.telegram_for(self.reader) is None
        ):
            raise Problem("unavailable")
        if self.proposer is not None and (
            "mail_send" not in operations
            or not settings.can_propose(self.name, self.proposer, "mail")
            or self.reply and not settings.can_read(self.name, self.proposer, "mail")
        ):
            raise Problem("no_access")
        if self.guard:
            self.guard()

    async def _users(self):
        self.check_local()
        users = await self.hass.auth.async_get_users()
        self.check_local()
        active = {u.id for u in users if u.is_active and not u.system_generated}
        if self.reader not in active or self.proposer is not None and self.proposer not in active:
            raise Problem("no_access")

    async def check_token(self, token):
        """Also called on the HA loop before commands on an open TLS session."""
        await self._users()
        data = self.entry.data
        required = {"mail_read"}
        if self.proposer is not None:
            required.add("mail_send")
        # A read keeps its answer when another call refreshes the token. A draft
        # or submission still ends with the credential that it started with.
        refreshed = (
            self.proposer is None and self._token_data is not data["token"]
            and accounts.same_grant(self._data, data)
        )
        if (
            self._token_data is not data["token"] and not refreshed
            or mail_credential(self._data if refreshed else data) != token
            or not required.issubset(self.runtime.granted)
            or not required.issubset(permissions(data, self.email))
        ):
            raise Problem("no_access")

    async def check(self, access):
        await self.check_token(access.credential)

    async def authorize(self):
        """Request a fresh, single-read credential. Proposal rights never supply it."""
        await self._users()
        if self.proposer is not None:
            await accounts.async_check_proposal(
                self.hass, self.name, "mail_send", self.proposer
            )
            await self._users()
        access = await accounts.async_read_access(
            self.hass, self.name, "mail_read",
            self.proposer if self.reply else self.reader,
        )
        self.check_local()
        if access.provider == "yandex":
            access = replace(access, email=mailbox(access.email))
        if (
            access.provider != self.profile.provider
            or not access.credential.isascii() or not access.credential.isprintable()
            or self._token_data is not None and (
                self._token_data is not self.entry.data["token"]
                and not (
                    self.proposer is None and accounts.same_grant(self._data, self.entry.data)
                )
                or access.email != self.email
            )
        ):
            raise Problem("no_access")
        self._data = self.entry.data
        self._token_data = self._data["token"]
        self.email = access.email
        await self.check(access)
        return access

    async def write_token(self, source):
        """Only a live execution callback can use the bound session for submission."""
        if not self.write_pending or not self.guard or not self.proposer:
            raise Problem("no_access")
        self.guard()
        # Verify both operations immediately before taking the write credential
        # from this exact session. Also catches a changed Yandex default address.
        await self.authorize()
        token = mail_credential(self.entry.data)
        if self.profile.provider == "yandex" and self.email != source:
            raise Problem("mail_stale")
        self.write_pending = False
        return token
