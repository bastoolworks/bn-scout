import asyncio
import socket
from contextlib import asynccontextmanager
from dataclasses import replace
from ipaddress import IPv4Interface

import pytest

from bn_scout.bacnet.ip import IPAdapter, IPConnection
from bn_scout.bacnet.reader import ObjectReader
from bn_scout.changes import Change, MissingProperty, Rejected, Setting, Target, command_priority_values, verify_changes, write_selected, write_value
from bn_scout.explorer import Device, ObjectIdentifier, Point, Property
from bn_scout.project import Project, load_project, save_project
from bn_scout.templates import (
    Entry, Profile, Template, compare_template, list_templates, make_template, put_template,
    resolve_template_setting, verify_template_changes,
)


POINT = Point(ObjectIdentifier("analog-value", 1), "Heating setpoint", "")
PROFILE = Profile(15, "Training AHU", "1.0")
SETTING = Setting(19.0, "real", "degrees-celsius")
TEMPLATE = Template("Heating", PROFILE, (Entry(POINT.identifier, POINT.name, "relinquish-default", SETTING),))


class Bench(ObjectReader):
    def __init__(self, devices):
        self.values = {device.instance: replace(SETTING, value=value)
                       for device, value in zip(devices, (19.0, 21.0, 22.0, 23.0), strict=True)}
        self.writes = []
        self.behavior = {}

    @asynccontextmanager
    async def client(self):
        yield self

    async def _read(self, client, device, object_id, prop):
        return {
            "model-name": "Other model" if device.instance == 4 else PROFILE.model,
            "firmware-revision": PROFILE.firmware,
            "vendor-identifier": PROFILE.vendor,
            "object-name": POINT.name,
        }[prop]

    async def _multiple(self, client, device, object_id, props):
        return {prop: await self._read(client, device, object_id, prop) for prop in props}

    async def read_setting(self, client, target):
        if self.behavior.get(target.device.instance) == "offline":
            raise TimeoutError("No response")
        return self.values[target.device.instance]

    async def read_template_setting(self, client, target, expected, *, check_write_mode=True):
        assert await self._read(client, target.device, str(target.point.identifier), "object-name") == target.point.name
        return await self.read_setting(client, target)

    async def read_point_selection(self, selection):
        return [(device, point, (Property("Present value", self.values[device.instance].value,
                                         "degrees-celsius", "present-value", "real"),), "")
                for device, point in selection]

    async def write_setting(self, client, target, setting):
        instance = target.device.instance
        self.writes.append((instance, setting.value))
        behavior = self.behavior.get(instance)
        if behavior == "reject":
            raise Rejected("Write access denied")
        if behavior == "mismatch":
            return
        self.values[instance] = setting
        if behavior == "lost":
            raise TimeoutError("Acknowledgement lost")


def test_template_preview_changes_only_differing_compatible_devices():
    devices = tuple(Device(i, f"AHU {i}", (POINT,), str(i)) for i in range(1, 5))
    bench = Bench(devices)
    description = Entry(POINT.identifier, POINT.name, "description", Setting("Old description", "character_string"))
    legacy = replace(TEMPLATE, entries=(*TEMPLATE.entries, description))
    assert Template.load(legacy.data()) == TEMPLATE

    async def trial():
        changes, blocked = await compare_template(bench, legacy, devices, lambda _: None)
        assert len(blocked) == 1 and "AHU 4" in blocked[0]
        assert [c.old.value for c in changes] == [19.0, 21.0, 22.0]
        bench.behavior[2] = "lost"
        results = await verify_changes(bench, changes, lambda _: None)
        assert [r.state for r in results] == ["Unchanged", "Verified", "Verified"]
        assert bench.writes == [(2, 19.0), (3, 19.0)]
        assert "lost" in results[1].detail
        changes, _ = await compare_template(bench, TEMPLATE, devices, lambda _: None)
        results = await verify_changes(bench, changes, lambda _: None)
        assert all(result.state == "Unchanged" for result in results)
        assert len(bench.writes) == 2

    asyncio.run(trial())


def test_create_template_name_picker_creates_or_confirms_replacement(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

    from bn_scout.ui import change_tools
    from bn_scout.ui.window import ExplorerWindow

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    tools = window.change_tools
    tools.library = tmp_path / "templates.sqlite3"
    put_template(tools.library, TEMPLATE)
    window.project_templates[TEMPLATE.name] = TEMPLATE
    device = Device(21, "Source FCU", ())
    root = window.add_device(device)
    window.add_point(root, POINT)
    window.tree.setCurrentItem(root)
    window.live = object()
    fresh = replace(TEMPLATE.entries[0], setting=replace(SETTING, value=21.0))
    entered = TEMPLATE.name
    answer = QMessageBox.StandardButton.Cancel
    prompts = []

    def choose(_window, _title, label, names, *, editable):
        assert editable and names[0] == "" and TEMPLATE.name in names
        assert "Source FCU (21)" in label
        return entered, True

    def confirm(_window, title, *_args):
        prompts.append(title)
        return answer

    async def snapshot(_adapter, source, points, name, _publish, *, denied):
        assert source == device and points == (POINT,) and not denied
        return replace(TEMPLATE, name=name, entries=(fresh,)), ()

    def operation(_kind, run, _status, *, timeout, completed):
        completed(asyncio.run(run(lambda _: None)))

    monkeypatch.setattr(QInputDialog, "getItem", choose)
    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(change_tools, "make_template", snapshot)
    monkeypatch.setattr(window, "start_operation", operation)
    monkeypatch.setattr(tools, "choose_points", lambda source, candidates, entries: entries)
    monkeypatch.setattr(tools, "table", lambda *_args, **_kwargs: True)
    try:
        tools.capture()
        assert list_templates(tools.library) == (TEMPLATE,)
        answer = QMessageBox.StandardButton.Yes
        tools.capture()
        replaced = replace(TEMPLATE, entries=(fresh,))
        assert list_templates(tools.library) == (replaced,)
        assert window.project_templates[TEMPLATE.name] == replaced
        entered = "New template"
        tools.capture()
        assert list_templates(tools.library) == (replaced, replace(replaced, name=entered))
        assert prompts == ["Replace template", "Replace template"]
    finally:
        window.dirty = False
        window.close()


@pytest.mark.parametrize("recovers", [True, False])
def test_template_preview_retries_missing_state_labels(recovers):
    labels = ("Auto", "Low", "Medium", "High")
    mode = Point(ObjectIdentifier("multi-state-value", 2), "Fan select", "")
    expected = Setting(1, "unsigned", states=labels)
    template = Template("Fan", PROFILE, (Entry(mode.identifier, mode.name, "present-value", expected),))
    reads = []

    class Peer(ObjectReader):
        @asynccontextmanager
        async def client(self):
            yield self

        async def _multiple(self, client, device, object_id, props, *, typed=()):
            if object_id.startswith("device,"):
                return dict(zip(props, (PROFILE.vendor, PROFILE.model, PROFILE.firmware)))
            assert "state-text" in props and typed == ("present-value", "relinquish-default")
            return {"object-name": mode.name, "present-value": Setting(2, "unsigned")}

        async def _read(self, client, device, object_id, prop):
            assert prop == "state-text"
            reads.append(prop)
            return labels if recovers and len(reads) == 2 else None

        async def _setting_value(self, client, device, object_id, prop, index=None):
            assert (prop, index) == ("priority-array", 0)
            raise MissingProperty("Unknown property.")

    changes, blocked = asyncio.run(compare_template(Peer(), template, (Device(1, "Fixture", ()),), lambda _: None))
    assert len(reads) == 2
    if recovers:
        assert len(changes) == 1 and changes[0].old.states == labels and not blocked
    else:
        assert not changes and blocked[0].endswith("Could not verify state labels.")


@pytest.mark.parametrize(("saved_value", "saved_labels", "live_labels", "number", "reason"), [
    (2, ("Cooling", "Fan", "Off"), ("Heating", "Cooling", "Fan"), 3, ""),
    (1, ("Low", "Medium", "High"), ("Auto", "Low", "Medium", "High"), 2, ""),
    (4, ("Locally", "Off", "Occupancy", "NoOccupancy"), ("Off", "Occupancy", "NoOccupancy"), 3, ""),
    (3, ("1Speed", "2Speeds", "3Speeds"), ("AnalogOutput4",), None, 'Saved state "3Speeds" is unavailable'),
    (2, ("Cooling", "Fan", "Off"), ("Fan", "Cooling", "fan"), None, "ambiguous on this device"),
    (2, ("Cooling", "", "Off"), ("Fan", "Cooling", "Off"), None, "blank or ambiguous label"),
])
def test_template_resolves_multi_state_labels_without_guessing(saved_value, saved_labels, live_labels, number, reason):
    identifier = ObjectIdentifier("multi-state-value", 1)
    target = Target(Device(1, "FCU", ()), Point(identifier, "Mode", ""), "present-value")
    saved = Setting(saved_value, "unsigned", states=saved_labels)
    live = Setting(1, "unsigned", states=live_labels)
    if reason:
        with pytest.raises(ValueError, match=reason):
            resolve_template_setting(target, live, saved)
    else:
        resolved = resolve_template_setting(target, live, saved)
        assert resolved == replace(live, value=number)


def test_template_apply_shares_client_and_checks_profile_once_per_device():
    devices = tuple(Device(i, f"AHU {i}", (POINT,), str(i)) for i in range(1, 5))
    profile_reads = []
    opened = []

    class SharedBench(Bench):
        @asynccontextmanager
        async def client(self):
            opened.append(1)
            yield self

        async def _multiple(self, client, device, object_id, props):
            profile_reads.append(device.instance)
            return await super()._multiple(client, device, object_id, props)

    bench = SharedBench(devices)
    first, second, _, wrong_profile = devices
    targets = [Target(device, POINT, "relinquish-default") for device in (first, first, second, wrong_profile)]
    changes = (Change(targets[0], SETTING, SETTING), Change(targets[1], SETTING, replace(SETTING, value=20.0)),
               Change(targets[2], bench.values[second.instance], SETTING),
               Change(targets[3], bench.values[wrong_profile.instance], SETTING))
    results = asyncio.run(verify_template_changes(bench, TEMPLATE, changes, lambda _: None))
    assert opened == [1] and profile_reads == [1, 2, 4]
    assert [row.state for row in results] == ["Unchanged", "Verified", "Verified", "Unavailable"]
    assert bench.writes == [(1, 20.0), (2, 19.0)]


def test_template_preview_checks_rows_across_targets_and_has_movable_divider(monkeypatch):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QSplitter

    from bn_scout.ui.window import ExplorerWindow

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    devices = tuple(Device(i, f"AHU {i}", (), str(i)) for i in range(1, 5))
    bench = Bench(devices)
    window.live = bench
    second_point = replace(POINT, identifier=ObjectIdentifier("analog-value", 2))
    changes = tuple(Change(Target(device, point, "relinquish-default"), bench.values[device.instance],
                           replace(SETTING, value=18.0 if point is POINT else 17.0))
                    for point in (POINT, second_point) for device in devices[:2])
    observed = {}
    table = window.change_tools.table

    def inspect_preview():
        dialog = app.activeModalWidget()
        splitter = dialog.findChild(QSplitter)
        left = splitter.widget(0)
        observed["column"] = left.horizontalHeaderItem(0).text()
        observed["fits"] = left.viewport().width() >= left.horizontalHeader().length()
        splitter.setSizes([320, 510])
        before = splitter.sizes()
        splitter.setSizes([440, 390])
        observed["movable"] = splitter.sizes() != before
        left.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
        buttons = dialog.findChild(QDialogButtonBox)
        next(button for button in buttons.buttons() if button.text() == "Write changes").click()

    def run_table(title, columns, rows, **kwargs):
        if title == "Preview changes":
            QTimer.singleShot(0, inspect_preview)
            return table(title, columns, rows, **kwargs)
        observed["results"] = [row[3] for row in rows]

    monkeypatch.setattr(window.change_tools, "table", run_table)
    try:
        window.change_tools.confirm_changes(changes, template=TEMPLATE)
        for _ in range(100):
            if "results" in observed:
                break
            QTest.qWait(25)
        assert observed == {"column": "Include", "fits": True, "movable": True, "results": ["Verified", "Verified"]}
        assert bench.writes == [(1, 18.0), (2, 18.0)]
    finally:
        window.dirty = False
        window.close()


def test_verification_keeps_stale_offline_and_rejected_results_visible():
    devices = tuple(Device(i, f"AHU {i}", (POINT,)) for i in range(1, 5))
    bench = Bench(devices)
    changes = tuple(Change(Target(d, POINT, "description"), bench.values[d.instance],
                           replace(SETTING, value=18.0)) for d in devices)
    bench.values[1] = replace(SETTING, value=22.0)
    bench.behavior.update({2: "offline", 3: "reject", 4: "mismatch"})
    results = asyncio.run(verify_changes(bench, changes, lambda _: None))
    assert [result.state for result in results] == [
        "Review again", "Unavailable", "Rejected", "Readback mismatch",
    ]
    assert bench.writes == [(3, 18.0), (4, 18.0)]


def test_project_round_trip_keeps_templates_and_last_good_file(tmp_path, monkeypatch):
    path = tmp_path / "bench.bsscout"
    binary = Point(ObjectIdentifier("binary-value", 1), "Damper", "",
                   present_value=Property("Present value", 1, states=("Closed", "Open")))
    mode = Point(ObjectIdentifier("multi-state-value", 1), "Mode", "",
                 present_value=Property("Present value", 2, state_text=("Off", "Auto", "Manual")))
    project = Project(IPConnection(IPv4Interface("192.0.2.1/24"), 47808),
                      (Device(42, "AHU", (POINT, binary, mode), "192.0.2.2", "2026-01-01T00:00:00Z"),),
                      (TEMPLATE,))
    save_project(path, project)
    assert load_project(path) == project
    previous = path.read_bytes()

    def fail(*_args):
        raise OSError("Disk failure")

    monkeypatch.setattr("bn_scout.project.os.replace", fail)
    with pytest.raises(OSError, match="Disk failure"):
        save_project(path, Project(None, ()))
    assert path.read_bytes() == previous
    path.write_text('{"version":999}')
    with pytest.raises(ValueError, match="Unsupported"):
        load_project(path)


def test_library_round_trip_and_rejection(tmp_path):
    location = tmp_path / "templates.sqlite3"
    put_template(location, TEMPLATE)
    assert list_templates(location) == (TEMPLATE,)
    with pytest.raises(ValueError, match="Invalid"):
        invalid = replace(TEMPLATE.entries[0], property_id="network-number")
        put_template(location, replace(TEMPLATE, entries=(invalid,)), replace=True)
    assert list_templates(location) == (TEMPLATE,)


def test_ip_busy_port_fails_before_network_discovery():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
        holder.bind(("127.0.0.1", 0))
        _, port = holder.getsockname()
        with pytest.raises(OSError, match="Cannot bind"):
            asyncio.run(IPAdapter(IPConnection(IPv4Interface("127.0.0.1/8"), port)).discover(lambda _: None))


def test_indexed_inventory_preserves_partial_results():
    class Peer(ObjectReader):
        @asynccontextmanager
        async def client(self):
            yield self

        async def _read(self, client, device, object_id, prop, index=None):
            if prop == "object-list":
                return {None: None, 0: 3, 1: ("analog-input", 1), 2: None, 3: ("binary-input", 1)}[index]
            return {"object-name": "Fan feedback", "description": "Run status"}.get(prop)

        async def _multiple(self, client, device, object_id, props):
            if object_id == "analog-input,1":
                return {"object-name": "Supply temperature", "description": "Duct sensor"}
            return None

    streamed = []
    progress = []
    scan = asyncio.run(Peer().scan_points(
        Device(1, "Fixture", ()), streamed.append,
        report_progress=lambda phase, done, total: progress.append((phase, done, total)),
    ))
    assert progress == [
        ("inventory", 0, 3), ("inventory", 1, 3), ("inventory", 2, 3), ("inventory", 3, 3),
        ("details", 0, 2), ("details", 1, 2), ("details", 2, 2),
    ]
    assert not scan.complete and scan.expected == 3
    assert [point.label for point in streamed] == [
        "AI1", "BI1", "AI1 · Supply temperature", "BI1 · Fan feedback",
    ]
    assert tuple(streamed[2:]) == scan.points
    assert [str(point.identifier) for point in scan.points] == ["analog-input,1", "binary-input,1"]


def test_routed_ip_inventory_batches_indexed_reads_and_retries_missing_entries():
    from bacpypes3.primitivedata import ObjectIdentifier as BACnetObjectIdentifier

    reads = []
    batches = []

    class Peer:
        async def read_property(self, address, object_id, prop, index):
            if prop != "object-list":
                return None
            reads.append(index)
            if index == 0:
                return 18
            assert index == 7
            if reads.count(index) == 2:
                return BACnetObjectIdentifier(("analog-input", index))

        async def read_property_multiple(self, address, parameters):
            object_id, refs = parameters[0]
            if object_id != "device,1":
                return []
            indices = [ref.propertyArrayIndex for ref in refs]
            batches.append(indices)
            return [(object_id, "object-list", index, BACnetObjectIdentifier(("analog-input", index)))
                    for index in reversed(indices) if index != 7]

    adapter = IPAdapter(IPConnection(IPv4Interface("192.0.2.1/24"), 47808))
    device = Device(1, "Fixture", (), "20:192.0.2.40@192.0.2.9")
    scan = asyncio.run(adapter.scan_points(device, lambda _: None, client=Peer()))
    assert scan.complete
    assert [point.identifier.instance for point in scan.points] == list(range(1, 19))
    assert batches == [list(range(1, 17)), [17, 18]]
    assert reads == [0, 7, 7]


def test_ip_point_details_group_replies_by_object_and_retry_missing_objects():
    from bacpypes3.primitivedata import ObjectIdentifier as BACnetObjectIdentifier

    requests = []

    class Peer:
        async def read_property_multiple(self, address, parameters):
            targets = [target for target, _ in parameters]
            requests.append(targets)
            if len(targets) > 1:
                targets = [targets[2], targets[0]]
            return [(BACnetObjectIdentifier(target), "object-name", None, f"Name for {target}")
                    for target in targets]

    async def check():
        adapter = IPAdapter(IPConnection(IPv4Interface("192.0.2.1/24"), 47808))
        device = Device(1, "Fixture", (), "20:192.0.2.40@192.0.2.9")
        points = tuple(Point(ObjectIdentifier("analog-input", i), "", "") for i in range(1, 4))
        fields = [fields["object-name"] async for _, fields in adapter.read_point_fields(Peer(), device, points)]
        assert fields == [f"Name for {point.identifier}" for point in points]
        assert requests == [["analog-input,1", "analog-input,2", "analog-input,3"], ["analog-input,2"]]

    asyncio.run(check())


def test_ip_inventory_completes_when_device_name_cannot_be_decoded():
    class Peer:
        async def read_property(self, address, object_id, prop, index):
            if prop == "object-list":
                return 2 if index == 0 else [("device", 1), ("analog-input", 1)]
            if prop == "object-name":
                if object_id == "device,1":
                    raise ValueError("minimum length: 1")
                return "Supply temperature"
            return None

        async def read_property_multiple(self, address, parameters):
            raise ValueError("minimum length: 1")

    async def check():
        adapter = IPAdapter(IPConnection(IPv4Interface("192.0.2.1/24"), 47808))
        peer = Peer()
        device = Device(1, "Device 1", (), "192.0.2.2")
        discovered = await adapter.device_metadata(peer, device)
        assert discovered.name == "Device 1"
        assert discovered.point_count == 1
        scan = await adapter.scan_points(discovered, lambda point: None, client=peer)
        assert scan.complete
        assert [point.label for point in scan.points] == ["DV1", "AI1 · Supply temperature"]

    asyncio.run(check())


@pytest.mark.parametrize("recovers", [True, False])
def test_inventory_retries_when_list_and_count_are_both_unavailable(recovers):
    attempts = []

    class Peer(ObjectReader):
        @asynccontextmanager
        async def client(self):
            yield self

        async def _read(self, client, device, object_id, prop, index=None):
            assert prop == "object-list"
            attempts.append(index)
            if recovers and len(attempts) == 3:
                return [("device", 1), ("network-port", 1)]
            return None

        async def _multiple(self, client, device, object_id, props):
            return {"object-name": {"device,1": "Fixture", "network-port,1": "NetworkPort-1"}[object_id]}

    device = Device(1, "Fixture", (), point_count=1)
    streamed = []
    operation = Peer().scan_points(device, streamed.append)
    if recovers:
        scan = asyncio.run(operation)
        assert scan.complete
        assert [point.label for point in scan.points] == ["DV1 · Fixture", "NP1 · NetworkPort-1"]
        assert attempts == [None, 0, None]
    else:
        with pytest.raises(TimeoutError, match="did not return its object list"):
            asyncio.run(operation)
        assert attempts == [None, 0, None, 0]
        assert not streamed


def test_ip_protocol_read_write_readback_and_rebind():
    from bacpypes3.app import Application
    from bacpypes3.argparse import SimpleArgumentParser
    from bacpypes3.local.analog import AnalogOutputObject, AnalogValueObject, AnalogValueObjectCmd
    from bacpypes3.local.binary import BinaryOutputObject, BinaryValueObject
    from bacpypes3.local.multistate import MultiStateValueObject

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as first, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as second:
        for sock in (first, second):
            sock.bind(("127.0.0.1", 0))
        server_port = first.getsockname()[1]
        client_port = second.getsockname()[1]

    async def trial():
        args = SimpleArgumentParser().parse_args(
            ["--instance", "101", "--address", f"127.0.0.1/32:{server_port}"]
        )
        server = Application.from_args(args)
        server.device_object.maxManager = 127
        server.add_object(AnalogValueObject(
            objectIdentifier=("analog-value", 1), objectName="Heating setpoint",
            description="Loopback fixture", presentValue=18.0, units="degrees-celsius",
            statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(AnalogValueObjectCmd(
            objectIdentifier=("analog-value", 2), objectName="Commandable setpoint",
            presentValue=18.0, relinquishDefault=18.0, units="degrees-celsius",
            statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(AnalogOutputObject(
            objectIdentifier=("analog-output", 1), objectName="Valve command",
            presentValue=0.0, relinquishDefault=41.5, units="percent",
            statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(AnalogValueObject(
            objectIdentifier=("analog-value", 3), objectName="Second setpoint",
            presentValue=18.0, units="degrees-celsius", statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(BinaryValueObject(
            objectIdentifier=("binary-value", 1), objectName="Damper", presentValue="inactive",
            inactiveText="Closed", activeText="Open", statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(BinaryOutputObject(
            objectIdentifier=("binary-output", 1), objectName="Fan output", presentValue="inactive",
            relinquishDefault="inactive", inactiveText="Open", activeText="Close", polarity="normal",
            statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        server.add_object(MultiStateValueObject(
            objectIdentifier=("multi-state-value", 1), objectName="Operating mode", presentValue=3,
            numberOfStates=3, stateText=["Off", "", "Auto"], statusFlags=[0, 0, 0, 0], outOfService=False,
        ))
        adapter = IPAdapter(IPConnection(IPv4Interface("127.0.0.1/32"), client_port))
        target = Target(Device(101, "Loopback fixture", (POINT,), f"127.0.0.1:{server_port}"),
                        POINT, "present-value")
        try:
            async with adapter.client() as client:
                initial = await adapter.read_setting(client, target)
            result, = await verify_changes(
                adapter, (Change(target, initial, replace(initial, value=19.0)),), lambda _: None
            )
            assert result.state == "Verified", result.detail
            assert result.actual.value == 19.0
            rows = await adapter.read_properties(target.device, POINT)
            assert any(row.name == "Present value" and float(row.value) == 19.0 for row in rows)
            second = Point(ObjectIdentifier("analog-value", 3), "Second setpoint", "")
            selected = await adapter.read_point_selection(((target.device, POINT), (target.device, second)))
            entries = tuple((replace(target, point=point),
                             next(row for row in properties if row.identifier == "present-value"))
                            for _, point, properties, _ in selected)
            outcomes = []
            await write_selected(adapter, entries, "19", outcomes.append)
            assert [outcome.state for _, outcome, _ in outcomes] == ["Unchanged", "Verified"]
            outcomes.clear()
            await write_selected(adapter, entries, "20", outcomes.append)
            assert outcomes[0][0].point == second and outcomes[0][1].state == "Review again"
            assert outcomes[1][1].state == "Verified"
            assert await adapter.check_reachability((target.device,)) == ((target.device, True),)
            inventory = []
            assert await adapter.scan_device_inventories((target.device,), inventory.append)
            assert any(event[0] == "inventory" and event[2].complete for event in inventory)
            scan = await adapter.scan_points(target.device, lambda _: None)
            assert next(point for point in scan.points if point.name == "Commandable setpoint").commandable
            assert not next(point for point in scan.points if point.name == "Second setpoint").commandable
            mode = next(point for point in scan.points if point.name == "Operating mode")
            assert mode.present_value.value == 3
            assert mode.present_value.display_value == "Auto"
            mode_properties = {row.identifier: row for row in await adapter.read_properties(target.device, mode)}
            detail = mode_properties["present-value"]
            assert detail.display_value == "Auto"
            assert mode_properties["state-text"].display_value == "1 · Off, 3 · Auto"
            template, skipped = await make_template(adapter, target.device, (mode,), "Loopback", lambda _: None)
            assert not skipped
            assert [(entry.property_id, entry.setting.kind, entry.setting.value) for entry in template.entries] == [
                ("present-value", "unsigned", 3)
            ]
            assert template.entries[0].setting.display_value == "Auto"
            assert replace(detail, value=2).display_value == "2"
            assert replace(detail, value=4).display_value == "4"
            mode_target = replace(target, point=mode)
            with pytest.raises(ValueError, match="state labels or datatype changed"):
                await write_value(adapter, mode_target, 1, expected_states=("On", "", "Auto"),
                                  expected_kind="unsigned")
            written = await write_value(adapter, mode_target, 1, expected_states=("Off", "", "Auto"),
                                        expected_kind="unsigned")
            assert written.state == "Verified" and written.actual.display_value == "Off"
            valve = next(point for point in scan.points if point.name == "Valve command")
            valve_target = replace(target, point=valve)
            valve_command = replace(valve_target, priority=16)
            valve_setting = Setting(23.5, "real", "percent")
            outcome_rows = []
            await command_priority_values(adapter, ((valve_command, valve.present_value),), valve_setting,
                                          outcome_rows.append)
            _, outcome, error = outcome_rows.pop()
            assert outcome is not None, error
            assert outcome.state == "Verified" and outcome.effective == valve_setting
            assert await adapter.read_output_priorities((valve_target,)) == (
                (valve_target, valve_setting, (None,) * 15 + (23.5,), ""),
            )
            await command_priority_values(adapter, ((valve_command, valve.present_value),), None, outcome_rows.append)
            _, outcome, error = outcome_rows.pop()
            assert outcome is not None, error
            assert outcome.state == "Verified" and outcome.effective.value == 41.5

            damper = next(point for point in scan.points if point.name == "Damper")
            assert damper.present_value.display_value == "Closed"
            binary = replace(target, point=damper)
            with pytest.raises(ValueError, match="labels or datatype changed"):
                await write_value(adapter, binary, 1, expected_states=("Inactive", "Active"))
            result = await write_value(adapter, binary, 1, expected_states=("Closed", "Open"))
            assert result.state == "Verified"
            assert result.actual.value == 1
            rows = await adapter.read_properties(target.device, damper)
            assert next(row for row in rows if row.identifier == "present-value").display_value == "Open"
            output = next(point for point in scan.points if point.name == "Fan output")
            assert output.present_value.states == ("Open", "Close")

            binary_setting = Setting(0, "enumerated", states=("Open", "Close"))

            async def command_output(priority, state):
                binary_target = replace(target, point=output, priority=priority)
                result = []
                proposed = replace(binary_setting, value=state) if state is not None else None
                await command_priority_values(adapter, ((binary_target, output.present_value),), proposed, result.append)
                _, outcome, error = result[0]
                assert outcome is not None, error
                assert outcome.state == "Verified", outcome.detail
                return outcome.actual.value, outcome.effective.value

            assert await command_output(8, 1) == (1, 1)
            assert await command_output(16, 0) == (0, 1)
            output_target = replace(target, point=output)
            snapshots = await adapter.read_output_priorities((output_target,))
            assert snapshots == ((output_target, replace(binary_setting, value=1), (None,) * 7 + (1,) + (None,) * 7 + (0,), ""),)
            assert await command_output(16, None) == (None, 1)
            assert await command_output(8, None) == (None, 0)
            assert await adapter.read_output_priorities((output_target,)) == ((output_target, binary_setting, (None,) * 16, ""),)
            command = replace(target, point=Point(ObjectIdentifier("analog-value", 2),
                                                  "Commandable setpoint", ""), priority=8)
            async with adapter.client() as client:
                initial = await adapter.read_setting(client, command)
            assert initial.value is None
            assigned = replace(initial, value=21.0)
            result, = await verify_changes(adapter, (Change(command, initial, assigned),), lambda _: None)
            assert result.state == "Verified", result.detail
            result, = await verify_changes(adapter, (Change(command, assigned, initial),), lambda _: None)
            assert result.state == "Verified", result.detail
            assert result.actual.value is None

            point = Point(ObjectIdentifier("device", 101), "Loopback fixture", "")
            manager = Target(target.device, point, "max-manager")
            result = await write_value(adapter, manager, "63")
            assert result.state == "Verified"
            assert result.actual.value == 63
            with pytest.raises(ValueError, match="Max Manager"):
                await write_value(adapter, manager, "128")
            name = replace(manager, property_id="object-name")
            result = await write_value(adapter, name, "Renamed fixture")
            assert result.state == "Verified"
            assert result.actual.value == "Renamed fixture"
            identity = replace(manager, property_id="object-identifier")
            result = await write_value(adapter, identity, "device,102")
            assert result.state == "Verified"
            assert result.actual.value == 102
            assert server.device_object.objectIdentifier[1] == 102
        finally:
            server.close()

    asyncio.run(trial())


def test_routed_discovery_uses_announced_network_and_filters_instances():
    from ipaddress import IPv4Address
    from types import SimpleNamespace

    import bacpypes3.settings as bacnet_settings

    bacnet_settings.settings.route_aware = True
    reads = []
    router_queries = []
    routed_queries = []

    class RouterFixture(IPAdapter):
        @asynccontextmanager
        async def client(self):
            yield self

        @property
        def nse(self):
            return self

        async def who_is_router_to_network(self, destination):
            assert str(destination) == "192.0.2.9"
            router_queries.append(destination)
            if len(router_queries) == 2:
                return []
            return [(None, SimpleNamespace(iartnNetworkList=[20, 20]))]

        async def who_is(self, low, high, destination, timeout):
            assert (low, high) == (42, 42)
            if str(destination) == "192.0.2.9":
                return []
            assert str(destination) == "20:*@192.0.2.9"
            routed_queries.append(destination)
            if len(routed_queries) == 1:
                return []
            inside = SimpleNamespace(iAmDeviceIdentifier=("device", 42),
                                     pduSource="20:21@192.0.2.9")
            outside = SimpleNamespace(iAmDeviceIdentifier=("device", 43),
                                      pduSource="20:22@192.0.2.9")
            return [inside, inside, outside]

        async def _read(self, app, device, object_id, prop, index=None):
            reads.append((prop, index))
            if prop == "object-list":
                return 1
            if len(reads) == 1:
                return None
            return "Downstream fixture"

    config = IPConnection(IPv4Interface("192.0.2.1/24"), 47808, IPv4Address("192.0.2.9"), 42, 42)
    progress = []
    devices = asyncio.run(RouterFixture(config).discover(progress.append))
    assert len(router_queries) == len(routed_queries) == 2
    assert len(devices) == 1 and len(progress) == 2
    assert reads == [("object-name", None), ("object-list", 0), ("object-name", None)]
    assert progress[-1] == devices[0]
    assert devices[0].name == "Downstream fixture"
    assert devices[0].address == "20:21@192.0.2.9"
    assert devices[0].point_count == 0


@pytest.mark.parametrize("station", ["", "20:14"])
def test_unscoped_discovery_finds_routed_devices_without_router_announcements(station):
    from types import SimpleNamespace

    from bacpypes3.primitivedata import ObjectIdentifier as BACnetObjectIdentifier

    class RouterFixture(IPAdapter):
        @asynccontextmanager
        async def client(self):
            yield self

        @property
        def nse(self):
            return self

        async def who_is_router_to_network(self, destination):
            assert destination is None
            return []

        async def who_is(self, low, high, destination, timeout):
            router = SimpleNamespace(iAmDeviceIdentifier=("device", 1), pduSource="192.0.2.9")
            if str(destination) == "*":
                return [router]
            downstream = SimpleNamespace(iAmDeviceIdentifier=("device", 2), pduSource="20:7@192.0.2.9")
            if str(destination) == "*:*":
                return [router, downstream]
            assert str(destination) == "20:*@192.0.2.9"
            other = SimpleNamespace(iAmDeviceIdentifier=("device", 3), pduSource="20:12@192.0.2.9")
            return [downstream, other]

        async def _read(self, app, device, object_id, prop, index=None):
            if prop == "object-identifier":
                assert object_id == "device,4194303" and device.address == "20:14@192.0.2.9"
                return BACnetObjectIdentifier(("device", 4))
            return 1 if prop == "object-list" else None

    adapter = RouterFixture(IPConnection(IPv4Interface("192.0.2.1/24"), 47808, mstp_station=station))
    devices = asyncio.run(adapter.discover(lambda _: None))
    expected = [
        (1, "192.0.2.9"), (2, "20:7@192.0.2.9"), (3, "20:12@192.0.2.9"),
    ]
    if station:
        expected.append((4, "20:14@192.0.2.9"))
    assert [(device.instance, device.address) for device in devices] == expected


def test_edit_selection_previews_mixed_values_and_reports_verified_results(monkeypatch):
    import time

    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QInputDialog
    from bn_scout.ui.window import ExplorerWindow

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    devices = tuple(Device(i, f"AHU {i}", (POINT,)) for i in range(1, 5))
    bench = Bench(devices)
    window.live = bench
    bench.label = "Fixture"
    dialogs = []

    def table(title, headers, rows, **kwargs):
        dialogs.append((title, headers, rows, kwargs))
        return "accept" in kwargs

    monkeypatch.setattr(window.change_tools, "table", table)
    monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *args, **kwargs: ("Relinquish default", True)))
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *args, **kwargs: ("19", True)))
    try:
        for device in devices[:3]:
            root = window.add_device(device)
            window.add_point(root, POINT)
            root.setExpanded(True)
            root.child(0).setSelected(True)
        window.update_actions()
        deadline = time.monotonic() + 4
        while window.job is not None and time.monotonic() < deadline:
            QTest.qWait(10)
        assert window.multi_ready
        assert window.edit_selection_action.isEnabled()
        window.edit_selection_action.trigger()
        deadline = time.monotonic() + 4
        while len(dialogs) < 3 and time.monotonic() < deadline:
            QTest.qWait(10)
        assert [dialog[0] for dialog in dialogs] == ["Current settings", "Preview changes", "Write results"]
        assert "…" in dialogs[0][3]["note"]
        assert dialogs[1][1] == ("Point", "Property", "New value", "AHU 1 (1)", "AHU 2 (2)", "AHU 3 (3)")
        assert dialogs[1][2][0] == ["AV1 · Heating setpoint", "Relinquish default", "19.0", "19.0", "21.0", "22.0"]
        assert dialogs[1][3]["center_values"]
        assert dialogs[2][1] == ("Point", "Property", "Device", "Result", "Actual value")
        assert [row[3] for row in dialogs[2][2]] == ["Verified", "Verified"]
        assert dialogs[2][2][0] == ("AV1 · Heating setpoint", "Relinquish default", "AHU 2 (2)", "Verified", "19.0")
        assert dialogs[2][3]["center_values"] and dialogs[2][3]["dismiss"].name == "Ok"
        assert bench.writes == [(2, 19.0), (3, 19.0)]
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_template_library_renames_saved_and_project_copies(tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QInputDialog, QListWidget, QPushButton
    from bn_scout.ui.window import ExplorerWindow

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    tools = window.change_tools
    tools.library = tmp_path / "templates.sqlite3"
    embedded = replace(TEMPLATE, name="Embedded")
    put_template(tools.library, TEMPLATE)
    window.project_templates = {TEMPLATE.name: TEMPLATE, embedded.name: embedded}
    actions = []
    views = []
    warnings = []
    monkeypatch.setattr(tools, "warn", warnings.append)
    monkeypatch.setattr(tools, "table", lambda title, columns, rows, **kwargs: views.append((title, columns, rows, kwargs)))

    def rename(name, new_name):
        monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *args, **kwargs: (new_name, True)))

        def select():
            dialog = app.activeModalWidget()
            buttons = dialog.findChildren(QPushButton)
            actions[:] = [button.text() for button in buttons]
            listing = dialog.findChild(QListWidget)
            listing.setCurrentRow(next(row for row in range(listing.count()) if listing.item(row).text() == name))
            next(button for button in buttons if button.text() == "View template").click()
            next(button for button in buttons if button.text() == "Rename").click()

        QTimer.singleShot(0, select)
        tools.show_library()

    try:
        rename(TEMPLATE.name, "Embedded")
        assert warnings == ["A template with that name already exists."]
        assert list_templates(tools.library) == (TEMPLATE,)
        rename(TEMPLATE.name, " Heating preview ")
        renamed = replace(TEMPLATE, name="Heating preview")
        assert actions == ["View template", "Rename", "Remove", "Import", "Export", "Apply to selection"]
        assert views[-1][:3] == (TEMPLATE.name, ("Point", "Property", "Saved value", "Units"),
                                 [(POINT.label, "Relinquish default", SETTING.display_value, SETTING.units)])
        assert "accept" not in views[-1][3]
        assert list_templates(tools.library) == (renamed,)
        assert window.project_templates == {renamed.name: renamed, embedded.name: embedded}
        rename(embedded.name, "Project only")
        assert list_templates(tools.library) == (renamed,)
        assert sorted(window.project_templates) == ["Heating preview", "Project only"]
        assert window.dirty
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_template_library_confirms_removal_and_keeps_other_templates(tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QListWidget, QMessageBox, QPushButton
    from bn_scout.ui.window import ExplorerWindow

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    tools = window.change_tools
    tools.library = tmp_path / "templates.sqlite3"
    project_only = replace(TEMPLATE, name="Project only")
    library_only = replace(TEMPLATE, name="Library only")
    put_template(tools.library, TEMPLATE)
    put_template(tools.library, library_only)
    window.project_templates = {TEMPLATE.name: TEMPLATE, project_only.name: project_only}
    prompts = []
    remaining = []

    def confirm(_parent, _title, message, buttons, default):
        prompts.append((message, buttons, default))
        return (QMessageBox.StandardButton.Cancel if len(prompts) == 1
                else QMessageBox.StandardButton.Yes)

    def click_remove():
        dialog = app.activeModalWidget()
        listing = dialog.findChild(QListWidget)
        remove = next(button for button in dialog.findChildren(QPushButton) if button.text() == "Remove")
        row = next(row for row in range(listing.count()) if listing.item(row).text() == TEMPLATE.name)
        listing.setCurrentRow(row)
        remove.click()
        remaining.append([listing.item(i).text() for i in range(listing.count())])
        remove.click()
        remaining.append([listing.item(i).text() for i in range(listing.count())])
        dialog.reject()

    monkeypatch.setattr(QMessageBox, "question", staticmethod(confirm))
    try:
        QTimer.singleShot(0, click_remove)
        tools.show_library()
        assert len(prompts) == 2
        assert all(TEMPLATE.name in message and default == QMessageBox.StandardButton.Cancel
                   for message, _buttons, default in prompts)
        assert remaining == [
            sorted([TEMPLATE.name, library_only.name, project_only.name]),
            sorted([library_only.name, project_only.name]),
        ]
        assert list_templates(tools.library) == (library_only,)
        assert window.project_templates == {project_only.name: project_only}
        assert window.dirty
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_ip_who_is_keeps_duplicate_instance_replies(monkeypatch):
    from bacpypes3.apdu import IAmRequest
    from bacpypes3.pdu import Address, GlobalBroadcast
    from bn_scout.bacnet.ip import Client

    async def discover():
        client = Client()
        monkeypatch.setattr(client, "request", lambda _apdu: None)
        future = client.who_is(42, 42, GlobalBroadcast(), timeout=0.01)
        for address in ("192.0.2.10", "192.0.2.11", "192.0.2.10"):
            await client.do_IAmRequest(IAmRequest(
                source=Address(address), iAmDeviceIdentifier=("device", 42),
                maxAPDULengthAccepted=480, segmentationSupported="no-segmentation", vendorID=1,
            ))
        return [str(reply.pduSource) for reply in await future]

    assert asyncio.run(discover()) == ["192.0.2.10", "192.0.2.11"]


def test_serial_rejects_an_occupied_mac_before_joining(monkeypatch):
    from bn_scout.bacnet import serial

    class Port:
        in_waiting = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read(self, _size):
            return next(data)

    # First a frame at MAC 5, then a bad frame and a split valid token at MAC 0.
    data = iter((bytes.fromhex("55 ff 00 07 05 00 00 be 55 ff 00 05 00 00 00 00 55"),
                 bytes.fromhex("ff 00 05 00 00 00 51")))
    monkeypatch.setattr(serial.pyserial, "Serial", lambda **_options: Port())

    def unexpected_client(**_options):
        pytest.fail("An occupied MAC must not join the token ring")

    monkeypatch.setattr(serial.native, "BACnetClient", unexpected_client)

    async def attempt():
        adapter = serial.SerialAdapter(serial.SerialConnection("COM4", 38400, 0))
        with pytest.raises(OSError, match="MAC 0 is already in use"):
            async with adapter.client():
                pytest.fail("An occupied MAC must not open the client")

    asyncio.run(attempt())


def test_serial_open_retries_transient_busy(monkeypatch):
    from bn_scout.bacnet import serial

    count = 0

    @asynccontextmanager
    async def fixture(**_kwargs):
        nonlocal count
        count += 1
        if count == 1:
            raise RuntimeError("Serial open failed: Device or resource busy")
        yield "open"

    monkeypatch.setattr(serial, "listen_for_masters", lambda _config: set())
    monkeypatch.setattr(serial.native, "BACnetClient", fixture)

    async def trial():
        adapter = serial.SerialAdapter(serial.SerialConnection("fixture", 19200, 20))
        async with adapter.client() as port:
            assert port == "open"

    asyncio.run(trial())
    assert count == 2


@pytest.mark.parametrize("first_pass_has_local_reply", [False, True])
def test_serial_discovery_combines_passes_and_ignores_routed_replies(monkeypatch, first_pass_has_local_reply):
    from types import SimpleNamespace
    from bn_scout.bacnet import serial

    calls = []
    opened = []
    progress = []

    def sighting(instance, mac, *, network=None, address=None):
        return SimpleNamespace(object_identifier=SimpleNamespace(instance=instance), mac_address=bytes([mac]),
                               source_network=network, source_address=address)

    class Client:
        async def discover(self, **options):
            calls.append(options)
            if len(calls) == 1:
                replies = [sighting(42, 1), sighting(79, 21),
                           sighting(43, 5, network=10, address=b"\xc0\x00\x02\x09\xba\xc0")]
                if first_pass_has_local_reply:
                    replies.append(sighting(42, 21))
                return replies
            if len(calls) == 2:
                return [sighting(42, 21), sighting(43, 5), sighting(42, 77)]
            return [sighting(43, 5), sighting(42, 18)]

        async def read_property(self, address, identifier, prop, index):
            assert (address, identifier.instance, index) == ("19", 4194303, None)
            return serial.native.PropertyValue.object_identifier(
                serial.native.ObjectIdentifier(serial.native.ObjectType.DEVICE, 42)
            )

    @asynccontextmanager
    async def fixture(**options):
        opened.append(options)
        yield Client()

    monkeypatch.setattr(serial, "listen_for_masters", lambda _config: {5, 18, 19, 21})
    monkeypatch.setattr(serial.native, "BACnetClient", fixture)

    class Adapter(serial.SerialAdapter):
        async def device_metadata(self, _client, device):
            assert [item.instance for item in progress if item.name.startswith("Device ")] == [42, 43, 42, 42]
            return replace(device, name=f"Fixture {device.instance}", point_count=1)

        async def read_properties(self, device, point, *, client=None):
            assert isinstance(client, Client)
            assert point.identifier == device.object_identifier
            return (Property("Model name", device.name, identifier="model-name"),)

    config = serial.SerialConnection("fixture", 19200, 1, low=42, high=43, first_station=1, last_station=22)
    details = []
    devices = asyncio.run(Adapter(config).discover(progress.append, publish_properties=details.append))
    assert len(opened) == 1
    assert calls == [{"timeout_ms": 5000, "low_limit": 42, "high_limit": 43}] * 3
    assert [(device.name, device.address) for device in devices] == [
        ("Fixture 42", "21"), ("Fixture 43", "5"), ("Fixture 42", "18"), ("Fixture 42", "19"),
    ]
    assert [(item.device, item.properties[0].value) for item in details] == [
        (device, device.name) for device in devices
    ]


def test_serial_retries_windows_port_release(monkeypatch):
    from contextlib import asynccontextmanager
    from bn_scout.bacnet import serial

    attempts, delays = [], []
    client = object()

    @asynccontextmanager
    async def open_client(**options):
        attempts.append(options["serial_port"])
        if len(attempts) < 3:
            raise RuntimeError("Serial open failed: Access is denied. (os error 5)")
        yield client

    async def sleep(delay):
        delays.append(delay)

    async def check():
        adapter = serial.SerialAdapter(serial.SerialConnection("COM4", 38400, 0))
        async with adapter.client() as opened:
            assert opened is client

    monkeypatch.setattr(serial, "listen_for_masters", lambda _config: set())
    monkeypatch.setattr(serial.native, "BACnetClient", open_client)
    monkeypatch.setattr(serial.asyncio, "sleep", sleep)
    asyncio.run(check())
    assert attempts == ["COM4"] * 3
    assert delays == [0.2, 0.4]


def test_serial_inventory_matches_array_indexes_and_falls_back_for_missing_entries():
    from bn_scout.bacnet import serial

    native = serial.native
    device = Device(154007, "Fixture", (), "7")
    adapter = serial.SerialAdapter(None)
    singles = []

    def value(index):
        return native.PropertyValue.object_identifier(native.ObjectIdentifier(native.ObjectType.ANALOG_VALUE, index))

    class Client:
        async def read_property_multiple(self, address, specs):
            assert address == "7"
            [(object_id, references)] = specs
            assert [index for _, index in references] == [1, 2, 3]
            return [{"object_id": object_id, "results": [
                {"property_id": prop, "array_index": index, "value": value(index)}
                for prop, index in reversed(references) if index != 2
            ]}]

        async def read_property(self, address, identifier, prop, index):
            singles.append(index)
            return value(index)

    async def read():
        return [value async for value in adapter.read_indexed_objects(Client(), device, "device,154007", 3)]

    assert asyncio.run(read()) == [("analog-value", 1), ("analog-value", 2), ("analog-value", 3)]
    assert singles == [2]


def test_serial_point_summaries_split_oversized_replies_and_keep_batching():
    from bn_scout.bacnet import serial

    device = Device(154007, "Fixture", (), "7")
    points = tuple(Point(ObjectIdentifier("analog-value", index), "", "") for index in range(1, 9))
    batches = []

    class Client:
        async def read_property_multiple(self, address, specs):
            assert address == "7"
            instances = tuple(oid.instance for oid, _ in specs)
            batches.append(instances)
            if instances == (1, 2, 3, 4):
                return []
            # Return responses out of order to check that each is matched by object ID.
            return [{"object_id": oid, "results": [
                {"property_id": serial.native.PropertyIdentifier.OBJECT_NAME,
                 "value": serial.native.PropertyValue.character_string(f"Point {oid.instance}")},
            ]} for oid, _ in reversed(specs)]

    async def read():
        return [(point, fields["object-name"])
                async for point, fields in serial.SerialAdapter(None).read_point_fields(Client(), device, points)]

    assert asyncio.run(read()) == [(point, f"Point {point.identifier.instance}") for point in points]
    assert batches == [(1, 2, 3, 4), (1, 2), (3, 4), (5, 6, 7, 8)]


def test_serial_discovery_verifies_a_router_that_announces_itself_with_a_network_source(monkeypatch):
    from types import SimpleNamespace
    from bn_scout.bacnet import serial

    def response(instance, mac, network=None):
        identifier = serial.native.ObjectIdentifier(serial.native.ObjectType.DEVICE, instance)
        return SimpleNamespace(object_identifier=identifier, mac_address=bytes([mac]), source_network=network,
                               source_address=b"\xc0\x00\x02\x09\xba\xc0" if network else None,
                               seconds_since_seen=0)

    router = response(112, 5, 1)
    routed_peer = response(999001, 5, 222)
    local = response(153020, 21)
    calls = []

    class Client:
        async def discover(self, **_limits):
            return [local, routed_peer, router]

        async def who_is_directed(self, address, **_limits):
            calls.append(("directed", address))

        async def discovered_devices(self):
            # A late forwarded reply must fail the local identity check.
            return [routed_peer, router]

    async def no_wait(_seconds):
        pass

    monkeypatch.setattr(serial.asyncio, "sleep", no_wait)

    class Adapter(serial.SerialAdapter):
        @asynccontextmanager
        async def client(self):
            yield Client()

        async def _read(self, client, device, object_id, prop, index=None):
            calls.append((device.address, object_id, prop))
            return router.object_identifier

        async def device_metadata(self, _client, device):
            return device

    progress = []
    devices = asyncio.run(Adapter(serial.SerialConnection("fixture", 19200, 0)).discover(progress.append))
    assert [(device.instance, device.address) for device in devices] == [
        (153020, "21"), (112, "5"), (999001, "222:0xc0000209bac0@5"),
    ]
    assert all(device.address != "5" for device in progress if device.instance == 999001)
    assert calls == [("directed", "5"),
                     ("5", "device,999001", "object-identifier"), ("5", "device,112", "object-identifier")]


@pytest.mark.parametrize("route_matches", [True, False])
def test_serial_routed_requests_verify_the_discovered_route_before_dispatching(route_matches):
    from types import SimpleNamespace
    from bn_scout.bacnet import serial

    gateway = Device(42, "Gateway", (), "222:0xc00002f1bac0@5")
    calls = []

    class Client:
        binding = None

        async def get_device(self, _instance):
            return self.binding

        async def discover(self, **limits):
            calls.append(("discover", limits))
            self.binding = SimpleNamespace(mac_address=b"\x05" if route_matches else b"\x06",
                                           source_network=222, source_address=b"\xc0\x00\x02\xf1\xba\xc0")

        async def read_property_from_device(self, instance, *args):
            calls.append(("read", instance))
            return serial.native.PropertyValue.character_string("Gateway")

        async def read_property_multiple_from_device(self, instance, _specs):
            calls.append(("bulk", instance))
            return []

        async def write_property_to_device(self, instance, *args, **kwargs):
            calls.append(("write", instance))

    async def trial():
        adapter = serial.SerialAdapter(serial.SerialConnection("fixture", 19200, 0))
        client = Client()
        target = Target(gateway, Point(gateway.object_identifier, gateway.name, ""), "object-name")
        value = await adapter._read(client, gateway, "device,42", "object-name")
        if route_matches:
            assert value == "Gateway"
            assert await adapter._multiple(client, gateway, "device,42", ("object-name",)) == {}
            await adapter.write_setting(client, target, Setting("New label", "character_string"))
        else:
            assert value is None
            with pytest.raises(TimeoutError, match="confirm the route"):
                await adapter.write_setting(client, target, Setting("New label", "character_string"))

    asyncio.run(trial())
    discover = ("discover", {"timeout_ms": 5000, "low_limit": 42, "high_limit": 42})
    assert calls == ([discover, ("read", 42), ("bulk", 42), ("write", 42)] if route_matches else [discover] * 4)


def test_serial_normalises_native_object_list_and_property_list():
    from bn_scout.bacnet import serial

    native = serial.native
    identifier = native.ObjectIdentifier(native.ObjectType.ANALOG_VALUE, 4)
    objects = native.PropertyValue.list([native.PropertyValue.object_identifier(identifier)])
    properties = native.PropertyValue.list([native.PropertyValue.enumerated(85)])
    assert serial.SerialAdapter._normalise(objects, "object-list") == [("analog-value", 4)]
    assert serial.SerialAdapter._normalise(properties, "property-list") == ("present-value",)
    assert serial.SerialAdapter._normalise(native.PropertyValue.unsigned(1), "property-list", 0) == 1
    assert serial.SerialAdapter._normalise(native.PropertyValue.enumerated(85), "property-list", 1) == "present-value"


def test_serial_device_properties_use_bacnet_labels_and_date_formats():
    from bn_scout.bacnet.serial import SerialAdapter, native

    values = (
        ("system-status", native.PropertyValue.enumerated(0), "operational"),
        ("system-status", native.PropertyValue.enumerated(128), "128"),
        ("segmentation-supported", native.PropertyValue.enumerated(3), "no-segmentation"),
        ("protocol-services-supported", native.PropertyValue.bit_string(2, b"\x07\x00"),
         "subscribe-cov; atomic-read-file; atomic-write-file"),
        ("protocol-object-types-supported", native.PropertyValue.bit_string(7, b"\x80"), "analog-input"),
        ("local-date", native.PropertyValue.date(2015, 4, 26, 7), "2015-4-26 sun"),
        ("local-date", native.PropertyValue.date(255, 255, 255, 255), "*-*-* *"),
        ("local-time", native.PropertyValue.time(10, 39, 32, 0), "10:39:32.00"),
    )
    for name, raw, expected in values:
        value = SerialAdapter._normalise(raw, name)
        assert SerialAdapter.format_property(name, value).value == expected


def test_unused_bacnet_ip_context_releases_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
        holder.bind(("127.0.0.1", 0))
        _, port = holder.getsockname()
    adapter = IPAdapter(IPConnection(IPv4Interface("127.0.0.1/32"), port))

    async def open_and_close():
        async with adapter.client():
            pass

    asyncio.run(open_and_close())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
        holder.bind(("127.0.0.1", port))


def test_property_list_fallback_reads_properties_beyond_the_standard_preview():
    class Peer(ObjectReader):
        @asynccontextmanager
        async def client(self):
            yield self

        async def _multiple(self, client, device, object_id, props):
            if props == ("all",):
                return None
            return {"object-name": "Setpoint"} if "object-name" in props else {}

        async def _read(self, client, device, object_id, prop, index=None):
            return {
                "property-list": ["present-value", "units", "resolution", "cov-increment"],
                "present-value": 22.0, "units": "percent",
                "resolution": 0.5, "cov-increment": 1.0,
            }.get(prop)

    rows = asyncio.run(Peer().read_properties(Device(1, "Fixture", ()), POINT))
    props = {row.identifier: row for row in rows}
    assert props["present-value"].value == 22.0
    assert props["present-value"].units == props["units"].value == "percent"
    assert props["present-value"].display_units == props["units"].display_value == "%"
    assert props["resolution"].value == 0.5
    assert props["cov-increment"].value == 1.0


def test_bacnet_real_displays_short_decimal_without_changing_the_value():
    from struct import pack, unpack

    from bacpypes3.primitivedata import Double, Real

    raw = unpack("!f", pack("!f", 0.3))[0]
    prop = ObjectReader.format_property("present-value", Real(raw))
    assert prop.value == raw
    assert prop.display_value == "0.3"
    assert pack("!f", float(prop.display_value)) == pack("!f", raw)
    double = ObjectReader.format_property("present-value", Double(raw))
    assert double.display_value == str(raw)


def test_parallel_reads_use_independent_links_and_keep_each_routed_trunk_serial():
    adapter = IPAdapter(IPConnection(IPv4Interface("192.0.2.1/24"), 47808))
    devices = tuple(Device(i, f"Fixture {i}", (), address) for i, address in enumerate((
        "20:21@192.0.2.2", "20:22@192.0.2.3", "30:21@192.0.2.2", "192.0.2.4", "192.0.2.5",
    )))
    assert [adapter.is_mstp(device) for device in devices] == [True, True, True, False, False]
    assert not adapter.is_mstp(Device(5, "Routed IP", (), "30:192.0.2.4@192.0.2.2"))
    active = set()
    peak = 0
    pairs = set()

    async def read(device):
        nonlocal peak
        link = adapter.request_link(device)
        assert link not in active
        active.add(link)
        peak = max(peak, len(active))
        if len(active) == 2:
            pairs.add(frozenset(active))
        await asyncio.sleep(0.01)
        active.remove(link)
        return device

    async def trial():
        assert await adapter.read_across_links(devices[:3], read) == devices[:3]
        assert await adapter.read_across_links(devices[3:], read) == devices[3:]

    asyncio.run(trial())
    assert peak == 2
    assert frozenset((("routed", 20), ("routed", 30))) in pairs
    assert frozenset((("ip", "192.0.2.4"), ("ip", "192.0.2.5"))) in pairs


def test_serial_binary_priority_array_reads_bulk_or_falls_back_to_indexed_values():
    import rusty_bacnet as native

    from bn_scout.bacnet.serial import SerialAdapter, SerialConnection

    point = Point(ObjectIdentifier("binary-output", 1), "Fan output", "")
    target = Target(Device(101, "Fixture", (), "21"), point, "present-value")
    adapter = SerialAdapter(SerialConnection("fixture", 19200, 20))
    slots = (None,) * 3 + (0,) + (None,) * 11 + (1,)

    class Client:
        def __init__(self, whole_array):
            self.whole_array = whole_array
            self.indexes = []

        async def read_property(self, _address, _object, _property, index):
            self.indexes.append(index)
            if index is None:
                if not self.whole_array:
                    return native.PropertyValue.list([native.PropertyValue.null()])
                return native.PropertyValue.list([native.PropertyValue.null() if value is None
                                                   else native.PropertyValue.enumerated(value) for value in slots])
            value = slots[index - 1]
            return native.PropertyValue.null() if value is None else native.PropertyValue.enumerated(value)

    async def trial():
        bulk = Client(True)
        assert await adapter.read_priority_array(bulk, target, "enumerated") == slots
        assert bulk.indexes == [None]

        fallback = Client(False)
        assert await adapter.read_priority_array(fallback, target, "enumerated") == slots
        assert fallback.indexes == [None, *range(1, 17)]

    asyncio.run(trial())


def test_serial_capture_batch_keeps_bacnet_wire_types():
    import rusty_bacnet as native
    from bacpypes3.primitivedata import PropertyIdentifier

    from bn_scout.bacnet.serial import SerialAdapter

    class Client:
        async def read_property_multiple(self, address, objects):
            assert address == "21"
            identifier, properties = objects[0]
            results = {
                "object-name": native.PropertyValue.character_string("Fixture value"),
                "present-value": native.PropertyValue.double(25.5),
                "relinquish-default": native.PropertyValue.double(20.5),
            }
            return [{"object_id": identifier, "results": [
                {"property_id": prop, "value": results.get(str(PropertyIdentifier(prop.to_raw())))}
                for prop, _ in properties
            ]}]

    target = Target(Device(1, "Fixture", (), "21"), POINT, "present-value")
    adapter = SerialAdapter(None)
    fields = asyncio.run(adapter.read_template_fields(Client(), target))
    assert fields["object-name"] == "Fixture value"
    assert fields["present-value"] == Setting(25.5, "double")
    assert fields["relinquish-default"] == Setting(20.5, "double")


@pytest.mark.parametrize("bulk_supported", [True, False])
def test_selected_template_points_capture_eligible_values_without_active_priorities(bulk_supported):
    from bn_scout.changes import MissingProperty

    setpoint = Point(ObjectIdentifier("analog-value", 1), "Setpoint", "")
    mode = Point(ObjectIdentifier("binary-value", 2), "Mode", "", commandable=True)
    blocked = Point(ObjectIdentifier("analog-value", 3), "Unknown priority mode", "")
    device = Device(1, "Fixture", ())
    scalar, bulk, progress = [], [], []
    profile = {"vendor-identifier": 1, "model-name": "Fixture", "firmware-revision": "1.0"}
    points = {
        str(setpoint.identifier): {"object-name": "Setpoint", "units": "degrees-celsius",
                                   "present-value": Setting(19.0, "real")},
        str(mode.identifier): {"object-name": "Mode", "relinquish-default": Setting(0, "enumerated"),
                               "inactive-text": "Off", "active-text": "On"},
        str(blocked.identifier): {"object-name": blocked.name, "present-value": Setting(22.0, "real")},
    }

    class Controller(ObjectReader):
        @asynccontextmanager
        async def client(self):
            yield self

        async def _multiple(self, _client, _device, identifier, props, *, typed=()):
            bulk.append((identifier, props))
            assert "description" not in props
            if not bulk_supported:
                return None
            fields = profile if identifier == "device,1" else points[identifier]
            return {prop: fields[prop] for prop in props if prop in fields}

        async def _read(self, _client, _device, identifier, prop):
            scalar.append((identifier, prop))
            assert prop != "description"
            fields = profile if identifier == "device,1" else points[identifier]
            return fields.get(prop)

        async def _setting_value(self, _client, _device, identifier, prop, index=None):
            scalar.append((identifier, prop))
            if prop == "priority-array":
                assert index == 0
                if identifier == str(blocked.identifier):
                    raise TimeoutError("No response")
                raise MissingProperty("Unknown property")
            return points[identifier][prop]

    controller = Controller()
    result, skipped = asyncio.run(make_template(controller, device, (setpoint, mode, blocked), "Fixture",
                                                 progress.append))
    assert progress == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert [(entry.identifier, entry.property_id, entry.setting.value) for entry in result.entries] == [
        (setpoint.identifier, "present-value", 19.0),
        (mode.identifier, "relinquish-default", 0),
    ]
    assert len(skipped) == 1 and blocked.name in skipped[0] and "No response" in skipped[0]
    if bulk_supported:
        assert len(bulk) == 4
        assert scalar == [(str(setpoint.identifier), "priority-array"), (str(blocked.identifier), "priority-array")]
    else:
        assert len(bulk) == 2
        assert (str(setpoint.identifier), "relinquish-default") not in scalar
        assert (str(mode.identifier), "present-value") not in scalar
