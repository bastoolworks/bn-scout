"""Versioned template interchange and a transactional local library."""

import json
import math
import sqlite3
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path

from bn_scout.changes import Change, Outcome, Rejected, Setting, Target, verify_change
from bn_scout.explorer import ObjectIdentifier, Point


@dataclass(frozen=True)
class Profile:
    vendor: int
    model: str
    firmware: str


@dataclass(frozen=True)
class Entry:
    identifier: ObjectIdentifier
    point_name: str
    property_id: str
    setting: Setting


@dataclass(frozen=True)
class Template:
    name: str
    profile: Profile
    entries: tuple[Entry, ...]

    def data(self):
        return {"version": 1, **asdict(self)}

    @classmethod
    def load(cls, data):
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("Unsupported template format.")
        name = data["name"]
        profile = Profile(**data["profile"])
        if (not isinstance(name, str) or not name.strip() or type(profile.vendor) is not int or not 0 <= profile.vendor <= 65535
                or not all(isinstance(x, str) and x.strip() for x in (profile.model, profile.firmware))):
            raise ValueError("Template name and equipment profile are required.")
        entries = []
        seen = set()
        for row in data["entries"]:
            identifier = ObjectIdentifier(**row["identifier"])
            point_name = row["point_name"]
            property_id = row["property_id"]
            raw = row["setting"]
            if not isinstance(raw["states"], (tuple, list)):
                raise ValueError("State labels must be a list.")
            setting = Setting(**(raw | {"states": tuple(raw["states"])}))
            key = (identifier, property_id)
            expected = {
                "character_string": str, "boolean": bool, "real": float, "double": float,
                "unsigned": int, "signed": int, "enumerated": int,
            }.get(setting.kind)
            if (key in seen or type(identifier.instance) is not int
                    or not 0 <= identifier.instance <= 4194302
                    or not transferable(identifier.object_type, property_id)
                    or not isinstance(point_name, str) or not point_name.strip()
                    or type(setting.value) is not expected
                    or not isinstance(setting.units, str)
                    or any(not isinstance(state, str) for state in setting.states)
                    or (setting.state_count is not None and (
                        setting.kind != "unsigned" or type(setting.state_count) is not int
                        or not 1 <= setting.state_count <= 2**32 - 1))):
                raise ValueError("Invalid or duplicate template setting.")
            if isinstance(setting.value, float) and not math.isfinite(setting.value):
                raise ValueError("Template numbers must be finite.")
            if type(setting.value) is int:
                setting.validate_integer(setting.value)
            elif type(setting.value) is float:
                setting.parse(str(setting.value))
            if property_id == "description" and setting.kind != "character_string":
                raise ValueError("Descriptions must be text.")
            seen.add(key)
            # Version 1 libraries and project files may contain old description entries.
            if property_id != "description":
                entries.append(Entry(identifier, point_name, property_id, setting))
        return cls(name.strip(), profile, tuple(entries))


def transferable(object_type, prop):
    values = {"analog-value", "binary-value", "multi-state-value",
              "integer-value", "positive-integer-value"}
    return object_type in values and prop in {"description", "relinquish-default", "present-value"}


def template_value_property(point):
    if not transferable(point.identifier.object_type, "present-value"):
        return None
    if point.commandable or any(prop.identifier in {"priority-array", "relinquish-default"}
                                for prop in point.properties):
        return "relinquish-default"
    return "present-value"


