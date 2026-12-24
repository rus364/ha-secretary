"""Google People API transport and field-level contact changes."""

import json
import re

from .bounded import read_json, single_attempt
from .contact_fields import (
    MAX_ENTRIES, NAME_PARTS, ContactValue, field_fingerprints, format_name, note_text, text,
    update_display_name,
)
from .planner import Problem
from .providers import digest

_BASE = "https://people.googleapis.com/v1/"
_FIELDS = {
    "names": {
        "given_name": "givenName", "family_name": "familyName", "display_name": "unstructuredName",
    },
    "nicknames": {"nickname": "value"},
    "organizations": {"organization": "name", "job_title": "title"},
    "biographies": {"note": "value"},
    "emailAddresses": {"emails": "value"},
    "phoneNumbers": {"phones": "value"},
}
CONTACT_MASK = "names,nicknames,emailAddresses,phoneNumbers,organizations,biographies,metadata"
_DELETE_MASK = CONTACT_MASK + (
    ",addresses,ageRanges,birthdays,calendarUrls,clientData,coverPhotos,events,externalIds,"
    "genders,imClients,interests,locales,locations,memberships,miscKeywords,occupations,"
    "photos,relations,sipAddresses,skills,urls,userDefined"
)
_NAME_PARTS = ("familyName", "givenName", "middleName", "honorificPrefix", "honorificSuffix")
_OUTPUT = {
    "names": {"displayName", "displayNameLastFirst"},
    "emailAddresses": {"formattedType"},
    "phoneNumbers": {"formattedType", "canonicalForm"},
    "organizations": {"formattedType"},
}
_DELETE_METADATA = {"resourceName", "etag", "metadata"}
_DELETE_OMIT = {"ageRanges", "clientData", "locales"}
_DELETE_KINDS = {
    "addresses": "address", "birthdays": "birthday", "calendarUrls": "event",
    "events": "event", "photos": "photo", "coverPhotos": "cover_photo",
    "relations": "relation", "imClients": "messenger", "sipAddresses": "messenger", "urls": "website",
    **{group: next(iter(keys)) for group, keys in _FIELDS.items()},
}
_SYSTEM_GROUPS = {
    "myContacts", "starred", "friends", "family", "coworkers", "all", "blocked", "chat", "voicemail",
}


async def _group_names(session, token, resources):
    """Resolve display names without putting provider IDs or system groups on the card."""
    resources = list(dict.fromkeys(resources))[:200]
    if not resources:
        return {}
    try:
        async with session.request(
            "GET", _BASE + "contactGroups:batchGet",
            params=[("groupFields", "groupType,name"), *[("resourceNames", key) for key in resources]],
            headers={"Authorization": "Bearer " + token}, allow_redirects=False, timeout=5,
        ) as response:
            if response.status != 200:
                return {}
            rows = (await read_json(response)).get("responses", [])
        groups = {}
        for row in rows:
            key = row["requestedResourceName"]
            group = row.get("contactGroup") or {}
            if group.get("groupType") == "SYSTEM_CONTACT_GROUP":
                groups[key] = ""
            elif isinstance(name := group.get("name"), str) and name:
                groups[key] = name
        return groups
    except Exception:
        return {}


def _date_value(row):
    value = row.get("date")
    if not isinstance(value, dict):
        return None
    year, month, day = (value.get(key, 0) for key in ("year", "month", "day"))
    if any(type(part) is not int for part in (year, month, day)):
        return None
    if 1 <= month <= 12 and 1 <= day <= 31:
        return f"{year:04d}-{month:02d}-{day:02d}" if 1 <= year <= 9999 else f"--{month:02d}-{day:02d}"
    if 1 <= year <= 9999 and not day:
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
        if not month:
            return f"{year:04d}"
    return None


