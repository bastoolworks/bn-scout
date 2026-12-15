import asyncio
import time
from threading import Event

import pytest

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bn_scout.explorer import DemoAdapter, Property
from bn_scout.ui.window import ExplorerWindow


def test_errors_pane_rechecks_conflicts_and_only_reopens_for_new_errors():
    from PySide6.QtWidgets import QToolButton

    from bn_scout.explorer import Device

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    first = Device(10, "First", (), "32:7@192.0.2.1")
    alias = Device(10, "First", (), "32:0x07@192.0.2.2")
    mac_conflict = Device(20, "MAC conflict", (), "32:7@192.0.2.1")
    instance_conflict = Device(10, "Instance conflict", (), "33:7@192.0.2.1")

    class Adapter:
        async def discover(self, publish, *, publish_properties):
            publish(first)
            return (first,)

        async def check_reachability(self, devices):
            return tuple((device, device == alias) for device in devices)

    window.show()
    try:
        window.add_device(first)
        window.add_device(alias)
        app.processEvents()
        assert window.errors_pane.isHidden()
        window.add_device(mac_conflict)
        wait_for(lambda: window.errors_pane.isVisible())
        assert set(window.errors_pane.errors) == {("mac", "32", 7)}
        assert window.errors_pane.width() == window.explorer_splitter.widget(0).width()
        close = window.errors_pane.findChild(QToolButton)
        close.click()
        window.update_errors()
        assert not window.errors_action.isChecked()
        assert window.errors_pane.isHidden()

        window.add_device(instance_conflict)
        wait_for(lambda: window.errors_pane.isVisible())
        assert set(window.errors_pane.errors) == {("mac", "32", 7), ("instance", 10)}
        window.live = Adapter()
        window.errors_pane.refresh_button.click()
        wait_for(lambda: len(window.errors_pane.errors) == 2
                 and all(key[0] == "offline" for key in window.errors_pane.errors))
        window.remove_devices({(20, mac_conflict.address), (10, instance_conflict.address)})
        wait_for(lambda: not window.errors_pane.errors)
        assert window.errors_pane.empty.isVisible()
        window.errors_action.trigger()
        assert window.errors_pane.isHidden()
    finally:
        window.dirty = False
        window.close()


def test_offline_explorer_read_cancel_and_reopen():
    from PySide6.QtCore import Qt

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.show()
    try:
        assert window.tree.topLevelItemCount() == 0
        file_menu, view_menu, settings_menu = [action.menu() for action in window.menuBar().actions()]
        assert (file_menu.title(), view_menu.title(), settings_menu.title()) == ("File", "View", "Settings")
        assert [action.text() for action in file_menu.actions()] == [
            "New Project", "Open Project…", "Save Project", "Save As…",
        ]
        assert [action.text() for action in view_menu.actions()] == ["Monitoring", "Errors"]
        assert [action.text() for action in settings_menu.actions()] == [
            "Open Demo", "MS/TP status interval…", "Monitoring sample time…", "AI access",
            "Trust AI agents to apply changes",
        ]
        assert window.trust_agents.isEnabled() and not window.trust_agents.isChecked()
        toolbar = window.centralWidget().layout().itemAt(0).layout()
        assert toolbar.itemAt(0).widget() is window.connect_button
        assert toolbar.itemAt(1).widget() is window.ai_access_button
        assert window.connect_button.text() == "Connect"
        assert window.connect_button.menu().actions()[-1] is window.disconnect_action
        assert window.disconnect_action.text() == "Disconnect" and not window.disconnect_action.isEnabled()
        assert not window.ai_access_button.isEnabled()
        assert window.ai_access_button.height() == window.connect_button.height()
        assert window.details_header.indexOf(window.library_button) == window.details_header.indexOf(window.capture_button) + 1
        tree_layout = window.tree.parentWidget().layout()
        tree_actions = tree_layout.itemAt(tree_layout.indexOf(window.tree) + 1).layout()
        assert tree_actions.itemAt(0).widget() is window.clear_tree_button
        assert tree_actions.itemAt(1).widget() is window.refresh_button
        window.open_demo_action.trigger()
        root = window.tree.topLevelItem(0)
        assert root.childCount() == 2
        assert root.child(0).text(0) == "AI1 · Supply air temperature"
        window.tree.setCurrentItem(root.child(0))
        window.update_button.click()
        assert window.cancel_read_action.isEnabled()
        wait_for(lambda: window.job.isRunning())
        window.activateWindow()
        app.processEvents()
        QTest.keyClick(window, Qt.Key.Key_Escape)
        assert window.status.text() == "Read cancelled."
        wait_for(lambda: window.job is None)

        window.update_button.click()
        window.open_demo_action.trigger()
        wait_for(lambda: window.job is None)
        assert window.details_heading.text() == "Training AHU"
        assert window.details.rowCount() == 2

        window.tree.setCurrentItem(window.tree.topLevelItem(0).child(0))
        window.update_button.click()
        wait_for(lambda: window.job is None)
        assert window.details.item(2, 1).text() == "Analog input"
        assert window.details.item(3, 1).text() == "1"
        assert window.details.item(5, 1).text() == "18.5"
        assert window.details.item(5, 2).text() == "°C"

        window.update_button.click()
        window.close()
        app.processEvents()
        assert window.job is None
    finally:
        window.close()



