"""Direct BACnet MS/TP using the Rusty BACnet serial transport."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched, chain
from time import monotonic

import rusty_bacnet as native
import serial as pyserial
from bacpypes3.basetypes import (
    BackupState, DeviceStatus, EngineeringUnits, ObjectTypesSupported, Segmentation, ServicesSupported,
)
from bacpypes3.primitivedata import Date, ObjectType, PropertyIdentifier, Real, Time

from bn_scout.bacnet.reader import ObjectReader
from bn_scout.changes import MissingProperty, Rejected, Setting
from bn_scout.explorer import Device


BAUD_RATES = (9600, 19200, 38400, 57600, 76800, 115200)
DEVICE_ENUM_TYPES = {
    "system-status": DeviceStatus,
    "segmentation-supported": Segmentation,
    "backup-and-restore-state": BackupState,
}
DEVICE_BIT_TYPES = {
    "protocol-services-supported": ServicesSupported,
    "protocol-object-types-supported": ObjectTypesSupported,
}


@dataclass(frozen=True)
class SerialConnection:
    port: str
    baud: int
    mac: int
    max_master: int = 127
    low: int = 0
    high: int = 4194302
    first_station: int = 0
    last_station: int = 254

    def __post_init__(self):
        if not self.port or self.baud not in BAUD_RATES:
            raise ValueError("Choose an available serial port and baud rate.")
        if not 0 <= self.mac <= self.max_master <= 127:
            raise ValueError("Client MAC must be 0–127 and no greater than Max Master.")
        if not 0 <= self.low <= self.high <= 4194302:
            raise ValueError("Check the device instance range.")
        if not 0 <= self.first_station <= self.last_station <= 254:
            raise ValueError("Check the station filter.")


def serial_ports():
    ports = native.list_serial_ports()
    return sorted(port for port in ports if not port.startswith("/dev/tty."))


def valid_header_crc(header):
    crc = 0xFF
    for octet in header:
        crc ^= octet
        for _ in range(8):
            crc = (crc >> 1) ^ (0x81 if crc & 1 else 0)
    return crc == 0x55


def listen_for_masters(config):
    # Token, Poll For Master and Reply To Poll For Master are zero-length
    # frames. Their source proves another master is already using that MAC.
    port = pyserial.Serial(baudrate=config.baud, timeout=0.1, exclusive=True)
    port.port = config.port
    port.rts = port.dtr = False
    buffer = bytearray()
    stations = set()
    with port:
        deadline = monotonic() + 2
        while monotonic() < deadline:
            buffer.extend(port.read(max(1, min(port.in_waiting, 4096))))
            offset = 0
            while (start := buffer.find(b"\x55\xff", offset)) >= 0 and start + 8 <= len(buffer):
                frame = buffer[start + 2:start + 8]
                if (frame[0] in (0, 1, 2) and frame[2] <= 127
                        and frame[3:5] == b"\x00\x00" and valid_header_crc(frame)):
                    stations.add(frame[2])
                    if frame[2] == config.mac:
                        return stations
                offset = start + 2
            del buffer[:-7]
    return stations


class SerialAdapter(ObjectReader):
    label = "Direct MS/TP"

    def __init__(self, connection):
        self.connection = connection
        self.observed_masters = None

    @staticmethod
    def is_mstp(device):
        return device.address.isdecimal() and 0 <= int(device.address) <= 254

    @staticmethod
    def decode_priority_value(value, kind):
        # Rusty converts a BACnet list to a list of Python primitives.
        if value is None:
            return None
        datatype = {"enumerated": int, "unsigned": int, "signed": int, "real": float,
                    "double": float, "boolean": bool, "character_string": str}.get(kind)
        if type(value) is datatype:
            return value
        raise ValueError("Invalid BACnet priority entry.")

    async def probe_online(self, client, device):
        identifier, prop = self._identifiers(f"device,{device.instance}", "object-identifier")
        try:
            await self._read_property(client, device, identifier, prop)
        except native.BacnetTransportError:
            return None
        except (native.BacnetTimeoutError, TimeoutError):
            return False
        except native.BacnetError:
            return None
        return True

    @asynccontextmanager
    async def client(self, *, apdu_timeout_ms=2500):
        config = self.connection
        async with AsyncExitStack() as stack:
            delays = (0.2, 0.4, 0.8, 1.6)
            for attempt in range(len(delays) + 1):
                try:
                    if self.observed_masters is None:
                        stations = await asyncio.to_thread(listen_for_masters, config)
                        if config.mac in stations:
                            raise OSError(f"MS/TP MAC {config.mac} is already in use. Choose an unused PC MAC.")
                        self.observed_masters = stations
                    client = await stack.enter_async_context(native.BACnetClient(
                        transport="mstp", serial_port=config.port, mstp_baud=config.baud,
                        mstp_mac=config.mac, mstp_max_master=config.max_master, apdu_timeout_ms=apdu_timeout_ms,
                    ))
                    break
                except (RuntimeError, pyserial.SerialException) as error:
                    # The native client can be releasing the port after a completed transaction.
                    message = str(error).lower()
                    busy = "resource busy" in message or (
                        "access is denied" in message
                        and ("serial open failed" in message or "could not open port" in message)
                    )
                    if not busy:
                        raise OSError(str(error)) from error
                    if attempt == len(delays):
                        raise OSError(f"Could not open {config.port} after retrying. {error}") from error
                    await asyncio.sleep(delays[attempt])
            yield client

    async def discover(self, publish, *, publish_properties=None):
        config = self.connection
        self.observed_masters = None
        limits = {"low_limit": config.low, "high_limit": config.high} if (config.low, config.high) != (0, 4194302) else {}
        devices = {}
        routed = {}

        def add(instance, address):
            key = instance, address
            if key not in devices:
                device = Device(instance, f"Device {instance}", (), address,
                                datetime.now(UTC).isoformat(timespec="seconds"))
                devices[key] = device
                publish(device)

        async with self.client() as client:
            # A pass with no new replies can be followed by replies from slow
            # stations or routers. Keep the same station in the ring throughout.
            for _ in range(3):
                sightings = await client.discover(timeout_ms=5000, **limits)
                for sighting in sightings:
                    if len(sighting.mac_address) != 1:
                        continue
                    mac = sighting.mac_address[0]
                    instance = sighting.object_identifier.instance
                    if (mac == config.mac or not config.first_station <= mac <= config.last_station
                            or not config.low <= instance <= config.high):
                        continue
                    if sighting.source_network is None and sighting.source_address is None:
                        add(instance, str(mac))
                    elif (address := self._routed_address(sighting)) is not None:
                        routed[instance, address] = str(mac)
            unresolved = set(routed.values()).difference(address for _, address in devices)
            for instance, address in await self.identify_forwarding_stations(client, unresolved, limits):
                add(instance, address)
            # The native I-Am table retains only one endpoint per instance.
            # Query other masters observed on this trunk by their link address.
            observed = (self.observed_masters or set()) - {int(address) for _, address in devices}
            for mac in sorted(observed):
                if config.first_station <= mac <= config.last_station:
                    station = Device(4194303, "", (), str(mac))
                    identity = await self._read(client, station, "device,4194303", "object-identifier")
                    if (isinstance(identity, native.ObjectIdentifier) and identity.object_type == native.ObjectType.DEVICE
                            and config.low <= identity.instance <= config.high):
                        add(identity.instance, station.address)
            for (instance, address), hop in routed.items():
                if (instance, hop) not in devices:
                    add(instance, address)
            for key, device in devices.items():
                devices[key] = await self.device_metadata(client, device)
                publish(devices[key])
            if publish_properties is not None:
                await self.read_discovered_device_properties(client, devices.values(), publish_properties)
        return tuple(devices.values())

    async def identify_forwarding_stations(self, client, stations, limits):
        if not stations:
            return ()
        # A global reply can carry the forwarding router's MAC. Some routers
        # also attach a network source address to their own I-Am.
        started = monotonic()
        for address in sorted(stations, key=int):
            await client.who_is_directed(address, **limits)
        await asyncio.sleep(2)

        verified = []
        for sighting in await client.discovered_devices():
            if len(sighting.mac_address) != 1 or sighting.seconds_since_seen > monotonic() - started:
                continue
            address = str(sighting.mac_address[0])
            instance = sighting.object_identifier.instance
            if address not in stations or not self.connection.low <= instance <= self.connection.high:
                continue
            # An unicast read to this link address must confirm its own ID.
            candidate = Device(instance, "", (), address)
            identity = await self._read(client, candidate, f"device,{instance}", "object-identifier")
            if identity == sighting.object_identifier:
                verified.append((instance, address))
                stations.remove(address)
        return verified

    @staticmethod
    def _routed_address(sighting):
        if (sighting is not None and len(sighting.mac_address) == 1
                and sighting.source_network is not None and 1 <= sighting.source_network <= 65534
                and sighting.source_address):
            return f"{sighting.source_network}:0x{sighting.source_address.hex()}@{sighting.mac_address[0]}"
        return None

    @classmethod
    async def _ensure_route(cls, client, device):
        if cls._routed_address(await client.get_device(device.instance)) == device.address:
            return
        # A new serial client starts with an empty discovery table.
        for _ in range(2):
            await client.discover(timeout_ms=5000, low_limit=device.instance, high_limit=device.instance)
            if cls._routed_address(await client.get_device(device.instance)) == device.address:
                return
        raise TimeoutError(f"Could not confirm the route to Device {device.instance}.")

    @classmethod
    async def _read_property(cls, client, device, identifier, prop, index=None):
        if "@" in device.address:
            await cls._ensure_route(client, device)
            return await client.read_property_from_device(device.instance, identifier, prop, index)
        return await client.read_property(device.address, identifier, prop, index)

    @classmethod
    async def _read(cls, client, device, object_id, prop, index=None):
        identifier, property_id = cls._identifiers(object_id, prop)
        try:
            result = await cls._read_property(client, device, identifier, property_id, index)
        except (native.BacnetError, TimeoutError):
            return None
        return cls._normalise(result, prop, index)

    @staticmethod
    def _normalise(result, prop, index=None):
        value = result.value
        if prop == "object-list" and index != 0:
            def object_pair(obj):
                return str(ObjectType(obj.object_type.to_raw())), obj.instance

            if index is not None:
                return object_pair(value)
            return [object_pair(getattr(entry, "value", entry)) for entry in value]
        if prop == "property-list":
            if index is None:
                return tuple(str(PropertyIdentifier(getattr(item, "value", item))) for item in value)
            return value if index == 0 else str(PropertyIdentifier(value))
        if prop in {"state-text", "alarm-values", "fault-values"}:
            if not isinstance(value, (list, tuple)):
                return None
            return tuple(getattr(item, "value", item) for item in value)
        if prop == "units":
            return str(EngineeringUnits(value))
        if result.tag == "enumerated" and prop in DEVICE_ENUM_TYPES:
            return DEVICE_ENUM_TYPES[prop](value)
        if result.tag == "bit_string" and prop in DEVICE_BIT_TYPES:
            return DEVICE_BIT_TYPES[prop](value.bits)
        if result.tag == "date":
            year, month, day, weekday = value
            return Date((255 if year == 255 else year - 1900, month, day, weekday))
        if result.tag == "time":
            return Time(value)
        return Real(value) if result.tag == "real" else value

    @classmethod
    async def _read_multiple_results(cls, client, device, specs, *, report_unsupported=False):
        try:
            if "@" in device.address:
                await cls._ensure_route(client, device)
                return await client.read_property_multiple_from_device(device.instance, specs)
            return await client.read_property_multiple(device.address, specs)
        except native.BacnetRejectError as error:
            if report_unsupported and error.reason == native.RejectReason.UNRECOGNIZED_SERVICE:
                raise
            return None
        except (native.BacnetError, TimeoutError):
            return None

    async def scan_points(self, device, publish, *, report_progress=None, client=None):
        if client is not None or not self.is_mstp(device):
            return await super().scan_points(device, publish, report_progress=report_progress, client=client)
        # Recover missed direct replies sooner during point scans. Other
        # operations and replies forwarded by a router keep their normal timeout.
        async with self.client(apdu_timeout_ms=1000) as client:
            return await super().scan_points(device, publish, report_progress=report_progress, client=client)

    def prefer_indexed_inventory(self, device):
        # An object identifier takes five bytes. Allow room for the ACK headers
        # inside an ordinary 480-byte MS/TP frame.
        return device.point_count is not None and device.point_count >= 90

    async def read_indexed_objects(self, client, device, object_id, count):
        identifier, prop = self._identifiers(object_id, "object-list")
        batch_size = 24
        start = 1
        while start <= count:
            indices = range(start, min(start + batch_size, count + 1))
            objects = {}
            if len(indices) > 1:
                specs = [(identifier, [(prop, index) for index in indices])]
                response = await self._read_multiple_results(client, device, specs)
                if response is None:
                    response = await self._read_multiple_results(client, device, specs)
                for result in response or ():
                    if result["object_id"] != identifier:
                        continue
                    for item in result["results"]:
                        index, value = item["array_index"], item["value"]
                        if (index in indices and item["property_id"] == prop
                                and isinstance(value, native.PropertyValue) and value.tag == "object_identifier"):
                            objects[index] = self._normalise(value, "object-list", index)
                if not objects:
                    batch_size //= 2
                    continue
            for index in indices:
                value = objects.get(index)
                if value is None:
                    value = await self._read(client, device, object_id, "object-list", index)
                    if value is None:
                        value = await self._read(client, device, object_id, "object-list", index)
                yield value
            start = indices.stop

    async def read_point_fields(self, client, device, points):
        remaining = iter(points)
        for batch in batched(remaining, 4):
            try:
                fields = await self._point_field_batch(client, device, batch)
            except native.BacnetRejectError:
                for point in chain(batch, remaining):
                    yield point, None
                return
            for point, summary in zip(batch, fields):
                yield point, summary

    async def _point_field_batch(self, client, device, batch):
        specs = [self._summary_spec(str(point.identifier), self.point_summary_properties(point)) for point in batch]
        response = await self._read_multiple_results(client, device, specs, report_unsupported=True)
        if not response:
            if len(batch) == 1:
                return [None]
            # A shorter reply can fit when the controller cannot segment.
            middle = len(batch) // 2
            first = await self._point_field_batch(client, device, batch[:middle])
            second = await self._point_field_batch(client, device, batch[middle:])
            return first + second

        summaries = []
        for point, (identifier, _) in zip(batch, specs):
            fields = next((self._decode_fields(result["results"]) for result in response
                           if result["object_id"] == identifier), None)
            if fields is None and len(batch) > 1:
                [fields] = await self._point_field_batch(client, device, (point,))
            summaries.append(fields)
        return summaries

    @classmethod
    async def _multiple(cls, client, device, object_id, props, *, typed=()):
        spec = cls._summary_spec(object_id, props)
        response = await cls._read_multiple_results(client, device, [spec])
        if response is None:
            return None
        return cls._decode_fields(response[0]["results"] if response else (), typed=typed)

    @classmethod
    def _summary_spec(cls, object_id, props):
        identifier, _ = cls._identifiers(object_id, "object-name")
        return identifier, [(cls._identifiers(object_id, prop)[1], None) for prop in props]

    @classmethod
    def _decode_fields(cls, items, *, typed=()):
        result = {}
        for item in items:
            value = item["value"]
            if not isinstance(value, native.PropertyValue):
                continue
            prop = str(PropertyIdentifier(item["property_id"].to_raw()))
            result[prop] = cls.primitive_setting(value) if prop in typed else cls._normalise(value, prop)
        return result

    @staticmethod
    def _identifiers(object_id, prop):
        kind, instance = object_id.split(",")
        identifier = native.ObjectIdentifier(native.ObjectType.from_raw(int(ObjectType(kind))), int(instance))
        return identifier, native.PropertyIdentifier.from_raw(int(PropertyIdentifier(prop)))

    @classmethod
    async def _setting_value(cls, client, device, object_id, prop, index=None):
        identifier, property_id = cls._identifiers(object_id, prop)
        try:
            result = await cls._read_property(client, device, identifier, property_id, index)
        except native.BacnetTimeoutError as error:
            raise TimeoutError(str(error)) from error
        except native.BacnetError as error:
            if getattr(error, "error_code", None) == native.ErrorCode.UNKNOWN_PROPERTY:
                raise MissingProperty(str(error)) from error
            raise Rejected(str(error)) from error
        if prop == "object-identifier" and result.tag == "object_identifier":
            if result.value.object_type == native.ObjectType.DEVICE:
                return Setting(result.value.instance, "device_instance")
        if (setting := cls.primitive_setting(result)) is not None:
            return setting
        raise ValueError(f"Unsupported BACnet value for {prop}.")

    @staticmethod
    def primitive_setting(result):
        if result.tag in {"null", "character_string", "real", "double", "unsigned", "signed", "enumerated", "boolean"}:
            return Setting(result.value, result.tag)
        return None

    async def write_setting(self, client, target, setting):
        await self.require_write_mode(client, target)
        identifier, property_id = self._identifiers(str(target.point.identifier), target.property_id)
        if setting.kind == "device_instance":
            value = native.PropertyValue.object_identifier(native.ObjectIdentifier(native.ObjectType.DEVICE, setting.value))
        else:
            encode = getattr(native.PropertyValue, setting.kind)
            value = native.PropertyValue.null() if setting.value is None else encode(setting.value)
        try:
            if "@" in target.device.address:
                await self._ensure_route(client, target.device)
                await client.write_property_to_device(target.device.instance, identifier, property_id, value,
                                                      priority=target.priority)
            else:
                await client.write_property(target.device.address, identifier, property_id, value, priority=target.priority)
        except native.BacnetTimeoutError as error:
            raise TimeoutError(str(error)) from error
        except native.BacnetTransportError as error:
            raise OSError(str(error)) from error
        except native.BacnetError as error:
            raise Rejected(str(error)) from error