def _deletion_values(field, row):
    """Yield human values without serialized People API objects."""
    kind = _DELETE_KINDS.get(field, "other")
    if field in ("photos", "coverPhotos"):
        if not row.get("default"):
            yield kind, "", ""
        return
    if field == "externalIds":
        value, id_type = row.get("value"), row.get("type")
        if isinstance(value, str) and value and isinstance(id_type, str) and id_type:
            value = f"{value} · {id_type}"
        yield kind, "", value if isinstance(value, str) and value else None
        return
    if field in ("names", "organizations"):
        keys = {attribute: key for key, attribute in _FIELDS[field].items()}
        if field == "names":
            keys.update(zip(_NAME_PARTS, NAME_PARTS, strict=True))
            keys["displayName"] = "display_name"
        skip = _OUTPUT.get(field, set()) - keys.keys()
        for key, value in row.items():
            if key in keys and value not in (None, ""):
                if key == "displayName" and row.get("unstructuredName") == value:
                    continue
                yield keys[key], "", value if isinstance(value, str) else None
            elif (
                key not in skip and key not in ("metadata", "type")
                and key != "id" and not key.endswith(("Id", "ID")) and isinstance(value, str) and value
            ):
                yield "other", key, value
        return
    if field == "addresses":
        components = ("poBox", "streetAddress", "extendedAddress", "city", "region", "postalCode", "country")
        value = row.get("formattedValue") or ", ".join(
            row[key] for key in components if isinstance(row.get(key), str) and row[key]
        )
    elif field in ("birthdays", "events"):
        value = _date_value(row) or row.get("text")
    elif field == "calendarUrls":
        value = row.get("url")
    elif field == "relations":
        value = row.get("person")
    elif field == "imClients":
        value = row.get("username")
    else:
        value = row.get("value")
    label = (row.get("key") if field == "userDefined" else field) if kind == "other" else ""
    if value is None and kind == "other":
        for key, stored in row.items():
            if (
                key not in ("key", "type", "formattedType", "etag", "resourceName")
                and key != "id" and not key.endswith(("Id", "ID")) and isinstance(stored, str) and stored
            ):
                yield kind, field, stored
        return
    if isinstance(value, str) and value:
        if kind in ("emails", "phones", "address", "relation", "event", "messenger", "website"):
            suffixes = (row.get("displayName"), row.get("formattedType") or row.get("type"), row.get("protocol"))
            value = " · ".join((value, *(part for part in suffixes if isinstance(part, str) and part)))
    else:
        value = None
    yield kind, label if isinstance(label, str) else field, value


def resource_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"people/[A-Za-z0-9_-]{1,250}", value):
        raise Problem("invalid_contact")
    return value


async def request(session, token, resource, *, method="GET", fields=None, source=None, full=False):
    params, body = {}, None
    write = method != "GET"
    if method in ("GET", "POST", "PATCH"):
        params["personFields"] = _DELETE_MASK if full else CONTACT_MASK
        if full:
            params["sources"] = "READ_SOURCE_TYPE_CONTACT"
    if method == "POST":
        endpoint = "people:createContact"
        body = fields
    else:
        endpoint = resource_key(resource)
    if method == "PATCH":
        endpoint += ":updateContact"
        params["updatePersonFields"] = ",".join(fields)
        body = {"resourceName": resource, "metadata": {"sources": [source]}, **fields}
    if method == "DELETE":
        endpoint += ":deleteContact"
    try:
        async with session.request(
            method, _BASE + endpoint, params=params, json=body,
            headers={"Authorization": "Bearer " + token}, allow_redirects=False, timeout=15,
            **(single_attempt() if write else {}),
        ) as response:
            status = response.status
            if status == 403 and write:
                raise Problem("contact_read_only")
            if status in (401, 403):
                raise Problem("no_access")
            if status == 404:
                if write:
                    raise Problem("stale_contact")
                return None
            if status == 400 and method == "PATCH":
                payload = await read_json(response)
                error = payload.get("error", {})
                if error.get("status") == "FAILED_PRECONDITION" or any(
                    item.get("reason") == "failedPrecondition" for item in error.get("errors", [])
                ):
                    raise Problem("stale_contact")
            if not 200 <= status < 300:
                raise Problem(
                    "contact_uncertain" if write and (status == 408 or status >= 500) else "contact_server"
                )
            if method == "DELETE":
                return None
            payload = await read_json(response)
            if not isinstance(payload, dict):
                raise Problem("contact_uncertain" if write else "invalid_response")
            return payload
    except Problem as err:
        if write and str(err) in ("partial", "unavailable"):
            raise Problem("contact_uncertain") from None
        raise
    except Exception:
        raise Problem("contact_uncertain" if write else "contact_server") from None


