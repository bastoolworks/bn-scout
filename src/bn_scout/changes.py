"""Typed settings and verified writes shared by direct edits and templates."""

import math
from dataclasses import dataclass, replace
from struct import pack, unpack

from bn_scout.explorer import Device, Point, Property, state_label


@dataclass(frozen=True)
class Target:
    device: Device
    point: Point
    property_id: str
    priority: int | None = None

    @property
    def label(self):
        return f"{self.device.name} · {self.point.name} · {self.property_id}"


@dataclass(frozen=True)
class Setting:
    value: str | int | float | bool | None
    kind: str
    units: str = ""
    states: tuple[str, ...] = ()
    state_count: int | None = None

    @property
    def display_value(self):
        if self.value is None:
            return "—"
        if self.states and type(self.value) is int:
            return state_label(self.value, self.states, 0 if self.kind == "enumerated" else 1)
        return Property("", self.value, data_type=self.kind).display_value

    def parse(self, text):
        if self.kind == "character_string":
            return text
        if self.kind == "device_instance":
            return parse_device_instance(text)
        if self.kind == "boolean":
            if text.lower() not in {"true", "false"}:
                raise ValueError("Enter true or false.")
            return text.lower() == "true"
        if self.kind in {"real", "double"}:
            value = float(text)
            if not math.isfinite(value):
                raise ValueError("Enter a finite number.")
            if self.kind == "real":
                try:
                    value = unpack("!f", pack("!f", value))[0]
                except OverflowError as error:
                    raise ValueError("Value is outside the BACnet Real range.") from error
            return value
        if self.kind in {"unsigned", "signed", "enumerated"}:
            try:
                value = int(text)
            except ValueError:
                key = text.strip().casefold()
                first = 0 if self.kind == "enumerated" else 1
                matches = [number for number, label in enumerate(self.states, first)
                           if key and label.strip().casefold() == key]
                if len(matches) != 1:
                    raise ValueError("Enter a valid state number or a unique state label.") from None
                value = matches[0]
            return self.validate_integer(value)
        raise ValueError(f"Unsupported setting type {self.kind}.")

    def validate_integer(self, value):
        lower, upper = (-2**31, 2**31 - 1) if self.kind == "signed" else (0, 2**32 - 1)
        if self.states:
            lower, upper = (0, len(self.states) - 1) if self.kind == "enumerated" else (1, len(self.states))
        elif self.state_count is not None:
            lower, upper = 1, self.state_count
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"Enter an integer from {lower} to {upper}.")
        return value

    def select_state(self, value, labels, kind):
        if self.kind != kind or self.states != labels:
            raise ValueError("The BACnet state labels or datatype changed. Refresh the point and try again.")
        return self.validate_integer(value)

    def compatible(self, other):
        return (self.kind, self.units, self.states, self.state_count) == (
            other.kind, other.units, other.states, other.state_count
        )


def parse_device_instance(text):
    try:
        number = int(text.strip().lower().removeprefix("device,"))
    except ValueError as error:
        raise ValueError("Enter a BACnet device instance from 0 to 4194302.") from error
    if not 0 <= number <= 4194302:
        raise ValueError("Enter a BACnet device instance from 0 to 4194302.")
    return number


@dataclass(frozen=True)
class Change:
    target: Target
    old: Setting
    new: Setting


@dataclass(frozen=True)
class Outcome:
    change: Change
    state: str
    actual: Setting | None = None
    detail: str = ""
    effective: Setting | None = None


class Rejected(Exception):
    pass


class MissingProperty(Rejected):
    pass


async def verify_changes(adapter, changes, publish, *, validate=None):
    results = []
    for change in changes:
        try:
            async with adapter.client() as client:
                if validate is not None:
                    await validate(client, change.target)
                result = await verify_change(adapter, client, change)
        except (OSError, TimeoutError, ValueError, Rejected) as error:
            result = Outcome(change, "Unavailable", detail=str(error))
        publish(result)
        results.append(result)
    return tuple(results)


async def verify_change(adapter, client, change, *, read_current=None, read_after=None):
    read_current = read_current if read_current is not None else adapter.read_setting
    current = await read_current(client, change.target)
    if not current.compatible(change.old) or current.value != change.old.value:
        return Outcome(change, "Review again", current, "Value or type changed since preview.")
    if current.value == change.new.value:
        return Outcome(change, "Unchanged", current)
    return await write_and_verify(adapter, client, change, read_current=read_after or read_current)


def property_units(units):
    return "degrees-celsius" if units == "°C" else units


