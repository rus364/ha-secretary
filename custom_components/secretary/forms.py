"""Selectors shared by service and provider flows."""

from collections import Counter
from collections.abc import Mapping

import voluptuous as vol
from homeassistant.helpers import selector

from .approvals import BUILTIN_ACTIONS
from .settings import FEATURES


def _mode(checkboxes: bool) -> selector.SelectSelectorMode:
    """Checkboxes show every option at once. The dropdown closes after each pick."""
    if checkboxes:
        return selector.SelectSelectorMode.LIST
    return selector.SelectSelectorMode.DROPDOWN


def choices(
    labels: dict[str, str], *, multiple: bool = False, compact: bool = False, key: str = ""
) -> selector.SelectSelector:
    """Labels are data. A translation under the optional key replaces a fixed option's label."""
    counts = Counter(labels.values())
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(
                    value=value,
                    label=label if counts[label] == 1 else f"{label} ({value})",
                )
                for value, label in labels.items()
            ],
            multiple=multiple,
            mode=_mode(multiple and not compact),
            **({"translation_key": key} if key else {}),
        )
    )


def translated(
    key: str, values: tuple[str, ...], *, multiple: bool = False
) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(values),
            translation_key=key,
            multiple=multiple,
            mode=_mode(multiple),
        )
    )


async def active_users(hass) -> dict[str, str]:
    return {
        user.id: user.name or user.id
        for user in await hass.auth.async_get_users()
        if user.is_active and not user.system_generated
    }


def calendar_labels(found) -> dict[str, str]:
    # The editor stores one ID per line. A single selection must never grant two IDs.
    # choices() adds the ID only where two calendars would look the same.
    return {
        info.id: f"{info.name} ({info.relation})"
        for info in found or () if info.id.splitlines() == [info.id]
    }


def _grant_keys(features):
    for feature in features:
        yield "read", feature
        if feature == "mail":
            yield "text", feature
        if feature in BUILTIN_ACTIONS:
            yield "propose", feature


def grant_fields(users, features):
    # Checkbox lists of every user would bury the suggested owner.
    return {
        vol.Optional(f"{action}_{feature}"): choices(users, multiple=True, compact=True)
        for action, feature in _grant_keys(features)
    }


def grant_values(users, read, propose, mail_text=()):
    grants = {
        f"{action}_{feature}": [uid for uid in group if uid in users]
        for action, mapping in (("read", read), ("propose", propose))
        for feature, group in mapping.items()
    }
    if mail_text:
        grants["text_mail"] = [uid for uid in mail_text if uid in users]
    return grants


def selected_grants(form, features):
    """Read flat wizard fields or the editor's per-feature sections."""
    result = {"feature_read": {}, "feature_propose": {}, "mail_text": []}
    for action, feature in _grant_keys(features):
        group = form.get(f"access_{feature}", form)
        key = f"{action}_{feature}"
        if not isinstance(group, Mapping) or key not in group:
            continue
        if action == "text":
            result["mail_text"] = group[key]
        else:
            result[f"feature_{action}"][feature] = group[key]
    return result