def returned_key(payload):
    return resource_key(payload.get("resourceName"))


def _rows(value):
    if not isinstance(value, list) or len(value) > MAX_ENTRIES or any(
        not isinstance(row, dict) for row in value
    ):
        raise Problem("contact_card_format")
    return value


def _metadata(row):
    result = row.get("metadata", {})
    if not isinstance(result, dict):
        raise Problem("contact_card_format")
    return result


def _projection(field, row):
    """Retain writable attributes, including source primary where supplied."""
    result = {
        key: value for key, value in row.items()
        if key != "metadata" and key not in _OUTPUT.get(field, ())
    }
    if _metadata(row).get("sourcePrimary"):
        result["metadata"] = {"sourcePrimary": True}
    return result


def _fingerprint(field, rows):
    if field in ("emailAddresses", "phoneNumbers"):
        values = sorted(
            (text(row.get("value")), text(row.get("type") or "", 128).lower())
            for row in rows
        )
        return digest(json.dumps(values))
    attributes = {*_FIELDS[field].values(), "type"} - {"unstructuredName"}
    values = []
    for row in rows:
        managed = {
            key: value for key, value in row.items() if key in attributes and value not in (None, "")
        }
        if field == "biographies" and "value" in managed:
            managed["value"] = note_text(managed["value"])
        if field == "nicknames" and managed.get("type") == "DEFAULT":
            managed.pop("type")
        if managed:
            values.append(managed)
    return digest(json.dumps(values, sort_keys=True, ensure_ascii=True))


def fingerprints(fields, change):
    expected = []
    for field, rows in fields.items():
        unstructured = rows[0].get("unstructuredName") if field == "names" and rows else None
        if field == "names" and change.display_name:
            # Google may parse the structured components again after an explicit display name edit.
            expected.append(("names.displayName", digest(change.display_name)))
            for key in ("given_name", "family_name"):
                if (value := getattr(change, key)) is not None:
                    expected.append((f"names.{_FIELDS[field][key]}", digest(value)))
        else:
            expected.append((field, _fingerprint(field, rows)))
            if unstructured is not None:
                expected.append(("names.unstructuredName", digest(text(unstructured))))
    return tuple(expected)


def _strict_values(field, rows):
    keys = _FIELDS[field]
    if field in ("emailAddresses", "phoneNumbers"):
        attributes = ("value", "type", "displayName") if field == "emailAddresses" else ("value", "type")
        return {next(iter(keys)): [tuple(row.get(key) or "" for key in attributes) for row in rows]}
    if field == "names":
        keys = {**keys, **dict(zip(NAME_PARTS, _NAME_PARTS, strict=True))}
    values = {}
    for key, attribute in keys.items():
        stored = [row.get(attribute) or "" for row in rows]
        if field == "biographies":
            stored = [note_text(value) for value in stored]
        values[key] = stored if any(stored) else []
    return values


def strict_fingerprints(fields):
    """Record the managed values in the field groups sent to Google."""
    values = {}
    for field, rows in fields.items():
        values.update(_strict_values(field, rows))
    if not values.get("display_name"):
        # Google derives a missing display name from the name parts.
        values.pop("display_name", None)
    return field_fingerprints(values)