def test_monitoring_add_sample_change_interval_remove_and_reopen(tmp_path, monkeypatch):
    from PySide6.QtCore import QPoint, QPointF, QSettings, Qt, QTimer
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox, QTabBar, QToolButton

    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.ui.monitoring import TrendSample
    from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE, value_action_rects

    finish_sample = Event()
    sampling = Event()
    present = Property("Present value", 22.5, "°C", "present-value")
    device = Device(21, "AHU", (), "192.0.2.4")
    first = Point(ObjectIdentifier("analog-input", 1), "Supply", "", present_value=present)
    second = Point(ObjectIdentifier("analog-input", 2), "Return", "", present_value=present)
    no_value = Point(ObjectIdentifier("schedule", 3), "Schedule", "")

    class Fixture:
        async def read_point_selection(self, _selection):
            return []

        async def read_present_values(self, selection, publish):
            sampling.set()
            while not finish_sample.is_set():
                await asyncio.sleep(0.01)
            for index, (_, _, prior) in enumerate(selection):
                publish((index, prior))

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "monitoring.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    window.live = Fixture()
    window.show()
    try:
        root = window.add_device(device)
        for point in (first, second, no_value):
            window.add_point(root, point)
        window.tree.setCurrentItem(root)
        app.processEvents()
        assert window.monitor_timer.interval() == 5000
        value = next(window.details.item(row, 1) for row in range(window.details.rowCount())
                     if window.details.item(row, 0).text() == first.label)
        actions = value.data(VALUE_ACTIONS_ROLE)
        assert [name for name, _ in actions] == ["monitor"]
        rect = value_action_rects(window.details.visualItemRect(value), actions)[0]
        QTest.mouseClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        wait_for(sampling.is_set)
        assert window.detail_pages.currentWidget() is window.monitoring
        assert window.detail_tabs.count() == 2
        assert window.detail_tabs.tabText(0) == device.name
        assert not window.details_heading.isVisible()
        assert not window.update_button.isVisible()
        window.detail_tabs.setCurrentIndex(0)
        assert window.update_button.isVisible()
        assert window.detail_tabs.tabButton(0, QTabBar.ButtonPosition.RightSide) is window.update_button
        window.detail_tabs.setCurrentIndex(1)

        monkeypatch.setattr(QInputDialog, "getInt", lambda *_args: (2, True))
        window.configure_monitor_interval()
        assert window.monitor_timer.interval() == 2000
        assert settings.value("monitoring/sample-seconds", type=int) == 2
        finish_sample.set()
        wait_for(lambda: window.status_job is None)
        entry = next(iter(window.monitoring.entries.values()))
        assert entry.value.text() == "22.5 °C" and len(entry.history) == 1
        assert entry.label.text().startswith("AHU (21) – ")

        offered = []

        def choose_monitor():
            menu = app.activePopupWidget()
            offered[:] = [action.text() for action in menu.actions()]
            for action in menu.actions():
                if action.text() == "Add to monitoring":
                    action.trigger()
            menu.close()

        root.setExpanded(True)
        QTimer.singleShot(0, choose_monitor)
        window.tree_context_menu(window.tree.visualItemRect(window.point_item(root, no_value.identifier)).center())
        assert "Add to monitoring" not in offered
        first_item = window.point_item(root, first.identifier)
        window.tree.clearSelection()
        first_item.setSelected(True)
        window.point_item(root, second.identifier).setSelected(True)
        window.point_item(root, no_value.identifier).setSelected(True)
        QTimer.singleShot(0, choose_monitor)
        window.tree_context_menu(window.tree.visualItemRect(first_item).center())
        assert {entry.point.identifier for entry in window.monitoring.entries.values()} == {
            first.identifier, second.identifier,
        }
        wait_for(lambda: window.job is None)
        window.sample_monitoring()
        wait_for(lambda: window.status_job is None)
        assert all(point.history for point in window.monitoring.entries.values())
        trend = window.monitoring.trend
        for monitored in window.monitoring.entries.values():
            monitored.history[:] = [TrendSample(1000, 10, "10 °C"), TrendSample(1600, 20, "20 °C")]
        assert trend.nearest_sample(entry.history, 1550).display == "20 °C"
        position = trend.plot_area().center().toPoint()
        QTest.mouseMove(trend, position)
        assert trend.hover_x is not None
        QTest.mousePress(trend, Qt.MouseButton.LeftButton, pos=position)
        shifted = position + QPoint(40, 0)
        QTest.mouseMove(trend, shifted)
        QTest.mouseRelease(trend, Qt.MouseButton.LeftButton, pos=shifted)
        assert trend.view_end is not None
        QTest.mouseDClick(trend, Qt.MouseButton.LeftButton, pos=position)
        assert trend.view_end is None
        buttons = {button.text(): button for button in window.monitoring.findChildren(QToolButton)}
        buttons["Fit timeline"].click()
        bounds = trend.data_bounds(trend.plotted_series())
        assert trend.time_range(bounds) == (1000, 1600)
        buttons["+"].click()
        assert trend.span == 480
        buttons["−"].click()
        assert trend.span == 600
        wheel = QWheelEvent(QPointF(position), QPointF(trend.mapToGlobal(position)), QPoint(), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(trend, wheel)
        assert trend.span == 480
        buttons["Select range"].click()
        QTest.mousePress(trend, Qt.MouseButton.LeftButton, pos=shifted)
        QTest.mouseMove(trend, position)
        QTest.mouseRelease(trend, Qt.MouseButton.LeftButton, pos=position)
        assert 1 <= trend.span < 480
        assert not buttons["Select range"].isChecked()
        buttons["Reset view"].click()
        assert trend.time_range(bounds) == (1300, 1600)
        entry.tick.setCheckState(Qt.CheckState.Unchecked)
        window.monitoring.table.selectRow(entry.label.row())
        window.monitoring.table.setFocus()
        QTest.keyClick(window.monitoring.table, Qt.Key.Key_Delete)
        assert window.monitoring.table.rowCount() == 1
        remaining = next(iter(window.monitoring.entries.values()))
        remaining.tick.setCheckState(Qt.CheckState.Unchecked)
        finish_sample.clear()
        sampling.clear()
        window.sample_monitoring()
        wait_for(sampling.is_set)
        window.disconnect_action.trigger()
        wait_for(lambda: window.status_job is None)
        assert window.live is None and not window.monitor_timer.isActive()
        assert window.scan_status.text() == "Disconnected."
        assert window.tree.currentItem() is root and root.text(1) == "Unknown"
        assert window.point_for(window.point_item(root, second.identifier)) == second
        assert window.monitoring.table.rowCount() == 1 and len(remaining.history) == 2
        assert remaining.value.text() == "20 °C (cached)"
        window.project_path = tmp_path / "watch-list.bnscout"
        assert window.save_project()
        saved_path = str(window.project_path)
        assert not window.dirty

        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Cancel)
        window.detail_tabs.tabCloseRequested.emit(1)
        assert window.monitoring.table.rowCount() == 1 and remaining.history
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        window.detail_tabs.tabCloseRequested.emit(1)
        assert window.detail_pages.currentWidget() is window.details
        assert window.update_button.isVisible()
        assert not window.monitoring.entries and not window.monitor_timer.isActive()
        assert window.dirty
        window.menuBar().actions()[1].menu().actions()[0].trigger()
        assert window.detail_pages.currentWidget() is window.monitoring
        assert window.monitoring.table.rowCount() == 0
        assert window.monitoring.point_pages.currentIndex() == 0

        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Discard)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (saved_path, ""))
        window.open_project()
        restored = next(iter(window.monitoring.entries.values()))
        assert restored.point.identifier == second.identifier
        assert restored.tick.checkState() == Qt.CheckState.Unchecked
        assert restored.value.text() == "22.5 °C (cached)" and not restored.history
        assert window.detail_pages.currentWidget() is window.monitoring and not window.dirty
    finally:
        finish_sample.set()
        window.dirty = False
        window.close()


class LateReplyAdapter(DemoAdapter):
    def __init__(self):
        self.started = Event()

    async def read_properties(self, device, point):
        self.started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            return (Property("Late result", 99),)


def test_late_reply_cannot_replace_reopened_project():
    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.adapter = LateReplyAdapter()
    try:
        window.open_demo()
        root = window.tree.topLevelItem(0)
        window.tree.setCurrentItem(root.child(0))
        window.start_read()
        wait_for(window.adapter.started.is_set)
        window.open_demo()
        wait_for(lambda: window.job is None)
        assert window.details_heading.text() == "Training AHU"
        assert window.details.item(0, 0).text() == "AI1 · Supply air temperature"
        assert window.details.item(0, 1).text() == ""
    finally:
        window.close()
        app.processEvents()


def wait_for(condition):
    deadline = time.monotonic() + 4
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert condition()


