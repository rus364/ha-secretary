"""Synthetic provider protocol tests. No HA installation or network required."""

import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import (
    DEVICE,
    GOOGLE,
    VERIFY,
    DeviceChallenge,
    available,
    callback_code,
    digest,
    identity,
    permissions,
    provider_binding,
    scopes,
    token_data,
    validate_session,
)
from custom_components.secretary.settings import Account


class OAuthTest(unittest.TestCase):
    def test_carddav_parser_is_a_manifest_requirement(self):
        component = Path(__file__).resolve().parents[1] / "custom_components" / "secretary"
        manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("defusedxml==0.7.1", manifest["requirements"])

    def test_explicit_app_binding_only(self):
        self.assertEqual(provider_binding("google:home"), "google")
        self.assertEqual(provider_binding("yandex:office"), "yandex")
        for name in (None, "unknown:x", "google", "yandex: ", "apps.googleusercontent.com"):
            self.assertIsNone(provider_binding(name))

    def test_browser_callback(self):
        flow = uuid4().hex
        redirect = "https://my.home-assistant.io/redirect/oauth"
        state = {"flow_id": flow, "redirect_uri": redirect}
        data = {"state": state, "code": uuid4().hex}
        end = time.monotonic() + 30
        self.assertEqual(callback_code(data, flow, redirect, end), data["code"])
        for payload, reason in (
            ({"error": "access_denied"}, "cancelled"),
            ({"code": data["code"]}, "mismatch"),
            ({**data, "state": {**state, "flow_id": uuid4().hex}}, "mismatch"),
            ({**data, "state": {**state, "redirect_uri": VERIFY}}, "mismatch"),
            ({**data, "iss": "https://oauth.yandex.ru"}, "mismatch"),
            ({"state": state}, "mismatch"),
        ):
            with self.assertRaisesRegex(Problem, reason):
                callback_code(payload, flow, redirect, end)
        with self.assertRaisesRegex(Problem, "expired"):
            callback_code(data, flow, redirect, 0)

    def device_response(self):
        return {
            "verification_url": VERIFY,
            "device_code": uuid4().hex,
            "user_code": uuid4().hex[:8],
            "expires_in": 60,
            "interval": 5,
        }

    @patch("custom_components.secretary.providers.time.monotonic")
    def test_device_url_interval_backoff_and_expiry(self, clock):
        self.assertEqual(VERIFY, "https://oauth.yandex.ru/device")
        self.assertEqual(DEVICE, "https://oauth.yandex.ru/device/code")
        response = self.device_response()
        with self.assertRaisesRegex(Problem, "mismatch"):
            DeviceChallenge.start(
                {**response, "verification_url": VERIFY + "?data"},
                requested_scope="login:info",
            )
        clock.return_value = 10
        # The live service returns this alias of the documented address.
        live = {**response, "verification_url": "https://ya.ru/device"}
        DeviceChallenge.start(live, requested_scope="login:info")
        challenge = DeviceChallenge.start(response, requested_scope="login:info")
        for key in ("device_code", "user_code"):
            self.assertNotIn(response[key], repr(challenge))
        with self.assertRaisesRegex(Problem, "pending"):
            challenge.poll()
        clock.return_value = 15
        self.assertEqual(challenge.poll()["code"], response["device_code"])
        challenge.slow_down()
        clock.return_value = 20
        with self.assertRaisesRegex(Problem, "pending"):
            challenge.poll()
        clock.return_value = 70
        with self.assertRaisesRegex(Problem, "expired"):
            challenge.poll()

    def test_device_scope_is_defaulted_only_when_omitted(self):
        requested = "login:email login:info mail:imap_ro mail:smtp"
        challenge = DeviceChallenge.start(self.device_response(), requested_scope=requested)
        response = {"access_token": uuid4().hex, "expires_in": 3600}
        self.assertEqual(challenge.token(response)["scope"], requested)
        self.assertEqual(token_data(response)["scope"], "")
        for reported, expected in (
            ("", ""),
            (None, ""),
            (["mail:smtp"], ""),
            ("mail:imap_ro", "mail:imap_ro"),
        ):
            with self.subTest(scope=reported):
                token = challenge.token({**response, "scope": reported})
                self.assertEqual(token["scope"], expected)
                self.assertEqual(token_data(response, token)["scope"], expected)

    def test_account_key_uses_verified_provider_id(self):
        subject, app = uuid4().hex, uuid4().hex
        info = {"id": subject, "client_id": app}
        first, _ = identity("yandex", app, info)
        again, _ = identity("yandex", app, {**info, "login": uuid4().hex})
        self.assertEqual(first, again)
        self.assertNotIn(subject, first)
        self.assertNotEqual(first, identity("google", app, {"sub": subject})[0])
        for provider, response in (("google", info), ("yandex", {**info, "client_id": ""})):
            with self.assertRaisesRegex(Problem, "identity_error"):
                identity(provider, app, response)

    def test_minimum_permissions_and_partial_grant(self):
        selected = ["mail_read", "tasks_read", "tasks_write"]
        self.assertCountEqual(
            scopes("google", selected), ["openid", GOOGLE + "gmail.readonly", GOOGLE + "tasks"]
        )
        data = {
            "provider": "google",
            "operations": selected,
            "token": {"scope": GOOGLE + "tasks " + GOOGLE + "gmail.send"},
        }
        self.assertEqual(permissions(data, None), ["tasks_read", "tasks_write"])
        data["operations"] = ["tasks_read"]
        self.assertEqual(permissions(data, None), ["tasks_read"])
        data["token"] = {}
        self.assertEqual(permissions(data, None), [])
        self.assertEqual(
            scopes("google", ["calendar_read"]), ["https://www.googleapis.com/auth/calendar.events.readonly", "openid"]
        )

    def test_yandex_scopes_password_and_email_binding(self):
        selected = ["calendar_list", "calendar_read", "free_busy", "calendar_write"]
        self.assertCountEqual(
            scopes("yandex", selected),
            [
                "login:info", "calendar:calendars.read", "calendar:events.read",
                "calendar:free_busy.read", "calendar:events.write", "login:email",
            ],
        )
        self.assertCountEqual(
            scopes("yandex", selected[:-1]),
            ["login:info", "calendar:calendars.read", "calendar:events.read", "calendar:free_busy.read"],
        )
        self.assertCountEqual(
            scopes("yandex", ["calendar_list", "calendar_read", "calendar_write"]),
            ["login:info", "calendar:calendars.read", "calendar:events.read", "calendar:events.write"],
        )
        self.assertEqual(scopes("yandex", []), ["login:info"])
        self.assertCountEqual(scopes("google", ["calendar_write"]), [GOOGLE + "calendar.events", "openid"])
        profile = Account.from_options({"provider": "yandex", "features": ["tasks", "mail"]})
        self.assertEqual(available(profile), ("mail_read", "mail_send"))
        self.assertCountEqual(
            scopes("yandex", ["contacts_read"]), ["login:info", "login:email"]
        )
        with self.assertRaisesRegex(Problem, "unsupported"):
            scopes("yandex", ["tasks_read"])
        email = uuid4().hex + "@example.invalid"
        data = {
            "provider": "yandex",
            "operations": ["contacts_read", "mail_read"],
            "token": {"scope": "mail:imap_ro CardDAV"},
        }
        self.assertEqual(permissions(data, None), [])
        self.assertEqual(permissions(data, email), ["mail_read"])
        data.update(contacts_user=digest(email), contacts_password=uuid4().hex)
        self.assertEqual(permissions(data, email), ["contacts_read", "mail_read"])
        self.assertEqual(permissions(data, "changed" + email), ["mail_read"])

    def test_contact_write_scopes_and_read_prerequisite(self):
        selected = ["contacts_read", "contacts_write"]
        self.assertEqual(scopes("google", selected), [GOOGLE + "contacts", "openid"])
        self.assertEqual(scopes("yandex", selected), scopes("yandex", ["contacts_read"]))
        data = {"provider": "google", "operations": selected, "token": {"scope": GOOGLE + "contacts"}}
        self.assertEqual(permissions(data, None), selected)
        self.assertEqual(permissions({**data, "operations": ["contacts_read"]}, None), ["contacts_read"])
        self.assertEqual(permissions({**data, "operations": ["contacts_write"]}, None), [])
        data["token"]["scope"] = GOOGLE + "contacts.readonly"
        self.assertEqual(permissions(data, None), ["contacts_read"])

    def test_refresh_rotation_and_omissions(self):
        base = {"access_token": uuid4().hex, "expires_in": "3600"}
        initial = token_data(
            {**base, "scope": "openid", "refresh_token": uuid4().hex, "id_token": uuid4().hex}
        )
        self.assertNotIn("id_token", initial)
        renewed = token_data(base, initial)
        self.assertEqual(renewed["refresh_token"], initial["refresh_token"])
        self.assertEqual(renewed["scope"], "openid")
        rotated = token_data({**base, "scope": "", "refresh_token": uuid4().hex}, initial)
        self.assertNotEqual(rotated["refresh_token"], initial["refresh_token"])
        self.assertEqual(rotated["scope"], "")
        validate_session(rotated)
        with self.assertRaisesRegex(Problem, "expired"):
            validate_session({**token_data(base), "expires_at": 0})
        with self.assertRaisesRegex(Problem, "reauth_required"):
            validate_session({})
        with self.assertRaisesRegex(Problem, "invalid_response"):
            token_data({"expires_in": 3600})