def library(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE IF NOT EXISTS templates (name TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    return connection


def put_template(path, template, *, original=None, replace=False):
    template = Template.load(template.data())
    if not template.entries and original is None:
        raise ValueError("A template requires at least one point value.")
    database = library(path)
    try:
        with database:
            if original is not None:
                removed = database.execute("DELETE FROM templates WHERE name = ?", (original,))
                if removed.rowcount != 1:
                    raise ValueError("The original template is no longer in the library.")
            if replace:
                database.execute("DELETE FROM templates WHERE name = ?", (template.name,))
            database.execute("INSERT INTO templates VALUES (?, ?)",
                             (template.name, json.dumps(template.data(), allow_nan=False)))
    finally:
        database.close()


def remove_template(path, template):
    database = library(path)
    try:
        with database:
            row = database.execute("SELECT payload FROM templates WHERE name = ?", (template.name,)).fetchone()
            if row is None or Template.load(json.loads(row[0])) != template:
                raise ValueError("The template changed. Reopen the library and try again.")
            removed = database.execute("DELETE FROM templates WHERE name = ? AND payload = ?",
                                       (template.name, row[0]))
            if removed.rowcount != 1:
                raise ValueError("The template changed. Reopen the library and try again.")
    finally:
        database.close()


def list_templates(path):
    database = library(path)
    try:
        return tuple(Template.load(json.loads(row[0])) for row in
                     database.execute("SELECT payload FROM templates ORDER BY name"))
    finally:
        database.close()


async def read_profile(adapter, client, device):
    keys = ("vendor-identifier", "model-name", "firmware-revision")
    identifier = f"device,{device.instance}"
    properties = await adapter._multiple(client, device, identifier, keys) or {}
    for key in keys:
        if key not in properties:
            properties[key] = await adapter._read(client, device, identifier, key)
    vendor, model, firmware = (properties[key] for key in keys)
    if vendor is None or not model or not firmware:
        raise ValueError(f"{device.name} did not provide an equipment profile.")
    return Profile(int(vendor), str(model), str(firmware))


async def make_template(adapter, device, points, name, publish, *, denied=()):
    entries, skipped = [], []
    total = len(points)
    publish((0, total))
    async with adapter.client() as client:
        profile = await read_profile(adapter, client, device)
        bulk_available = True
        for completed, point in enumerate(points, 1):
            prop = template_value_property(point)
            if prop is None or (point.identifier, prop) in denied:
                skipped.append(f"{point.label} · Value is outside the transferable settings or is read-only.")
                publish((completed, total))
                continue
            target = Target(device, point, prop)
            try:
                fields = await adapter.read_template_fields(client, target) if bulk_available else None
                bulk_available = bool(fields)
                fields = fields or {}
                label = fields.get("object-name") or await adapter._read(
                    client, device, str(point.identifier), "object-name"
                )
                if not label:
                    raise ValueError("Object name unavailable.")
                # A readable default identifies a commandable point even when the inventory is stale.
                if fields.get("relinquish-default") is not None:
                    target = Target(device, point, "relinquish-default")
                    if (point.identifier, target.property_id) in denied:
                        raise ValueError("Relinquish default is read-only.")
                if target.property_id == "present-value":
                    await adapter.require_write_mode(client, target)
                setting = await adapter.read_setting(client, target, fields=fields)
                if setting.value is None:
                    raise ValueError("No transferable value returned.")
                entries.append(Entry(point.identifier, str(label), target.property_id, setting))
            except (OSError, ValueError, TimeoutError, Rejected) as error:
                skipped.append(f"{point.label} · {target.property_id}: {error}")
            publish((completed, total))
    return Template(name, profile, tuple(entries)), tuple(skipped)


async def compare_template(adapter, template, devices, publish):
    entries = tuple(entry for entry in template.entries if entry.property_id != "description")
    if not entries:
        return (), ("This template contains no captured point values.",)
    async with adapter.client() as client:
        async def compare_device(device):
            try:
                profile = await read_profile(adapter, client, device)
                if profile != template.profile:
                    raise ValueError("Vendor, model or firmware differs.")
            except (OSError, ValueError, Rejected) as error:
                publish(device.name)
                return (), (f"{device.name} · {error}",)
            changes, blocked = [], []
            for entry in entries:
                target = Target(device, Point(entry.identifier, entry.point_name, ""), entry.property_id)
                try:
                    old = await adapter.read_template_setting(client, target, entry.setting)
                    new = resolve_template_setting(target, old, entry.setting)
                    changes.append(Change(target, old, new))
                except (OSError, ValueError, Rejected) as error:
                    blocked.append(f"{target.label} · {error}")
            publish(device.name)
            return changes, blocked

        comparisons = await adapter.read_across_links(devices, compare_device)
    return (tuple(change for changes, _ in comparisons for change in changes),
            tuple(reason for _, blocked in comparisons for reason in blocked))


def resolve_template_setting(target, live, saved):
    if live.compatible(saved):
        return saved
    if (not target.point.identifier.object_type.startswith("multi-state-")
            or live.kind != "unsigned" or saved.kind != live.kind or live.units != saved.units
            or not live.states or not saved.states):
        raise ValueError("Datatype, units or state labels differ.")

    # A controller can change state numbers when its available modes change.
    saved.validate_integer(saved.value)
    label = saved.states[saved.value - 1].strip()
    key = label.casefold()
    if not key or sum(state.strip().casefold() == key for state in saved.states) != 1:
        raise ValueError("The saved state has a blank or ambiguous label.")
    matches = [number for number, state in enumerate(live.states, 1) if state.strip().casefold() == key]
    if len(matches) > 1:
        raise ValueError(f'Saved state "{label}" is ambiguous on this device.')
    if not matches:
        available = ", ".join(state.strip() for state in live.states if state.strip()) or "none"
        raise ValueError(f'Saved state "{label}" is unavailable. Available states: {available}.')
    return replace(live, value=matches[0])


async def verify_template_changes(adapter, template, changes, publish):
    results = []
    profiles = {}

    def report(result):
        results.append(result)
        publish(result)

    try:
        async with adapter.client() as client:
            for change in changes:
                device = change.target.device
                key = device.instance, device.address
                if key not in profiles:
                    try:
                        actual = await read_profile(adapter, client, device)
                        profiles[key] = None if actual == template.profile else "Device profile changed since preview."
                    except (OSError, ValueError, Rejected) as error:
                        profiles[key] = str(error) or type(error).__name__
                if (reason := profiles[key]) is not None:
                    report(Outcome(change, "Unavailable", detail=reason))
                    continue
                try:
                    read_current = partial(adapter.read_template_setting, expected=change.new)
                    read_after = partial(read_current, check_write_mode=False)
                    result = await verify_change(adapter, client, change, read_current=read_current, read_after=read_after)
                except (OSError, ValueError, Rejected) as error:
                    result = Outcome(change, "Unavailable", detail=str(error) or type(error).__name__)
                report(result)
    except (OSError, ValueError, Rejected) as error:
        for change in changes[len(results):]:
            report(Outcome(change, "Unavailable", detail=str(error) or type(error).__name__))
    return tuple(results)
