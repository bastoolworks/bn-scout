"""Device row metadata and branch controls for the BACnet tree."""

from ipaddress import IPv4Address

from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import QHeaderView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTreeWidget

from bn_scout.explorer import Device


TREE_ITEM_PADDING = "4px 6px"
DOWNSTREAM_COUNT_ROLE = Qt.ItemDataRole.UserRole + 2


def routing(device):
    station, via, router = device.address.partition("@")
    network, sep, address = station.partition(":")
    if sep and network.isdecimal() and "." not in network:
        return network, address, router if via and address != router else ""
    return "0", station, ""


def station_details(address):
    if address.startswith("0x"):
        try:
            payload = bytes.fromhex(address[2:])
        except ValueError:
            return "BACnet", address
        if len(payload) == 1:
            return "MAC", str(payload[0])
        if len(payload) == 6 and payload[4:] == b"\xba\xc0":
            return "IP", str(IPv4Address(payload[:4]))
        return "BACnet", address
    return ("IP" if "." in address else "MAC"), address


def device_details(device, downstream_count=0):
    network, address, _ = routing(device)
    kind, station = station_details(address)
    address_line = f"{kind} {station}" if station else "Offline demo"
    count = device.point_count
    if count is None and device.points:
        count = sum(point.identifier != device.object_identifier for point in device.points)
    points = "Points unknown" if count is None else f"{count} {'point' if count == 1 else 'points'}"
    downstream = f"{downstream_count} {'device' if downstream_count == 1 else 'devices'}"
    return f"Instance {device.instance}", f"Network {network}", address_line, f"{points} · {downstream}"


class DeviceDelegate(QStyledItemDelegate):
    vertical_padding = 7
    horizontal_padding = 6
    subtitle_spacing = 2

    @staticmethod
    def subtitle_font(font):
        small = QFont(font)
        small.setPointSizeF(max(9, font.pointSizeF() - 2))
        return small

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        device = index.data(Qt.ItemDataRole.UserRole)
        if index.column() == 0 and isinstance(device, Device):
            small = QFontMetrics(self.subtitle_font(option.font))
            size.setHeight(QFontMetrics(option.font).height()
                           + (small.height() + self.subtitle_spacing) * len(device_details(device))
                           + 2 * self.vertical_padding)
        return size

    def paint(self, painter, option, index):
        device = index.data(Qt.ItemDataRole.UserRole)
        if index.column() != 0 or not isinstance(device, Device):
            super().paint(painter, option, index)
            return
        chrome = QStyleOptionViewItem(option)
        self.initStyleOption(chrome, index)
        chrome.text = ""
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, chrome, painter, option.widget)
        painter.save()
        painter.setClipRect(option.rect)
        rect = option.rect.adjusted(self.horizontal_padding, self.vertical_padding,
                                    -self.horizontal_padding, -self.vertical_padding)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
        alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.setFont(option.font)
        painter.setPen(chrome.palette.color(role))
        metrics = QFontMetrics(option.font)
        painter.drawText(QRect(rect.x(), rect.y(), rect.width(), metrics.height()), alignment,
                         metrics.elidedText(device.name, Qt.TextElideMode.ElideRight, rect.width()))
        top = rect.y() + metrics.height() + self.subtitle_spacing
        small = self.subtitle_font(option.font)
        painter.setFont(small)
        if not selected:
            painter.setPen(chrome.palette.color(QPalette.ColorRole.PlaceholderText))
        metrics = QFontMetrics(small)
        for line in device_details(device, index.data(DOWNSTREAM_COUNT_ROLE) or 0):
            painter.drawText(QRect(rect.x(), top, rect.width(), metrics.height()), alignment,
                             metrics.elidedText(line, Qt.TextElideMode.ElideRight, rect.width()))
            top += metrics.height() + self.subtitle_spacing
        painter.restore()


class DeviceTree(QTreeWidget):
    minimum_name_width = 150

    def __init__(self):
        super().__init__()
        self.preferred_name_width = 220
        self.fitting_columns = False
        self.setHeaderLabels(["Devices and points", "Status"])
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(0, self.preferred_name_width)
        header.sectionResized.connect(self.remember_column_width)

    def status_width_hint(self):
        option = QStyleOptionViewItem()
        self.initViewItemOption(option)
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasDisplay
        option.text = max(("Online", "Offline", "Unknown"), key=option.fontMetrics.horizontalAdvance)
        text_width = self.style().sizeFromContents(QStyle.ContentsType.CT_ItemViewItem, option, QSize(), self).width()
        return max(self.header().sectionSizeHint(1), text_width)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        if self.columnCount() == 2:
            scroll_width = self.verticalScrollBar().sizeHint().width()
            hint.setWidth(self.minimum_name_width + self.status_width_hint() + 2 * self.frameWidth() + scroll_width)
        return hint

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.Resize and self.columnCount() == 2:
            self.fit_columns(event.size().width())
        return super().viewportEvent(event)

    def fit_columns(self, width):
        status_minimum = self.status_width_hint()
        names = max(self.minimum_name_width, min(self.preferred_name_width, width - status_minimum))
        self.fitting_columns = True
        try:
            self.setColumnWidth(0, names)
            self.setColumnWidth(1, max(status_minimum, width - names))
        finally:
            self.fitting_columns = False

    def remember_column_width(self, column, _previous, width):
        if self.fitting_columns or column != 0:
            return
        available = self.viewport().width()
        self.preferred_name_width = max(self.minimum_name_width, min(width, available - self.status_width_hint()))
        self.fit_columns(available)

    def can_expand(self, index):
        device = index.data(Qt.ItemDataRole.UserRole)
        return self.model().hasChildren(index) or (isinstance(device, Device) and device.point_count != 0)

    def mouseDoubleClickEvent(self, event):
        position = event.position().toPoint()
        index = self.indexAt(position).siblingAtColumn(0)
        if (event.button() == Qt.MouseButton.LeftButton and index.isValid()
                and self.can_expand(index) and position.x() >= self.visualRect(index).left()):
            self.setExpanded(index, not self.isExpanded(index))
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def drawBranches(self, painter, rect, index):
        if not self.can_expand(index):
            return
        painter.save()
        x = rect.right() - self.indentation() // 2
        y = rect.center().y()
        painter.setPen(self.palette().color(QPalette.ColorRole.Text))
        painter.drawRect(x - 5, y - 5, 10, 10)
        painter.drawLine(x - 3, y, x + 3, y)
        if not self.isExpanded(index):
            painter.drawLine(x, y - 3, x, y + 3)
        painter.restore()