def test_router_branch_opens_and_downstream_device_expands_lazily():
    from PySide6.QtCore import QPoint, Qt

    from bn_scout.bacnet.reader import PointScan
    from bn_scout.explorer import Device
    from bn_scout.ui.device_tree import device_details

    class Fixture:
        label = "BACnet/IP"

        async def scan_points(self, device, publish, *, report_progress=None):
            assert device.instance == 42
            point = DemoAdapter.device.points[0]
            publish(point)
            return PointScan((point,), 1)

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.live = Fixture()
    window.show()
    try:
        station = window.add_device(Device(42, "Downstream AHU", (), "20:21@192.0.2.9", point_count=1))
        router = window.add_device(Device(112, "Router", (), "192.0.2.9", point_count=0))
        assert window.tree.topLevelItemCount() == 1
        assert station.parent() is router
        assert device_details(window.device_for(station)) == (
            "Instance 42", "Network 20", "MAC 21", "1 point · 0 devices",
        )
        assert window.device_for(station).instance == 42
        assert not router.isExpanded()
        assert router.toolTip(0).splitlines()[-1] == "0 points · 1 device"
        other = Device(43, "Second AHU", (), "20:22@192.0.2.9", point_count=0)
        window.add_device(other)
        assert router.data(0, Qt.ItemDataRole.AccessibleDescriptionRole).splitlines()[-1] == "0 points · 2 devices"
        window.remove_devices({(other.instance, other.address)})
        assert router.toolTip(0).splitlines()[-1] == "0 points · 1 device"
        rect = window.tree.visualItemRect(router)
        QTest.mouseClick(window.tree.viewport(), Qt.MouseButton.LeftButton,
                         pos=QPoint(rect.left() - window.tree.indentation() // 2, rect.center().y()))
        assert router.isExpanded()
        assert not station.isExpanded()
        rect = window.tree.visualItemRect(station)
        QTest.mouseDClick(window.tree.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        assert station.isExpanded()
        wait_for(lambda: window.job is None)
        assert len(window.points_for(station)) == 1
        assert not window.points_for(router)
        assert station.toolTip(0).splitlines()[-1] == "1 point · 0 devices"
        assert window.device_for(station.child(0)).instance == 42
        QTest.mouseDClick(window.tree.viewport(), Qt.MouseButton.LeftButton,
                          pos=window.tree.visualItemRect(station).center())
        assert not station.isExpanded()
        window.remove_devices({(42, "20:21@192.0.2.9")})
        assert router.toolTip(0).splitlines()[-1] == "0 points · 0 devices"
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_connection_defaults_survive_a_restart_per_transport(tmp_path, monkeypatch):
    from ipaddress import IPv4Address, IPv4Interface

    from PySide6.QtCore import QSettings, Qt
    from PySide6.QtWidgets import QDialogButtonBox

    from bn_scout.bacnet.ip import IPConnection
    from bn_scout.bacnet.serial import SerialConnection
    from bn_scout.ui import connection as connection_ui
    from bn_scout.ui.connection import IPDialog, SerialDialog

    monkeypatch.setattr(connection_ui, "serial_ports", lambda: ["COM6"])
    app = QApplication.instance() or QApplication([])
    filename = str(tmp_path / "bn-scout.ini")

    class AcceptedDialog:
        def __init__(self, _, saved):
            assert saved is None
            self.connection = connection

        def exec(self):
            return True

    discoveries = []

    class DiscoveryAdapter:
        label = "Fixture"

        def __init__(self, connection):
            self.connection = connection

        async def discover(self, _publish, *, publish_properties=None):
            discoveries.append(self.connection)
            return ()

    window = ExplorerWindow(settings=QSettings(filename, QSettings.Format.IniFormat))
    ip = IPConnection(IPv4Interface("192.0.2.2/24"), 47809, IPv4Address("192.0.2.1"), 30, 500)
    serial = SerialConnection("COM6", 19200, 20, 60, 500, 750, 10, 30)
    try:
        serial_dialog = SerialDialog(window)
        for dialog in (IPDialog(window), serial_dialog):
            assert dialog.windowFlags() & Qt.WindowType.WindowCloseButtonHint
            assert [button.text() for button in dialog.findChild(QDialogButtonBox).buttons()] == ["Connect"]
        serial_dialog.accept_connection()
        assert serial_dialog.connection.mac == 0
        connection = ip
        window.connect_live(AcceptedDialog, DiscoveryAdapter, "ip")
        wait_for(lambda: window.job is None)
        connection = serial
        window.connect_live(AcceptedDialog, DiscoveryAdapter, "serial")
        wait_for(lambda: window.job is None)
        assert discoveries == [ip, serial]
        window.dirty = False
    finally:
        window.close()

    reopened = ExplorerWindow(settings=QSettings(filename, QSettings.Format.IniFormat))
    try:
        assert reopened.live is None
        assert reopened.connection_defaults("ip") == ip
        assert reopened.connection_defaults("serial") == serial
        dialog = SerialDialog(reopened, reopened.connection_defaults("serial"))
        dialog.accept_connection()
        assert dialog.connection == serial
        reopened.saved_connection = IPConnection(IPv4Interface("198.51.100.2/24"), 47808)
        assert reopened.connection_defaults("ip") == reopened.saved_connection
        assert reopened.connection_defaults("serial") == serial
    finally:
        reopened.close()
        app.processEvents()


def test_explorer_columns_shrink_and_points_span_the_status_column():
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QSplitter

    app = QApplication.instance() or QApplication([])
    original_style = app.style().objectName()
    app.setStyle("Fusion")
    window = ExplorerWindow()
    window.show()
    try:
        window.open_demo()
        root = window.tree.topLevelItem(0)
        root.setExpanded(True)
        point = root.child(0)
        splitter = window.findChild(QSplitter)
        app.processEvents()
        assert window.tree.columnWidth(0) == 220
        assert window.details.columnWidth(0) == 400
        assert point.isFirstColumnSpanned()
        assert window.tree.visualItemRect(point).right() > window.tree.columnWidth(0)
        assert not root.isFirstColumnSpanned()

        splitter.setSizes([1, 900])
        app.processEvents()
        # Native font metrics and sibling controls can limit how far a pane shrinks.
        available = window.tree.viewport().width()
        status_minimum = window.tree.status_width_hint()
        assert window.tree.columnWidth(1) == max(status_minimum, available - 220)
        assert window.tree.columnWidth(0) >= 150
        assert window.tree.header().length() == available

        window.resize(720, 510)
        app.processEvents()
        assert 150 <= window.details.columnWidth(0) < 400
        assert window.details.horizontalHeader().length() == window.details.viewport().width()

        window.resize(1400, 610)
        splitter.setSizes([420, 840])
        app.processEvents()
        assert window.tree.columnWidth(0) == 220
        assert window.details.columnWidth(0) == 400

        def drag_divider(header, section, delta):
            x = header.sectionViewportPosition(section) + header.sectionSize(section) - 1
            start = QPoint(x, header.height() // 2)
            end = start + QPoint(delta, 0)
            QTest.mousePress(header.viewport(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(header.viewport(), end)
            QTest.mouseRelease(header.viewport(), Qt.MouseButton.LeftButton, pos=end)
            app.processEvents()

        drag_divider(window.tree.header(), 0, 16)
        assert window.tree.columnWidth(0) == 236
        assert window.tree.header().length() == window.tree.viewport().width()

        drag_divider(window.details.horizontalHeader(), 0, -35)
        assert window.details.columnWidth(0) == 365
        drag_divider(window.details.horizontalHeader(), 1, -25)
        assert window.details.columnWidth(2) == 125
        assert window.details.horizontalHeader().length() == window.details.viewport().width()

        window.resize(720, 510)
        app.processEvents()
        assert window.details.columnWidth(0) < 365
        window.resize(1400, 610)
        splitter.setSizes([420, 840])
        app.processEvents()
        assert window.tree.columnWidth(0) == 236
        assert window.details.columnWidth(0) == 365
        assert window.details.columnWidth(2) == 125
    finally:
        window.close()
        app.setStyle(original_style)
        app.processEvents()


def test_clear_tree_removes_discovery_before_reconnecting(tmp_path):
    from ipaddress import IPv4Interface

    from PySide6.QtCore import QSettings

    from bn_scout.bacnet.ip import IPConnection
    from bn_scout.explorer import Device

    connection = IPConnection(IPv4Interface("192.0.2.2/24"), 47808)
    fresh_device = Device(43, "Fresh controller", (), "192.0.2.6")

    class AcceptedDialog:
        def __init__(self, parent, saved):
            assert saved == connection
            self.connection = saved

        def exec(self):
            return True

    class DiscoveryAdapter:
        label = "BACnet/IP"

        def __init__(self, connection):
            self.connection = connection

        async def discover(self, publish, *, publish_properties=None):
            publish(fresh_device)
            return (fresh_device,)

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "bn-scout.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    window.show()
    try:
        connection_width = window.connect_button.width()
        old_device = DemoAdapter().device
        root = window.add_device(old_device)
        window.add_point(root, old_device.points[0])
        window.tree.setCurrentItem(root)
        window.tree_filter.setText("Training")
        window.saved_connection = connection
        window.live = DiscoveryAdapter(connection)
        window.loaded_devices.add((old_device.instance, old_device.address))
        window.scan_status.setText("Discovery complete.")

        window.clear_tree_button.click()
        assert window.tree.topLevelItemCount() == 0
        assert window.details.rowCount() == 0
        assert not window.devices and not window.loaded_devices
        assert not window.tree_filter.text() and not window.scan_status.text()
        assert window.live is None and window.dirty
        assert window.connect_button.isEnabled() and not window.clear_tree_button.isEnabled()
        assert window.connect_button.text() == "Connect" and window.connect_button.width() == connection_width
        assert not window.ai_access_button.isEnabled() and not window.ai_action.isEnabled()

        window.connect_live(AcceptedDialog, DiscoveryAdapter, "ip")
        wait_for(lambda: window.job is None)
        assert list(window.devices) == [(fresh_device.instance, fresh_device.address)]
        assert window.clear_tree_button.isEnabled()
        assert window.connect_button.text() == "Connected" and window.connect_button.width() == connection_width
        assert "#217249" in window.connect_button.styleSheet()
        assert window.ai_access_button.isEnabled() and window.ai_action.isEnabled()
        assert window.disconnect_action.isEnabled()
    finally:
        window.dirty = False
        window.close()


def test_discovery_progress_stays_under_toolbar_when_selection_changes():
    from bn_scout.explorer import Device

    finish = Event()

    class DiscoveryFixture:
        label = "BACnet/IP"

        async def discover(self, publish, *, publish_properties=None):
            device = Device(42, "Fixture controller", (), "192.0.2.5")
            publish(device)
            while not finish.is_set():
                await asyncio.sleep(0.01)
            return (device,)

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.live = DiscoveryFixture()
    window.show()
    try:
        app.processEvents()
        height = window.scan_panel.height()
        tree_top = window.tree.mapTo(window.centralWidget(), window.tree.rect().topLeft()).y()
        window.discover()
        wait_for(lambda: "1 found" in window.scan_status.text())
        assert window.scan_panel.isVisible()
        assert window.scan_progress.isVisible()
        assert window.scan_progress.maximum() == 0
        first_frame = window.scan_progress.grab().toImage()
        wait_for(lambda: window.scan_progress.grab().toImage() != first_frame)
        assert window.scan_cancel_button.isVisible()
        assert window.scan_panel.y() > window.connect_button.y()
        assert window.scan_progress.geometry() == window.scan_status.parentWidget().geometry()
        assert window.scan_panel.height() == height
        assert window.tree.mapTo(window.centralWidget(), window.tree.rect().topLeft()).y() == tree_top
        assert window.tree.currentItem().text(0) == "Fixture controller"
        finish.set()
        wait_for(lambda: window.job is None)
        assert not window.scan_progress.isVisible()
        assert not window.scan_cancel_button.isVisible()
        assert "Discovery complete" in window.scan_status.text()
        assert window.scan_panel.height() == height
        assert window.tree.mapTo(window.centralWidget(), window.tree.rect().topLeft()).y() == tree_top
        assert window.tree.topLevelItemCount() == 1
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_template_capture_shows_progress_and_can_cancel():
    from types import SimpleNamespace

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.show()
    finish = Event()
    outcomes = []

    async def capture(publish):
        publish((1, 3))
        while not finish.is_set():
            await asyncio.sleep(0.01)
        return SimpleNamespace(entries=(object(), object())), ("A point was skipped.",)

    try:
        app.processEvents()
        height = window.scan_panel.height()
        window.start_operation("template-capture", capture, "Capturing template…", timeout=5,
                               completed=outcomes.append)
        wait_for(lambda: window.scan_progress.maximum() == 3)
        assert window.scan_progress.isVisible() and window.scan_progress.value() == 1
        assert "1 of 3 points checked" in window.scan_status.text()
        assert window.scan_cancel_button.isVisible()
        assert window.scan_panel.height() == height
        window.scan_cancel_button.click()
        wait_for(lambda: window.job is None)
        assert outcomes == []
        assert not window.scan_progress.isVisible()

        window.start_operation("template-capture", capture, "Capturing template…", timeout=5,
                               completed=outcomes.append)
        finish.set()
        wait_for(lambda: bool(outcomes))
        assert window.scan_status.text() == "Read 2 of 3 point values."
        assert not window.scan_progress.isVisible()
        assert window.scan_panel.height() == height
    finally:
        window.close()
        app.processEvents()


def test_device_summary_separates_routed_and_direct_addresses():
    from bn_scout.explorer import Device

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    cases = [
        ("192.0.2.9:47809", {"Network": "0", "IP address": "192.0.2.9"}),
        ("20:21@192.0.2.9:47809", {"Network": "20", "MAC address": "21", "Router IP address": "192.0.2.9"}),
        ("21", {"Network": "0", "MAC address": "21"}),
        ("30:192.0.2.4@192.0.2.9", {"Network": "30", "IP address": "192.0.2.4", "Router IP address": "192.0.2.9"}),
        ("5", {"Network": "0", "MAC address": "5"}),
        ("222:0xc00002f1bac0@5", {"Network": "222", "IP address": "192.0.2.241", "Router MAC address": "5"}),
    ]
    try:
        for instance, (address, expected) in enumerate(cases, start=1):
            item = window.add_device(Device(instance, "Fixture", (), address))
            window.tree.setCurrentItem(item)
            rows = {
                window.details.item(row, 0).text(): window.details.item(row, 1).text()
                for row in range(window.details.rowCount())
            }
            assert rows == {"Device instance": str(instance), **expected}
        assert window.devices[(2, cases[1][0])].parent() is window.devices[(1, cases[0][0])]
        serial_router = window.devices[(5, "5")]
        assert window.devices[(6, cases[5][0])].parent() is serial_router
        assert serial_router.isExpanded()
    finally:
        window.close()
        app.processEvents()


def test_point_scan_displays_known_work_as_a_percentage():
    from bn_scout.explorer import Device

    inventory_done = Event()

    class PointFixture:
        label = "BACnet/IP"

        async def scan_points(self, device, publish, *, report_progress):
            report_progress("inventory", 0, 4)
            publish(DemoAdapter.device.points[0])
            report_progress("inventory", 2, 4)
            while not inventory_done.is_set():
                await asyncio.sleep(0.01)
            report_progress("details", 1, 4)
            await asyncio.sleep(30)

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.show()
    window.live = PointFixture()
    try:
        item = window.add_device(Device(42, "Fixture controller", (), "192.0.2.5"))
        window.tree.setCurrentItem(item)
        window.scan_points()
        wait_for(lambda: window.scan_progress.text() == "50%")
        assert window.scan_progress.maximum() == 4
        assert window.scan_progress.value() == 2
        assert "Reading object list" in window.scan_status.text()
        inventory_done.set()
        wait_for(lambda: window.scan_progress.text() == "25%")
        assert "Reading names and values" in window.scan_status.text()
        window.scan_cancel_button.click()
        wait_for(lambda: window.job is None)
        assert not window.scan_progress.isVisible()
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_live_selection_loads_properties_and_enter_writes_only_verified_values():
    from contextlib import asynccontextmanager

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLineEdit

    from bn_scout.changes import Rejected, Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point

    class Controller:
        label = "BACnet/IP"
        value = 22.0
        writes = []
        reads = []
        scans = []

        async def scan_points(self, device, publish, *, report_progress=None):
            from bn_scout.bacnet.reader import PointScan

            self.scans.append(device.instance)
            return PointScan((point,), 1)

        async def read_properties(self, device, point):
            self.reads.append((device.instance, point.identifier))
            if point.identifier.object_type == "device":
                return (Property("Object name", device.name, identifier="object-name"),)
            return (
                Property("Object name", "TempSetPoint", identifier="object-name"),
                Property("Object identifier", str(point.identifier), identifier="object-identifier"),
                Property("Present value", self.value, "°C", "present-value"),
                Property("Units", "degrees-celsius", identifier="units"),
            )

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_setting(self, client, target):
            return Setting(self.value, "real", "degrees-celsius")

        async def write_setting(self, client, target, setting):
            self.writes.append(setting.value)
            if setting.value > 23:
                raise Rejected("write-access-denied")
            self.value = setting.value

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    controller = Controller()
    window.live = controller
    window.show()
    try:
        root = window.add_device(Device(1, "Controller", (), "192.0.2.5"))
        point = Point(ObjectIdentifier("analog-value", 9), "TempSetPoint", "")
        window.add_point(root, point)
        root.setExpanded(True)
        window.tree.setCurrentItem(root)
        wait_for(lambda: window.job is None)
        device_identity = (1, ObjectIdentifier("device", 1))
        assert controller.reads == [device_identity]
        window.update_button.click()
        wait_for(lambda: window.job is None)
        assert controller.scans == [1]
        assert controller.reads[0] == device_identity
        tag = window.details.findItems("AV9 · TempSetPoint", Qt.MatchFlag.MatchExactly)[0]
        pos = window.details.visualItemRect(tag).center()
        reads_before_point = controller.reads.copy()
        QTest.mouseClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        assert window.selected_point() is None
        assert controller.reads == reads_before_point
        QTest.mouseDClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        wait_for(lambda: window.details.rowCount() == 6 and window.job is None)
        assert controller.reads == [*reads_before_point, (1, point.identifier)]
        assert window.selected_point().identifier == point.identifier
        window.update_button.click()
        wait_for(lambda: window.job is None)
        assert controller.reads == [*reads_before_point, (1, point.identifier), (1, point.identifier)]
        assert controller.scans == [1]
        value_row = 4
        assert window.details.item(value_row, 1).text() == "22.0"
        assert not window.details.item(2, 1).flags() & Qt.ItemFlag.ItemIsEditable
        assert not window.details.item(3, 1).flags() & Qt.ItemFlag.ItemIsEditable
        assert window.details.item(2, 1).foreground().color().lightness() < 128
        assert window.status.parentWidget() is window.scan_status.parentWidget()
        assert window.details.item(value_row, 1).flags() & Qt.ItemFlag.ItemIsEditable

        def edit_value(value, key=Qt.Key.Key_Return):
            cell = window.details.item(value_row, 1)
            window.details.editItem(cell)
            editors = [editor for editor in window.details.findChildren(QLineEdit) if editor.isVisible()]
            assert len(editors) == 1
            editor = editors[0]
            editor.setText(value)
            QTest.keyClick(editor, key)

        edit_value("23", Qt.Key.Key_Tab)
        app.processEvents()
        assert controller.writes == []
        assert window.details.item(value_row, 1).text() == "22.0"

        edit_value("22.5")
        wait_for(lambda: window.details.item(value_row, 1).text() == "22.5" and window.job is None)
        assert window.status.text() == ""
        assert controller.value == 22.5
        assert window.details.item(value_row, 1).text() == "22.5"

        edit_value("24")
        wait_for(lambda: "hasn’t been recorded" in window.status.text())
        assert controller.writes == [22.5, 24.0]
        assert window.details.item(value_row, 1).text() == "22.5"
        assert not window.details.item(value_row, 1).flags() & Qt.ItemFlag.ItemIsEditable

        window.tree.setCurrentItem(root)
        wait_for(lambda: window.job is None)
        tag_row = window.details.findItems("AV9 · TempSetPoint", Qt.MatchFlag.MatchExactly)[0].row()
        assert window.details.item(tag_row, 1).text() == "22.5"
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_device_identity_edit_rekeys_the_tree_and_long_values_wrap(monkeypatch):
    from contextlib import asynccontextmanager

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLineEdit, QMessageBox

    from bn_scout.changes import Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point

    class Controller:
        label = "BACnet/IP"
        instance = 101

        async def read_properties(self, _device, point):
            return point.properties

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_setting(self, _client, target):
            assert target.point.identifier.instance == self.instance
            return Setting(self.instance, "device_instance")

        async def write_setting(self, _client, target, setting):
            assert target.point.identifier.instance == 101
            self.instance = setting.value

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    window.show()
    controller = Controller()
    window.live = controller
    try:
        address = "192.0.2.2"
        root = window.add_device(Device(101, "Fixture", (), address))
        point = Point(ObjectIdentifier("device", 101), "Fixture", "", (
            Property("Object identifier", "device,101", identifier="object-identifier"),
            Property("Protocol services supported", "subscribe-cov; read-property; " * 30,
                     identifier="protocol-services-supported"),
        ))
        window.add_point(root, point)
        window.tree.setCurrentItem(root)
        wait_for(lambda: window.job is None)
        assert window.status.text() == ""
        assert not window.update_button.icon().isNull()
        assert root.childCount() == 0
        assert window.details.item(0, 0).text() == "Device instance"
        instance = window.details.item(0, 1)
        assert instance.text() == "101"
        assert instance.flags() & Qt.ItemFlag.ItemIsEditable
        window.details.editItem(instance)
        editor = window.details.findChild(QLineEdit)
        editor.setText("102")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        wait_for(lambda: (102, address) in window.devices and window.job is None)
        assert (101, address) not in window.devices
        assert window.details.item(0, 1).text() == "102"
        assert window.device_object(root).identifier.instance == 102
        assert window.device_object(root).properties[0].value == "device,102"
        protocol_row = window.details.findItems("Protocol services supported", Qt.MatchFlag.MatchExactly)[0].row()
        assert window.details.rowHeight(protocol_row) > window.details.rowHeight(0)
        assert window.details.rowHeight(0) >= window.details.fontMetrics().height() + 8
        assert window.tree.visualItemRect(root).height() >= window.tree.fontMetrics().height() + 8

        window.live = None
        window.selection_changed(root, None, auto_read=False)
        assert window.details.item(0, 1).text() == "102"
        assert not window.details.item(0, 1).flags() & Qt.ItemFlag.ItemIsEditable
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_binary_dropdown_writes_only_an_explicitly_confirmed_state():
    from contextlib import asynccontextmanager
    from dataclasses import replace

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QComboBox

    from bn_scout.changes import Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point

    class Controller:
        value = 0

        def __init__(self):
            self.writes = []

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_setting(self, _client, _target):
            return Setting(self.value, "enumerated", states=("Closed", "Open"))

        async def write_setting(self, _client, _target, setting):
            self.writes.append(setting.value)
            self.value = setting.value

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    window.show()
    controller = Controller()
    window.live = controller
    try:
        root = window.add_device(Device(101, "Fixture", (), "192.0.2.2"))
        value = Property("Present value", "inactive", identifier="present-value", states=("Closed", "Open"))
        damper = Point(ObjectIdentifier("binary-value", 1), "Damper command", "", present_value=value)
        feedback = replace(damper, identifier=ObjectIdentifier("binary-input", 1), name="Damper feedback")
        window.add_point(root, damper)
        window.add_point(root, feedback)
        window.tree.setCurrentItem(root)

        def editor():
            window.details.editItem(window.details.item(3, 1))
            return next(combo for combo in window.details.findChildren(QComboBox) if combo.isVisible())

        assert window.details.item(3, 1).text() == "Closed"
        assert window.details.item(4, 1).text() == "Closed"
        assert not window.details.item(4, 1).flags() & Qt.ItemFlag.ItemIsEditable

        combo = editor()
        assert [combo.itemText(i) for i in range(combo.count())] == ["Closed", "Open"]
        assert combo.currentIndex() == 0
        combo.setCurrentIndex(1)
        QTest.keyClick(combo, Qt.Key.Key_Escape)
        assert controller.writes == []
        assert window.details.item(3, 1).text() == "Closed"

        combo = editor()
        combo.showPopup()
        options = combo.view()
        option = options.model().index(1, 0)
        QTest.mouseClick(options.viewport(), Qt.MouseButton.LeftButton, pos=options.visualRect(option).center())
        assert combo.currentIndex() == 1
        assert controller.writes == []
        QTest.keyClick(combo, Qt.Key.Key_Return)
        wait_for(lambda: window.details.item(3, 1).text() == "Open" and window.job is None)
        assert controller.writes == [1]
        assert window.details.item(4, 1).text() == "Closed"
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_mstp_status_probe_yields_to_foreground_point_scan(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QInputDialog

    from bn_scout.bacnet.reader import PointScan
    from bn_scout.explorer import Device

    entered = Event()
    closing = Event()
    released = Event()
    foreground = Event()

    class Controller:
        label = "Fixture"

        @staticmethod
        def is_mstp(device):
            return device.address.isdecimal()

        async def check_reachability(self, devices, publish):
            assert [device.address for device in devices] == ["21"]
            entered.set()
            try:
                await asyncio.sleep(30)
            finally:
                closing.set()
                while not released.is_set():
                    await asyncio.sleep(0.005)
                publish((devices[0], False))

        async def scan_points(self, device, publish, **_options):
            foreground.set()
            assert released.is_set()
            return PointScan((), 0)

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    window.live = Controller()
    try:
        assert window.status_timer.interval() == 10_000
        root = window.add_device(Device(1, "Serial", (), "21"))
        window.add_device(Device(2, "IP only", (), "192.0.2.5"))
        window.tree.setCurrentItem(root)
        window.check_mstp_status()
        wait_for(entered.is_set)
        window.update_button.click()
        wait_for(closing.is_set)
        assert window.status_job is not None and window.job.kind == "points"
        assert not foreground.is_set()
        released.set()
        wait_for(lambda: window.job is None and window.status_job is None)
        assert foreground.is_set()
        assert root.text(1) == "Online"
        assert window.status_misses == {}

        monkeypatch.setattr(QInputDialog, "getInt", lambda *_args: (0, True))
        window.configure_status_interval()
        assert not window.status_timer.isActive()
        assert settings.value("mstp/status-interval", type=int) == 0
    finally:
        released.set()
        window.dirty = False
        window.close()
        app.processEvents()


def test_mstp_status_marks_two_misses_offline_and_recovers(tmp_path):
    from PySide6.QtCore import QSettings

    from bn_scout.explorer import Device

    class Controller:
        online = False

        @staticmethod
        def is_mstp(device):
            return device.address.isdecimal()

        async def check_reachability(self, devices, publish):
            for device in devices:
                publish((device, self.online))

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    window.live = Controller()
    try:
        root = window.add_device(Device(1, "Serial", (), "21", "2026-01-01T00:00:00+00:00"))
        ip = window.add_device(Device(2, "IP only", (), "192.0.2.5"))
        window.tree.setCurrentItem(root)
        for online, status in ((False, "Online"), (False, "Offline"), (None, "Unknown"), (True, "Online")):
            window.live.online = online
            window.check_mstp_status()
            wait_for(lambda: window.status_job is None)
            assert root.text(1) == status
            assert ip.text(1) == "Online"
        assert window.tree.topLevelItemCount() == 2
        assert "2026-01-01" not in root.toolTip(1)
    finally:
        window.close()
        app.processEvents()


def test_mstp_status_probes_the_shared_router_and_its_stations_independently(tmp_path):
    from ipaddress import IPv4Interface

    from PySide6.QtCore import QSettings

    from bn_scout.bacnet.ip import IPAdapter, IPConnection
    from bn_scout.explorer import Device

    class Controller(IPAdapter):
        unreachable = set()
        calls = []

        async def check_reachability(self, devices, publish):
            self.calls.append([device.instance for device in devices])
            for device in devices:
                publish((device, device.instance not in self.unreachable))

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    controller = Controller(IPConnection(IPv4Interface("192.0.2.1/24"), 47808))
    window.live = controller
    try:
        router = window.add_device(Device(1, "Router", (), "192.0.2.5"))
        station = window.add_device(Device(2, "Controller", (), "20:21@192.0.2.5"))
        sibling = window.add_device(Device(3, "Second controller", (), "20:22@192.0.2.5"))
        unrelated = window.add_device(Device(4, "IP only", (), "192.0.2.6"))

        def checks(unreachable, expected):
            controller.unreachable = unreachable
            for _ in range(2):
                window.check_mstp_status()
                wait_for(lambda: window.status_job is None)
            assert tuple(item.text(1) for item in (router, station, sibling, unrelated)) == expected

        checks({2}, ("Online", "Offline", "Online", "Online"))
        checks({1, 2, 3}, ("Offline", "Offline", "Offline", "Online"))
        checks(set(), ("Online", "Online", "Online", "Online"))
        assert all(sorted(call) == [1, 2, 3] for call in controller.calls)
    finally:
        window.close()
        app.processEvents()


def test_inline_multiwrite_shows_actual_values_and_lists_failed_targets(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from PySide6.QtCore import QSettings, Qt
    from PySide6.QtWidgets import QLineEdit

    from bn_scout.changes import Rejected, Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE, value_action_rects

    class Controller:
        values = {1: 20.0, 2: 25.0, 3: 30.0}
        units = {1: "percent", 2: "percent", 3: "degrees-celsius"}

        def __init__(self):
            self.writes = []
            self.check_second = Event()
            self.write_second = Event()

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_properties(self, device, point):
            number = point.identifier.instance
            common = (
                Property("Present value", self.values[number], self.units[number], "present-value", "real"),
                Property("Units", self.units[number], identifier="units"),
                Property("Description", point.name, identifier="description"),
            )
            return (*common, Property("Resolution", 0.5, identifier="resolution")) if number == 1 else common

        async def read_point_selection(self, selection):
            return [(device, point, await self.read_properties(device, point), "") for device, point in selection]

        async def read_setting(self, _client, target):
            number = target.point.identifier.instance
            if number == 2:
                while not self.check_second.is_set():
                    await asyncio.sleep(0.01)
            return Setting(self.values[number], "real", self.units[number])

        async def write_setting(self, _client, target, setting):
            number = target.point.identifier.instance
            self.writes.append((number, setting.value))
            if number == 2:
                while not self.write_second.is_set():
                    await asyncio.sleep(0.01)
                raise Rejected("write-access-denied")
            self.values[number] = setting.value

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    controller = Controller()
    window.live = controller
    dialogs = []
    monkeypatch.setattr(window.change_tools, "table", lambda *args: dialogs.append(args))
    window.show()
    try:
        root = window.add_device(Device(101, "Fixture", (), "192.0.2.2"))
        for number in (1, 2, 3):
            window.add_point(root, Point(ObjectIdentifier("analog-value", number), f"Point {number}", ""))
        root.setExpanded(True)
        window.tree.setCurrentItem(root.child(0))
        root.child(1).setSelected(True)
        wait_for(lambda: window.job is None and window.multi_ready)
        assert window.details_heading.text() == "2 items selected"
        assert [window.details.item(i, 0).text() for i in range(window.details.rowCount())] == [
            "Present value", "Units", "Description",
        ]
        cell = window.details.item(0, 1)
        assert cell.text() == "..."
        assert window.details.item(0, 2).text() == "%"
        actions = cell.data(VALUE_ACTIONS_ROLE)
        assert [name for name, _ in actions] == ["individual"]
        eye = value_action_rects(window.details.visualItemRect(cell), actions)[0]
        QTest.mouseClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=eye.center())
        assert dialogs[-1][2] == [("Fixture (101)", "AV1 · Point 1", "20.0", "%"),
                                   ("Fixture (101)", "AV2 · Point 2", "25.0", "%")]

        window.details.editItem(cell)
        editor = next(widget for widget in window.details.findChildren(QLineEdit) if widget.isVisible())
        editor.setText("30")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        wait_for(lambda: "1 of 2 checked" in window.scan_status.text())
        assert window.scan_progress.isVisible() and window.scan_progress.value() == 1
        assert window.scan_progress.maximum() == 4
        assert not window.scan_cancel_button.isVisible()
        controller.check_second.set()
        wait_for(lambda: "1 of 2 processed" in window.scan_status.text())
        assert window.scan_progress.value() == 3
        controller.write_second.set()
        wait_for(lambda: window.job is None and dialogs[-1][0] == "Writes not verified")
        assert not window.scan_progress.isVisible()
        assert not window.scan_status.text()
        assert controller.writes == [(1, 30.0), (2, 30.0)]
        assert dialogs[-1][2] == [("Fixture (101)", "AV2 · Point 2", "present-value", "write-access-denied")]
        assert controller.values[1] == 30.0 and controller.values[2] == 25.0
        assert not window.details.item(0, 1).flags() & Qt.ItemFlag.ItemIsEditable

        root.child(2).setSelected(True)
        wait_for(lambda: window.job is None and window.multi_ready)
        assert [window.details.item(i, 0).text() for i in range(window.details.rowCount())] == ["Description"]
    finally:
        controller.check_second.set()
        controller.write_second.set()
        window.dirty = False
        window.close()
        app.processEvents()


@pytest.mark.parametrize(
    "object_type, kind, labels, initial, selected, expected_label, expected_writes",
    [
        ("binary-value", "enumerated", ("Closed", "Open"), (0, 1), 1, "Open", [(1, 1)]),
        ("multi-state-value", "unsigned", ("2", "Manual", "Manual"), (1, 3), 2, "Manual", [(1, 2), (2, 2)]),
    ],
)
def test_two_devices_share_matching_points_and_can_multiwrite_states(
    tmp_path, object_type, kind, labels, initial, selected, expected_label, expected_writes
):
    from contextlib import asynccontextmanager

    from PySide6.QtCore import QSettings, Qt
    from PySide6.QtWidgets import QComboBox

    from bn_scout.changes import Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point

    class Controller:
        values = {1: initial[0], 2: initial[1]}
        writes = []

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_setting(self, _client, target):
            return Setting(self.values[target.device.instance], kind, states=labels)

        async def write_setting(self, _client, target, setting):
            self.writes.append((target.device.instance, setting.value))
            self.values[target.device.instance] = setting.value

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    controller = Controller()
    window.live = controller
    window.show()
    try:
        roots = []
        for device_id, state in controller.values.items():
            root = window.add_device(Device(device_id, f"Fixture {device_id}", (), f"192.0.2.{device_id}"))
            state_metadata = {"states": labels} if kind == "enumerated" else {"state_text": labels}
            value = Property("Present value", state, identifier="present-value", **state_metadata)
            window.add_point(root, Point(ObjectIdentifier(object_type, 1), "Damper", "", present_value=value))
            if kind == "unsigned":
                mismatched = Property("Present value", state, identifier="present-value",
                                      state_text=("Off", f"Controller {device_id}", "Auto"))
                window.add_point(root, Point(ObjectIdentifier(object_type, 2), "Unmatched state labels", "",
                                             present_value=mismatched))
            else:
                window.add_point(root, Point(ObjectIdentifier(object_type, 2), f"Different name {device_id}", "",
                                             present_value=value))
            roots.append(root)
        window.tree.setCurrentItem(roots[0])
        roots[1].setSelected(True)
        assert window.multi_ready and window.details.rowCount() == 1
        assert window.details.item(0, 0).text() == f"{ObjectIdentifier(object_type, 1).short} · Damper"
        assert window.details.item(0, 1).text() == "..."
        window.details.editItem(window.details.item(0, 1))
        combo = next(widget for widget in window.details.findChildren(QComboBox) if widget.isVisible())
        assert combo.currentIndex() == -1
        if kind == "unsigned":
            assert [combo.itemText(i) for i in range(combo.count())] == [
                "2 · State 1", "Manual · State 2", "Manual · State 3",
            ]
        combo.setCurrentIndex(combo.findData(selected))
        QTest.keyClick(combo, Qt.Key.Key_Return)
        wait_for(lambda: window.job is None and window.details.item(0, 1).text() == expected_label)
        assert controller.writes == expected_writes
        assert window.details.cellWidget(0, 2) is None
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_binary_output_priority_controls_keep_effective_state_and_clear_slot(tmp_path):
    from contextlib import asynccontextmanager

    from PySide6.QtCore import QSettings, QTimer, Qt
    from PySide6.QtWidgets import QDialogButtonBox

    from bn_scout.changes import Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.ui.priority_dialog import PriorityDialog
    from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE, VALUE_PRIORITY_ROLE, value_action_rects

    class Controller:
        def __init__(self):
            self.slots = {8: 1}
            self.writes = []

        @property
        def effective(self):
            return self.slots[min(self.slots)] if self.slots else 0

        @asynccontextmanager
        async def client(self):
            yield self

        async def read_properties(self, _device, _point):
            return (
                Property("Present value", self.effective, identifier="present-value", states=("Open", "Close")),
                Property("Priority array", str(self.slots), identifier="priority-array"),
            )

        async def read_output_priorities(self, targets):
            return [(target, await self.read_setting(None, target),
                     tuple(self.slots.get(priority) for priority in range(1, 17)), "") for target in targets]

        async def read_setting(self, _, target):
            value = self.effective if target.priority is None else self.slots.get(target.priority)
            return Setting(value, "enumerated", states=("Open", "Close"))

        async def write_setting(self, _, target, setting):
            self.writes.append((target.priority, setting.value))
            if setting.value is None:
                self.slots.pop(target.priority, None)
            else:
                self.slots[target.priority] = setting.value

    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "fixture.ini"), QSettings.Format.IniFormat)
    window = ExplorerWindow(settings=settings)
    controller = Controller()
    window.live = controller
    window.show()
    try:
        root = window.add_device(Device(101, "Fixture", (), "192.0.2.2"))
        window.add_point(root, Point(ObjectIdentifier("binary-output", 1), "Fan contact", ""))
        root.setExpanded(True)
        window.tree.setCurrentItem(root.child(0))
        wait_for(lambda: window.job is None and window.details.rowCount() == 2)

        def value():
            return window.details.item(0, 1)

        def choose(priority, button_text, state=None, *, double_click=False):
            observed = []
            completed = []
            table_checks = []

            def select():
                dialog = app.activeModalWidget()
                if not isinstance(dialog, PriorityDialog):
                    return
                if not dialog.loaded:
                    QTimer.singleShot(10, select)
                    return
                slot = dialog.slots.item(0, 0)
                QTest.mouseClick(dialog.slots.viewport(), Qt.MouseButton.LeftButton,
                                 pos=dialog.slots.visualItemRect(slot).center())
                table_checks.append((dialog.slots.hasFocus(), dialog.slots.selectedItems(), slot.flags()))
                observed.extend(dialog.priorities.itemText(i) for i in (0, 15))
                observed.append(dialog.control.text())
                observed.append(dialog.slots.item(7, 2).text())
                observed.append(dialog.slots.item(15, 2).text())
                buttons = dialog.findChild(QDialogButtonBox)
                observed.append({button.text() for button in buttons.buttons()})
                observed.append(dialog.priority)
                observed.append(dialog.states.currentText())
                dialog.priorities.setCurrentIndex(priority - 1)
                if state is not None:
                    dialog.states.setCurrentIndex(state)
                completed.append(True)
                if button_text:
                    next(button for button in buttons.buttons() if button.text() == button_text).click()
                else:
                    dialog.close()

            def close_if_stuck():
                dialog = app.activeModalWidget()
                if isinstance(dialog, PriorityDialog):
                    dialog.reject()

            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(close_if_stuck)
            timeout.start(1500)
            QTimer.singleShot(0, select)
            rect = window.details.visualItemRect(value())
            if double_click:
                QTest.mouseDClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
            else:
                options = value_action_rects(rect, value().data(VALUE_ACTIONS_ROLE))[0]
                QTest.mouseClick(window.details.viewport(), Qt.MouseButton.LeftButton, pos=options.center())
            timeout.stop()
            assert completed
            assert table_checks == [(False, [], Qt.ItemFlag.ItemIsEnabled)]
            assert observed[:2] == ["1 · Highest", "16 · Lowest"]
            assert observed[5] == {"Write", "Clear selected priority"}
            wait_for(lambda: window.job is None)
            return observed

        assert value().text() == "Close"
        assert not value().flags() & Qt.ItemFlag.ItemIsEditable
        assert value().flags() & Qt.ItemFlag.ItemIsSelectable
        assert value().data(VALUE_PRIORITY_ROLE) == 16
        assert [action for action, _ in value().data(VALUE_ACTIONS_ROLE)] == ["priority"]
        QTest.mouseClick(window.details.viewport(), Qt.MouseButton.LeftButton,
                         pos=window.details.visualItemRect(value()).center())
        assert value().isSelected()

        initial = choose(16, "Write", 1, double_click=True)
        assert initial[2:5] == ["Priority 8 controls the output.", "Controlling", "Empty"]
        assert initial[-2:] == [16, "Close"]
        assert controller.writes == [(16, 1)]
        occupied = choose(16, "Write", 0)
        assert occupied[2:5] == ["Priority 8 controls the output.", "Controlling", "Occupied"]
        assert controller.writes == [(16, 1), (16, 0)]
        assert value().text() == "Close"
        assert "effective value is still Close" in window.status.text()

        choose(8, "Clear selected priority")
        assert controller.writes == [(16, 1), (16, 0), (8, None)]
        assert value().text() == "Open"
        assert controller.slots == {16: 0}
        active = choose(16, None)
        assert active[2:5] == ["Priority 16 controls the output.", "Empty", "Controlling"]
        assert active[-1] == "Open"
        assert controller.writes == [(16, 1), (16, 0), (8, None)]
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_priority_popup_prefills_analog_value_and_validates_unnamed_multistate_values():
    from dataclasses import replace

    from bn_scout.changes import Setting, Target
    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.ui.priority_dialog import PriorityDialog
    from bn_scout.ui.property_editor import VALUE_PRIORITY_ROLE

    app = QApplication.instance() or QApplication([])
    device = Device(1, "Fixture controller", ())
    analog = Target(device, Point(ObjectIdentifier("analog-output", 1), "Valve", ""), "present-value")
    current = Setting(42.5, "real", "percent")
    window = ExplorerWindow()
    window.live = object()
    try:
        root = window.add_device(device)
        present = Property("Present value", 42.5, "percent", "present-value", "real")
        window.add_point(root, replace(analog.point, present_value=present))
        window.add_point(root, Point(ObjectIdentifier("analog-value", 1), "Commandable setpoint", "",
                                     present_value=present, commandable=True))
        window.tree.setCurrentItem(root)
        assert all(window.details.item(row, 1).data(VALUE_PRIORITY_ROLE) == 16 for row in (2, 3))
    finally:
        window.close()

    popup = PriorityDialog(None, 16, ((analog, Property("Present value", 42.5, "percent")),))
    try:
        slots = (None,) * 3 + (0.0,) + (None,) * 11 + (23.5,)
        popup.show_snapshots(((analog, current, slots, ""),))
        assert popup.text.text() == "42.5"
        assert popup.units.text() == "%"
        assert popup.control.text() == "Priority 4 controls the output."
        assert popup.slots.item(3, 1).text() == "0.0"
        assert popup.slots.item(3, 2).text() == "Controlling"
        assert "background-color: #f3f4f5" in popup.slots.styleSheet()
        popup.text.setText("invalid")
        assert not popup.write_button.isEnabled()
        popup.text.setText("23.5")
        assert popup.proposed_value() == replace(current, value=23.5)
    finally:
        popup.close()

    multi = replace(analog, point=Point(ObjectIdentifier("multi-state-output", 1), "Mode", ""))
    current = Setting(2, "unsigned", state_count=3)
    popup = PriorityDialog(None, 16, ((multi, Property("Present value", 2)),))
    try:
        popup.show_snapshots(((multi, current, (None,) * 16, ""),))
        assert popup.text.text() == "2"
        popup.text.setText("0")
        assert not popup.write_button.isEnabled()
        popup.text.setText("4")
        assert not popup.write_button.isEnabled()
        popup.text.setText("3")
        assert popup.proposed_value() == replace(current, value=3)
        labelled = Setting(2, "unsigned", states=("Cooling", "Fan", "Off"))
        slots = (None,) * 15 + (2,)
        popup.show_snapshots(((multi, labelled, slots, ""),))
        assert popup.states.currentText() == "Fan"
        assert popup.slots.item(15, 1).text() == "Fan"
        popup.states.setCurrentIndex(popup.states.findData(3))
        assert popup.proposed_value() == replace(labelled, value=3)
    finally:
        popup.close()
        app.processEvents()


def test_priority_popup_summarizes_selected_points_and_keeps_eye_after_priority():
    from PySide6.QtWidgets import QComboBox, QLabel

    from bn_scout.changes import Setting, Target
    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.ui.priority_dialog import PriorityDialog
    from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    device = Device(1, "Fixture", ())
    entries = tuple(
        (Target(device, Point(ObjectIdentifier("binary-output", number), f"Fan {number}", ""), "present-value"),
         Property("Present value", value, identifier="present-value", states=("Open", "Close")))
        for number, value in ((1, 0), (2, 1))
    )
    popup = PriorityDialog(window, 16, entries)
    try:
        window.live = object()
        window.multi_ready = True
        window.add_multi_row("Present value", entries, editable=True)
        actions = window.details.item(0, 1).data(VALUE_ACTIONS_ROLE)
        assert [name for name, _ in actions] == ["priority", "individual"]
        assert "2 items selected" in [label.text() for label in popup.findChildren(QLabel)]
        assert len(popup.findChildren(QComboBox)) == 2
        states = ("Open", "Close")
        popup.show_snapshots((
            (entries[0][0], Setting(0, "enumerated", states=states), (None,) * 3 + (0,) + (None,) * 12, ""),
            (entries[1][0], Setting(1, "enumerated", states=states), (None,) * 15 + (1,), ""),
        ))
        assert popup.control.text() == "Controlling priority varies across selected items."
        for index in (3, 15):
            assert popup.slots.item(index, 1).text() == "..."
            assert popup.slots.item(index, 2).text() == "Controls 1/2"
        assert popup.slots.item(0, 2).text() == "Empty"
        assert popup.proposed_value() is None
    finally:
        popup.close()
        window.close()
        app.processEvents()


def test_create_template_loads_missing_inventory_for_the_reference_device(monkeypatch):
    from bn_scout.bacnet.reader import PointScan
    from bn_scout.explorer import Device, ObjectIdentifier, Point

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    reference = Device(154007, "Fixture FCU", (), "7", point_count=1)
    point = Point(ObjectIdentifier("analog-value", 2), "Setpoint", "")
    captured = []

    class Adapter:
        async def scan_points(self, device, publish, *, report_progress):
            assert device == reference
            publish(point)
            return PointScan((point,), 1)

    try:
        root = window.add_device(reference)
        window.tree.setCurrentItem(root)
        window.live = Adapter()
        monkeypatch.setattr(window.change_tools, "capture_from", lambda root: captured.append(window.points_for(root)))
        window.change_tools.capture()
        wait_for(lambda: window.job is None)
        assert captured == [(point,)]
        assert (reference.instance, reference.address) in window.loaded_devices
    finally:
        window.dirty = False
        window.close()
        app.processEvents()


def test_template_picker_shows_source_and_live_capture_values():
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QAbstractItemView, QDialogButtonBox, QLabel, QPushButton, QTableWidget

    from bn_scout.changes import Setting
    from bn_scout.explorer import Device, ObjectIdentifier, Point
    from bn_scout.templates import Entry

    app = QApplication.instance() or QApplication([])
    window = ExplorerWindow()
    writable = Point(ObjectIdentifier("analog-value", 2), "Setpoint", "", present_value=
                     Property("Present value", 35.0, "°C", "present-value", "real"))
    binary = Point(ObjectIdentifier("binary-value", 3), "Heating enabled", "", present_value=
                   Property("Present value", 1, identifier="present-value", states=("Off", "On")))
    multi_state = Point(ObjectIdentifier("multi-state-value", 1), "Fan mode", "", present_value=
                        Property("Present value", 3, identifier="present-value", state_text=("Off", "", "Auto")))
    unlabelled = Point(ObjectIdentifier("multi-state-value", 2), "Occupancy", "", present_value=
                       Property("Present value", 2, identifier="present-value", state_text=("Occupied", "")))
    unavailable = Point(ObjectIdentifier("analog-value", 4), "Unavailable value", "")
    device = Device(154007, "Fixture FCU", ())
    points = (writable, binary, multi_state, unlabelled, unavailable)
    live_values = (Setting(21.0, "real", "degrees-celsius"), Setting(1, "enumerated", states=("Off", "On")),
                   Setting(3, "unsigned", states=("Off", "", "Auto")), Setting(2, "unsigned", states=("Occupied", "")))
    entries = tuple(Entry(point.identifier, point.name, "present-value", value) for point, value in zip(points, live_values))
    observed = {}

    def inspect_picker():
        dialog = app.activeModalWidget()
        observed["source"] = dialog.findChild(QLabel).text()
        table = dialog.findChild(QTableWidget)
        observed["rows"] = [[table.item(row, column).text() for column in (1, 2)]
                            for row in range(table.rowCount())]
        observed["editable"] = any(table.item(row, 1).flags() & Qt.ItemFlag.ItemIsEditable
                                   for row in range(table.rowCount()))
        observed["padded"] = table.rowHeight(0) >= table.fontMetrics().height() + 8
        observed["selection_mode"] = table.selectionMode()
        ticks = [table.item(row, 0) for row in range(table.rowCount())]
        observed["started_unchecked"] = all(tick.checkState() == Qt.CheckState.Unchecked for tick in ticks)
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        buttons["Select all"].click()
        observed["select_all"] = [tick.checkState() == Qt.CheckState.Checked for tick in ticks]
        observed["unavailable_disabled"] = not bool(ticks[-1].flags() & Qt.ItemFlag.ItemIsEnabled)
        buttons["Deselect all"].click()
        observed["deselect_all"] = all(tick.checkState() == Qt.CheckState.Unchecked for tick in ticks)
        table.setCurrentCell(1, 0)
        QTest.keyClick(table, Qt.Key.Key_Space)
        observed["highlighted"] = len(table.selectedItems())
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

    try:
        QTimer.singleShot(0, inspect_picker)
        selected = window.change_tools.choose_points(device, points, entries)
        assert selected == (entries[1],)
        assert observed == {
            "source": "Fixture FCU (154007)",
            "rows": [
                ["AV2 · Setpoint", "21.0 °C"], ["BV3 · Heating enabled", "On"],
                ["MSV1 · Fan mode", "Auto"], ["MSV2 · Occupancy", "2"], ["AV4 · Unavailable value", "Unavailable"],
            ],
            "editable": False, "padded": True, "selection_mode": QAbstractItemView.SelectionMode.NoSelection,
            "started_unchecked": True, "select_all": [True, True, True, True, False],
            "unavailable_disabled": True, "deselect_all": True, "highlighted": 0,
        }
    finally:
        window.close()
        app.processEvents()