async def write_selected(adapter, entries, requested, publish, *, preflight=None):
    """Resolve live datatypes before writing, then verify each target independently."""
    changes = []
    async with adapter.client() as client:
        for checked, (target, prop) in enumerate(entries, 1):
            try:
                current = await adapter.read_setting(client, target)
                if (property_units(current.units) != property_units(prop.units)
                        or (prop.data_type and prop.data_type != current.kind)):
                    raise ValueError("The units or datatype changed. Refresh and try again.")
                if prop.state_labels:
                    value = current.select_state(requested, prop.state_labels, prop.state_kind)
                    observed = prop.state_number
                else:
                    value = current.parse(requested)
                    observed = current.parse(str(prop.value))
                if current.value != observed:
                    outcome = Outcome(Change(target, current, current), "Review again", current,
                                      "The value changed since it was displayed.")
                    publish((target, outcome, ""))
                    continue
                changes.append(Change(target, current, replace(current, value=value)))
            except (OSError, TimeoutError, ValueError, Rejected) as error:
                publish((target, None, str(error) or type(error).__name__))
            finally:
                if preflight is not None:
                    preflight(checked)

        if changes and any(not change.old.compatible(changes[0].old) for change in changes):
            for change in changes:
                publish((change.target, None, "BACnet datatypes, units or state labels differ."))
            return

        for change in changes:
            try:
                outcome = await verify_change(adapter, client, change)
                publish((change.target, outcome, ""))
            except (OSError, TimeoutError, ValueError, Rejected) as error:
                publish((change.target, None, str(error) or type(error).__name__))


async def command_priority_values(adapter, entries, requested, publish):
    async with adapter.client() as client:
        for target, _ in entries:
            try:
                if target.property_id != "present-value" or target.priority is None or not 1 <= target.priority <= 16:
                    raise ValueError("Choose a valid command priority.")
                current = await adapter.read_setting(client, target)
                if requested is not None and not current.compatible(requested):
                    raise ValueError("The BACnet datatype, units or state labels changed. Refresh the point.")
                value = None if requested is None else requested.value
                change = Change(target, current, replace(current, value=value))
                if current.value == value:
                    effective = await adapter.read_setting(client, replace(target, priority=None))
                    outcome = Outcome(change, "Unchanged", current, effective=effective)
                else:
                    outcome = await write_and_verify(adapter, client, change)
                publish((target, outcome, ""))
            except (OSError, TimeoutError, ValueError, Rejected) as error:
                publish((target, None, str(error) or type(error).__name__))


async def write_and_verify(adapter, client, change, *, read_current=None):
    lost_reply = False
    try:
        await adapter.write_setting(client, change.target, change.new)
    except Rejected as error:
        return Outcome(change, "Rejected", detail=str(error))
    except (TimeoutError, OSError):
        lost_reply = True
    target = change.target
    if target.property_id == "object-identifier" and change.new.kind == "device_instance":
        instance = change.new.value
        device = target.device
        if target.point.identifier == device.object_identifier:
            device = replace(device, instance=instance)
        target = replace(target, device=device,
                         point=replace(target.point, identifier=replace(target.point.identifier, instance=instance)))
    try:
        reader = read_current if read_current is not None else adapter.read_setting
        actual = await reader(client, target)
    except (TimeoutError, OSError, ValueError, Rejected) as error:
        return Outcome(change, "Unverified", detail=str(error))
    if actual.compatible(change.new) and actual.value == change.new.value:
        detail = "Verified by readback after the acknowledgement was lost." if lost_reply else ""
        effective = None
        if change.target.priority:
            try:
                effective = await adapter.read_setting(client, replace(change.target, priority=None))
                detail = f"{detail} Effective present value: {effective.display_value}.".strip()
            except (TimeoutError, OSError, ValueError, Rejected):
                detail = f"{detail} Effective present value unavailable.".strip()
        return Outcome(change, "Verified", actual, detail, effective)
    return Outcome(change, "Unverified" if lost_reply else "Readback mismatch", actual)


async def read_targets(adapter, targets):
    settings = []
    async with adapter.client() as client:
        for target in targets:
            try:
                settings.append((target, await adapter.read_setting(client, target), ""))
            except (OSError, TimeoutError, ValueError, Rejected) as error:
                settings.append((target, None, str(error)))
    return tuple(settings)


async def validate_point_write(adapter, client, target):
    name = await adapter._read(client, target.device, str(target.point.identifier), "object-name")
    if name is None or str(name) != target.point.name:
        raise ValueError("The live point name does not match the inventory.")
    await adapter.require_write_mode(client, target)


async def plan_settings(adapter, requests, publish):
    changes, blocked = [], []
    async with adapter.client() as client:
        for completed, (target, value, units) in enumerate(requests, 1):
            try:
                await validate_point_write(adapter, client, target)
                old = await adapter.read_setting(client, target)
                if units is not None and property_units(units) != old.units:
                    raise ValueError(f"The controller reports units {old.units or '(none)'}.")
                new = None if value is None else old.parse(value)
                changes.append(Change(target, old, replace(old, value=new)))
            except (OSError, TimeoutError, ValueError, Rejected) as error:
                blocked.append(f"{target.label} · {error}")
            publish((completed, len(requests)))
    return tuple(changes), tuple(blocked)


async def write_value(adapter, target, value, *, expected_states=(), expected_kind="enumerated"):
    async with adapter.client() as client:
        current = await adapter.read_setting(client, target)
        value = (current.select_state(value, expected_states, expected_kind)
                 if expected_states else current.parse(value))
        if target.property_id == "max-manager" and not 0 <= value <= 127:
            raise ValueError("Max Manager must be between 0 and 127.")
        new = replace(current, value=value)
        change = Change(target, current, new)
        if current.value == new.value:
            return Outcome(change, "Unchanged", current)
        return await write_and_verify(adapter, client, change)
