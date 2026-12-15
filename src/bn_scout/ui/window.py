"""The desktop explorer window."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QItemSelectionModel, QSettings, QSignalBlocker, Qt, QTimer, Slot
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPushButton,
    QSizePolicy, QSplitter, QStackedLayout, QStackedWidget, QStyle, QTabBar, QTableWidgetItem, QToolButton, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from bn_scout import APP_NAME, LEGACY_APP_NAME
from bn_scout.bacnet.ip import IPAdapter
from bn_scout.bacnet.reader import DeviceProperties
from bn_scout.bacnet.serial import SerialAdapter
from bn_scout.changes import Target, command_priority_values, parse_device_instance, write_selected, write_value
from bn_scout.codex_config import register_codex
from bn_scout.explorer import BINARY_OBJECT_TYPES, DemoAdapter, Device, Point, Property, binary_state_labels
from bn_scout.project import MonitoringSelection, Project, connection_data, connection_from_data, load_project, save_project
from bn_scout.ui.ai_access import AIAccess
from bn_scout.ui.change_tools import ChangeTools
from bn_scout.ui.connection import IPDialog, SerialDialog
from bn_scout.ui.details_table import DetailsTable
from bn_scout.ui.device_tree import (
    DOWNSTREAM_COUNT_ROLE, TREE_ITEM_PADDING, DeviceDelegate, DeviceTree, device_details, routing, station_details,
)
from bn_scout.ui.errors import ErrorsPane, inventory_errors
from bn_scout.ui.multi_selection import common_entries, selected_value
from bn_scout.ui.monitoring import MonitoringPane
from bn_scout.ui.operation import Operation
from bn_scout.ui.priority_dialog import PriorityDialog
from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE, VALUE_PRIORITY_ROLE, PropertyEditor
from bn_scout.ui.scan_progress import ScanProgress


DEVICE_OBJECT_ROLE = Qt.ItemDataRole.UserRole + 1
SCAN_OPERATIONS = {"discover", "refresh", "points"}
PROGRESS_OPERATIONS = SCAN_OPERATIONS | {"template-capture", "custom", "inline-write", "multi-write", "mcp-read"}
SELECTION_READS = {"read", "device-read", "multi-read"}
DIRECT_VALUE_TYPES = {
    "analog-value", "binary-value", "multi-state-value", "integer-value", "positive-integer-value",
}
COMMANDABLE_OUTPUT_TYPES = {"analog-output", "binary-output", "multi-state-output", "lighting-output", "binary-lighting-output"}
CONNECTED_BUTTON_STYLE = """
    QPushButton { background-color: #217249; color: white; }
    QPushButton:disabled { background-color: #547b66; color: white; }
"""
AI_ACCESS_BUTTON_STYLE = """
    QPushButton { background-color: transparent; border-color: #9faab6; color: #30363a; }
    QPushButton:checked { background-color: #e2efff; border-color: #87a9d2; color: #193e64; }
    QPushButton:disabled { background-color: #eceff2; border-color: #c9ced4; color: #666c71; }
"""


class ExplorerWindow(QMainWindow):
    def __init__(self, *, settings=None):
        super().__init__()
        self.settings = settings if settings is not None else QSettings(LEGACY_APP_NAME, LEGACY_APP_NAME)
        self.setWindowTitle(APP_NAME)
        self.resize(1120, 610)
        self.adapter = DemoAdapter()
        self.generation = 0
        self.job = None
        self.status_job = None
        self.status_misses = {}
        self.live = None
        self.devices = {}
        self.pending_expansion = {}
        self.loaded_devices = set()
        self.partial_inventories = set()
        self.read_only_properties = set()
        self.output_priorities = {}
        self.pending_property_read = False
        self.multi_items = ()
        self.multi_ready = False
        self.project_path = None
        self.saved_connection = None
        self.dirty = False
        self.demo = False
        self.project_templates = {}
        self.scan_error = ""
        self.error_timer = QTimer(self)
        self.error_timer.setSingleShot(True)
        self.error_timer.timeout.connect(self.update_errors)

        self.capture_button = QPushButton("Create template")
        self.library_button = QPushButton("Templates")
        self.selection_count = QLabel()
        self.connect_button = QPushButton("Connect")
        self.connect_button.setProperty("primary", True)
        self.ai_access_button = QPushButton("AI Access Off")
        self.ai_access_button.setCheckable(True)
        self.ai_access_button.setAccessibleName("AI Access")
        self.ai_access_button.setStyleSheet(AI_ACCESS_BUTTON_STYLE)
        self.refresh_button = QPushButton("Refresh whole tree")
        self.update_button = QToolButton()
        self.update_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload))
        self.update_button.setAccessibleName("Update selection")
        self.update_button.setToolTip("Update selection")
        self.update_button.setAutoRaise(True)
        self.status = QLabel()
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.tree = DeviceTree()
        self.tree.setStyleSheet(f"QTreeWidget::item {{ padding: {TREE_ITEM_PADDING}; }}")
        self.tree.setItemDelegate(DeviceDelegate(self.tree))
        self.tree.itemExpanded.connect(self.load_expanded_device)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setAccessibleName("Devices and points")
        self.details_heading = QLabel()
        self.details_heading.setObjectName("detailsHeading")
        self.details = DetailsTable()
        self.details.setStyleSheet("QTableWidget::item { padding: 4px 7px; }")
        self.details.setAccessibleName("Object details")
        self.details.setItemDelegateForColumn(1, PropertyEditor(self.details))
        self.details.itemChanged.connect(self.commit_value)
        self.details.cellDoubleClicked.connect(self.open_overview_point)
        self.details.value_action_requested.connect(self.open_value_action)
        self.details.setWordWrap(True)
        self.details.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.details.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.details.verticalHeader().hide()

        tree_pane = QWidget()
        tree_layout = QVBoxLayout(tree_pane)
        tree_layout.setContentsMargins(0, 0, 0, 0)
        self.tree_filter = QLineEdit()
        self.tree_filter.setPlaceholderText("Filter devices and points")
        self.tree_filter.textChanged.connect(self.filter_tree)
        tree_layout.addWidget(self.tree_filter)
        tree_layout.addWidget(self.tree)
        self.clear_tree_button = QPushButton("Clear tree")
        self.clear_tree_button.clicked.connect(self.clear_tree)
        tree_actions = QHBoxLayout()
        tree_actions.addWidget(self.clear_tree_button)
        tree_actions.addWidget(self.refresh_button)
        tree_layout.addLayout(tree_actions)
        tree_layout.addWidget(self.selection_count)
        detail_pane = QWidget()
        pane = QVBoxLayout(detail_pane)
        heading = self.details_header = QHBoxLayout()
        heading.addWidget(self.details_heading)
        self.detail_tabs = QTabBar()
        self.detail_tabs.setTabsClosable(True)
        self.detail_tabs.addTab("")
        for side in (QTabBar.ButtonPosition.LeftSide, QTabBar.ButtonPosition.RightSide):
            self.detail_tabs.setTabButton(0, side, None)
        self.detail_tabs.hide()
        heading.addWidget(self.detail_tabs)
        heading.addWidget(self.update_button)
        heading.addStretch()
        heading.addWidget(self.capture_button)
        heading.addWidget(self.library_button)
        pane.addLayout(heading)
        self.detail_pages = QStackedWidget()
        self.detail_pages.addWidget(self.details)
        self.monitoring = MonitoringPane()
        self.monitoring.selection_changed.connect(self.monitoring_changed)
        self.monitoring.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.detail_pages.addWidget(self.monitoring)
        self.detail_tabs.currentChanged.connect(self.set_detail_page)
        self.detail_tabs.tabCloseRequested.connect(self.close_monitoring)
        pane.addWidget(self.detail_pages, stretch=1)

        splitter = QSplitter()
        splitter.addWidget(tree_pane)
        splitter.addWidget(detail_pane)
        splitter.setSizes([290, 640])
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)

        toolbar = QHBoxLayout()
        toolbar.addWidget(self.connect_button)
        toolbar.addWidget(self.ai_access_button)
        toolbar.addStretch()
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addLayout(toolbar)
        self.scan_panel = QWidget()
        scan_layout = QHBoxLayout(self.scan_panel)
        scan_layout.setContentsMargins(0, 0, 0, 0)
        self.scan_progress = ScanProgress()
        self.scan_status = QLabel()
        scan_text = QWidget()
        scan_text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        text_layout = QHBoxLayout(scan_text)
        text_layout.setContentsMargins(8, 0, 48, 0)
        text_layout.setSpacing(14)
        text_layout.addWidget(self.scan_status)
        text_layout.addWidget(self.status, stretch=1)
        scan_meter = QWidget()
        meter_layout = QStackedLayout(scan_meter)
        meter_layout.setContentsMargins(0, 0, 0, 0)
        meter_layout.setStackingMode(QStackedLayout.StackingMode.StackAll)
        meter_layout.addWidget(self.scan_progress)
        meter_layout.addWidget(scan_text)
        meter_layout.setCurrentWidget(scan_text)
        self.scan_elapsed = QLabel()
        self.scan_cancel_button = QPushButton("Cancel scan")
        self.scan_cancel_button.clicked.connect(self.cancel_read)
        scan_layout.addWidget(scan_meter, stretch=1)
        scan_layout.addWidget(self.scan_elapsed)
        scan_layout.addWidget(self.scan_cancel_button)
        self.scan_panel.setFixedHeight(max(self.scan_cancel_button.sizeHint().height(),
                                           self.scan_status.fontMetrics().height() + 8))
        layout.addWidget(self.scan_panel)
        self.explorer_splitter = QSplitter(Qt.Orientation.Vertical)
        self.explorer_splitter.addWidget(splitter)
        self.errors_pane = ErrorsPane()
        self.explorer_splitter.addWidget(self.errors_pane)
        self.explorer_splitter.setChildrenCollapsible(False)
        self.explorer_splitter.setStretchFactor(0, 1)
        self.explorer_splitter.setStretchFactor(1, 0)
        self.errors_height = 145
        self.errors_pane.hide()
        self.errors_pane.close_requested.connect(lambda: self.show_errors(False))
        self.errors_pane.refresh_requested.connect(self.refresh_errors)
        layout.addWidget(self.explorer_splitter, stretch=1)
        self.setCentralWidget(central)

        file_menu = self.menuBar().addMenu("File")
        self.new_project_action = file_menu.addAction("New Project", self.new_project)
        self.new_project_action.setShortcuts(QKeySequence.StandardKey.New)
        self.open_project_action = file_menu.addAction("Open Project…", self.open_project)
        self.open_project_action.setShortcuts(QKeySequence.StandardKey.Open)
        save_action = file_menu.addAction("Save Project", self.save_project)
        save_action.setShortcuts(QKeySequence.StandardKey.Save)
        save_as_action = file_menu.addAction("Save As…", lambda: self.save_project(save_as=True))
        save_as_action.setShortcuts(QKeySequence.StandardKey.SaveAs)

        view_menu = self.menuBar().addMenu("View")
        view_menu.addAction("Monitoring", self.show_monitoring)
        self.errors_action = view_menu.addAction("Errors")
        self.errors_action.setCheckable(True)
        self.errors_action.toggled.connect(self.show_errors)
        settings_menu = self.menuBar().addMenu("Settings")
        self.open_demo_action = settings_menu.addAction("Open Demo", self.open_demo)
        settings_menu.addAction("MS/TP status interval…", self.configure_status_interval)
        settings_menu.addAction("Monitoring sample time…", self.configure_monitor_interval)
        self.ai_access = AIAccess(self)
        self.ai_action = settings_menu.addAction("AI access")
        self.trust_agents = settings_menu.addAction("Trust AI agents to apply changes")
        self.trust_agents.setCheckable(True)
        self.trust_agents.setChecked(self.settings.value("ai/trust-writes", False, type=bool))
        self.trust_agents.toggled.connect(self.configure_agent_trust)
        self.ai_action.setCheckable(True)
        self.ai_action.toggled.connect(self.set_ai_access)
        self.ai_access_button.toggled.connect(self.set_ai_access)
        self.monitor_timer = QTimer(self)
        interval = self.settings.value("monitoring/sample-seconds", 5, type=int)
        self.monitor_timer.setInterval(1000 * (interval if 1 <= interval <= 3600 else 5))
        self.monitor_timer.timeout.connect(self.sample_monitoring)
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.check_mstp_status)
        interval = self.settings.value("mstp/status-interval", 10, type=int)
        if 0 < interval <= 3600:
            self.status_timer.start(interval * 1000)

        connections = QMenu(self.connect_button)
        connections.addAction("BACnet/IP", lambda: self.connect_live(IPDialog, IPAdapter, "ip"))
        connections.addAction("Direct MS/TP", lambda: self.connect_live(SerialDialog, SerialAdapter, "serial"))
        connections.addSeparator()
        self.disconnect_action = connections.addAction("Disconnect", self.disconnect_live)
        self.connect_button.setMenu(connections)
        connect_size = self.connect_button.sizeHint()
        self.connect_button.setText("Connected")
        self.connect_button.setStyleSheet(CONNECTED_BUTTON_STYLE)
        self.connect_button.setFixedSize(connect_size.expandedTo(self.connect_button.sizeHint()))
        self.connect_button.setText("Connect")
        self.connect_button.setStyleSheet("")
        access_width = self.ai_access_button.sizeHint().width()
        self.ai_access_button.setText("AI Access On")
        self.ai_access_button.setFixedSize(max(access_width, self.ai_access_button.sizeHint().width()),
                                         self.connect_button.height())
        self.ai_access_button.setText("AI Access Off")
        self.refresh_button.clicked.connect(self.refresh_tree)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.update_elapsed)
        self.update_button.clicked.connect(self.update_selection)
        self.cancel_read_action = QAction("Cancel operation", self)
        self.cancel_read_action.setShortcut(Qt.Key.Key_Escape)
        self.cancel_read_action.triggered.connect(self.cancel_read)
        self.addAction(self.cancel_read_action)
        self.tree.currentItemChanged.connect(self.selection_changed)
        self.tree.itemSelectionChanged.connect(self.tree_selection_changed)
        self.tree.itemClicked.connect(self.inspect_current_device)
        self.change_tools = ChangeTools(self)
        self.edit_selection_action = QAction("Edit selection…", self.tree)
        self.edit_selection_action.triggered.connect(self.change_tools.edit)
        self.tree.addAction(self.edit_selection_action)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.tree_context_menu)
        self.capture_button.clicked.connect(self.change_tools.capture)
        self.library_button.clicked.connect(self.change_tools.show_library)
        self.new_project()

    def configure_agent_trust(self, enabled):
        if enabled and QMessageBox.question(
            self, "Trust AI agents to apply changes?",
            "Whenever AI Access is on, all local MCP clients can change controller settings "
            "without further approval in BN-Scout. This applies to all projects and future sessions. "
            "Uncheck this setting to restore manual review.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            with QSignalBlocker(self.trust_agents):
                self.trust_agents.setChecked(False)
            return
        self.settings.setValue("ai/trust-writes", enabled)
        self.settings.sync()

    def set_ai_access_checked(self, checked):
        for control in (self.ai_access_button, self.ai_action):
            with QSignalBlocker(control):
                control.setChecked(checked)
        self.ai_access_button.setText("AI Access On" if checked else "AI Access Off")

    def set_ai_access(self, enabled, *, restoring=False):
        if self.live is None:
            self.set_ai_access_checked(self.settings.value("ai/enabled", False, type=bool))
            return
        if enabled:
            try:
                self.ai_access.endpoint.start()
            except OSError as error:
                self.status.setText(f"Could not enable AI access. {error}")
                self.set_ai_access_checked(False)
                return
            try:
                added = register_codex()
            except (OSError, ValueError) as error:
                self.status.setText(f"AI access enabled. Codex setup could not finish. {error}")
            else:
                message = ("AI access is on. Restart Codex or your AI app to connect."
                           if added or not restoring else "AI access is on. BN-Scout is registered with Codex.")
                self.status.setText(message)
        else:
            self.ai_access.stop()
            self.status.setText("AI access disabled.")
        self.settings.setValue("ai/enabled", enabled)
        self.set_ai_access_checked(enabled)

    def invalidate_read(self):
        self.generation += 1
        self.pause_status_check()
        if self.job is not None:
            self.job.cancel()

    def show_errors(self, visible):
        if visible == self.errors_pane.isHidden():
            if visible:
                self.errors_pane.show()
                self.explorer_splitter.setSizes([self.explorer_splitter.height() - self.errors_height,
                                                 self.errors_height])
            else:
                self.errors_height = self.explorer_splitter.sizes()[1] or self.errors_height
                self.errors_pane.hide()
        with QSignalBlocker(self.errors_action):
            self.errors_action.setChecked(visible)

    def refresh_errors(self):
        if self.live is not None:
            self.discover()
        else:
            self.update_errors()

    def update_errors(self):
        # Wait for discovery to reconcile old sightings with the new scan.
        if self.job is not None and self.job.kind in {"discover", "refresh"}:
            return
        errors = inventory_errors((self.device_for(item), item.text(1)) for item in self.devices.values())
        if self.scan_error:
            errors["scan"] = self.scan_error
        if self.errors_pane.set_errors(errors):
            self.show_errors(True)

    def can_replace_project(self):
        if self.job is not None and self.job.writing:
            return False
        if not self.dirty:
            return True
        choice = QMessageBox.question(
            self, "Unsaved project", "Save your changes before leaving this project?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if choice == QMessageBox.StandardButton.Save:
            return self.save_project()
        return choice == QMessageBox.StandardButton.Discard

    def new_project(self):
        if self.can_replace_project():
            self.reset_project()

    def reset_project(self):
        self.project_path = None
        self.saved_connection = None
        self.dirty = False
        self.project_templates = {}
        self.reset_inventory()

    def clear_tree(self):
        if self.job is not None or not self.devices:
            return
        self.dirty = self.dirty or not self.demo
        self.reset_inventory()

    def reset_inventory(self):
        self.invalidate_read()
        self.ai_access.stop()
        self.reset_monitoring()
        self.demo = False
        self.setWindowTitle(APP_NAME)
        self.live = None
        self.devices.clear()
        self.scan_error = ""
        self.errors_pane.set_errors({})
        self.status_misses.clear()
        self.pending_expansion.clear()
        self.loaded_devices.clear()
        self.partial_inventories.clear()
        self.read_only_properties.clear()
        self.output_priorities.clear()
        self.pending_property_read = False
        self.multi_items = ()
        self.multi_ready = False
        with QSignalBlocker(self.tree):
            self.tree.clear()
        self.tree_filter.clear()
        self.scan_status.clear()
        self.scan_status.setProperty("failed", False)
        self.details.setRowCount(0)
        self.set_details_heading(self.project_path.stem if self.project_path else "Untitled project")
        self.status.clear()
        self.set_ai_access_checked(self.settings.value("ai/enabled", False, type=bool))
        self.update_actions()

    def open_demo(self):
        if not self.can_replace_project():
            return
        self.reset_project()
        self.demo = True
        self.setWindowTitle(f"{APP_NAME} · Offline demo")
        device = self.adapter.device
        root = self.add_device(device)
        for point in device.points:
            self.add_point(root, point)
        root.setExpanded(True)
        self.tree.setCurrentItem(root)

    def open_project(self):
        if not self.can_replace_project():
            return
        name, _ = QFileDialog.getOpenFileName(self, "Open project", "", f"{APP_NAME} project (*.bnscout *.bsscout)")
        if not name:
            return
        path = Path(name)
        try:
            project = load_project(path)
        except (OSError, ValueError, TypeError, KeyError) as error:
            QMessageBox.warning(self, "Could not open project", str(error))
            return
        self.reset_project()
        self.project_path = path
        self.saved_connection = project.connection
        self.project_templates = {item.name: item for item in project.templates}
        for device in project.devices:
            root = self.add_device(device, "Unknown")
            for point in device.points:
                self.add_point(root, point)
        self.set_details_heading(path.stem)
        self.restore_monitoring(project.monitoring)
        self.status.clear()
        self.update_actions()

    def save_project(self, _checked=False, *, save_as=False):
        path = None if save_as else self.project_path
        if path is None:
            name, _ = QFileDialog.getSaveFileName(self, "Save project", "", f"{APP_NAME} project (*.bnscout)")
            if not name:
                return False
            path = Path(name)
            if not path.suffix:
                path = path.with_suffix(".bnscout")
        devices = []
        for root in self.devices.values():
            device = root.data(0, Qt.ItemDataRole.UserRole)
            points = self.points_for(root)
            device_object = root.data(0, DEVICE_OBJECT_ROLE)
            if device_object is not None:
                points = (device_object, *points)
            devices.append(replace(device, points=points))
        monitoring = tuple(MonitoringSelection(
            entry.device.instance, entry.device.address, entry.point.identifier,
            entry.tick.checkState() == Qt.CheckState.Checked,
        ) for entry in self.monitoring.entries.values())
        try:
            save_project(path, Project(self.saved_connection, tuple(devices), tuple(self.project_templates.values()), monitoring))
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Could not save project", str(error))
            return False
        self.project_path = path
        self.dirty = False
        self.status.clear()
        return True

    def connection_defaults(self, kind):
        saved = connection_data(self.saved_connection)
        if saved is not None and saved["kind"] == kind:
            return self.saved_connection
        remembered = self.settings.value(f"connection/{kind}", "", type=str)
        if not remembered:
            return None
        try:
            data = json.loads(remembered)
            if isinstance(data, dict) and data.get("kind") == kind:
                return connection_from_data(data)
        except (KeyError, TypeError, ValueError):
            return None
        return None

    def connect_live(self, dialog_type, adapter_type, kind):
        if self.job is not None:
            return
        dialog = dialog_type(self, self.connection_defaults(kind))
        if dialog.exec():
            if self.demo or (self.saved_connection != dialog.connection and self.devices):
                if not self.can_replace_project():
                    return
                self.reset_project()
            self.ai_access.reset()
            self.live = adapter_type(dialog.connection)
            self.saved_connection = dialog.connection
            self.settings.setValue(f"connection/{kind}", json.dumps(connection_data(dialog.connection)))
            self.dirty = True
            self.set_details_heading(self.live.label)
            if (current := self.tree.currentItem()) is not None:
                self.selection_changed(current, current, auto_read=False)
            self.status.clear()
            self.discover()
            if self.settings.value("ai/enabled", False, type=bool):
                self.set_ai_access(True, restoring=True)
            if self.monitoring.entries and not self.monitor_timer.isActive():
                self.monitor_timer.start()

    def disconnect_live(self):
        if self.live is None or self.job is not None:
            return
        self.live = None
        self.pause_status_check()
        self.monitor_timer.stop()
        self.monitoring.pause()
        self.ai_access.stop()
        self.set_ai_access_checked(self.settings.value("ai/enabled", False, type=bool))
        self.pending_property_read = False
        self.scan_error = ""
        for root in self.devices.values():
            self.record_device_status(root, None)
        self.error_timer.start(0)
        current = self.tree.currentItem()
        if current is None:
            self.set_details_heading(self.project_path.stem if self.project_path else "Untitled project")
        self.selection_changed(current, current, auto_read=False)
        self.scan_status.setProperty("failed", False)
        self.scan_status.setText("Disconnected.")
        self.status.clear()

    def update_elapsed(self):
        job = self.job
        elapsed = f"{int(monotonic() - job.started_at)} s" if job else ""
        self.scan_elapsed.setText(elapsed if job is not None and job.generation == self.generation else "")

    def configure_monitor_interval(self):
        seconds, accepted = QInputDialog.getInt(
            self, "Monitoring sample time", "Seconds between samples", self.monitor_timer.interval() // 1000, 1, 3600
        )
        if accepted:
            self.settings.setValue("monitoring/sample-seconds", seconds)
            self.monitor_timer.setInterval(seconds * 1000)

    def set_details_heading(self, text):
        self.details_heading.setText(text)
        self.detail_tabs.setTabText(0, text)

    def set_detail_page(self, index):
        policy = QSizePolicy.Policy.Expanding if index == 1 else QSizePolicy.Policy.Ignored
        self.monitoring.setSizePolicy(policy, policy)
        self.detail_pages.setCurrentIndex(index)
        self.update_button.setVisible(index == 0)

    def show_monitoring(self):
        if self.detail_tabs.count() == 1:
            self.detail_tabs.addTab("Monitoring")
            self.detail_tabs.setTabButton(0, QTabBar.ButtonPosition.RightSide, self.update_button)
            self.details_heading.hide()
            self.detail_tabs.show()
        self.detail_tabs.setCurrentIndex(1)

    def close_monitoring(self, index=1):
        if index != 1:
            return
        if self.monitoring.entries:
            answer = QMessageBox.question(
                self, "Close Monitoring", "Closing Monitoring will clear all monitored points and trend history. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.monitoring_changed()
        self.reset_monitoring()

    def reset_monitoring(self):
        self.monitor_timer.stop()
        if self.status_job is not None and getattr(self.status_job, "monitoring", False):
            self.pause_status_check()
        self.monitoring.clear()
        self.detail_tabs.setCurrentIndex(0)
        if self.detail_tabs.count() > 1:
            self.detail_tabs.setTabButton(0, QTabBar.ButtonPosition.RightSide, None)
            self.details_header.insertWidget(2, self.update_button)
            self.detail_tabs.removeTab(1)
        self.detail_tabs.hide()
        self.update_button.show()
        self.details_heading.show()

    def monitoring_changed(self):
        self.dirty = True

    @staticmethod
    def monitored_present_value(point):
        present = next((prop for prop in point.properties if prop.identifier == "present-value"), point.present_value)
        return present if present is not None and present.identifier == "present-value" else None

    def restore_monitoring(self, selections):
        with QSignalBlocker(self.monitoring):
            for selection in selections:
                root = self.devices.get((selection.device_instance, selection.device_address))
                if root is None:
                    continue
                point = self.point_for(self.point_item(root, selection.point))
                if point is not None:
                    present = self.monitored_present_value(point) or Property("Present value", "", identifier="present-value")
                    self.monitoring.add(self.device_for(root), point, present, trend=selection.trend, cached=True)
        if self.monitoring.entries:
            self.show_monitoring()

    def monitoring_adapter(self):
        adapter = self.adapter if self.demo else self.live
        return adapter if callable(getattr(adapter, "read_present_values", None)) else None

    def tree_context_menu(self, position):
        menu = QMenu(self.tree)
        menu.addAction(self.edit_selection_action)
        item = self.tree.itemAt(position)
        if item is not None and self.monitoring_adapter() is not None:
            selection = self.tree.selectedItems() if item.isSelected() else (item,)
            entries = tuple(
                (Target(self.device_for(row), point, "present-value"), present)
                for row in selection
                if (point := self.point_for(row)) is not None
                and (present := self.monitored_present_value(point)) is not None
            )
            if entries:
                menu.addAction("Add to monitoring", lambda: self.add_monitored_points(entries))
        menu.exec(self.tree.viewport().mapToGlobal(position))

    def add_monitored_points(self, entries):
        if self.monitoring_adapter() is None:
            return
        for target, present in entries:
            if target.property_id == present.identifier == "present-value":
                self.monitoring.add(target.device, target.point, present)
        if self.monitoring.entries:
            self.show_monitoring()
            if not self.monitor_timer.isActive():
                self.monitor_timer.start()
                self.sample_monitoring()

    def sample_monitoring(self):
        adapter = self.monitoring_adapter()
        if (adapter is None or not self.monitoring.entries or self.job is not None or self.status_job is not None
                or QApplication.activeModalWidget() is not None):
            return
        entries = tuple(self.monitoring.entries.values())
        selection = tuple((entry.device, entry.point, entry.present) for entry in entries)
        job = Operation(lambda publish: adapter.read_present_values(selection, publish), self,
                        timeout=max(10, 3 * len(entries)))
        job.discard_status = False
        job.monitoring = True
        job.monitor_entries = entries
        job.monitor_pending = set(range(len(entries)))
        job.progress.connect(self.monitor_sample_received)
        job.failed.connect(self.monitor_sample_failed)
        job.finished.connect(self.status_check_finished)
        self.status_job = job
        job.start()

    @Slot(object)
    def monitor_sample_received(self, result):
        job = self.sender()
        if job is self.status_job and not job.discard_status:
            index, reading = result
            job.monitor_pending.discard(index)
            self.monitoring.record(job.monitor_entries[index], reading)

    @Slot(str)
    def monitor_sample_failed(self, _message):
        job = self.sender()
        if job is self.status_job and not job.discard_status:
            for index in job.monitor_pending:
                self.monitoring.record(job.monitor_entries[index], None)

    def configure_status_interval(self):
        current = self.status_timer.interval() // 1000 if self.status_timer.isActive() else 0
        seconds, accepted = QInputDialog.getInt(
            self, "MS/TP status checks", "Seconds between checks (0 disables)", current, 0, 3600
        )
        if accepted:
            self.pause_status_check()
            self.settings.setValue("mstp/status-interval", seconds)
            if seconds:
                self.status_timer.start(seconds * 1000)
            else:
                self.status_timer.stop()

    def check_mstp_status(self):
        adapter = self.live
        if (self.job is not None or self.status_job is not None or not hasattr(adapter, "is_mstp")
                or QApplication.activeModalWidget() is not None):
            return
        targets = {}
        for key, item in self.devices.items():
            device = self.device_for(item)
            if not adapter.is_mstp(device):
                continue
            targets[key] = device
            if (router := self.device_for(item.parent())) is not None:
                targets[(router.instance, router.address)] = router
        if not targets:
            return
        devices = tuple(targets.values())
        job = Operation(lambda publish: adapter.check_reachability(devices, publish), self, timeout=None)
        job.discard_status = False
        job.status_pending = targets
        job.progress.connect(self.apply_status_check)
        job.failed.connect(self.status_check_failed)
        job.finished.connect(self.status_check_finished)
        self.status_job = job
        job.start()

    def pause_status_check(self):
        if self.status_job is not None and not self.status_job.discard_status:
            self.status_job.discard_status = True
            self.status_job.cancel()

    @Slot(object)
    def apply_status_check(self, result):
        job = self.sender()
        if job is self.status_job and not job.discard_status:
            device, online = result
            job.status_pending.pop((device.instance, device.address), None)
            self.apply_status_result(device, online)

    @Slot(str)
    def status_check_failed(self, _message):
        job = self.sender()
        if job is self.status_job and not job.discard_status:
            for device in job.status_pending.values():
                self.apply_status_result(device, None)

    def apply_status_result(self, device, online):
        root = self.devices.get((device.instance, device.address))
        if root is not None:
            self.record_device_status(root, online)

    def record_device_status(self, root, online):
        self.error_timer.start(0)
        device = self.device_for(root)
        key = (device.instance, device.address)
        if online is None:
            self.status_misses.pop(key, None)
            root.setText(1, "Unknown")
            return
        if not online:
            misses = self.status_misses[key] = min(self.status_misses.get(key, 0) + 1, 2)
            if misses == 2:
                root.setText(1, "Offline")
            return
        self.status_misses.pop(key, None)
        seen = datetime.now(UTC).isoformat(timespec="seconds")
        root.setData(0, Qt.ItemDataRole.UserRole, replace(device, last_seen=seen))
        root.setText(1, "Online")
        root.setToolTip(1, f"Last seen {seen}")
        if self.tree.currentItem() is root:
            for row in range(self.details.rowCount()):
                if self.details.item(row, 0).text() == "Last seen":
                    self.details.item(row, 1).setText(seen)
                    break

    @Slot()
    def status_check_finished(self):
        job = self.sender()
        job.deleteLater()
        if self.status_job is job:
            self.status_job = None
            if self.job is not None:
                self.job.start()

    def set_operation_status(self, kind, message):
        if kind in PROGRESS_OPERATIONS:
            self.scan_status.setText(message)
            self.scan_status.setProperty("failed", False)
            if message:
                self.status.clear()
        else:
            self.status.setText(message)

    def refresh_tree(self):
        if self.live is None or self.job is not None:
            return
        confirm = QMessageBox.question(
            self, "Refresh whole tree",
            "Rescan this connection. A complete, unfiltered scan removes missing devices.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        adapter = self.live

        async def refresh(publish):
            devices = await adapter.discover(lambda device: publish(("device", device)), publish_properties=publish)
            publish(("scanning",))
            complete = await adapter.scan_device_inventories(devices, publish)
            return devices, complete

        timeout = 300
        if isinstance(adapter, SerialAdapter):
            # The scans share one trunk. Allow each known device time to finish its inventory.
            point_count = sum(self.device_for(root).point_count or 0 for root in self.devices.values())
            timeout += 2 * point_count
        self.start_operation("refresh", refresh, "Refreshing the tree…", timeout=timeout)

    def reconcile_points(self, root, scan):
        self.record_mstp_response(root)
        device = self.device_for(root)
        key = (device.instance, device.address)
        if not scan.complete:
            self.partial_inventories.add(key)
            self.loaded_devices.discard(key)
            return
        keys = {point.identifier for point in scan.points}
        for i in reversed(range(root.childCount())):
            point = self.point_for(root.child(i))
            if point is not None and point.identifier not in keys:
                root.point_items.pop(point.identifier, None)
                root.takeChild(i)
        self.loaded_devices.add(key)
        self.partial_inventories.discard(key)
        count = sum(point.identifier != device.object_identifier for point in scan.points)
        self.set_device_metadata(root, replace(device, point_count=count))

    def record_mstp_response(self, root):
        if hasattr(self.live, "is_mstp") and self.live.is_mstp(self.device_for(root)):
            self.record_device_status(root, True)

    @staticmethod
    def set_device_metadata(item, device):
        item.setData(0, Qt.ItemDataRole.UserRole, device)
        item.setText(0, device.name)
        ExplorerWindow.update_device_description(item)
        item.setChildIndicatorPolicy(
            QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator if device.point_count != 0
            else QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicatorWhenChildless
        )

    @staticmethod
    def update_device_description(item):
        device = ExplorerWindow.device_for(item)
        details = "\n".join(device_details(device, item.data(0, DOWNSTREAM_COUNT_ROLE) or 0))
        item.setToolTip(0, details)
        item.setData(0, Qt.ItemDataRole.AccessibleDescriptionRole, details)

    def add_device(self, device, status="Online"):
        key = (device.instance, device.address)
        item = self.devices.get(key)
        if item is None:
            item = QTreeWidgetItem(self.tree)
            item.point_items = {}
            self.devices[key] = item
        else:
            previous = self.device_for(item)
            if device.point_count is None:
                device = replace(device, point_count=previous.point_count)
        self.set_device_metadata(item, device)
        if status == "Online":
            self.status_misses.pop(key, None)
        item.setText(1, "" if self.demo else status)
        item.setToolTip(1, f"Last seen {device.last_seen}" if device.last_seen else "No live sighting")
        self.arrange_devices()
        self.error_timer.start(0)
        if self.tree.currentItem() is item:
            self.selection_changed(item, None, auto_read=False)
        return item

    def arrange_devices(self):
        local = {}
        downstream_counts = dict.fromkeys(self.devices.values(), 0)
        for item in self.devices.values():
            _, address, router = routing(self.device_for(item))
            if address and not router:
                local[address] = item
        for item in self.devices.values():
            _, _, router = routing(self.device_for(item))
            parent = local.get(router)
            if parent is not None:
                downstream_counts[parent] += 1
            if item.parent() is parent:
                continue
            expanded = item.isExpanded()
            current = self.tree.currentItem()
            selected = self.tree.selectedItems()
            self.detach_device(item)
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
                if router.isdecimal():
                    with QSignalBlocker(self.tree):
                        parent.setExpanded(True)
            item.setExpanded(expanded)
            if current is not None:
                self.tree.setCurrentItem(current, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            for entry in selected:
                entry.setSelected(True)
        for item, count in downstream_counts.items():
            if count != (item.data(0, DOWNSTREAM_COUNT_ROLE) or 0):
                item.setData(0, DOWNSTREAM_COUNT_ROLE, count)
                self.update_device_description(item)

    def detach_device(self, item):
        parent = item.parent()
        if parent is None:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
        else:
            parent.removeChild(item)

    def remove_devices(self, keys):
        removed = [self.devices.pop(key) for key in keys]
        for key in keys:
            self.loaded_devices.discard(key)
            self.partial_inventories.discard(key)
            self.status_misses.pop(key, None)
            self.pending_expansion.pop(key, None)
        # Move surviving downstream stations out from under routers being removed.
        self.arrange_devices()
        for item in removed:
            self.detach_device(item)
        self.error_timer.start(0)

    @staticmethod
    def device_object(root):
        device = ExplorerWindow.device_for(root)
        return root.data(0, DEVICE_OBJECT_ROLE) or Point(device.object_identifier, device.name, "")

    @staticmethod
    def point_item(root, identifier):
        return root.point_items.get(identifier)

    @staticmethod
    def add_point(root, point, *, previous_identifier=None):
        device = ExplorerWindow.device_for(root)
        is_self = point.identifier == device.object_identifier
        if is_self:
            previous = root.data(0, DEVICE_OBJECT_ROLE)
        else:
            row = ExplorerWindow.point_item(root, previous_identifier or point.identifier)
            previous = ExplorerWindow.point_for(row)
            if row is None:
                row = QTreeWidgetItem(root)
                row.setFirstColumnSpanned(True)
        if previous is not None and point.name == str(point.identifier) and not point.properties:
            return
        if previous is not None and not point.properties:
            point = replace(point, properties=previous.properties, observed_at=previous.observed_at,
                            present_value=point.present_value or previous.present_value,
                            commandable=point.commandable or previous.commandable)
        if is_self:
            root.setData(0, DEVICE_OBJECT_ROLE, point)
        else:
            if previous_identifier is not None and previous_identifier != point.identifier:
                root.point_items.pop(previous_identifier, None)
            root.point_items[point.identifier] = row
            row.setText(0, point.label)
            row.setToolTip(0, f"{point.label}\n{point.description}".rstrip())
            row.setData(0, Qt.ItemDataRole.UserRole, point)

    @staticmethod
    def point_for(item):
        data = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        return data if isinstance(data, Point) else None

    @staticmethod
    def device_item(item):
        if item is None:
            return None
        return item.parent() if ExplorerWindow.point_for(item) is not None else item

    @staticmethod
    def device_for(item):
        root = ExplorerWindow.device_item(item)
        return root.data(0, Qt.ItemDataRole.UserRole) if root is not None else None

    @staticmethod
    def points_for(root):
        return tuple(point for i in range(root.childCount())
                     if (point := ExplorerWindow.point_for(root.child(i))) is not None)

    def load_expanded_device(self, item):
        device = self.device_for(item)
        if self.live is None or device is None or device.point_count == 0:
            return
        key = (device.instance, device.address)
        if key in self.loaded_devices or (key not in self.partial_inventories and self.points_for(item)):
            return
        if self.job is not None:
            if getattr(self.job, "device_key", None) != key:
                self.pending_expansion[key] = None
            if self.job.kind == "device-read":
                self.pending_property_read = True
                self.invalidate_read()
        else:
            self.scan_points_for(item)

    def selected_point(self):
        return self.point_for(self.tree.currentItem())

    def selected_device(self):
        return self.device_for(self.tree.currentItem())

    def tree_selection_changed(self):
        if len(self.tree.selectedItems()) > 1 or self.multi_items:
            self.selection_changed(self.tree.currentItem(), None)
        else:
            self.update_actions()

    def inspect_current_device(self, item, _column):
        if (item is self.tree.currentItem() and not self.multi_items and self.point_for(item) is None
                and self.job is None and callable(getattr(self.live, "read_properties", None))
                and not self.device_object(item).properties):
            self.start_read()

    def selection_changed(self, current, previous, *, auto_read=True):
        items = tuple(self.tree.selectedItems())
        if len(items) > 1:
            if items != self.multi_items:
                self.multi_items = items
                self.multi_ready = False
                if self.job is not None and self.job.kind in SELECTION_READS:
                    self.invalidate_read()
                self.pending_property_read = self.live is not None
            self.render_multi_selection()
            self.update_actions()
            if auto_read and self.pending_property_read and self.job is None:
                self.start_read()
            return
        if self.multi_items:
            if self.job is not None and self.job.kind == "multi-read":
                self.invalidate_read()
            self.multi_items = ()
            self.multi_ready = False
            current = items[0] if items else None
            if current is not None and current is not self.tree.currentItem():
                with QSignalBlocker(self.tree):
                    self.tree.setCurrentItem(current)
        if auto_read:
            if current is not previous and self.job is None:
                self.status.clear()
            if self.job is not None and self.job.kind in SELECTION_READS:
                self.invalidate_read()
            self.pending_property_read = (
                current is not None and callable(getattr(self.live, "read_properties", None))
                and (self.point_for(current) is not None or not self.device_object(current).properties)
            )
        self.details.setRowCount(0)
        if current is not None:
            self.set_details_heading(current.text(0))
            point = self.point_for(current)
            if point is None:
                device = self.device_for(current)
                if not self.demo:
                    device_point = self.device_object(current)
                    instance = Property("Device instance", device.instance, identifier="object-identifier")
                    self.add_property(device, device_point, instance, label="Device instance", overview=False)
                    network, station, router = routing(device)
                    self.add_row("Network", network, "")
                    if station:
                        kind, address = station_details(station)
                        self.add_row(f"{kind} address", address.partition(":")[0] if kind == "IP" else address, "")
                    if router:
                        if router.isdecimal():
                            self.add_row("Router MAC address", router, "")
                        else:
                            self.add_row("Router IP address", router.partition(":")[0], "")
                        self.details.item(self.details.rowCount() - 1, 1).setToolTip(
                            "BACnet router used to reach this device."
                        )
                    if device.last_seen:
                        self.add_row("Last seen", device.last_seen, "")
                    for prop in device_point.properties:
                        if prop.identifier != "object-identifier":
                            self.add_property(device, device_point, prop)
                    if device_point.description and not any(
                        prop.identifier == "description" for prop in device_point.properties
                    ):
                        self.add_property(device, device_point, Property(
                            "Description", device_point.description, identifier="description"
                        ))
                for point_row in self.points_for(current):
                    prop = point_row.present_value or next(
                        (entry for entry in point_row.properties if entry.name == "Present value"), None
                    )
                    if prop is None:
                        self.add_row(point_row.label, "", "", point_link=point_row.identifier)
                        continue
                    self.add_property(device, point_row, prop, label=point_row.label)
                for index in range(current.childCount()):
                    child = current.child(index)
                    if self.point_for(child) is None:
                        downstream = self.device_for(child)
                        self.add_row(downstream.name, "", "")
            else:
                device = self.device_for(current)
                if point.properties:
                    for prop in point.properties:
                        self.add_property(device, point, prop)
                else:
                    ident = Property("Object identifier", str(point.identifier), identifier="object-identifier")
                    self.add_property(device, point, ident)
                    self.add_row("Description", point.description, "")
        self.update_actions()
        if auto_read and self.pending_property_read and self.job is None:
            self.start_read()

    def render_multi_selection(self):
        self.details.setRowCount(0)
        self.set_details_heading(f"{len(self.multi_items)} items selected")
        points = tuple(self.point_for(item) for item in self.multi_items)
        if any(points) and not all(points):
            return
        columns = []
        for item, point in zip(self.multi_items, points):
            device = self.device_for(item)
            if point is not None:
                columns.append({
                    prop.identifier: (Target(device, point, prop.identifier), prop)
                    for prop in point.properties if prop.identifier
                })
            else:
                columns.append({
                    (candidate.identifier, candidate.name): (Target(device, candidate, "present-value"), prop)
                    for candidate in self.points_for(item) if candidate.name_known
                    if (prop := candidate.present_value) is not None
                })
        for entries in common_entries(columns):
            target, prop = entries[0]
            if prop.identifier == "object-identifier":
                self.add_row(prop.name, "", "")
                for label, field in (("    Type", "object_type"), ("    Instance", "instance")):
                    parts = tuple((target, replace(prop, value=getattr(target.point.identifier, field)))
                                  for target, prop in entries)
                    if field == "object_type":
                        parts = tuple((target, replace(part, value=part.value.replace("-", " ").capitalize()))
                                      for target, part in parts)
                    self.add_multi_row(label, parts, editable=False)
            else:
                self.add_multi_row(prop.name if points[0] else target.point.label, entries, editable=True)

    def add_multi_row(self, label, entries, *, editable):
        target, prop = entries[0]
        mixed = any(selected_value(entry) != selected_value(prop) for _, entry in entries[1:])
        shown = replace(prop, value="...") if mixed else prop
        commandable = tuple(self.has_priority(target) for target, _ in entries)
        editable = (editable and self.multi_ready and target.property_id not in {"object-identifier", "object-name", "max-manager"}
                    and (all(commandable) or not any(commandable))
                    and all(self.property_is_editable(target, entry) for target, entry in entries))
        priority_entries = entries if editable and all(commandable) else ()
        self.add_row(label, shown.display_value, prop.display_units,
                     edit=(entries, shown) if editable and not priority_entries else None)
        if priority_entries:
            self.add_value_action("priority", priority_entries)
        if target.property_id == "present-value" and self.monitoring_adapter() is not None:
            self.add_value_action("monitor", entries)
        if mixed:
            self.add_value_action("individual", (label, entries))

    def add_value_action(self, action, payload):
        item = self.details.item(self.details.rowCount() - 1, 1)
        with QSignalBlocker(self.details):
            actions = item.data(VALUE_ACTIONS_ROLE) or ()
            item.setData(VALUE_ACTIONS_ROLE, (*actions, (action, payload)))
            if action == "priority":
                item.setData(VALUE_PRIORITY_ROLE, self.output_priority(payload))
                item.setToolTip("Double-click or use … to open command priorities.")
            elif action == "monitor":
                item.setToolTip(f"{item.toolTip()}\nUse the trend icon or press M to add Present value to monitoring.")
            elif any(name == "monitor" for name, _ in actions):
                item.setToolTip(f"{item.toolTip()}\nUse the eye or press Space to view individual values.")
            elif actions:
                item.setToolTip("Use … for command priorities or the eye to view individual values.")
            else:
                item.setToolTip("Use the eye or press Space to view individual values.")

    @Slot(str, object)
    def open_value_action(self, action, payload):
        if action == "priority":
            self.choose_output_priority(payload)
        elif action == "monitor":
            self.add_monitored_points(payload)
        else:
            self.show_individual_values(*payload)

    @staticmethod
    def has_priority(target):
        point = target.point
        return target.property_id == "present-value" and (
            point.commandable or point.identifier.object_type in COMMANDABLE_OUTPUT_TYPES
            or any(prop.identifier in {"priority-array", "relinquish-default"} for prop in point.properties)
        )

    def output_priority(self, entries):
        return self.output_priorities.get(frozenset(self.property_key(target) for target, _ in entries), 16)

    def choose_output_priority(self, entries):
        if self.job is not None or self.live is None:
            return
        adapter = self.live
        targets = tuple(target for target, _ in entries)
        dialog = PriorityDialog(self, self.output_priority(entries), entries)
        self.start_operation(
            "priority-read", lambda _: adapter.read_output_priorities(targets), "",
            timeout=max(60, len(targets) * 45), completed=dialog.show_snapshots,
        )
        job = self.job
        result = dialog.exec()
        if self.job is job:
            self.invalidate_read()
        if not result:
            return
        priority = dialog.priority
        self.output_priorities[frozenset(self.property_key(target) for target, _ in entries)] = priority
        value = None if result == PriorityDialog.clear_priority else dialog.proposed_value()
        if result != PriorityDialog.clear_priority and value is None:
            return
        self.start_multi_write(entries, value, priority=priority)

    def show_individual_values(self, label, entries):
        self.change_tools.table(
            f"Individual values · {label.strip()}", ("Device", "Point", "Actual value", "Units"),
            [(f"{target.device.name} ({target.device.instance})", target.point.label, prop.display_value,
              prop.display_units) for target, prop in entries],
        )

    def add_row(self, name, value, units, *, edit=None, point_link=None):
        row = self.details.rowCount()
        with QSignalBlocker(self.details):
            self.details.insertRow(row)
            for column, text in enumerate((name, value, units)):
                item = QTableWidgetItem(str(text))
                if column == 1 and edit is not None:
                    item.setData(Qt.ItemDataRole.UserRole, edit)
                    if edit[1].state_labels:
                        item.setToolTip("Double-click, choose a state, then press Enter to write and verify.")
                    else:
                        item.setToolTip("Double-click to edit, then press Enter to write and verify.")
                else:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if column == 1:
                        base = self.details.palette().color(QPalette.ColorRole.Base)
                        item.setForeground(QColor("#535d67" if base.lightness() >= 128 else "#b2bac3"))
                        item.setToolTip("Read-only in this view.")
                if column == 0 and point_link is not None:
                    item.setData(Qt.ItemDataRole.UserRole, point_link)
                    item.setToolTip(f"{name}\nDouble-click to open point properties.")
                self.details.setItem(row, column, item)

    @Slot(int, int)
    def open_overview_point(self, row, column):
        if column == 1:
            item = self.details.item(row, column)
            for action, payload in (item.data(VALUE_ACTIONS_ROLE) or ()) if item is not None else ():
                if action == "priority":
                    self.open_value_action(action, payload)
                    break
            return
        if column != 0 or self.selected_point() is not None:
            return
        item = self.details.item(row, column)
        identifier = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        root = self.tree.currentItem()
        if identifier is None or root is None:
            return
        for index in range(root.childCount()):
            child = root.child(index)
            point = self.point_for(child)
            if point is not None and point.identifier == identifier:
                root.setExpanded(True)
                self.tree.setCurrentItem(child)
                return

    @staticmethod
    def property_key(target):
        return target.device.instance, target.device.address, target.point.identifier, target.property_id

    def add_property(self, device, point, prop, *, label=None, overview=True):
        kind = point.identifier.object_type
        if prop.identifier == "object-identifier" and label is None:
            self.add_row("Object identifier", "", "")
            self.add_row("    Type", kind.replace("-", " ").capitalize(), "")
            label = "    Instance"
            prop = replace(prop, value=point.identifier.instance)
            overview = False

        is_binary_value = kind in BINARY_OBJECT_TYPES and prop.identifier in {"present-value", "relinquish-default"}
        if is_binary_value and not prop.states:
            labels = {entry.identifier: entry.value for entry in point.properties}
            prop = replace(prop, states=binary_state_labels(labels.get("inactive-text"), labels.get("active-text")))

        target = Target(device, point, prop.identifier)
        edit = (target, prop) if self.property_is_editable(target, prop) else None
        priority_controlled = edit is not None and self.has_priority(target)
        self.add_row(label or prop.name, prop.display_value, prop.display_units, edit=None if priority_controlled else edit,
                     point_link=point.identifier if label is not None and overview else None)
        if priority_controlled:
            self.add_value_action("priority", (edit,))
        if prop.identifier == "present-value" and self.monitoring_adapter() is not None:
            self.add_value_action("monitor", ((target, prop),))

    def property_is_editable(self, target, prop):
        point = target.point
        kind = point.identifier.object_type
        supported = prop.identifier == "description" or (
            prop.identifier in {"present-value", "relinquish-default"} and kind in DIRECT_VALUE_TYPES
        ) or (
            kind == "device" and prop.identifier in {"object-identifier", "object-name", "max-manager"}
        )
        writable = supported or self.has_priority(target)
        return (self.live is not None and writable
                and (not prop.state_labels or prop.state_number is not None)
                and self.property_key(target) not in self.read_only_properties)

    @Slot(QTableWidgetItem)
    def commit_value(self, item):
        edit = item.data(Qt.ItemDataRole.UserRole)
        if edit is None or self.live is None:
            return
        target, prop = edit
        requested = item.data(Qt.ItemDataRole.EditRole) if prop.state_labels else item.text()
        observed = prop.state_number if prop.state_labels else prop.display_value
        if requested == observed and not prop.state_labels:
            return
        # Keep showing the observed value until the device confirms the change.
        with QSignalBlocker(self.details):
            item.setText(prop.display_value)
        if requested == observed:
            return
        if prop.state_labels and type(requested) is not int:
            return
        if isinstance(target, tuple):
            self.start_multi_write(target, requested)
            return
        if self.job is not None:
            self.status.setText("Value hasn’t been recorded. Wait for the current operation to finish.")
            return
        adapter = self.live
        if target.property_id in {"object-identifier", "max-manager"}:
            QTimer.singleShot(0, self, lambda: self.start_inline_write(adapter, target, prop, requested))
        else:
            self.start_inline_write(adapter, target, prop, requested)

    def start_inline_write(self, adapter, target, prop, requested):
        if adapter is not self.live or self.job is not None:
            self.status.setText("Value hasn’t been recorded. The active connection or operation changed.")
            return
        if target.property_id in {"object-identifier", "max-manager"} and not self.confirm_device_change(target, requested):
            return
        self.start_operation(
            "inline-write", lambda _publish: write_value(adapter, target, requested,
                                                         expected_states=prop.state_labels, expected_kind=prop.state_kind),
            "Writing and verifying value…", timeout=40, writing=True,
            completed=lambda outcome: self.finish_inline_write(outcome, prop)
        )

    def confirm_device_change(self, target, text):
        try:
            if target.property_id == "object-identifier":
                number = parse_device_instance(text)
                if number != target.point.identifier.instance:
                    root = self.devices.get((target.device.instance, target.device.address))
                    known_device = any(device_id == number for device_id, _ in self.devices)
                    identifier = replace(target.point.identifier, instance=number)
                    known_proxy = root is not None and self.point_item(root, identifier) is not None
                    if known_device or known_proxy:
                        raise ValueError("This device instance is already in the discovered inventory.")
                message = (f"Change {target.point.label}’s device instance to {number}? "
                           "Confirm the instance is unique. Other BACnet clients may need to rediscover it.")
            else:
                number = int(text)
                if not 0 <= number <= 127:
                    raise ValueError("Max Manager must be between 0 and 127.")
                _, station, _ = routing(target.device)
                if station.isdecimal() and number < int(station):
                    raise ValueError("Max Manager must be at least the device’s station MAC.")
                message = (f"Set Max Manager to {number} on {target.device.name}? "
                           "Make sure it covers the manager stations that need to join the trunk.")
        except ValueError as error:
            self.status.setText(f"Value hasn’t been recorded. {error}")
            return False
        answer = QMessageBox.question(self, "Confirm device configuration change", message,
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                      QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Yes

    def apply_device_change(self, root, *, instance=None, name=None):
        device = self.device_for(root)
        if instance is not None and instance != device.instance:
            old_key = (device.instance, device.address)
            new_key = (instance, device.address)
            self.devices.pop(old_key, None)
            self.devices[new_key] = root
            if old_key in self.loaded_devices:
                self.loaded_devices.remove(old_key)
                self.loaded_devices.add(new_key)
            if old_key in self.partial_inventories:
                self.partial_inventories.remove(old_key)
                self.partial_inventories.add(new_key)
            device = replace(device, instance=instance)
        if name is not None:
            device = replace(device, name=name)
        self.set_device_metadata(root, device)
        self.error_timer.start(0)

    def finish_inline_write(self, outcome, prop):
        root = self.cache_write_outcome(outcome, prop)
        current = self.tree.currentItem()
        if root is not None and self.device_item(current) is root:
            self.selection_changed(current, None, auto_read=False)
        if outcome.state in {"Verified", "Unchanged"}:
            self.status.clear()
        else:
            detail = outcome.detail or outcome.state
            self.status.setText(f"Value hasn’t been recorded or could not be verified. {detail}")

    def cache_write_outcome(self, outcome, prop):
        target = outcome.change.target
        root = self.devices.get((target.device.instance, target.device.address))
        if target.priority is None and outcome.state == "Rejected" and (
            "write-access-denied" in outcome.detail.lower()
            or "writeaccessdenied" in outcome.detail.lower()
            or "code=40" in outcome.detail
        ):
            self.read_only_properties.add(self.property_key(target))
        actual = outcome.effective if target.priority is not None else outcome.actual
        if root is not None and actual is not None and actual.value is not None:
            confirmed = replace(prop, value=actual.value, data_type=actual.kind,
                                states=actual.states if prop.states else (),
                                state_text=actual.states if actual.kind == "unsigned" else ())
            device = self.device_for(root)
            is_self = target.point.identifier == device.object_identifier
            point = (self.device_object(root) if is_self
                     else self.point_for(self.point_item(root, target.point.identifier)))
            if point is None:
                return root
            changes = {}
            if prop.identifier == "object-identifier" and actual.kind == "device_instance":
                identifier = replace(point.identifier, instance=actual.value)
                confirmed = replace(confirmed, name="Object identifier", value=str(identifier))
                changes["identifier"] = identifier
                if is_self:
                    self.apply_device_change(root, instance=actual.value)
            elif prop.identifier == "object-name":
                changes["name"] = str(actual.value)
                if is_self:
                    self.apply_device_change(root, name=str(actual.value))
            elif prop.identifier == "description":
                changes["description"] = str(confirmed.value)
            elif prop.identifier == "present-value":
                changes["present_value"] = confirmed
            properties = tuple(confirmed if entry.identifier == prop.identifier else entry
                               for entry in point.properties)
            updated = replace(point, properties=properties, observed_at=datetime.now(UTC).isoformat(timespec="seconds"),
                              **changes)
            self.add_point(root, updated, previous_identifier=point.identifier)
            self.dirty = True
        return root

    def start_multi_write(self, entries, requested, *, priority=None):
        if self.job is not None or self.live is None or (len(entries) > 1 and not self.multi_ready):
            return
        adapter = self.live
        write = write_selected
        if priority is not None:
            entries = tuple((replace(target, priority=priority), prop) for target, prop in entries)
            write = command_priority_values
        pending = dict(entries)
        total = len(pending)
        if total == 0:
            return
        preflight_count = total if priority is None else 0
        prepared = 0
        failures = []
        effective_notes = []

        def update_progress():
            completed = total - len(pending)
            self.scan_progress.set_work(prepared + completed, preflight_count + total)
            if prepared < preflight_count:
                message = f"Checking current values… {prepared} of {total} checked."
            else:
                message = f"Writing and verifying… {completed} of {total} processed."
            self.scan_status.setText(message)

        def progress(result):
            nonlocal prepared
            if isinstance(result, int):
                prepared = result
                update_progress()
                return
            target, outcome, error = result
            prop = pending.pop(target)
            update_progress()
            if outcome is not None:
                self.cache_write_outcome(outcome, prop)
                if outcome.state in {"Verified", "Unchanged"}:
                    if priority is not None and outcome.effective is None:
                        effective_notes.append(f"{target.point.label}: effective value unavailable.")
                    elif priority is not None and requested is not None and outcome.effective.value != outcome.change.new.value:
                        effective = outcome.effective.display_value
                        effective_notes.append(f"{target.point.label}: effective value is still {effective}.")
                    return
                error = outcome.detail or outcome.state
            failures.append((target, error))

        def finished(error=None):
            self.selection_changed(self.tree.currentItem(), None, auto_read=False)
            failures.extend((target, error or "No verified result was returned.") for target in pending)
            if failures:
                self.status.setText(f"{len(failures)} writes failed or could not be verified.")
                self.change_tools.table("Writes not verified", ("Device", "Point", "Property", "Details"), [
                    (f"{target.device.name} ({target.device.instance})", target.point.label, target.property_id, detail)
                    for target, detail in failures
                ])
            elif effective_notes:
                message = f"Priority {priority} verified. "
                self.status.setText(message + (effective_notes[0] if len(effective_notes) == 1
                                               else f"{len(effective_notes)} effective values differ or are unavailable."))
                self.status.setToolTip("\n".join(effective_notes))
            else:
                self.status.clear()
                self.status.setToolTip("")

        def run(publish):
            if priority is None:
                return write(adapter, entries, requested, publish, preflight=publish)
            return write(adapter, entries, requested, publish)

        message = "Checking current values…" if priority is None else "Writing and verifying…"
        self.start_operation("multi-write", run, message, timeout=None, completed=finished,
                             progress=progress, writing=True)
        update_progress()

    def filter_tree(self):
        query = self.tree_filter.text().strip().casefold()
        def visit(root, ancestor_matches=False):
            device = self.device_for(root)
            details = device_details(device, root.data(0, DOWNSTREAM_COUNT_ROLE) or 0)
            matches = ancestor_matches or query in " ".join((device.name, *details)).casefold()
            descendant_matches = False
            for index in range(root.childCount()):
                child = root.child(index)
                point = self.point_for(child)
                if point is None:
                    visible = visit(child, matches)
                else:
                    text = f"{point.label} {point.identifier} {point.description}".casefold()
                    visible = matches or query in text
                    child.setHidden(not visible)
                descendant_matches |= visible
            visible = matches or descendant_matches
            root.setHidden(not visible)
            if query and descendant_matches:
                with QSignalBlocker(self.tree):
                    root.setExpanded(True)
            return visible

        for index in range(self.tree.topLevelItemCount()):
            visit(self.tree.topLevelItem(index))
        self.update_actions()

    @staticmethod
    def is_visible(item):
        while item is not None:
            if item.isHidden():
                return False
            item = item.parent()
            if item is not None and not item.isExpanded():
                return False
        return True

    def update_actions(self):
        idle = self.job is None
        connected = self.live is not None
        self.details.setEditTriggers(
            (QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)
            if idle else QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.refresh_button.setEnabled(idle and connected)
        self.errors_pane.refresh_button.setEnabled(idle)
        self.clear_tree_button.setEnabled(idle and bool(self.devices))
        self.update_button.setEnabled(idle and (
            (self.live is not None and self.selected_device() is not None)
            or (self.demo and self.selected_point() is not None)
        ))
        selected = self.tree.selectedItems()
        hidden = sum(not self.is_visible(item) for item in selected)
        self.selection_count.setText(f"{len(selected)} selected" + (f" · {hidden} filtered" if hidden else ""))
        self.edit_selection_action.setEnabled(idle and self.live is not None and bool(selected))
        self.capture_button.setEnabled(idle and self.live is not None and self.selected_device() is not None)
        self.library_button.setEnabled(idle)
        writing = not idle and self.job.writing
        for action in (self.new_project_action, self.open_project_action, self.open_demo_action):
            action.setEnabled(not writing)
        self.connect_button.setEnabled(idle)
        self.disconnect_action.setEnabled(idle and connected)
        connection_text = "Connected" if connected else "Connect"
        if self.connect_button.text() != connection_text:
            self.connect_button.setText(connection_text)
            self.connect_button.setStyleSheet(CONNECTED_BUTTON_STYLE if connected else "")
        self.ai_access_button.setEnabled(connected)
        self.ai_access_button.setToolTip("Allow local MCP clients to use BN-Scout." if connected
                                        else "Connect to BACnet to change AI access.")
        self.ai_action.setEnabled(connected)
        scanning = not idle and self.job.kind in SCAN_OPERATIONS
        can_cancel = not idle and not writing and self.job.generation == self.generation
        self.cancel_read_action.setEnabled(can_cancel)
        show_progress = not idle and self.job.kind in PROGRESS_OPERATIONS and self.job.generation == self.generation
        self.scan_progress.setVisible(show_progress)
        self.scan_cancel_button.setText("Cancel scan" if scanning else "Cancel")
        self.scan_cancel_button.setVisible(show_progress and can_cancel)

    def start_operation(self, kind, operation, message, *, timeout, completed=None, progress=None,
                        writing=False, on_start=None):
        if self.job is not None:
            return
        job = Operation(operation, self, timeout=timeout)
        job.kind = kind
        job.completed = completed
        job.on_progress = progress
        job.outcome = None
        job.writing = writing
        job.scan_items = set()
        job.generation = self.generation
        job.progress.connect(self.show_progress)
        job.received.connect(self.show_result)
        job.failed.connect(self.show_failure)
        job.finished.connect(self.read_finished)
        self.job = job
        job.started_at = monotonic()
        self.timer.start()
        self.update_elapsed()
        if kind in PROGRESS_OPERATIONS:
            self.scan_progress.reset_scan()
        self.set_operation_status(kind, message)
        self.update_actions()
        if on_start is not None:
            on_start(job)
        if self.status_job is None:
            job.start()
        else:
            self.pause_status_check()
        return job

    def discover(self, *, on_start=None):
        if self.live is not None:
            adapter = self.live
            previous = [self.device_for(root) for root in self.devices.values()]

            async def discover_and_check(publish):
                devices = await adapter.discover(publish, publish_properties=publish)
                keys = {(device.instance, device.address) for device in devices}
                missing = [device for device in previous if (device.instance, device.address) not in keys]
                if devices and missing:
                    for device, online in await adapter.check_reachability(missing):
                        publish((device, {True: "Online", False: "Offline", None: "Unknown"}[online]))
                elif not devices:
                    for device in missing:
                        publish((device, "Unknown"))
                return devices

            return self.start_operation("discover", discover_and_check, "Discovering BACnet devices…",
                                        timeout=180, on_start=on_start)

    def update_selection(self):
        if self.multi_items or self.selected_point() is not None:
            self.start_read(refresh_all=True)
        elif (device := self.selected_device()) is not None and device.point_count != 0:
            self.scan_points()
        else:
            self.start_read()

    def scan_points(self):
        item = self.device_item(self.tree.currentItem())
        if item is not None:
            self.scan_points_for(item)
            item.setExpanded(True)

    def scan_points_for(self, item, *, completed=None, on_start=None):
        if self.live is None or self.job is not None:
            return
        device = self.device_for(item)
        adapter = self.live
        key = (device.instance, device.address)
        self.loaded_devices.discard(key)
        self.partial_inventories.add(key)
        job = self.start_operation(
            "points", lambda publish: adapter.scan_points(
                device, publish, report_progress=lambda phase, done, total: publish((phase, done, total))
            ),
            f"Reading the object list from {device.name}…", timeout=max(180, 2 * (device.point_count or 0)),
            completed=completed, on_start=on_start,
        )
        job.device_key = key
        return job

    def start_read(self, *, refresh_all=False):
        if self.job is not None:
            return
        self.pending_property_read = False
        if self.multi_items:
            self.start_multi_read(refresh_all=refresh_all)
            return
        point = self.selected_point()
        device = self.selected_device()
        if device is None or (point is None and self.live is None):
            return
        kind = "read"
        if point is None:
            kind = "device-read"
            point = self.device_object(self.tree.currentItem())
        adapter = self.live or self.adapter
        self.start_operation(
            kind, lambda _publish: adapter.read_properties(device, point),
            "", timeout=45
        )
        self.job.read_device_name = device.name

    def start_multi_read(self, *, refresh_all):
        adapter = self.live
        if adapter is None:
            return
        selection = tuple((self.device_for(item), self.point_for(item)) for item in self.multi_items)
        points = [point for _, point in selection if point is not None]
        if points and len(points) != len(selection):
            return
        self.multi_ready = False
        self.render_multi_selection()
        self.status.clear()
        self.status.setToolTip("")

        if points:
            async def read(_publish):
                return await adapter.read_point_selection(selection)

            def complete(result):
                failures = []
                for device, point, properties, error in result:
                    if properties is None:
                        failures.append(f"{device.name} · {point.label}: {error}")
                    else:
                        self.cache_point_properties(device, point, properties)
                self.multi_ready = not failures
                self.render_multi_selection()
                if failures:
                    self.details.setRowCount(0)
                    self.status.setText(f"{len(failures)} selected points could not be read.")
                    self.status.setToolTip("\n".join(failures))
        else:
            devices = tuple(device for item, (device, _) in zip(self.multi_items, selection)
                            if refresh_all or (device.point_count != 0
                                               and (device.instance, device.address) not in self.loaded_devices
                                               and not self.points_for(item)))
            if not devices:
                self.multi_ready = True
                self.render_multi_selection()
                return

            async def read(publish):
                return await adapter.scan_device_inventories(devices, publish)

            def complete(result):
                self.multi_ready = result
                self.render_multi_selection()
                if not result:
                    self.status.setText("One or more selected device inventories could not be fully read.")

        self.start_operation("multi-read", read, "", timeout=max(45, 180 * len(selection)),
                             completed=complete, progress=self.update_multi_inventory if not points else None)

    def update_multi_inventory(self, event):
        kind, key, result = event
        root = self.devices[key]
        if kind == "point":
            self.add_point(root, result)
        else:
            self.reconcile_points(root, result)

    def cache_point_properties(self, device, point, result):
        root = self.devices[(device.instance, device.address)]
        names = {prop.name: prop.value for prop in result}
        updated = replace(
            point, name=names.get("Object name", point.name),
            description=names.get("Description", point.description),
            properties=tuple(result),
            observed_at=datetime.now(UTC).isoformat(timespec="seconds"),
            present_value=next((prop for prop in result if prop.identifier == "present-value"), None),
            commandable=any(prop.identifier in {"priority-array", "relinquish-default"} for prop in result),
        )
        self.add_point(root, updated)
        if point.identifier == device.object_identifier and updated.name_known:
            self.set_device_metadata(root, replace(self.device_for(root), name=updated.name))
        self.record_mstp_response(root)
        self.dirty = True
        return updated

    def cancel_read(self):
        kind = self.job.kind if self.job else "read"
        self.invalidate_read()
        message = "Read cancelled." if kind in {"read", "device-read"} else "Operation cancelled."
        self.set_operation_status(kind, message)
        self.update_elapsed()
        self.update_actions()

    @Slot(object)
    def show_progress(self, result):
        job = self.sender()
        if job.generation != self.generation:
            return
        if job.on_progress is not None:
            job.on_progress(result)
        elif isinstance(result, DeviceProperties):
            device = result.device
            root = self.devices[(device.instance, device.address)]
            self.cache_point_properties(device, self.device_object(root), result.properties)
            if self.tree.currentItem() is root and not self.multi_items:
                self.pending_property_read = False
                self.selection_changed(root, None, auto_read=False)
            self.scan_status.setText(f"Reading device properties… {len(job.scan_items)} devices found.")
        elif job.kind == "discover":
            if isinstance(result, tuple):
                self.add_device(*result)
            else:
                self.dirty = True
                root = self.add_device(result)
                if self.tree.currentItem() is None:
                    with QSignalBlocker(self.tree):
                        self.tree.setCurrentItem(root)
                    self.selection_changed(root, None, auto_read=False)
                job.scan_items.add((result.instance, result.address))
                self.scan_status.setText(f"Discovering BACnet devices… {len(job.scan_items)} found.")
        elif job.kind == "refresh":
            self.dirty = True
            if result[0] == "device":
                self.add_device(result[1])
                job.scan_items.add((result[1].instance, result[1].address))
                self.scan_status.setText(f"Refreshing the tree… {len(job.scan_items)} devices found.")
            elif result[0] == "scanning":
                job.scan_items.clear()
                self.scan_status.setText("Reading points across the network…")
            elif result[0] == "point":
                self.add_point(self.devices[result[1]], result[2])
                job.scan_items.add((result[1], result[2].identifier))
                self.scan_status.setText(f"Reading points across the network… {len(job.scan_items)} objects found.")
            else:
                self.reconcile_points(self.devices[result[1]], result[2])
        elif job.kind == "template-capture":
            completed, total = result
            self.scan_progress.set_work(completed, total)
            self.scan_status.setText(f"Reading live template values… {completed} of {total} points checked.")
        elif job.kind == "points":
            if isinstance(result, tuple):
                phase, completed, total = result
                self.scan_progress.set_work(completed, total)
                label = "Reading object list" if phase == "inventory" else "Reading names and values"
                self.scan_status.setText(f"{label}… {completed} of {total}")
                return
            self.dirty = True
            root = self.devices[job.device_key]
            self.add_point(root, result)

    @Slot(object)
    def show_result(self, result):
        job = self.sender()
        if job.generation != self.generation:
            return
        if job.kind == "points":
            root = self.devices[job.device_key]
            self.reconcile_points(root, result)
            self.filter_tree()
            if self.tree.currentItem() is root:
                self.selection_changed(root, None, auto_read=False)
            self.scan_status.setText(f"{len(result.points)} of {result.expected} objects read."
                                     + ("" if result.complete else " Previous points retained."))
            job.outcome = (result,)
        elif job.completed is not None:
            if job.kind == "template-capture":
                template, skipped = result
                total = len(template.entries) + len(skipped)
                self.set_operation_status(job.kind, f"Read {len(template.entries)} of {total} point values.")
            elif job.kind in {"inline-write", "multi-write"}:
                self.scan_status.clear()
            elif job.kind not in {"multi-read", "priority-read"}:
                self.set_operation_status(job.kind, "Operation complete.")
            job.outcome = (result,)
        elif job.kind == "discover":
            self.filter_tree()
            if not result:
                message = "No BACnet devices replied. Check the connection and discovery filters."
                if isinstance(self.live, SerialAdapter):
                    baud = self.live.connection.baud
                    message = f"No MS/TP devices replied at {baud:,} baud. Check the baud rate, PC MAC and filters."
                self.scan_status.setText(message)
                self.scan_error = message
            else:
                self.scan_error = ""
                self.scan_status.setText(f"Discovery complete. {len(result)} devices responded.")
        elif job.kind == "refresh":
            devices, complete = result
            self.scan_error = "" if devices else "No devices replied during the tree refresh."
            config = self.live.connection
            keys = {(device.instance, device.address) for device in devices}
            unrestricted = (config.low == 0 and config.high == 4194302
                            and getattr(config, "first_station", 0) == 0
                            and getattr(config, "last_station", 254) == 254)
            # With no responding peer, loss of the link cannot be ruled out.
            if complete and unrestricted and keys:
                self.remove_devices(self.devices.keys() - keys)
                self.scan_status.setText("Tree refresh complete.")
            else:
                self.scan_status.setText("Previous devices retained. The scan was filtered, incomplete or empty.")
        else:
            point, device = self.selected_point(), self.selected_device()
            if device is None:
                return
            if point is None:
                root = self.tree.currentItem()
                self.cache_point_properties(device, self.device_object(root), result)
                self.selection_changed(root, None, auto_read=False)
                self.status.clear()
                return
            if self.live:
                point = self.cache_point_properties(device, point, result)
                self.set_details_heading(point.label)
            self.details.setRowCount(0)
            for prop in result:
                self.add_property(device, point, prop)
            self.status.clear()

    @Slot(str)
    def show_failure(self, message):
        job = self.sender()
        if job.generation == self.generation:
            if job.kind == "priority-read":
                job.outcome = ((),)
            elif job.kind == "multi-write":
                self.scan_status.clear()
                job.outcome = (message,)
            elif job.kind == "inline-write":
                self.scan_status.clear()
                self.status.setText(f"Value hasn’t been recorded or could not be verified. {message}")
            else:
                contexts = {"discover": "Discovery failed", "refresh": "Tree refresh failed",
                            "template-capture": "Could not capture the template"}
                if job.kind == "points":
                    root = self.devices.get(job.device_key)
                    if self.tree.currentItem() is root:
                        self.pending_property_read = False
                    name = self.device_for(root).name if root is not None else "the selected device"
                    context = f"Could not load points from {name}"
                elif job.kind == "device-read":
                    context = f"Could not read Device properties from {job.read_device_name}"
                else:
                    context = contexts.get(job.kind, "Operation failed")
                # Keep a successful scan summary beside a point error, but only one failure.
                if self.scan_status.property("failed") and job.kind not in PROGRESS_OPERATIONS:
                    self.scan_status.clear()
                    self.scan_status.setProperty("failed", False)
                self.set_operation_status(job.kind, f"{context}. {message}")
                if job.kind in {"discover", "refresh"}:
                    self.scan_error = f"{context}. {message}"
                if job.kind in PROGRESS_OPERATIONS:
                    self.scan_status.setProperty("failed", True)

    @Slot()
    def read_finished(self):
        job = self.sender()
        self.job = None
        self.timer.stop()
        self.update_elapsed()
        job.deleteLater()
        self.update_actions()
        self.error_timer.start(0)
        if job.generation == self.generation and job.completed is not None and job.outcome is not None:
            job.completed(job.outcome[0])
        while self.job is None and self.pending_expansion:
            key = next(iter(self.pending_expansion))
            self.pending_expansion.pop(key)
            item = self.devices.get(key)
            if item is not None and item.isExpanded():
                self.load_expanded_device(item)
        if self.job is None and self.pending_property_read:
            self.start_read()

    def closeEvent(self, event):
        if not self.can_replace_project():
            event.ignore()
            return
        self.status_timer.stop()
        self.monitor_timer.stop()
        self.ai_access.stop()
        if self.status_job is not None:
            self.pause_status_check()
            self.status_job.wait()
            self.status_job = None
            if self.job is not None:
                self.job.deleteLater()
                self.job = None
        if self.job is not None:
            self.job.cancel()
            self.job.wait()
        self.settings.sync()
        super().closeEvent(event)
