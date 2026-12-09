"""BACnet/IPv4 discovery and reads via BACpypes3."""

import asyncio
import errno
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv4Interface
from itertools import batched

from bacpypes3.apdu import AbortPDU, AbortReason, ErrorRejectAbortNack
from bacpypes3.app import Application
from bacpypes3.basetypes import ErrorType, PropertyReference
from bacpypes3.constructeddata import Choice
from bacpypes3.primitivedata import Boolean, CharacterString, Double, Enumerated, Integer, Null, ObjectIdentifier, Real, Unsigned
from bacpypes3.argparse import SimpleArgumentParser
from bacpypes3.pdu import Address, GlobalBroadcast, LocalBroadcast
from bacpypes3.settings import settings

from bn_scout.bacnet.reader import ObjectReader
from bn_scout.changes import MissingProperty, Rejected, Setting
from bn_scout.explorer import Device


IP_TYPES = (
    (Null, "null", lambda _value: None), (Boolean, "boolean", bool),
    (CharacterString, "character_string", str), (Double, "double", float),
    (Real, "real", float), (Enumerated, "enumerated", int),
    (Unsigned, "unsigned", int), (Integer, "signed", int),
)


class DiscoveryReplies(dict):
    def __setitem__(self, instance, apdu):
        super().__setitem__((instance, str(apdu.pduSource)), apdu)


class Client(Application):
    def who_is(self, low_limit=None, high_limit=None, address=None, timeout=3):
        future = super().who_is(low_limit, high_limit, address, timeout)
        request = self._who_is_futures[-1]
        if request.address is None:
            # Keep distinct responders even when they advertise the same instance.
            request.only_one = False
            request.i_ams = DiscoveryReplies()
        return future

    async def do_WhoIsRequest(self, apdu):
        # A browser is a client and need not announce a local device.
        return


@dataclass(frozen=True)
class IPConnection:
    interface: IPv4Interface
    port: int
    router: IPv4Address | None = None
    low: int = 0
    high: int = 4194302
    mstp_station: str = ""

    def __post_init__(self):
        if not 1 <= self.port <= 65535 or not 0 <= self.low <= self.high <= 4194302:
            raise ValueError("Check the UDP port and inclusive device instance range.")
        if self.router and self.router not in self.interface.network:
            raise ValueError("The router must be on the selected local subnet.")
        if not isinstance(self.mstp_station, str):
            raise ValueError("The MS/TP station must be text.")
        if self.mstp_station:
            network, _, mac = self.mstp_station.partition(":")
            if not (network.isdecimal() and mac.isdecimal()
                    and 1 <= int(network) <= 65534 and 0 <= int(mac) <= 254):
                raise ValueError("Enter an MS/TP station as network:MAC (for example, 32:14).")


