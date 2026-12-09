"""Read-only inventory and transport boundary for the explorer."""

import asyncio
from dataclasses import dataclass
from math import isfinite
from struct import pack
from typing import Protocol


UNIT_SYMBOLS = {
    "amperes": "A",
    "cubic-feet-per-minute": "cfm",
    "cubic-meters-per-hour": "m³/h",
    "cubic-meters-per-second": "m³/s",
    "degrees-celsius": "°C",
    "degrees-fahrenheit": "°F",
    "hertz": "Hz",
    "kilopascals": "kPa",
    "kilowatt-hours": "kWh",
    "kilowatts": "kW",
    "liters-per-second": "L/s",
    "meters-per-second": "m/s",
    "parts-per-million": "ppm",
    "pascals": "Pa",
    "percent": "%",
    "revolutions-per-minute": "rpm",
    "seconds": "s",
    "volts": "V",
    "watts": "W",
}

DEFAULT_BINARY_STATES = ("Inactive", "Active")
BINARY_OBJECT_TYPES = {"binary-input", "binary-output", "binary-value"}


def binary_state_labels(inactive, active):
    return tuple(str(label) if label else default
                 for label, default in zip((inactive, active), DEFAULT_BINARY_STATES))


def state_label(number, labels, first):
    if type(number) is int and 0 <= number - first < len(labels):
        label = labels[number - first]
        if label.strip():
            return label
    return str(number)


@dataclass(frozen=True)
class ObjectIdentifier:
    object_type: str
    instance: int

    def __str__(self) -> str:
        return f"{self.object_type},{self.instance}"

    @property
    def short(self) -> str:
        kind = self.object_type
        if kind.isdecimal():
            return f"Type {kind} #{self.instance}"
        if kind == "device":
            prefix = "DV"
        elif "-" in kind:
            prefix = "".join(part[0] for part in kind.split("-") if part).upper()
        else:
            prefix = kind[:2].upper()
        return f"{prefix}{self.instance}"


@dataclass(frozen=True)
class Point:
    identifier: ObjectIdentifier
    name: str
    description: str
    properties: tuple["Property", ...] = ()
    observed_at: str = ""
    present_value: "Property | None" = None
    commandable: bool = False

    @property
    def name_known(self) -> bool:
        return bool(self.name) and self.name != str(self.identifier)

    @property
    def label(self) -> str:
        return f"{self.identifier.short} · {self.name}" if self.name_known else self.identifier.short


@dataclass(frozen=True)
class Device:
    instance: int
    name: str
    points: tuple[Point, ...]
    address: str = ""
    last_seen: str = ""
    point_count: int | None = None

    @property
    def object_identifier(self):
        return ObjectIdentifier("device", self.instance)


@dataclass(frozen=True)
class Property:
    name: str
    value: str | int | float | bool
    units: str = ""
    identifier: str = ""
    data_type: str = ""
    states: tuple[str, ...] = ()
    state_text: tuple[str, ...] = ()

    @property
    def binary_state(self) -> int | None:
        return {"0": 0, "inactive": 0, "1": 1, "active": 1}.get(str(self.value).lower())

    @property
    def display_units(self) -> str:
        return UNIT_SYMBOLS.get(self.units, self.units)

    @property
    def state_labels(self) -> tuple[str, ...]:
        return self.states or self.state_text

    @property
    def state_kind(self) -> str:
        return "enumerated" if self.states else "unsigned"

    @property
    def state_number(self) -> int | None:
        if self.states:
            return self.binary_state
        if self.state_text:
            if type(self.value) is int:
                return self.value
            if isinstance(self.value, str) and len(self.value) <= 10 and self.value.isdecimal():
                return int(self.value)
        return None

    @property
    def display_value(self) -> str:
        if self.state_labels and (number := self.state_number) is not None:
            return state_label(number, self.state_labels, 0 if self.states else 1)
        if self.identifier == "units":
            units = str(self.value)
            return UNIT_SYMBOLS.get(units, units)
        if self.data_type == "real" and isinstance(self.value, float) and isfinite(self.value):
            try:
                binary = pack("!f", self.value)
            except OverflowError:
                return str(self.value)
            for digits in range(1, 10):
                text = format(self.value, f".{digits}g")
                number = float(text)
                try:
                    candidate = pack("!f", number)
                except OverflowError:
                    continue
                if candidate == binary:
                    if 1e-4 <= abs(number) < 1e7 or number == 0:
                        return str(number)
                    return text
        return str(self.value)


class ReadAdapter(Protocol):
    async def read_properties(
        self, device: Device, point: Point
    ) -> tuple[Property, ...]: ...


class DemoAdapter:
    device = Device(
        1001,
        "Training AHU",
        (
            Point(ObjectIdentifier("analog-input", 1), "Supply air temperature",
                  "Temperature downstream of the supply fan"),
            Point(ObjectIdentifier("binary-input", 1), "Supply fan status",
                  "Supply fan run feedback"),
        ),
    )

    async def read_properties(
        self, device: Device, point: Point
    ) -> tuple[Property, ...]:
        await asyncio.sleep(1.5)
        if device != self.device or point not in device.points:
            raise ValueError("Point is outside the demo project.")
        reading = (
            Property("Present value", 18.5, "°C", "present-value")
            if point.identifier.object_type == "analog-input"
            else Property("Present value", 1, identifier="present-value", states=("Stopped", "Running"))
        )
        return (
            Property("Object name", point.name),
            Property("Object identifier", str(point.identifier), identifier="object-identifier"),
            Property("Description", point.description),
            reading,
        )

    async def read_present_values(self, selection, publish):
        original_points = {point.identifier: point for point in self.device.points}
        for index, (_, point, _) in enumerate(selection):
            properties = await self.read_properties(self.device, original_points[point.identifier])
            publish((index, next(prop for prop in properties if prop.identifier == "present-value")))
