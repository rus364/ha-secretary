"""Edit vCard 3.0 and 4.0 without reserializing untouched content lines."""

from dataclasses import dataclass
import json
import re

from .contact_fields import (
    MAX_ENTRIES, NAME_PARTS, ContactValue, entry_fingerprint, field_fingerprints, format_name,
    note_text, text, update_display_name,
)
from .planner import Problem, folded
from .providers import digest

_SINGLE = {
    "FN": "display_name", "NICKNAME": "nickname", "ORG": "organization",
    "TITLE": "job_title", "NOTE": "note",
}
_MULTIPLE = {"EMAIL": "emails", "TEL": "phones"}
_REVIEW_GROUPS = {prop: (key,) for prop, key in (_SINGLE | _MULTIPLE).items()}
_REVIEW_GROUPS["N"] = ("family_name", "given_name")
_ATTACHMENTS = {"PHOTO": "photo", "SOUND": "sound", "LOGO": "logo", "KEY": "key"}
_DELETE_KINDS = {
    **_SINGLE, **_MULTIPLE, **_ATTACHMENTS, "N": "given_name",
    "ADR": "address", "LABEL": "address", "BDAY": "birthday", "X-ABDATE": "event",
    "ANNIVERSARY": "event", "URL": "website", "RELATED": "relation", "X-ABRELATEDNAMES": "relation",
    "IMPP": "messenger", "X-SOCIALPROFILE": "messenger", "X-JABBER": "messenger",
    "X-SKYPE": "messenger", "X-ICQ": "messenger", "X-AIM": "messenger",
    "CATEGORIES": "group", "X-CATEGORIES": "group", "X-GROUP": "group",
}
_DELETE_SKIP = {
    "VERSION", "UID", "REV", "PRODID", "SOURCE", "PROFILE", "CLIENTPIDMAP",
    "X-ABLABEL", "X-ABADR", "X-ABUID", "X-ABSHOWAS",
}
_REVIEW_TYPES = (
    "text", "uri", "date", "date-time", "date-and-or-time", "time", "timestamp",
    "boolean", "integer", "float", "utc-offset", "language-tag",
)
_SPLIT_HEADER = re.compile(r'((?:[^":]|"[^"]*")*):')
_SPLIT_PARAMS = re.compile(r';(?=(?:[^"]*"[^"]*")*[^"]*$)')


def _unsafe():
    return Problem("contact_card_format")


def _parts(value, delimiter):
    """Split structured values without changing their original escaping."""
    parts = re.split(rf"(\\.|{re.escape(delimiter)})", value)
    result = [parts[0]]
    for separator, tail in zip(parts[1::2], parts[2::2], strict=True):
        if separator == delimiter:
            result.append(tail)
        else:
            result[-1] += separator + tail
    return result


def _decode(value, limit=512, *, note=False):
    def unescape(match):
        char = match[1]
        if char not in ("\\", ",", ";", "n", "N"):
            raise _unsafe()
        return "\n" if char in ("n", "N") else char

    value = re.sub(r"\\(.|$)", unescape, value)
    if limit is None:
        return value
    return note_text(value) if note else text(value, limit)


def _encode(value):
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", r"\n")


def _single_value(value):
    if len(_parts(value, ",")) != 1:
        raise _unsafe()
    return value


def _name_parts(parts, *, allow_opaque=False):
    decoded = []
    for part in parts:
        try:
            decoded.append(" ".join(map(_decode, _parts(part, ","))))
        except Problem:
            if not allow_opaque:
                raise
            decoded.append(None)
    return tuple(decoded)


def _fold(line, newline):
    parts, current, size = [], [], 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            parts.append("".join(current))
            current, size = [" "], 1
        current.append(char)
        size += width
    parts.append("".join(current))
    return newline.join(parts) + newline


@dataclass(frozen=True)
class _Line:
    raw: str
    unfolded: str

    @property
    def property(self):
        return re.split(r"[;:]", self.unfolded, maxsplit=1)[0].upper().rpartition(".")

    def parse(self, *, uri=False, review=False):
        match = _SPLIT_HEADER.match(self.unfolded)
        if match is None or len(match[1]) > 4096:
            raise _unsafe()
        head = match[1]
        types = []
        allowed = _REVIEW_TYPES if review else ("text", "uri") if uri else ("text",)
        for param in _SPLIT_PARAMS.split(head)[1:]:
            key, sep, value = param.partition("=")
            if not sep:
                raise _unsafe()
            value = value.strip('"')
            key = key.upper()
            if key == "ENCODING" or (key == "CHARSET" and value.upper() != "UTF-8"):
                raise _unsafe()
            if key == "VALUE" and value.lower() not in allowed:
                raise _unsafe()
            if key == "TYPE":
                types.extend(kind.strip('"') for kind in value.split(","))
        return head, self.unfolded[match.end():], tuple(types)


