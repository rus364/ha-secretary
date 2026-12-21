"""Selectors shared by service and provider flows."""

from collections import Counter

from homeassistant.helpers import selector


def choices(
    labels: dict[str, str], *, multiple: bool = False
) -> selector.SelectSelector:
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
            mode=selector.SelectSelectorMode.DROPDOWN,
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
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )
