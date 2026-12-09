"""Portable local project files and atomic replacement."""

import json
import os
from dataclasses import asdict, dataclass, replace
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from tempfile import NamedTemporaryFile

from bn_scout.bacnet.ip import IPConnection
from bn_scout.bacnet.serial import SerialConnection
from bn_scout.explorer import Device, ObjectIdentifier, Point, Property
from bn_scout.templates import Template


@dataclass(frozen=True)
class MonitoringSelection:
    device_instance: int
    device_address: str
    point: ObjectIdentifier
    trend: bool = True

    @classmethod
    def load(cls, row):
        selection = cls(**(row | {"point": ObjectIdentifier(**row["point"])}))
        if (type(selection.device_instance) is not int or not 0 <= selection.device_instance <= 4194302
                or not isinstance(selection.device_address, str) or type(selection.trend) is not bool
                or not isinstance(selection.point.object_type, str) or type(selection.point.instance) is not int
                or not 0 <= selection.point.instance <= 4194302):
            raise ValueError("Invalid monitoring selection in project.")
        return selection


@dataclass(frozen=True)
class Project:
    connection: IPConnection | SerialConnection | None
    devices: tuple[Device, ...]
    templates: tuple[Template, ...] = ()
    monitoring: tuple[MonitoringSelection, ...] = ()


def write_json(path, data):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def connection_data(connection):
    if isinstance(connection, IPConnection):
        return dict(asdict(connection), interface=str(connection.interface),
                    router=str(connection.router) if connection.router else None, kind="ip")
    if isinstance(connection, SerialConnection):
        return dict(asdict(connection), kind="serial")
    return None


def connection_from_data(data):
    if data is None:
        return None
    config = dict(data)
    kind = config.pop("kind")
    if kind == "ip":
        config["interface"] = IPv4Interface(config["interface"])
        config["router"] = IPv4Address(config["router"]) if config["router"] else None
        return IPConnection(**config)
    if kind == "serial":
        return SerialConnection(**config)
    raise ValueError("Unknown connection type.")


def save_project(path, project):
    write_json(path, {"version": 1, "connection": connection_data(project.connection),
                      "devices": [asdict(device) for device in project.devices],
                      "templates": [template.data() for template in project.templates],
                      "monitoring": [asdict(selection) for selection in project.monitoring]})


def load_property(row):
    if not isinstance(row, dict):
        raise ValueError("Invalid cached property.")
    states = row.get("states", [])
    if not isinstance(states, list) or len(states) not in (0, 2) or any(not isinstance(label, str) for label in states):
        raise ValueError("Invalid cached binary state labels.")
    state_text = row.get("state_text", [])
    if not isinstance(state_text, list) or any(not isinstance(label, str) for label in state_text):
        raise ValueError("Invalid cached multi-state text.")
    return Property(**(row | {"states": tuple(states), "state_text": tuple(state_text)}))


def load_project(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Unsupported BN-Scout project format.")
    connection = connection_from_data(data["connection"])
    devices = []
    seen = set()
    for item in data["devices"]:
        device = Device(**item)
        if (type(device.instance) is not int or not 0 <= device.instance <= 4194302
                or not all(isinstance(v, str) for v in (device.name, device.address, device.last_seen))
                or (device.point_count is not None and (
                    type(device.point_count) is not int or device.point_count < 0
                ))
                or (device.instance, device.address) in seen):
            raise ValueError("Invalid or duplicate device in project.")
        seen.add((device.instance, device.address))
        points = []
        for entry in device.points:
            properties = tuple(load_property(row) for row in entry.get("properties", []))
            raw_present_value = entry.get("present_value")
            present_value = load_property(raw_present_value) if raw_present_value is not None else None
            cached = (*properties, present_value) if present_value is not None else properties
            if any(type(prop.value) not in (str, int, float, bool)
                   or not isinstance(prop.name, str) or not isinstance(prop.units, str)
                   or not isinstance(prop.identifier, str) or not isinstance(prop.data_type, str)
                   for prop in cached):
                raise ValueError("Invalid cached property.")
            point = Point(**(entry | {"identifier": ObjectIdentifier(**entry["identifier"]),
                                     "properties": properties, "present_value": present_value}))
            if (type(point.identifier.instance) is not int
                    or not 0 <= point.identifier.instance <= 4194302
                    or type(point.commandable) is not bool
                    or not all(isinstance(value, str) for value in
                               (point.identifier.object_type, point.name, point.description, point.observed_at))):
                raise ValueError("Invalid point in project.")
            points.append(point)
        devices.append(replace(device, points=tuple(points)))
    templates = tuple(Template.load(row) for row in data.get("templates", []))
    monitoring = tuple(MonitoringSelection.load(row) for row in data.get("monitoring", []))
    return Project(connection, tuple(devices), templates, monitoring)
