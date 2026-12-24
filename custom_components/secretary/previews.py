"""Redact addresses in previews of untrusted provider data."""

from ipaddress import IPv6Address
from unicodedata import category

_DOMAIN_DOTS = frozenset(".\uff0e")
_IDEOGRAPHIC_DOTS = frozenset("\u3002\uff61")
_TIME_COLONS = frozenset(":\uff1a")
_ANGLE_DELIMITERS = {"<": ">", "＜": "＞", "﹤": "﹥"}
_DELIMITERS = {
    **_ANGLE_DELIMITERS, "«": "»", "‹": "›", "⟨": "⟩",
    "(": ")", "（": "）", "[": "]", "［": "］",
}
_CLOSERS = frozenset(_DELIMITERS.values())
_PROSE_DELIMITERS = _DELIMITERS.keys() | _DELIMITERS.values()
_LOCAL_PUNCT = frozenset(".!#$%&'*+/=?^_`{|}~-")


def _is_local(ch: str) -> bool:
    if ch in _LOCAL_PUNCT:
        return True
    # Some prose delimiters are Unicode symbols and would also match a local part.
    return ch not in _PROSE_DELIMITERS and category(ch)[0] in ("L", "M", "N", "S")


def _is_domain(ch: str) -> bool:
    return category(ch)[0] in ("L", "M", "N") or ch == "-"


def _is_clock_time(text: str, start: int, end: int) -> bool:
    hour_text = text[start:end]
    if (
        not 1 <= len(hour_text) <= 2
        or end + 2 >= len(text)
        or text[end] not in _TIME_COLONS
    ):
        return False
    minute_text = text[end + 1 : end + 3]
    # Decimal digits, including full-width digits, can be parsed by int().
    return (
        hour_text.isdecimal()
        and 0 <= int(hour_text) <= 23
        and minute_text.isdecimal()
        and 0 <= int(minute_text) <= 59
        and (end + 3 == len(text) or not text[end + 3].isdigit())
    )


def _is_escaped(text: str, index: int) -> bool:
    start = index
    while start > 0 and text[start - 1] == "\\":
        start -= 1
    return (index - start) % 2 != 0


def _local_start(text: str, pos: int, at: int) -> int:
    closing = at - 1
    if closing >= pos and text[closing] == '"' and not _is_escaped(text, closing):
        opening = text.rfind('"', pos, closing)
        while opening >= pos and _is_escaped(text, opening):
            opening = text.rfind('"', pos, opening)
        if opening >= pos and (opening == pos or not _is_local(text[opening - 1])):
            return opening

    start = at
    while start > pos and _is_local(text[start - 1]):
        start -= 1
    return start


def _normalize_ipv4(value: str) -> str | None:
    parts = value.split(".")
    if len(parts) != 4 or not all(
        1 <= len(part) <= 3 and part.isascii() and part.isdigit() and int(part) <= 255
        for part in parts
    ):
        return None
    return ".".join(str(int(part)) for part in parts)


def _is_address_literal(inner: str) -> bool:
    if inner[:5].lower() == "ipv6:":
        addr = inner[5:]
        head, sep, tail = addr.rpartition(":")
        if sep and "." in tail:
            normalized = _normalize_ipv4(tail)
            if normalized is None:
                return False
            addr = f"{head}:{normalized}"
        try:
            IPv6Address(addr)
        except ValueError:
            return False
        return True
    return _normalize_ipv4(inner) is not None


def _redact_emails(text: str) -> str:
    """Redact dotted addresses, address literals and explicit angle-bracket mailboxes."""
    matches: list[tuple[int, int]] = []

    def add_match(start: int, end: int) -> None:
        # The confirmed quoted address can contain earlier matches.
        while matches and start < matches[-1][1]:
            start = min(start, matches.pop()[0])
        matches.append((start, end))

    cursor = 0
    length = len(text)
    while (at := text.find("@", cursor)) != -1:
        cursor = at + 1
        start = _local_start(text, 0, at)
        if matches and text[start] != '"':
            start = max(start, matches[-1][1])
        if start == at:
            continue

        if cursor < length and text[cursor] == "[":
            close = text.find("]", cursor + 1)
            if close > cursor + 1:
                inner = text[cursor + 1 : close]
                if _is_address_literal(inner):
                    cursor = close + 1
                    add_match(start, cursor)
                    continue

        end = cursor
        while end < length and _is_domain(text[end]):
            end += 1
        if end == cursor:
            continue

        # Check for a closer after the candidate domain and any trailing whitespace.
        angle_enclosed = any_enclosed = False
        close = _DELIMITERS.get(text[start - 1]) if start else None
        if close:
            probe = end
            while probe < length and (
                _is_domain(text[probe])
                or text[probe] in _DOMAIN_DOTS
                or text[probe] in _IDEOGRAPHIC_DOTS
            ):
                probe += 1
            ws_probe = probe
            while ws_probe < length and text[ws_probe].isspace():
                ws_probe += 1
            angle_enclosed = (
                text[start - 1] in _ANGLE_DELIMITERS
                and ws_probe < length and text[ws_probe] == close
            )
            any_enclosed = ws_probe < length and text[ws_probe] in _CLOSERS

        dots = 0
        used_dot = False
        prev_start = cursor
        label = text[cursor:end]
        all_numeric = label.isascii() and label.isdigit()
        while end + 1 < length:
            sep = text[end]
            if sep in _DOMAIN_DOTS:
                is_dot = True
            elif not used_dot and sep in _IDEOGRAPHIC_DOTS:
                is_dot = False
            else:
                break
            if not _is_domain(text[end + 1]):
                break
            label_start = end + 1
            label_end = label_start + 1
            while label_end < length and _is_domain(text[label_end]):
                label_end += 1
            label = text[label_start:label_end]
            if not is_dot and not (
                angle_enclosed
                or (text[prev_start:end].isascii() and label.isascii())
                or (dots == 0 and (text[start:at].isascii() or any_enclosed))
            ):
                break
            # An IPv4 address's last octet can look like an hour before a port.
            all_numeric_domain = all_numeric and dots >= 2
            if not (sep == "." and all_numeric_domain) and _is_clock_time(
                text, label_start, label_end
            ):
                break
            dots += 1
            used_dot = used_dot or is_dot
            prev_start, end = label_start, label_end
            all_numeric = all_numeric and label.isascii() and label.isdigit()
        if dots or (
            start > 0 and end < length
            and text[end] == _ANGLE_DELIMITERS.get(text[start - 1])
            and not any(ch.isspace() for ch in text[start:at])
        ):
            add_match(start, end)
            cursor = end

    parts: list[str] = []
    pos = 0
    for start, end in matches:
        parts.extend((text[pos:start], "[redacted]"))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _preview(value: str) -> str:
    """Show only short printable metadata. Never infer recipients from it."""
    text = "".join(c if c.isprintable() else " " for c in value)
    text = _redact_emails(text)
    return text if len(text) <= 160 else text[:159] + "…"
