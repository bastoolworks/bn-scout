"""Active BACnet diagnostics and their explorer pane."""

from collections import defaultdict

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QLabel, QListWidget, QListWidgetItem, QPushButton, QHBoxLayout, QStyle, QToolButton, QVBoxLayout, QWidget

from bn_scout.ui.device_tree import routing, station_details


def inventory_errors(rows):
    instances = defaultdict(dict)
    macs = defaultdict(dict)
    errors = {}
    for device, status in rows:
        label = f"{device.name} ({device.instance})"
        if status == "Offline":
            errors["offline", device.instance, device.address] = f"Device offline · {label} at {device.address}"
            continue
        network, address, _ = routing(device)
        kind, station = station_details(address)
        if not station:
            continue
        if kind == "MAC":
            if not station.isdecimal() or not 0 <= int(station) <= 254:
                continue
            station = int(station)
            macs[network, station][device.instance] = label
        elif kind == "IP":
            station = station.removesuffix(":47808")
        instances[device.instance][kind, station, network] = f"{label} at {device.address}"

    for (network, mac), devices in sorted(macs.items()):
        if len(devices) > 1:
            scope = "local MS/TP trunk" if network == "0" else f"network {network}"
            errors["mac", network, mac] = f"Duplicate MAC {mac} on {scope} · " + ", ".join(devices.values())
    for instance, devices in sorted(instances.items()):
        # A BACnet/IP device may answer directly and through its router.
        routed_ips = {address for kind, address, network in devices if kind == "IP" and network != "0"}
        members = [label for (kind, address, network), label in devices.items()
                   if (kind, network) != ("IP", "0") or address not in routed_ips]
        if len(members) > 1:
            errors["instance", instance] = f"Duplicate device instance {instance} · " + ", ".join(members)
    return errors


class ErrorsPane(QWidget):
    close_requested = Signal()
    refresh_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setAccessibleName("Errors")
        self.errors = {}
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setAccessibleName("Refresh errors")
        self.refresh_button.clicked.connect(self.refresh_requested)
        close_button = QToolButton()
        close_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_TitleBarCloseButton))
        close_button.setAccessibleName("Close errors")
        close_button.setToolTip("Close errors")
        close_button.clicked.connect(self.close_requested)
        self.title = QLabel("Errors")
        header = QHBoxLayout()
        header.addWidget(self.title)
        header.addStretch(1)
        header.addWidget(self.refresh_button)
        header.addWidget(close_button)
        self.listing = QListWidget()
        self.listing.setAccessibleName("Active errors")
        self.listing.setWordWrap(True)
        self.empty = QLabel("No active errors")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(header)
        layout.addWidget(self.listing, 1)
        layout.addWidget(self.empty, 1)
        self.listing.hide()

    def set_errors(self, errors):
        if errors == self.errors:
            return False
        added = bool(errors.keys() - self.errors.keys())
        self.errors = errors
        self.title.setText(f"Errors ({len(errors)})" if errors else "Errors")
        self.listing.clear()
        dark = self.palette().color(QPalette.ColorRole.Base).lightness() < 128
        red = QColor("#ff8c8c" if dark else "#a52222")
        for message in errors.values():
            item = QListWidgetItem(message, self.listing)
            item.setForeground(red)
        self.listing.setVisible(bool(errors))
        self.empty.setVisible(not errors)
        return added