class VCard:
    def __init__(self, source, *, creating=False):
        self.source = source
        self._creating = creating
        self.lines = []
        self.newline = "\r\n" if source.partition("\n")[0].endswith("\r") else "\n"
        physical = re.findall(r"[^\n]*\n|[^\n]+$", source)
        for raw in physical:
            line = raw.removesuffix("\n").removesuffix("\r")
            if self.lines and line.startswith((" ", "\t")):
                previous = self.lines[-1]
                self.lines[-1] = _Line(previous.raw + raw, previous.unfolded + line[1:])
            else:
                self.lines.append(_Line(raw, line))
        self.properties = {}
        if (
            len(self.lines) < 3 or self.lines[0].unfolded.upper() != "BEGIN:VCARD"
            or self.lines[-1].unfolded.upper() != "END:VCARD"
        ):
            raise _unsafe()
        for index, line in enumerate(self.lines[1:-1], 1):
            field = line.property[-1]
            if field in ("BEGIN", "END"):
                raise _unsafe()
            self.properties.setdefault(field, []).append(index)
        self.version = self._one("VERSION")[2]
        if self.version not in ("3.0", "4.0"):
            raise _unsafe()

    @classmethod
    def new(cls, uid):
        return cls(
            f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nN:;;;;\r\nFN:\r\nEND:VCARD\r\n", creating=True,
        )

    def fingerprint(self):
        """Hash managed fields for readback verification."""
        fields = self.fields()
        for key in _MULTIPLE.values():
            if key in fields:
                fields[key] = entry_fingerprint((entry.value, entry.types) for entry in fields[key])
        fields["unreadable"] = sorted(fields["unreadable"])
        return digest(json.dumps(fields, sort_keys=True))

    def strict_fingerprints(self):
        """Record managed values without the verification normalization of entries."""
        values = self.fields()
        values.pop("unreadable")
        for key in _MULTIPLE.values():
            if key in values:
                values[key] = [(entry.value, entry.types, entry.label) for entry in values[key]]
        try:
            _, _, names = self._names()
        except Problem:
            pass
        else:
            for key, part in zip(NAME_PARTS, names, strict=True):
                try:
                    values[key] = tuple(map(_decode, _parts(part, ",")))
                except Problem:
                    values[key] = part
        return field_fingerprints(values)

    def _one(self, field):
        indices = self.properties.get(field, [])
        if len(indices) > 1:
            raise _unsafe()
        if not indices:
            return None, field, ""
        index = indices[0]
        head, value, _ = self.lines[index].parse()
        return index, head, value

    def _names(self):
        index, head, value = self._one("N")
        parts = _parts(value, ";")
        if len(parts) > 5:
            raise _unsafe()
        parts.extend([""] * (5 - len(parts)))
        return index, head, parts

    def _entries(self, property_name):
        indices = self.properties.get(property_name, [])
        if len(indices) > MAX_ENTRIES:
            raise _unsafe()
        labels = self._labels()
        result = []
        for index in indices:
            line = self.lines[index]
            _, value, types = line.parse(uri=property_name == "TEL")
            label = labels.get(line.property[0], "")
            result.append(ContactValue(_decode(_single_value(value)), label, types, index))
        return tuple(result)

    def _labels(self):
        labels = {
            self.lines[index].property[0]: index
            for index in self.properties.get("X-ABLABEL", [])
            if self.lines[index].property[0]
        }
        result = {}
        for group, index in labels.items():
            try:
                result[group] = _decode(self.lines[index].parse()[1], 128)
            except Problem:
                pass  # A vendor label can remain opaque.
        return result

    def fields(self):
        result, unreadable = {}, set()
        try:
            _, _, parts = self._names()
        except Problem:
            unreadable.update(("given_name", "family_name"))
        else:
            for key, part in zip(("family_name", "given_name"), parts[:2], strict=True):
                try:
                    result[key] = _decode(_single_value(part))
                except Problem:
                    unreadable.add(key)
        for field, key in _SINGLE.items():
            try:
                value = self._one(field)[2]
                if field == "ORG":
                    value = _parts(value, ";")[0]
                if field == "NICKNAME":  # Many cards leave commas in other text unescaped.
                    value = _single_value(value)
                result[key] = _decode(value, note=key == "note")
            except Problem:
                unreadable.add(key)
        for field, key in _MULTIPLE.items():
            try:
                result[key] = self._entries(field)
            except Problem:
                unreadable.add(key)
        return {**result, "unreadable": frozenset(unreadable)}

    def changed_groups(self, updated):
        """Identify properties changed by an edit, including derived name changes."""
        return tuple(
            keys for prop, keys in _REVIEW_GROUPS.items()
            if [self.lines[index].unfolded for index in self.properties.get(prop, ())]
            != [updated.lines[index].unfolded for index in updated.properties.get(prop, ())]
        )

    def adjusted_name(self, key):
        part = self._names()[2][NAME_PARTS.index(key)]
        return text(" ".join(map(_decode, _parts(part, ","))))

    def deletion_details(self):
        """Decode each property independently for the deletion card."""
        labels = self._labels()
        for line in self.lines[1:-1]:
            group, _, prop = line.property
            if prop in _DELETE_SKIP or prop.startswith(("X-ADDRESSBOOK", "X-ABMETA")):
                continue
            kind = _DELETE_KINDS.get(prop, "other")
            label = labels.get(group, "")
            if label.startswith("_$!<") and label.endswith(">!$_"):
                label = label[4:-4]
            if not label and kind == "other":
                label = re.split(r"[;:]", line.unfolded, maxsplit=1)[0].rsplit(".", 1)[-1]
            if prop in _ATTACHMENTS:
                yield kind, label, ""
                continue
            try:
                _, value, types = line.parse(review=True)
            except Problem:
                yield kind, label, None
                continue
            if prop == "N":
                parts = _parts(value, ";")
                if len(parts) > len(NAME_PARTS):
                    yield kind, label, None
                else:
                    for name, part in zip(NAME_PARTS, parts):
                        if part:
                            yield name, label, self._review_value(_parts(part, ","))
                continue
            if prop in ("ADR", "ORG"):
                parts = [item for part in _parts(value, ";") for item in _parts(part, ",") if item]
            elif prop in ("CATEGORIES", "X-CATEGORIES", "NICKNAME"):
                parts = _parts(value, ",")
            else:
                parts = [value]
            value = self._review_value(parts)
            if value and kind in ("birthday", "event"):
                value = re.sub(r"^(\d{4})(\d{2})(\d{2})$", r"\1-\2-\3", value)
            if value and prop in _MULTIPLE and not label and types:
                value = " · ".join((value, *types))
            if value != "":
                yield kind, label, value

    @staticmethod
    def _review_value(parts):
        try:
            return ", ".join(_decode(part, None) for part in parts)
        except Problem:
            return None

    def edit(self, change):
        fields = self.fields()
        singles = change.singles()
        touched = set(singles) | {key for key in _MULTIPLE.values() if change.changes_entries(key)}
        if touched & fields["unreadable"]:
            raise _unsafe()
        replacements, additions = {}, []

        def put(index, head, value, *, clear=False):
            if clear:
                if index is not None:
                    replacements[index] = ""
            elif index is None:
                additions.append(_fold(f"{head}:{value}", self.newline))
            else:
                replacements[index] = _fold(f"{head}:{value}", self.newline)

        display_name = singles.pop("display_name", None)
        display, parts = None, None
        names = {
            part: singles[key] for part, key in enumerate(("family_name", "given_name"))
            if key in singles and singles[key] != fields[key]
        }
        if names:
            index, head, parts = self._names()
            if display_name is None and "display_name" in fields and not self._creating:
                display = update_display_name(
                    fields["display_name"], _name_parts(parts, allow_opaque=True), names,
                )
            for part, value in names.items():
                parts[part] = _encode(value)
            put(index, head, ";".join(parts))

        for field, key in _SINGLE.items():
            if key not in singles or singles[key] == fields[key]:
                continue
            index, head, original = self._one(field)
            value = _encode(singles[key])
            units = _parts(original, ";")[1:] if field == "ORG" else []
            put(index, head, ";".join([value, *units]), clear=not value and not units)

        for field, key in _MULTIPLE.items():
            if not change.changes_entries(key):
                continue
            entries = fields[key]
            updated = change.entries(key, entries)
            fields[key] = updated
            keep = {entry.slot for entry in updated}
            for entry in entries:
                if entry.slot not in keep:
                    replacements[entry.slot] = ""
            for entry in updated:
                if entry.slot is not None:
                    continue
                head = field + (";VALUE=text" if field == "TEL" and self.version == "4.0" else "")
                if entry.types:
                    head += ";TYPE=" + entry.types[0]
                put(None, head, _encode(entry.value))

        if display_name is not None or self._creating:
            display = display_name
            if not display:
                display = format_name(_name_parts(parts if parts is not None else self._names()[2]))
            if not display and self._creating and display_name is None:
                fallback = [singles.get(key, "") for key in ("organization", "nickname")]
                fallback.extend(fields[key][0].value for key in _MULTIPLE.values() if fields[key])
                display = next((value for value in fallback if folded(value)), "")
            if not folded(display):
                raise Problem("invalid_contact")
        if display is not None and display != fields.get("display_name"):
            index, head, _ = self._one("FN")
            put(index, head, _encode(text(display)))

        removed_groups = {
            group for index, replacement in replacements.items()
            if not replacement
            for group, _, field in (self.lines[index].property,)
            if group and field in _MULTIPLE
        }
        groups_in_use = {
            line.property[0] for i, line in enumerate(self.lines)
            if line.property[-1] != "X-ABLABEL" and replacements.get(i, line.raw)
        }
        for index in self.properties.get("X-ABLABEL", []):
            group = self.lines[index].property[0]
            if group and group in removed_groups - groups_in_use:
                replacements[index] = ""
        return "".join(
            replacements.get(index, line.raw) for index, line in enumerate(self.lines[:-1])
        ) + "".join(additions) + self.lines[-1].raw
