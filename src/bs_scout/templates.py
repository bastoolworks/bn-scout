"""Versioned template interchange and a transactional local library."""

import json
import math
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from bs_scout.changes import Change, MissingProperty, Rejected, Setting, Target
from bs_scout.explorer import ObjectIdentifier, Point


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
            if setting.kind not in {"character_string", "boolean"}:
                setting.parse(str(setting.value))
            if property_id == "description" and setting.kind != "character_string":
                raise ValueError("Descriptions must be text.")
            seen.add(key)
            entries.append(Entry(identifier, point_name, property_id, setting))
        if not entries:
            raise ValueError("A template requires at least one setting.")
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
    database = library(path)
    try:
        with database:
            if replace:
                database.execute("DELETE FROM templates WHERE name = ?", (template.name,))
            if original:
                database.execute("DELETE FROM templates WHERE name = ?", (original,))
            database.execute("INSERT INTO templates VALUES (?, ?)",
                             (template.name, json.dumps(template.data(), allow_nan=False)))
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
    properties = {}
    for key in ("vendor-identifier", "model-name", "firmware-revision"):
        properties[key] = await adapter._read(client, device, f"device,{device.instance}", key)
    vendor = properties["vendor-identifier"]
    model = properties["model-name"]
    firmware = properties["firmware-revision"]
    if vendor is None or not model or not firmware:
        raise ValueError(f"{device.name} did not provide an equipment profile.")
    return Profile(int(vendor), str(model), str(firmware))


async def make_template(adapter, device, points, name, publish, *, include_setpoints=False, denied=()):
    entries, skipped = [], []
    async with adapter.client() as client:
        profile = await read_profile(adapter, client, device)
        for point in points:
            label = await adapter._read(client, device, str(point.identifier), "object-name")
            if not label:
                skipped.append(f"{point.identifier} · name unavailable")
                continue
            properties = ("description", "relinquish-default")
            value_property = template_value_property(point)
            if include_setpoints and value_property == "present-value":
                properties += ("present-value",)
            for prop in properties:
                if (point.identifier, prop) in denied:
                    continue
                if not transferable(point.identifier.object_type, prop):
                    skipped.append(f"{label} · {prop} is outside the transferable settings")
                    continue
                try:
                    target = Target(device, point, prop)
                    if prop == "present-value":
                        await adapter.require_write_mode(client, target)
                    setting = await adapter.read_setting(client, target)
                    entries.append(Entry(point.identifier, str(label), prop, setting))
                except MissingProperty as error:
                    if prop != "relinquish-default" or value_property == prop:
                        skipped.append(f"{label} · {prop}: {error}")
                except (ValueError, TimeoutError, Rejected) as error:
                    skipped.append(f"{label} · {prop}: {error}")
            publish(str(label))
    return Template(name, profile, tuple(entries)), tuple(skipped)


async def compare_template(adapter, template, devices, publish):
    changes, blocked = [], []
    async with adapter.client() as client:
        for device in devices:
            try:
                profile = await read_profile(adapter, client, device)
                if profile != template.profile:
                    raise ValueError("Vendor, model or firmware differs.")
            except (ValueError, TimeoutError, Rejected) as error:
                blocked.append(f"{device.name} · {error}")
                continue
            for entry in template.entries:
                target = Target(device, Point(entry.identifier, entry.point_name, ""), entry.property_id)
                identifier = str(entry.identifier)
                try:
                    name = await adapter._read(client, device, identifier, "object-name")
                    if str(name) != entry.point_name:
                        raise ValueError("Object name or identity differs.")
                    if entry.property_id == "present-value":
                        await adapter.require_write_mode(client, target)
                    old = await adapter.read_setting(client, target)
                    if not old.compatible(entry.setting):
                        raise ValueError("Datatype, units or state labels differ.")
                    changes.append(Change(target, old, entry.setting))
                except (TimeoutError, ValueError, Rejected) as error:
                    blocked.append(f"{target.label} · {error}")
            publish(device.name)
    return tuple(changes), tuple(blocked)