class GoogleContact:
    def __init__(self, person):
        self.person = person
        metadata = _metadata(person)
        self.sources = _rows(metadata.get("sources", []))
        self.contact_sources = [row for row in self.sources if row.get("type") == "CONTACT"]
        self.source = None
        if len(self.contact_sources) == 1:
            source = self.contact_sources[0]
            identifier, etag = source.get("id"), source.get("etag")
            if identifier and etag:
                self.source = {"type": "CONTACT", "id": text(identifier), "etag": text(etag)}

    @property
    def revision(self):
        if self.source is not None:
            return self.source["etag"]
        return digest(json.dumps(self.person, sort_keys=True))

    def _values(self, field):
        rows = _rows(self.person.get(field, []))
        return [row for row in rows if self._contact_row(row)]

    def _contact_row(self, row):
        if not self.contact_sources:
            return True
        source = _metadata(row).get("source")
        if not isinstance(source, dict) or not source.get("type"):
            # Without row provenance, a replacement could discard another value.
            raise Problem("contact_card_format")
        if source["type"] != "CONTACT":
            return False
        if self.source is not None and source.get("id") != self.source["id"]:
            raise Problem("contact_card_format")
        return True

    @staticmethod
    def _primary(field, rows):
        if field in ("names", "biographies") and len(rows) > 1:
            raise Problem("contact_card_format")
        return next((i for i, row in enumerate(rows) if _metadata(row).get("sourcePrimary")), 0)

    @staticmethod
    def _entries(rows):
        def label(row):
            parts = row.get("displayName"), row.get("formattedType", row.get("type"))
            return " · ".join(part for part in parts if part)

        return tuple(
            ContactValue(row["value"], label(row), (row["type"],) if row.get("type") else (), i)
            for i, row in enumerate(rows)
        )

    def fields(self):
        result, unreadable = {}, set()
        for field, keys in _FIELDS.items():
            try:
                rows = self._values(field)
                if field in ("emailAddresses", "phoneNumbers"):
                    result[next(iter(keys))] = self._entries(rows)
                else:
                    row = rows[self._primary(field, rows)] if rows else {}
                    read_text = note_text if field == "biographies" else text
                    result.update({
                        key: read_text(row.get("displayName" if key == "display_name" else attribute, ""))
                        for key, attribute in keys.items()
                    })
            except (KeyError, Problem):
                unreadable.update(keys)
        return {**result, "unreadable": frozenset(unreadable)}

    def edit(self, change):
        singles, updated = change.singles(), {}
        for field, keys in _FIELDS.items():
            if field in ("emailAddresses", "phoneNumbers"):
                key = next(iter(keys))
                if not change.changes_entries(key):
                    continue
                rows = self._values(field)
                try:
                    existing = self._entries(rows)
                except KeyError:
                    raise Problem("contact_card_format") from None
                entries = change.entries(key, existing)
                if list(existing) != entries:
                    updated[field] = [
                        _projection(field, rows[entry.slot]) if entry.slot is not None
                        else {"value": entry.value, **({"type": entry.types[0]} if entry.types else {})}
                        for entry in entries
                    ]
                continue
            selected = {attribute: singles[key] for key, attribute in keys.items() if key in singles}
            if not selected:
                continue
            rows = self._values(field)
            index = self._primary(field, rows)
            original = rows[index] if rows else {}
            previous = _projection(field, original)
            if field == "biographies" and "value" in previous:
                previous["value"] = note_text(previous["value"])
            row = previous.copy()
            display_name = selected.pop("unstructuredName", None)
            for attribute, value in selected.items():
                if value:
                    row[attribute] = value
                else:
                    row.pop(attribute, None)
            display_changed = display_name is not None and display_name != original.get("displayName", "")
            if row == previous and not display_changed:
                continue
            if display_name is not None:
                if display_name:
                    row["unstructuredName"] = display_name
                else:
                    row.pop("unstructuredName", None)
            elif field == "names" and isinstance(previous.get("unstructuredName"), str):
                parts = tuple(previous.get(attribute, "") for attribute in _NAME_PARTS)
                replacements = {
                    index: selected[attribute] for index, attribute in enumerate(_NAME_PARTS)
                    if attribute in selected and selected[attribute] != parts[index]
                }
                if replacements:
                    row["unstructuredName"] = update_display_name(
                        text(previous["unstructuredName"]),
                        tuple(part if isinstance(part, str) else None for part in parts),
                        replacements,
                    )
            values = [_projection(field, value) for value in rows]
            if rows:
                values.pop(index)
            # A biography with only its content type, or a nickname with only its
            # type, no longer has a value to update.
            if set(row) - {"metadata"} and (
                field not in ("biographies", "nicknames") or "value" in row
            ):
                values.insert(index, row)
            updated[field] = values
        return updated

    def preview(self, change):
        updated = self.edit(change)
        if not updated:
            return {}, ()
        if rows := updated.get("names"):
            row = rows[0]
            row["displayName"] = row.get("unstructuredName") or format_name(
                tuple(text(row.get(key, "")) for key in _NAME_PARTS)
            )
        groups = tuple(_FIELDS[group].keys() for group in updated)
        keys = {key for group in groups for key in group}
        return {key: value for key, value in GoogleContact(updated).fields().items() if key in keys}, groups

    def adjusted_value(self, key):
        for group, keys in _FIELDS.items():
            if key in keys or group == "names" and key in NAME_PARTS:
                rows = self._values(group)
                if key in ("emails", "phones"):
                    return tuple(
                        ContactValue(
                            row["value"], row.get("displayName", ""),
                            (row["type"],) if row.get("type") else (),
                        )
                        for row in rows
                    )
                values = _strict_values(group, rows)[key]
                return note_text("\n".join(map(note_text, values)))
        raise Problem("invalid_contact")

    def _deletion_rows(self, field):
        rows = self.person.get(field, [])
        for row in rows if isinstance(rows, list) else [None]:
            try:
                if not isinstance(row, dict):
                    raise Problem("contact_card_format")
                if self._contact_row(row):
                    yield row
            except Problem:
                yield None

    async def deletion_details(self, session, token):
        """Describe the values in the contact source, including attachment types."""
        details = []
        omitted = 0
        for field in sorted(self.person.keys() - _DELETE_METADATA - {"memberships"}):
            for row in self._deletion_rows(field):
                if field in _DELETE_OMIT:
                    if row is None or any(value for key, value in row.items() if key not in _DELETE_METADATA):
                        omitted += 1
                elif row is not None:
                    details.extend(_deletion_values(field, row))
                else:
                    kind = _DELETE_KINDS.get(field, "other")
                    details.append((kind, field if kind == "other" else "", None))
        resources = []
        for row in self._deletion_rows("memberships"):
            group = row.get("contactGroupMembership") if row is not None else None
            if row is not None and "domainMembership" in row:
                continue
            key = group.get("contactGroupResourceName") if isinstance(group, dict) else None
            if not isinstance(key, str) or not re.fullmatch(r"contactGroups/[A-Za-z0-9_-]{1,250}", key):
                details.append(("group", "", None))
            elif key.rsplit("/", 1)[1] not in _SYSTEM_GROUPS:
                resources.append(key)
        groups = await _group_names(session, token, resources)
        details.extend(("group", "", groups.get(key)) for key in resources if groups.get(key) != "")
        return details, omitted

    def _read_fingerprint(self, key):
        field, _, attribute = key.partition(".")
        rows = self._values(field)
        if not attribute:
            return _fingerprint(field, rows)
        row = rows[self._primary(field, rows)] if rows else {}
        return digest(text(row.get(attribute, "")))

    def matches(self, expected):
        return self.source is not None and all(
            self._read_fingerprint(field) == value for field, value in expected
        )

    def strict_fingerprints(self):
        values = {}
        for field in _FIELDS:
            try:
                values.update(_strict_values(field, self._values(field)))
            except Problem:
                continue
        return field_fingerprints(values)