class IPAdapter(ObjectReader):
    label = "BACnet/IP"

    def __init__(self, connection: IPConnection):
        self.connection = connection

    @staticmethod
    def routed_network(device):
        station = device.address.partition("@")[0]
        network, sep, _ = station.partition(":")
        return int(network) if sep and network.isdecimal() else None

    def request_link(self, device):
        network = self.routed_network(device)
        return ("routed", network) if network is not None else ("ip", device.address)

    def is_mstp(self, device):
        station = device.address.partition("@")[0].partition(":")[2]
        return self.routed_network(device) is not None and station.isdecimal() and 0 <= int(station) <= 254

    @classmethod
    def decode_priority_value(cls, value, kind):
        if isinstance(value, Choice):
            value = getattr(value, value._choice, None) if value._choice else None
        setting = cls.primitive_setting(value)
        if setting is not None and setting.kind in {"null", kind}:
            return setting.value
        raise ValueError("Invalid BACnet priority entry.")

    @staticmethod
    def primitive_setting(value):
        for datatype, kind, coercion in IP_TYPES:
            if isinstance(value, datatype):
                return Setting(coercion(value), kind)
        return None

    def read_client(self):
        return self.client(single_attempt=True)

    @asynccontextmanager
    async def client(self, *, single_attempt=False):
        config = self.connection
        for attempt in range(4):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.bind((str(config.interface.ip), config.port))
                except OSError as error:
                    busy = error.errno in {errno.EADDRINUSE, 10048}
                    if not busy or attempt == 3:
                        message = f"Cannot bind {config.interface.ip}:{config.port}. {error}"
                        raise OSError(message) from error
                else:
                    break
            # Reopening a just-closed interface can briefly encounter the old UDP socket.
            await asyncio.sleep(0.15)
        settings.route_aware = True
        args = SimpleArgumentParser().parse_args(
            ["--address", f"{config.interface}:{config.port}"]
        )
        app = Client.from_args(args)
        if single_attempt:
            # Finish the wire transaction before the two-second read deadline
            # so a stalled station cannot retry during the next trunk request.
            app.device_object.numberOfApduRetries = 0
            app.device_object.apduTimeout = 1800
        # BACpypes3 creates its unicast and broadcast endpoints asynchronously.
        endpoints = [
            task for layer in app.link_layers.values() for task in layer.server._transport_tasks
        ]
        try:
            if endpoints:
                _, pending = await asyncio.wait(endpoints, timeout=1)
                if pending:
                    raise OSError(f"BACnet sockets did not become ready on {config.interface}:{config.port}.")
                for task in endpoints:
                    task.result()
            yield app
        finally:
            for task in endpoints:
                if not task.done():
                    task.cancel()
            if endpoints:
                await asyncio.gather(*endpoints, return_exceptions=True)
            app.close()
            await asyncio.sleep(0)

    async def discover(self, publish, *, publish_properties=None):
        config = self.connection
        seen = {}
        async with self.client() as app:
            router = Address(f"{config.router}:{config.port}") if config.router else None
            routes = {}

            def record(instance, source):
                if not config.low <= instance <= config.high:
                    return
                station, via, hop = source.partition("@")
                network, _, address = station.partition(":")
                if via and address == hop:
                    # Some routers answer through a self-route for their own device.
                    source = hop
                elif via and router is None and network.isdecimal() and 1 <= int(network) <= 65534:
                    routes[(int(network), hop)] = None
                key = (instance, source)
                if key not in seen:
                    device = Device(instance, f"Device {instance}", (), source, datetime.now(UTC).isoformat(timespec="seconds"))
                    publish(device)
                    seen[key] = device

            # A global Who-Is can reach routed devices even when their router
            # misses the network-number inquiry. Keep explicit router scans scoped.
            for broadcast in (LocalBroadcast(), GlobalBroadcast()):
                try:
                    announced = await asyncio.wait_for(
                        app.nse.who_is_router_to_network(destination=router), timeout=5
                    )
                except TimeoutError:
                    announced = ()
                routes.update(dict.fromkeys(
                    (network, str(reply.pduSource) if router is None else str(router))
                    for _, reply in announced for network in reply.iartnNetworkList
                    if 1 <= network <= 65534
                ))
                sightings = await app.who_is(config.low, config.high, router or broadcast, timeout=2)
                for sighting in sightings:
                    record(sighting.iAmDeviceIdentifier[1], str(sighting.pduSource))
                # A routed I-Am also identifies the route for a focused retry.
                for network, hop in tuple(routes):
                    destination = Address(f"{network}:*@{hop}")
                    sightings = await app.who_is(config.low, config.high, destination, timeout=2)
                    for sighting in sightings:
                        record(sighting.iAmDeviceIdentifier[1], str(sighting.pduSource))

            if config.mstp_station:
                network, mac = map(int, config.mstp_station.split(":"))
                hops = (str(router),) if router else (hop for number, hop in routes if number == network)
                for hop in hops:
                    address = f"{network}:{mac}@{hop}"
                    if any(source == address for _, source in seen):
                        continue
                    # Read the Device object's actual instance without relying on I-Am.
                    station = Device(4194303, "", (), address)
                    identity = await self._read(app, station, "device,4194303", "object-identifier")
                    if isinstance(identity, ObjectIdentifier) and str(identity[0]) == "device":
                        record(identity[1], address)

            async def describe(device):
                device = await self.device_metadata(app, device)
                publish(device)
                seen[(device.instance, device.address)] = device

            await self.read_across_links(seen.values(), describe)
            if publish_properties is not None:
                await self.read_discovered_device_properties(app, seen.values(), publish_properties)
        return tuple(seen.values())

    @staticmethod
    async def _read(app, device, object_id, prop, index=None):
        try:
            result = await asyncio.wait_for(
                app.read_property(device.address, object_id, prop, index), timeout=2
            )
            if isinstance(result, ErrorRejectAbortNack) or type(result) is str and result in ("-no object class-", "-no property type-"):
                return None
            return result
        except (ErrorRejectAbortNack, TimeoutError):
            return None
        except ValueError:
            if prop != "object-name":
                raise
            # Some controllers return an empty name, which BACpypes3 rejects.
            return None

    def prefer_indexed_inventory(self, device):
        # A router can forward small replies even when a segmented Object_List stalls.
        return self.routed_network(device) is not None

    async def read_indexed_objects(self, client, device, object_id, count):
        if not self.prefer_indexed_inventory(device):
            async for identifier in super().read_indexed_objects(client, device, object_id, count):
                yield identifier
            return

        batch_size = 16
        for start in range(1, count + 1, batch_size):
            indices = range(start, min(start + batch_size, count + 1))
            references = [PropertyReference(propertyIdentifier="object-list", propertyArrayIndex=index)
                          for index in indices]
            result = await self._read_multiple_results(client, device, [(object_id, references)])
            objects = {index: value for _, prop, index, value in result
                       if str(prop) == "object-list" and isinstance(value, ObjectIdentifier)} if result else {}
            for index in indices:
                identifier = objects.get(index)
                if identifier is None:
                    identifier = await self._read(client, device, object_id, "object-list", index)
                    if identifier is None:
                        identifier = await self._read(client, device, object_id, "object-list", index)
                yield identifier

    async def read_point_fields(self, client, device, points):
        # Keep routed replies small and send one request at a time on the trunk.
        for batch in batched(points, 3):
            if len(batch) == 1:
                async for point, fields in super().read_point_fields(client, device, batch):
                    yield point, fields
                continue
            requests = [(str(point.identifier), self.point_summary_properties(point)) for point in batch]
            result = await self._read_multiple_results(client, device, requests)
            fields_by_object = {}
            for object_id, prop, _, value in result or ():
                if value is not None and not isinstance(value, (ErrorRejectAbortNack, ErrorType)):
                    fields_by_object.setdefault(str(object_id), {})[str(prop)] = value
            for point in batch:
                fields = fields_by_object.get(str(point.identifier))
                if fields is None:
                    fields = await self._multiple(
                        client, device, str(point.identifier), self.point_summary_properties(point)
                    )
                yield point, fields

    @staticmethod
    async def _read_multiple_results(app, device, requests):
        try:
            result = await asyncio.wait_for(
                app.read_property_multiple(device.address, requests), timeout=2
            )
        except (ErrorRejectAbortNack, TimeoutError, ValueError):
            return None
        return result if isinstance(result, list) else None

    @staticmethod
    async def _multiple(app, device, object_id, props, *, typed=()):
        result = await IPAdapter._read_multiple_results(app, device, [(object_id, list(props))])
        if result is None:
            return None
        return {
            str(prop): IPAdapter.primitive_setting(value) if str(prop) in typed else value
            for _, prop, _, value in result
            if value is not None and not isinstance(value, (ErrorRejectAbortNack, ErrorType))
        }

    @staticmethod
    async def _setting_value(app, device, object_id, prop, index=None):
        try:
            result = await asyncio.wait_for(app.read_property(device.address, object_id, prop, index), 3)
        except ErrorRejectAbortNack as error:
            result = error
        if isinstance(result, AbortPDU) and result.apduAbortRejectReason == AbortReason.noResponse:
            raise TimeoutError("The controller did not respond.")
        if isinstance(result, ErrorRejectAbortNack):
            if str(getattr(result, "errorCode", "")) in {"unknown-property", "unknownProperty"}:
                raise MissingProperty(str(result))
            raise Rejected(str(result))
        if result is None or type(result) is str and result in ("-no object class-", "-no property type-"):
            raise ValueError(f"The controller did not supply a typed value for {prop}.")
        if prop == "object-identifier" and isinstance(result, ObjectIdentifier) and str(result[0]) == "device":
            return Setting(int(result[1]), "device_instance")
        if prop == "priority-array" and isinstance(result, Choice):
            result = getattr(result, result._choice)
        if (setting := IPAdapter.primitive_setting(result)) is not None:
            return setting
        raise ValueError(f"Unsupported BACnet value for {prop}.")

    async def write_setting(self, app, target, setting):
        await self.require_write_mode(app, target)
        value = Null(()) if setting.value is None else setting.value
        if setting.kind == "device_instance":
            value = ObjectIdentifier(("device", setting.value))
        try:
            result = await asyncio.wait_for(app.write_property(
                target.device.address, str(target.point.identifier), target.property_id,
                value, priority=target.priority,
            ), timeout=3)
        except ErrorRejectAbortNack as error:
            result = error
        if isinstance(result, AbortPDU) and result.apduAbortRejectReason == AbortReason.noResponse:
            raise TimeoutError("No write acknowledgement.")
        if result is not None:
            raise Rejected(str(result))
