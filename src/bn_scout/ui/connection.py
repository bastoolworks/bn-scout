"""Connection settings for the live explorer."""

from ipaddress import IPv4Address, IPv4Interface

from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QPushButton, QSpinBox,
)

from bn_scout.bacnet.ip import IPConnection
from bn_scout.bacnet.serial import BAUD_RATES, SerialConnection, serial_ports


class IPDialog(QDialog):
    def __init__(self, parent, saved=None):
        super().__init__(parent)
        self.setWindowTitle("BACnet/IP connection")
        self.connection = None
        form = QFormLayout(self)
        self.interface = QComboBox()
        for interface in QNetworkInterface.allInterfaces():
            flags = interface.flags()
            if not flags & interface.InterfaceFlag.IsUp or flags & interface.InterfaceFlag.IsLoopBack:
                continue
            for entry in interface.addressEntries():
                if entry.ip().protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                    address = f"{entry.ip().toString()}/{entry.prefixLength()}"
                    self.interface.addItem(f"{interface.humanReadableName()} · {address}", address)
        self.port = self.number(1, 65535, 47808)
        self.router = QLineEdit()
        self.router.setPlaceholderText("Optional IPv4 address")
        self.low = self.number(0, 4194302, 0)
        self.high = self.number(0, 4194302, 4194302)
        self.mstp_station = QLineEdit()
        self.mstp_station.setPlaceholderText("Optional network:MAC, e.g. 32:14")
        self.mstp_station.setToolTip("Check a known routed MS/TP station that may not answer discovery.")
        self.error = QLabel()
        self.error.setWordWrap(True)
        form.addRow("Local IPv4", self.interface)
        form.addRow("UDP port", self.port)
        form.addRow("BACnet router", self.router)
        form.addRow("First device instance", self.low)
        form.addRow("Last device instance", self.high)
        form.addRow("MS/TP station to check", self.mstp_station)
        form.addRow(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Connect")
        buttons.accepted.connect(self.accept_connection)
        form.addRow(buttons)

        if isinstance(saved, IPConnection):
            self.interface.setCurrentIndex(self.interface.findData(str(saved.interface)))
            self.port.setValue(saved.port)
            self.router.setText(str(saved.router) if saved.router else "")
            self.low.setValue(saved.low)
            self.high.setValue(saved.high)
            self.mstp_station.setText(saved.mstp_station)

    @staticmethod
    def number(minimum, maximum, value):
        field = QSpinBox()
        field.setRange(minimum, maximum)
        field.setValue(value)
        return field

    def accept_connection(self):
        try:
            address = self.interface.currentData()
            router = self.router.text().strip()
            self.connection = IPConnection(
                IPv4Interface(address or ""), self.port.value(),
                IPv4Address(router) if router else None, self.low.value(), self.high.value(),
                mstp_station=self.mstp_station.text().strip(),
            )
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.accept()


class SerialDialog(QDialog):
    def __init__(self, parent, saved=None):
        super().__init__(parent)
        self.setWindowTitle("Direct MS/TP connection")
        self.connection = None
        form = QFormLayout(self)
        self.port = QComboBox()
        self.reload_ports()
        rescan = QPushButton("Rescan ports")
        rescan.clicked.connect(self.reload_ports)
        self.baud = QComboBox()
        for rate in BAUD_RATES:
            self.baud.addItem(str(rate), rate)
        self.baud.setCurrentText("38400")
        self.baud.setToolTip("BN-Scout sets this baud rate when it opens the port. Match the MS/TP trunk.")
        self.mac = QLineEdit("0")
        self.mac.setPlaceholderText("Unused station MAC (0–127)")
        self.mac.setToolTip("Use a station MAC that is free on the MS/TP trunk.")
        self.max_master = IPDialog.number(0, 127, 127)
        self.low = IPDialog.number(0, 4194302, 0)
        self.high = IPDialog.number(0, 4194302, 4194302)
        self.first = IPDialog.number(0, 254, 0)
        self.last = IPDialog.number(0, 254, 254)
        self.error = QLabel()
        self.error.setWordWrap(True)
        form.addRow("Serial port", self.port)
        form.addRow("", rescan)
        form.addRow("Baud rate", self.baud)
        form.addRow("PC MAC", self.mac)
        form.addRow("Max Master", self.max_master)
        form.addRow("First device instance", self.low)
        form.addRow("Last device instance", self.high)
        form.addRow("First station filter", self.first)
        form.addRow("Last station filter", self.last)
        form.addRow(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Connect")
        buttons.accepted.connect(self.accept_connection)
        form.addRow(buttons)

        if isinstance(saved, SerialConnection):
            self.port.setCurrentIndex(self.port.findText(saved.port))
            self.baud.setCurrentText(str(saved.baud))
            self.mac.setText(str(saved.mac))
            self.max_master.setValue(saved.max_master)
            self.low.setValue(saved.low)
            self.high.setValue(saved.high)
            self.first.setValue(saved.first_station)
            self.last.setValue(saved.last_station)

    def reload_ports(self):
        selected = self.port.currentText()
        ports = serial_ports()
        self.port.clear()
        self.port.addItems(ports)
        likely = [port for port in ports if "usb" in port.lower() or port.upper().startswith("COM")]
        if selected in ports:
            self.port.setCurrentText(selected)
        elif len(likely) == 1:
            self.port.setCurrentText(likely[0])
        elif len(ports) != 1:
            self.port.setCurrentIndex(-1)

    def accept_connection(self):
        try:
            if not self.mac.text().strip().isdigit():
                raise ValueError("Enter an unused PC station MAC.")
            self.connection = SerialConnection(
                self.port.currentText(), self.baud.currentData(), int(self.mac.text()),
                self.max_master.value(), self.low.value(), self.high.value(),
                self.first.value(), self.last.value(),
            )
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.accept()
