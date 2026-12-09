"""Shared BACnet inventory and point reads."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, replace

from bacpypes3.primitivedata import Double, Real

from bn_scout.changes import MissingProperty, Rejected
from bn_scout.explorer import (
    BINARY_OBJECT_TYPES, DEFAULT_BINARY_STATES, Device, ObjectIdentifier, Point, Property, binary_state_labels, state_label,
)


BINARY_TEXT_PROPERTIES = ("inactive-text", "active-text")


def multi_state_labels(labels):
    if not isinstance(labels, (list, tuple)):
        return ()
    # Keep empty entries in place so that subsequent labels retain their BACnet index.
    return tuple(str(label) if isinstance(label, str) else "" for label in labels)


@dataclass(frozen=True)
class PointScan:
    points: tuple[Point, ...]
    expected: int

    @property
    def complete(self):
        return len(self.points) == self.expected


@dataclass(frozen=True)
class DeviceProperties:
    device: Device
    properties: tuple[Property, ...]


class ObjectReader:
    def read_client(self):
        return self.client()

    def request_link(self, device):
        # A direct serial adapter has one physical trunk.
        return None

    async def read_across_links(self, devices, read):
        groups = {}
        for device in devices:
            groups.setdefault(self.request_link(device), []).append(device)
        slots = asyncio.Semaphore(2)

        async def read_link(devices_on_link):
            async with slots:
                return [await read(device) for device in devices_on_link]

        tasks = [asyncio.create_task(read_link(group)) for group in groups.values()]
        try:
            return tuple(result for batch in await asyncio.gather(*tasks) for result in batch)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def check_reachability(self, devices, publish=None):
        async with self.read_client() as client:
            async def check(device):
                result = device, await self.probe_online(client, device)
                if publish is not None:
                    publish(result)
                return result

            return await self.read_across_links(devices, check)

    async def read_present_values(self, selection, publish):
        grouped = {}
        for index, (device, point, present) in enumerate(selection):
            grouped.setdefault(device, []).append((index, point, present))
        async with self.read_client() as client:
            async def read(device):
                for index, point, present in grouped[device]:
                    try:
                        raw = await self._read(client, device, str(point.identifier), "present-value")
                    except (OSError, TimeoutError, ValueError):
                        raw = None
                    reading = None if raw is None else self.format_property(
                        "present-value", raw, present.units, states=present.states, state_text=present.state_text
                    )
                    publish((index, reading))

            await self.read_across_links(grouped, read)

    async def probe_online(self, client, device):
        value = await self._read(client, device, f"device,{device.instance}", "object-identifier")
        return value is not None

    async def scan_device_inventories(self, devices, publish):
        if not devices:
            return True
        async with self.read_client() as client:
            async def scan(device):
                key = (device.instance, device.address)
                try:
                    result = await self.scan_points(
                        device, lambda point: publish(("point", key, point)), client=client
                    )
                except (TimeoutError, OSError):
                    return False
                publish(("inventory", key, result))
                return result.complete

            return all(await self.read_across_links(devices, scan))

    async def device_metadata(self, client, device):
        identifier = f"device,{device.instance}"
        name = await self._read(client, device, identifier, "object-name")
        count = await self._read(client, device, identifier, "object-list", 0)
        if not name:
            # A device can answer discovery before it responds to confirmed reads.
            name = await self._read(client, device, identifier, "object-name")
        # The standard Object_List includes the Device object itself.
        return replace(device, name=str(name or device.name),
                       point_count=max(0, int(count) - 1) if isinstance(count, int) else None)

    async def read_discovered_device_properties(self, client, devices, publish):
        async def read(device):
            point = Point(device.object_identifier, device.name, "")
            try:
                properties = await self.read_properties(device, point, client=client)
            except (OSError, ValueError):
                # A device can answer discovery while its Device properties remain unavailable.
                return
            publish(DeviceProperties(device, properties))

        await self.read_across_links(devices, read)

    async def scan_points(self, device, publish, *, report_progress=None, client=None):
        async with (self.client() if client is None else nullcontext(client)) as client:
            object_id = f"device,{device.instance}"
            points = {}

            def progress(phase, completed, total):
                if report_progress is not None:
                    report_progress(phase, completed, total)

            def add(identifier):
                if identifier is not None:
                    object_type, instance = identifier
                    key = ObjectIdentifier(str(object_type), instance)
                    if key not in points:
                        point = Point(key, str(key), "")
                        points[key] = point
                        publish(point)

            def update(point):
                points[point.identifier] = point
                publish(point)

            # Retry with live reads so a cached discovery count cannot complete an inventory.
            indices = (0, None) if self.prefer_indexed_inventory(device) else (None, 0)
            for _ in range(2):
                for index in indices:
                    value = await self._read(client, device, object_id, "object-list", index)
                    if value is not None:
                        break
                if value is not None:
                    break
            else:
                raise TimeoutError("The device did not return its object list.")

            if index is None:
                expected = len(value)
                progress("inventory", 0, expected)
                for completed, identifier in enumerate(value, 1):
                    add(identifier)
                    progress("inventory", completed, expected)
            else:
                expected = int(value)
                progress("inventory", 0, expected)
                completed = 0
                async for identifier in self.read_indexed_objects(client, device, object_id, expected):
                    add(identifier)
                    completed += 1
                    progress("inventory", completed, expected)
            if points:
                progress("details", 0, len(points))
                await self._load_point_names(client, device, tuple(points.values()), update, progress)
            return PointScan(tuple(points.values()), expected)

    def prefer_indexed_inventory(self, device):
        return False

    async def read_indexed_objects(self, client, device, object_id, count):
        for index in range(1, count + 1):
            yield await self._read(client, device, object_id, "object-list", index)

    @staticmethod
    def point_summary_properties(point):
        kind = point.identifier.object_type
        properties = ("object-name", "description", "present-value", "units")
        if kind.endswith("-value"):
            properties += ("relinquish-default",)
        if kind in BINARY_OBJECT_TYPES:
            properties += BINARY_TEXT_PROPERTIES
        elif kind.startswith("multi-state-"):
            properties += ("state-text",)
        return properties

    async def read_point_fields(self, client, device, points):
        bulk_available = True
        for point in points:
            fields = await self._multiple(
                client, device, str(point.identifier), self.point_summary_properties(point)
            ) if bulk_available else None
            bulk_available = fields is not None
            yield point, fields

    async def _load_point_names(self, client, device, points, publish, progress):
        completed = 0
        async for point, fields in self.read_point_fields(client, device, points):
            target = str(point.identifier)
            kind = point.identifier.object_type
            is_binary = kind in BINARY_OBJECT_TYPES
            is_multi_state = kind.startswith("multi-state-")
            bulk_available = fields is not None
            fields = fields if bulk_available else {}
            name = fields.get("object-name")
            if name is None:
                name = await self._read(client, device, target, "object-name")
                if name is not None:
                    fields["description"] = await self._read(client, device, target, "description")
            if name is not None:
                value, units = fields.get("present-value"), fields.get("units")
                if value is None and not bulk_available and kind.startswith(
                    ("analog-", "binary-", "multi-state-")
                ):
                    value = await self._read(client, device, target, "present-value")
                    if value is not None:
                        units = await self._read(client, device, target, "units")
                states = ()
                if is_binary and value is not None:
                    if not bulk_available:
                        for prop in BINARY_TEXT_PROPERTIES:
                            fields[prop] = await self._read(client, device, target, prop)
                    states = binary_state_labels(*(fields.get(prop) for prop in BINARY_TEXT_PROPERTIES))
                state_text = ()
                if is_multi_state and value is not None:
                    state_text = multi_state_labels(fields.get("state-text"))
                    if not state_text:
                        state_text = multi_state_labels(await self._read(client, device, target, "state-text"))
                summary = (self.format_property("present-value", value, units, states=states, state_text=state_text)
                           if value is not None else None)
                publish(replace(point, name=str(name), description=str(fields.get("description") or ""),
                                present_value=summary, commandable=fields.get("relinquish-default") is not None))
            completed += 1
            progress("details", completed, len(points))

    async def read_point_selection(self, selection):
        points = {}
        for device, point in selection:
            points.setdefault(device, []).append(point)
        async with self.read_client() as client:
            async def read_device(device):
                result = []
                for point in points[device]:
                    try:
                        properties = await self.read_properties(device, point, client=client)
                        result.append((device, point, properties, ""))
                    except (OSError, TimeoutError, ValueError) as error:
                        result.append((device, point, None, str(error) or type(error).__name__))
                return result

            return tuple(row for batch in await self.read_across_links(points, read_device) for row in batch)

    async def read_output_priorities(self, targets):
        grouped = {}
        for target in targets:
            grouped.setdefault(target.device, []).append(target)
        async with self.read_client() as client:
            async def read_device(device):
                result = []
                for target in grouped[device]:
                    effective = None
                    try:
                        effective = await self.read_setting(client, target)
                        slots = await self.read_priority_array(client, target, effective.kind)
                        result.append((target, effective, slots, ""))
                    except (OSError, ValueError, Rejected) as error:
                        result.append((target, effective, None, str(error) or type(error).__name__))
                return result

            return tuple(row for batch in await self.read_across_links(grouped, read_device) for row in batch)

    async def read_priority_array(self, client, target, kind):
        object_id = str(target.point.identifier)
        values = await self._read(client, target.device, object_id, "priority-array")
        if isinstance(values, (list, tuple)) and len(values) == 16:
            try:
                return tuple(self.decode_priority_value(value, kind) for value in values)
            except ValueError:
                pass
        slots = []
        for index in range(1, 17):
            slot = await self._setting_value(client, target.device, object_id, "priority-array", index)
            if slot.kind == "null":
                slots.append(None)
            elif slot.kind == kind:
                slots.append(slot.value)
            else:
                raise ValueError(f"Priority {index} did not match the Present Value datatype.")
        return tuple(slots)

    async def read_properties(self, device, point, *, client=None):
        target = str(point.identifier)
        is_device = point.identifier.object_type == "device"
        primary = ("object-name", "description") if is_device else ("object-name", "description", "present-value", "units")
        extra = {
            "device": ("vendor-identifier", "vendor-name", "model-name", "firmware-revision",
                       "application-software-version", "system-status", "protocol-revision"),
        }.get(point.identifier.object_type, ("status-flags", "out-of-service", "reliability", "relinquish-default"))
        is_binary = point.identifier.object_type in BINARY_OBJECT_TYPES
        is_multi_state = point.identifier.object_type.startswith("multi-state-")
        if is_binary:
            extra += BINARY_TEXT_PROPERTIES
        elif is_multi_state:
            extra += ("state-text",)
        async with (self.client() if client is None else nullcontext(client)) as app:
            properties = await self._multiple(app, device, target, ("all",)) or {}
            if "object-name" not in properties:
                if is_device:
                    name = await self._read(app, device, target, "object-name")
                    if name is None:
                        raise TimeoutError("The Device object did not respond.")
                    properties["object-name"] = name
                    # Older devices may answer only a subset of detailed reads.
                    try:
                        async with asyncio.timeout(6):
                            await self.read_fallback_properties(app, device, target, (*primary, *extra), properties)
                    except TimeoutError:
                        pass
                else:
                    await self.read_fallback_properties(app, device, target, (*primary, *extra), properties)
            elif is_multi_state and "state-text" not in properties:
                state_text = await self._read(app, device, target, "state-text")
                if state_text is not None:
                    properties["state-text"] = state_text
            if properties.get("object-name") is None:
                raise TimeoutError("The object did not respond.")
            if "present-value" not in properties and point.identifier.object_type.startswith(
                ("analog-", "binary-", "multi-state-")
            ):
                value = await self._read(app, device, target, "present-value")
                if value is not None:
                    properties["present-value"] = value
            properties["object-identifier"] = target
            states = binary_state_labels(*(properties.get(prop) for prop in BINARY_TEXT_PROPERTIES)) if is_binary else ()
            state_text = multi_state_labels(properties.get("state-text")) if is_multi_state else ()
            return tuple(
                self.format_property(prop, value, properties.get("units"), states=states, state_text=state_text)
                for prop in dict.fromkeys(("object-name", "object-identifier", *primary[1:], *extra, *properties))
                if (value := properties.get(prop)) is not None
            )

    async def read_fallback_properties(self, client, device, target, standard, properties):
        reported = await self._read(client, device, target, "property-list")
        names = tuple(dict.fromkeys((*standard, *(str(prop) for prop in reported or ()))))
        names = tuple(prop for prop in names if prop != "object-list" and prop not in properties)
        for offset in range(0, len(names), 6):
            group = names[offset:offset + 6]
            batch = await self._multiple(client, device, target, group)
            if batch:
                properties.update(batch)
            for prop in group:
                if prop not in properties:
                    value = await self._read(client, device, target, prop)
                    if value is not None:
                        properties[prop] = value
        if reported and any(str(prop) == "object-list" for prop in reported):
            count = await self._read(client, device, target, "object-list", 0)
            if count is not None:
                properties["object-list"] = f"{count} objects"

    @staticmethod
    def format_property(prop, value, units=None, *, states=(), state_text=()):
        labels = {"object-name": "Object name", "object-identifier": "Object identifier",
                  "description": "Description", "present-value": "Present value",
                  "max-manager": "Max Manager"}
        units = str(units or "")
        unit_label = "°C" if units == "degrees-celsius" else units
        data_type = "real" if isinstance(value, Real) and not isinstance(value, Double) else ""
        if isinstance(value, (Real, Double)):
            value = float(value)
        state_value = prop in {"present-value", "relinquish-default"}
        multi_state_value = prop in {"present-value", "relinquish-default", "feedback-value"}
        if multi_state_value and state_text and isinstance(value, int) and not isinstance(value, bool):
            value = int(value)
        elif prop == "state-text":
            value = ", ".join(f"{index} · {label}" for index, label in enumerate(state_text, 1) if label.strip()) or "—"
        elif state_text and prop in {"alarm-values", "fault-values"} and isinstance(value, (list, tuple)):
            value = ", ".join(state_label(int(entry), state_text, 1) for entry in value
                              if isinstance(entry, int) and not isinstance(entry, bool)) or "—"
        if prop in {"protocol-services-supported", "protocol-object-types-supported"}:
            value = str(value).replace(";", "; ")
        return Property(
            labels.get(prop, prop.replace("-", " ").capitalize()),
            value if type(value) in (str, int, float, bool) else str(value),
            unit_label if state_value else "",
            prop, data_type, states if state_value else (), state_text if multi_state_value else (),
        )

    async def read_template_fields(self, client, target):
        values = (target.property_id,)
        if target.property_id == "present-value":
            values += ("relinquish-default",)
        properties = ("object-name", "units", *values)
        kind = target.point.identifier.object_type
        if kind in BINARY_OBJECT_TYPES:
            properties += BINARY_TEXT_PROPERTIES
        elif kind.startswith("multi-state-"):
            properties += ("state-text", "number-of-states")
        return await self._multiple(client, target.device, str(target.point.identifier), properties, typed=values)

    async def read_template_setting(self, client, target, expected, *, check_write_mode=True):
        object_id = str(target.point.identifier)
        fields = await self.read_template_fields(client, target) or {}
        name = fields.get("object-name") or await self._read(client, target.device, object_id, "object-name")
        if name is None:
            raise ValueError("Could not verify the object name.")
        if str(name) != target.point.name:
            raise ValueError("Object name or identity differs.")
        if check_write_mode and target.property_id == "present-value":
            if fields.get("relinquish-default") is not None:
                raise ValueError("This point requires an explicit BACnet priority.")
            await self.require_write_mode(client, target)
        return await self.read_setting(client, target, fields=fields, expected=expected)

    async def read_setting(self, client, target, *, fields=None, expected=None):
        device_setting = (target.point.identifier.object_type == "device"
                          and target.property_id in {"object-identifier", "object-name", "max-manager"})
        if not device_setting and target.property_id not in {"description", "present-value", "relinquish-default"}:
            raise ValueError("This property is outside the editable setting types.")
        object_id = str(target.point.identifier)
        fields = fields or {}
        raw = fields.get(target.property_id)
        if raw is None:
            raw = await self._setting_value(client, target.device, object_id, target.property_id)
        if device_setting:
            return raw
        if target.property_id == "description":
            if raw.kind != "character_string":
                raise ValueError("The description is not BACnet text.")
            return raw
        async def metadata(prop):
            if prop in fields:
                return fields[prop]
            return await self._read(client, target.device, object_id, prop)

        kind = target.point.identifier.object_type
        # BACnet binary and multi-state values do not use EngineeringUnits.
        if fields and (kind in BINARY_OBJECT_TYPES or kind.startswith("multi-state-")):
            units = fields.get("units")
        else:
            units = await metadata("units")
        if expected is not None and expected.units and units is None:
            units = await self._read(client, target.device, object_id, "units")
            if units is None:
                raise ValueError("Could not verify units.")
        states = ()
        state_count = None
        if kind in BINARY_OBJECT_TYPES:
            labels = [await metadata(prop) for prop in BINARY_TEXT_PROPERTIES]
            if expected is not None:
                for index, label in enumerate(expected.states):
                    if index < len(labels) and not labels[index] and label != DEFAULT_BINARY_STATES[index]:
                        labels[index] = await self._read(client, target.device, object_id, BINARY_TEXT_PROPERTIES[index])
                        if not labels[index]:
                            raise ValueError("Could not verify state labels.")
            states = binary_state_labels(*labels)
        elif kind.startswith("multi-state-"):
            states = multi_state_labels(await metadata("state-text"))
            count = fields.get("number-of-states")
            incomplete = isinstance(count, int) and len(states) < count
            if expected is not None and expected.states and (not states or incomplete):
                states = multi_state_labels(await self._read(client, target.device, object_id, "state-text"))
                if not states or (isinstance(count, int) and len(states) < count):
                    raise ValueError("Could not verify state labels.")
            if not states:
                count = await metadata("number-of-states")
                if count is None and expected is not None and expected.state_count is not None:
                    count = await self._read(client, target.device, object_id, "number-of-states")
                if not isinstance(count, int) or count < 1:
                    raise ValueError("The controller did not report its state count.")
                state_count = int(count)
        if target.priority is not None:
            slot = await self._setting_value(client, target.device, object_id, "priority-array", target.priority)
            if slot.value is not None and raw.kind != slot.kind:
                raise ValueError("Priority slot datatype differs from Present Value.")
            raw = replace(raw, value=slot.value)
        return replace(raw, units=str(units or ""), states=states, state_count=state_count)

    async def require_write_mode(self, client, target):
        if target.property_id != "present-value" or target.priority is not None:
            return
        try:
            await self._setting_value(client, target.device, str(target.point.identifier), "priority-array", 0)
        except MissingProperty:
            return
        raise ValueError("This point requires an explicit BACnet priority.")
