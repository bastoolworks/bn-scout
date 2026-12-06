import time
from dataclasses import replace
from types import SimpleNamespace

from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from bn_scout.bacnet.reader import DeviceProperties, PointScan
from bn_scout.explorer import Device, ObjectIdentifier, Point, Property
from bn_scout.project import Project, load_project, save_project
from bn_scout.ui.window import ExplorerWindow


def settle(window):
    deadline = time.monotonic() + 3
    while window.job is not None and time.monotonic() < deadline:
        QTest.qWait(5)
    assert window.job is None


def labels(window):
    return {window.details.item(row, 0).text(): window.details.item(row, 1).text()
            for row in range(window.details.rowCount())}


def test_discovery_populates_each_device_pane_without_expanding_or_scanning_points(tmp_path):
    devices = (
        Device(41, "Controller A", (), "192.0.2.2", point_count=197),
        Device(42, "Controller B", (), "192.0.2.3", point_count=1),
    )

    class Adapter:
        async def discover(self, publish, *, publish_properties):
            for device in devices:
                publish(device)
            for device in reversed(devices):
                model = Property("Model name", f"Model {device.instance}", identifier="model-name")
                publish_properties(DeviceProperties(device, (model,)))
            return devices

        async def read_properties(self, *_):
            raise AssertionError("Selecting a device with prefetched properties should not read again.")

        async def scan_points(self, *_args, **_kwargs):
            raise AssertionError("Discovery should not scan a device's points.")

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    try:
        window.live = Adapter()
        window.discover()
        settle(window)
        first, second = (window.devices[(device.instance, device.address)] for device in devices)
        assert window.tree.currentItem() is first
        assert labels(window)["Model name"] == "Model 41"
        assert not first.isExpanded() and not second.isExpanded()
        assert first.childCount() == second.childCount() == 0
        window.tree.setCurrentItem(second)
        assert labels(window)["Model name"] == "Model 42"
        assert window.job is None
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_refresh_and_selection_merge_only_the_own_device_object(tmp_path, monkeypatch):
    device = Device(410, "Fixture router", (), "192.0.2.9", point_count=0)
    own = Point(device.object_identifier, device.name, "")
    proxy = Point(ObjectIdentifier("device", 51), "Proxy", "")

    class Router:
        connection = SimpleNamespace(low=0, high=4194302)
        inventory = (own,)

        async def discover(self, publish, *, publish_properties=None):
            publish(device)
            return (device,)

        async def scan_device_inventories(self, devices, publish):
            key = device.instance, device.address
            for point in self.inventory:
                publish(("point", key, point))
            publish(("inventory", key, PointScan(self.inventory, len(self.inventory))))
            return True

        async def read_properties(self, controller, point):
            assert controller.instance == 410
            return (
                Property("Object name", point.name, identifier="object-name"),
                Property("Object identifier", str(point.identifier), identifier="object-identifier"),
                Property("Model name", f"Model {point.identifier.instance}", identifier="model-name"),
            )

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    try:
        router = Router()
        window.live = router
        root = window.add_device(device)
        root.setExpanded(True)
        window.tree.setCurrentItem(root)
        settle(window)
        assert labels(window)["Model name"] == "Model 410"
        for _ in range(2):
            window.refresh_tree()
            settle(window)
            assert root.childCount() == 0
            assert window.device_for(root).point_count == 0
            assert labels(window)["Model name"] == "Model 410"

        router.inventory = (own, proxy)
        window.refresh_tree()
        settle(window)
        assert root.childCount() == 1
        assert window.device_for(root).point_count == 1
        child = root.child(0)
        assert window.point_for(child).identifier == proxy.identifier
        window.tree.setCurrentItem(child)
        settle(window)
        assert labels(window)["Model name"] == "Model 51"
        window.tree.setCurrentItem(root)
        settle(window)
        assert labels(window)["Model name"] == "Model 410"
        assert proxy.label in labels(window)

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(tmp_path / "router"), ""))
        assert window.save_project()
        assert window.project_path == tmp_path / "router.bnscout"
        saved, = load_project(window.project_path).devices
        assert [point.identifier for point in saved.points] == [own.identifier, proxy.identifier]
        assert saved.points[0].properties[-1].value == "Model 410"
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_existing_project_shows_cached_own_properties_on_the_parent(tmp_path, monkeypatch):
    device = Device(410, "Fixture router", (), "192.0.2.9")
    own = Point(device.object_identifier, device.name, "", (
        Property("Vendor name", "Fixture vendor", identifier="vendor-name"),
    ))
    proxy = Point(ObjectIdentifier("device", 51), "Proxy", "")
    path = tmp_path / "legacy.bsscout"
    save_project(path, Project(None, (replace(device, points=(proxy, own)),)))
    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    try:
        window.open_project()
        root = window.tree.topLevelItem(0)
        window.tree.setCurrentItem(root)
        assert root.childCount() == 1
        assert window.point_for(root.child(0)) == proxy
        assert window.device_object(root) == own
        assert labels(window)["Vendor name"] == "Fixture vendor"
        assert labels(window)["Device instance"] == "410"
    finally:
        window.close()
        app.processEvents()


def test_verified_proxy_identity_changes_leave_the_owner_intact(tmp_path):
    from bn_scout.changes import Change, Outcome, Setting, Target

    device = Device(410, "Fixture router", (), "192.0.2.9")
    identifier = Property("Object identifier", "device,51", identifier="object-identifier")
    proxy = Point(ObjectIdentifier("device", 51), "Proxy", "", (identifier,))
    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    try:
        root = window.add_device(device)
        window.add_point(root, proxy)
        child = root.child(0)
        target = Target(device, proxy, identifier.identifier)
        assert not window.confirm_device_change(target, "410")
        assert "already in the discovered inventory" in window.status.text()
        change = Change(target, Setting(51, "device_instance"), Setting(52, "device_instance"))
        window.cache_write_outcome(Outcome(change, "Verified", change.new), identifier)
        assert window.devices == {(410, device.address): root}
        assert window.device_for(root) == device
        assert root.child(0) is child
        assert window.point_for(child).identifier == ObjectIdentifier("device", 52)
        assert window.point_for(child).properties[0].value == "device,52"
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_unknown_device_expands_before_slow_metadata_and_can_retry_partial_scan(tmp_path):
    import asyncio
    from threading import Event

    from PySide6.QtCore import Qt

    device = Device(99, "Unknown count", (), "192.0.2.5")
    point = Point(ObjectIdentifier("analog-input", 1), "Temperature", "")
    entered = Event()
    cancelled = Event()

    class Controller:
        reads = 0
        scans = 0

        async def discover(self, publish, *, publish_properties=None):
            publish(device)
            return (device,)

        async def read_properties(self, _device, _point):
            self.reads += 1
            if self.reads == 1:
                entered.set()
                try:
                    await asyncio.sleep(30)
                finally:
                    cancelled.set()
            return (Property("Model name", "Fixture", identifier="model-name"),)

        async def scan_points(self, _device, publish, *, report_progress=None):
            self.scans += 1
            publish(point)
            return PointScan((point,), 2 if self.scans == 1 else 1)

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    window.show()
    try:
        controller = Controller()
        window.live = controller
        window.discover()
        settle(window)
        root = window.tree.topLevelItem(0)
        assert root is window.tree.currentItem()
        assert controller.reads == 0
        assert window.tree.can_expand(window.tree.indexFromItem(root))
        pos = window.tree.visualItemRect(root).center()
        QTest.mouseClick(window.tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        deadline = time.monotonic() + 3
        while not entered.is_set() and time.monotonic() < deadline:
            QTest.qWait(5)
        assert entered.is_set()
        QTest.mouseDClick(window.tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        settle(window)
        assert cancelled.is_set()
        assert root.isExpanded() and window.point_for(root.child(0)) == point
        assert controller.scans == 1
        assert "Previous points retained" in window.scan_status.text()

        for _ in range(2):
            QTest.mouseDClick(window.tree.viewport(), Qt.MouseButton.LeftButton,
                              pos=window.tree.visualItemRect(root).center())
        settle(window)
        assert root.isExpanded()
        assert controller.scans == 2
        assert window.device_for(root).point_count == 1
        assert window.scan_status.text() == "1 of 1 objects read."
    finally:
        if window.job is not None:
            window.invalidate_read()
        window.dirty = False
        window.close()
        app.processEvents()


def test_scan_failure_replaces_an_earlier_device_read_error(tmp_path):
    device = Device(101, "Fixture gateway", (), "192.0.2.2", point_count=1)

    class Controller:
        async def read_properties(self, _device, _point):
            raise TimeoutError("The Device object did not respond.")

        async def scan_points(self, _device, publish, *, report_progress=None):
            raise TimeoutError("The device did not return its object list.")

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow(settings=QSettings(str(tmp_path / "prefs"), QSettings.Format.IniFormat))
    try:
        window.live = Controller()
        root = window.add_device(device)
        window.tree.setCurrentItem(root)
        settle(window)
        assert window.status.text() == "Could not read Device properties from Fixture gateway. The Device object did not respond."
        root.setExpanded(True)
        settle(window)
        assert window.status.text() == ""
        assert window.scan_status.text() == "Could not load points from Fixture gateway. The device did not return its object list."
    finally:
        window.dirty = False
        window.close()
        app.processEvents()
