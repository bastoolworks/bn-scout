"""Live Present value readings and their session history."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from time import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QHBoxLayout, QLabel, QMenu, QSplitter, QStackedWidget, QTableWidget,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from bn_scout.ui.property_editor import paint_monitor_icon


COLORS = ("#2873b4", "#ad501e", "#308250", "#8750a3", "#b13f67", "#167e84")


@dataclass(frozen=True)
class TrendSample:
    timestamp: float
    value: float | str | None
    display: str


@dataclass(eq=False)
class MonitoredPoint:
    device: object
    point: object
    present: object
    label: QTableWidgetItem
    value: QTableWidgetItem
    tick: QTableWidgetItem
    color: QColor
    history: list[TrendSample] = field(default_factory=list)


class MonitoringPane(QSplitter):
    selection_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self.entries = {}
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName("Monitored points")
        self.table.setHorizontalHeaderLabels(["Device – Point", "Present value", "Trend"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.context_menu)
        self.table.installEventFilter(self)
        self.trend = Trend(self.entries)
        self.table.itemChanged.connect(self.table_item_changed)
        chart = QWidget()
        chart_layout = QVBoxLayout(chart)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        tools = QHBoxLayout()
        for text, hint, action in (
            ("+", "Zoom in", lambda: self.trend.zoom(1)),
            ("−", "Zoom out", lambda: self.trend.zoom(-1)),
            ("Fit timeline", "Show all recorded samples", self.trend.fit_timeline),
            ("Reset view", "Return to the latest five minutes", self.trend.reset_view),
        ):
            button = QToolButton()
            button.setText(text)
            button.setToolTip(hint)
            button.setAccessibleName(hint)
            button.clicked.connect(action)
            tools.addWidget(button)
        self.select_range = QToolButton()
        self.select_range.setText("Select range")
        self.select_range.setToolTip("Drag across the chart to zoom to a time range")
        self.select_range.setCheckable(True)
        self.select_range.toggled.connect(self.trend.set_range_selection)
        self.trend.range_selection_finished.connect(lambda: self.select_range.setChecked(False))
        tools.insertWidget(2, self.select_range)
        tools.addStretch()
        chart_layout.addLayout(tools)
        chart_layout.addWidget(self.trend, stretch=1)
        self.point_pages = QStackedWidget()
        self.point_pages.addWidget(self.empty_state())
        self.point_pages.addWidget(self.table)
        self.addWidget(self.point_pages)
        self.addWidget(chart)
        self.setSizes([250, 250])
        self.setChildrenCollapsible(False)

    def empty_state(self):
        empty = QWidget()
        layout = QVBoxLayout(empty)
        layout.addStretch()
        instruction = QLabel("Right-click a point in the tree and choose Add to monitoring,")
        instruction.setWordWrap(True)
        instruction.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(instruction)
        action = QHBoxLayout()
        action.setSpacing(3)
        action.addStretch()
        action.addWidget(QLabel("or click"))
        icon = QLabel()
        icon.setAccessibleName("Trend icon")
        pixmap = QPixmap(19, 18)
        pixmap.fill(Qt.GlobalColor.transparent)
        with QPainter(pixmap) as painter:
            paint_monitor_icon(painter, pixmap.rect(), self.palette().color(QPalette.ColorRole.Text))
        icon.setPixmap(pixmap)
        action.addWidget(icon)
        action.addWidget(QLabel("beside Present value."))
        action.addStretch()
        layout.addLayout(action)
        layout.addStretch()
        return empty

    def table_item_changed(self, item):
        if item.column() == 2:
            self.trend.update()
            self.selection_changed.emit()

    @staticmethod
    def key(device, point):
        return device.instance, device.address, point.identifier

    def add(self, device, point, present, *, trend=True, cached=False):
        key = self.key(device, point)
        if key in self.entries:
            self.table.selectRow(self.entries[key].label.row())
            return
        used = {entry.color.name() for entry in self.entries.values()}
        color = QColor(next((color for color in COLORS if color not in used), COLORS[len(self.entries) % len(COLORS)]))
        label = QTableWidgetItem(f"{device.name} ({device.instance}) – {point.label}")
        label.setForeground(color)
        label.setToolTip(f"Device {device.instance} · {device.address}")
        display = f"{present.display_value} {present.display_units}".strip()
        value = QTableWidgetItem(f"{display} (cached)" if cached and display else "Waiting for sample…")
        if cached:
            value.setToolTip("Connect to resume live monitoring.")
        tick = QTableWidgetItem()
        tick.setFlags(tick.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        tick.setCheckState(Qt.CheckState.Checked if trend else Qt.CheckState.Unchecked)
        self.entries[key] = MonitoredPoint(device, point, present, label, value, tick, color)
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column, item in enumerate((label, value, tick)):
            self.table.setItem(row, column, item)
        self.table.selectRow(row)
        self.point_pages.setCurrentIndex(1)
        self.selection_changed.emit()

    def context_menu(self, position):
        row = self.table.rowAt(position.y())
        entry = next((entry for entry in self.entries.values() if entry.label.row() == row), None)
        if entry is None:
            return
        menu = QMenu(self)
        remove = menu.addAction("Remove from monitoring")
        if menu.exec(self.table.viewport().mapToGlobal(position)) is remove:
            self.remove(entry)

    def remove(self, entry):
        key = self.key(entry.device, entry.point)
        if self.entries.get(key) is not entry:
            return
        del self.entries[key]
        self.table.removeRow(entry.label.row())
        if not self.entries:
            self.point_pages.setCurrentIndex(0)
            self.trend.reset_view()
        self.trend.update()
        self.selection_changed.emit()

    def remove_selected(self):
        selected = {index.row() for index in self.table.selectionModel().selectedRows()}
        for entry in tuple(entry for entry in self.entries.values() if entry.label.row() in selected):
            self.remove(entry)

    def eventFilter(self, watched, event):
        if (watched is self.table and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Delete):
            self.remove_selected()
            return True
        return super().eventFilter(watched, event)

    def clear(self):
        self.entries.clear()
        self.table.setRowCount(0)
        self.point_pages.setCurrentIndex(0)
        self.trend.reset_view()

    def pause(self):
        for entry in self.entries.values():
            entry.value.setText(f"{entry.history[-1].display} (cached)" if entry.history else "Paused")
            entry.value.setToolTip("Connect to resume live monitoring.")

    def record(self, entry, reading):
        if self.entries.get(self.key(entry.device, entry.point)) is not entry:
            return
        if reading is None:
            display = "Unavailable"
            sample = None
        else:
            display = f"{reading.display_value} {reading.display_units}".strip()
            sample = reading.state_number if reading.state_number is not None else reading.value
            if isinstance(sample, (int, float)):
                sample = float(sample) if isfinite(sample) else None
        entry.value.setText(display)
        entry.value.setToolTip("")
        timestamp = time()
        if entry.history:
            timestamp = max(timestamp, entry.history[-1].timestamp)
        entry.history.append(TrendSample(timestamp, sample, display))
        self.trend.update()


class Trend(QWidget):
    range_selection_finished = Signal()

    def __init__(self, entries):
        super().__init__()
        self.entries = entries
        self.setAccessibleName("Monitoring trend")
        self.setMinimumHeight(130)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setToolTip("Move over the trend to read samples. Drag left or right to pan, scroll to zoom, or double-click to return to the latest samples.")
        self.reset_view()

    def reset_view(self):
        self.span = 300.0
        self.view_end = None
        self.set_range_selection(False)
        self.range_selection_finished.emit()

    def fit_timeline(self):
        self.span = None
        self.view_end = None
        self.set_range_selection(False)
        self.range_selection_finished.emit()

    def set_range_selection(self, enabled):
        self.selecting_range = enabled
        self.hover_x = None
        self.drag_x = None
        self.selection_x = None
        if enabled:
            self.setFocus(Qt.FocusReason.OtherFocusReason)
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.unsetCursor()
        self.update()

    def plotted_series(self):
        return [entry for entry in self.entries.values()
                if entry.history and entry.tick.checkState() == Qt.CheckState.Checked]

    @staticmethod
    def data_bounds(series):
        start = min(entry.history[0].timestamp for entry in series)
        end = max(entry.history[-1].timestamp for entry in series)
        return start, max(start + 1, end)

    def time_range(self, bounds):
        start, latest = bounds
        available = latest - start
        span = available if self.span is None else min(self.span, available)
        end = latest if self.view_end is None else min(latest, max(start + span, self.view_end))
        return end - span, end

    def plot_area(self):
        return QRectF(self.rect()).adjusted(66, 14, -36, -28)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.plot_area().contains(event.position()):
            self.drag_x = event.position().x()
            if self.selecting_range:
                self.selection_x = self.drag_x
                self.hover_x = None
            else:
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        area = self.plot_area()
        if self.selecting_range:
            if self.drag_x is not None:
                self.selection_x = max(area.left(), min(area.right(), event.position().x()))
                self.update()
            return
        series = self.plotted_series()
        if self.drag_x is not None and series and area.width() > 0:
            bounds = self.data_bounds(series)
            begin, end = self.time_range(bounds)
            x = event.position().x()
            next_end = max(bounds[0] + end - begin, end - (x - self.drag_x) * (end - begin) / area.width())
            self.view_end = None if next_end >= bounds[1] else next_end
            self.drag_x = x
        self.hover_x = event.position().x() if area.contains(event.position()) else None
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.selecting_range and self.drag_x is not None:
                self.finish_range_selection(event.position().x())
            self.drag_x = None
            if not self.selecting_range:
                self.unsetCursor()
        super().mouseReleaseEvent(event)

    def finish_range_selection(self, x):
        area = self.plot_area()
        x = max(area.left(), min(area.right(), x))
        series = self.plotted_series()
        if series and abs(x - self.drag_x) >= 4:
            bounds = self.data_bounds(series)
            begin, end = self.time_range(bounds)
            seconds_per_pixel = (end - begin) / area.width()
            left, right = sorted((x, self.drag_x))
            self.span = max(1, (right - left) * seconds_per_pixel)
            self.view_end = min(bounds[1], begin + (right - area.left()) * seconds_per_pixel)
        self.set_range_selection(False)
        self.range_selection_finished.emit()

    def keyPressEvent(self, event):
        if self.selecting_range and event.key() == Qt.Key.Key_Escape:
            self.set_range_selection(False)
            self.range_selection_finished.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def leaveEvent(self, event):
        self.hover_x = None
        self.update()
        super().leaveEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        area = self.plot_area()
        steps = event.angleDelta().y() / 120
        if self.selecting_range or not steps or not area.contains(event.position()):
            event.ignore()
            return
        fraction = (event.position().x() - area.left()) / area.width()
        if self.zoom(steps, fraction):
            event.accept()
        else:
            event.ignore()

    def zoom(self, steps, fraction=0.5):
        series = self.plotted_series()
        if not series:
            return False
        bounds = self.data_bounds(series)
        begin, end = self.time_range(bounds)
        anchor = begin + fraction * (end - begin)
        self.span = min(bounds[1] - bounds[0], max(1, (end - begin) * 0.8 ** steps))
        next_end = anchor + (1 - fraction) * self.span
        self.view_end = None if next_end >= bounds[1] else next_end
        self.update()
        return True

    @staticmethod
    def nearest_sample(history, timestamp):
        if not history or not history[0].timestamp <= timestamp <= history[-1].timestamp:
            return None
        index = bisect_left(history, timestamp, key=lambda sample: sample.timestamp)
        candidates = history[max(0, index - 1):index + 1]
        return min(candidates, key=lambda sample: abs(sample.timestamp - timestamp))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        painter.fillRect(self.rect(), palette.color(QPalette.ColorRole.Base))
        painter.setPen(palette.color(QPalette.ColorRole.Text))
        series = self.plotted_series()
        if not series:
            checked = any(entry.tick.checkState() == Qt.CheckState.Checked for entry in self.entries.values())
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             "Waiting for trend samples" if checked else "Select a point’s Trend checkbox")
            return

        begin, end = self.time_range(self.data_bounds(series))
        visible = []
        for entry in series:
            first = bisect_left(entry.history, begin, key=lambda sample: sample.timestamp)
            last = bisect_right(entry.history, end, key=lambda sample: sample.timestamp)
            visible.append(entry.history[max(0, first - 1):last + 1])
        samples = [sample.value for history in visible for sample in history if sample.value is not None]
        labels = dict.fromkeys(value for value in samples if isinstance(value, str))
        numbers = [value for value in samples if isinstance(value, (int, float))]
        categories = {label: index + (max(numbers) + 1 if numbers else 0) for index, label in enumerate(labels)}
        values = numbers + list(categories.values())
        low, high = (min(values), max(values)) if values else (0, 1)
        padding = (high - low) * 0.05 or 0.5
        low, high = low - padding, high + padding
        area = self.plot_area()

        def y(value):
            return area.bottom() - (value - low) / (high - low) * area.height()

        for step in range(5):
            fraction = step / 4
            row = area.top() + fraction * area.height()
            column = area.left() + fraction * area.width()
            painter.setPen(palette.color(QPalette.ColorRole.Midlight))
            painter.drawLine(QPointF(area.left(), row), QPointF(area.right(), row))
            painter.setPen(palette.color(QPalette.ColorRole.Text))
            if numbers:
                painter.drawText(QRectF(0, row - 8, 61, 16), Qt.AlignmentFlag.AlignRight, f"{high - fraction * (high - low):.4g}")
            stamp = datetime.fromtimestamp(begin + fraction * (end - begin)).strftime("%H:%M:%S")
            painter.drawText(QRectF(column - 32, area.bottom() + 5, 64, 17), Qt.AlignmentFlag.AlignCenter, stamp)
        if not numbers:
            for label, value in categories.items():
                text = painter.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, 61)
                painter.drawText(QRectF(0, y(value) - 8, 61, 16), Qt.AlignmentFlag.AlignRight, text)

        if self.selecting_range and self.drag_x is not None and self.selection_x is not None:
            left, right = sorted((self.drag_x, self.selection_x))
            fill = palette.color(QPalette.ColorRole.Highlight)
            fill.setAlphaF(0.20)
            painter.fillRect(QRectF(left, area.top(), right - left, area.height()), fill)

        painter.save()
        painter.setClipRect(area)
        for entry, history in zip(series, visible):
            painter.setPen(entry.color)
            path = QPainterPath()
            previous = False
            for sample in history:
                if sample.value is None:
                    previous = False
                    continue
                value = categories.get(sample.value, sample.value)
                position = QPointF(area.left() + (sample.timestamp - begin) / (end - begin) * area.width(), y(value))
                if previous:
                    path.lineTo(position)
                else:
                    path.moveTo(position)
                    painter.drawEllipse(position, 2, 2)
                previous = True
            painter.drawPath(path)
        painter.restore()

        if self.hover_x is not None and area.left() <= self.hover_x <= area.right():
            timestamp = begin + (self.hover_x - area.left()) / area.width() * (end - begin)
            painter.setPen(palette.color(QPalette.ColorRole.Mid))
            painter.drawLine(QPointF(self.hover_x, area.top()), QPointF(self.hover_x, area.bottom()))
            lines = [(palette.color(QPalette.ColorRole.Text), datetime.fromtimestamp(timestamp).strftime("%H:%M:%S"))]
            for entry in series:
                sample = self.nearest_sample(entry.history, timestamp)
                if sample is not None:
                    stamp = datetime.fromtimestamp(sample.timestamp).strftime("%H:%M:%S")
                    lines.append((entry.color, f"{entry.label.text()}   {sample.display}   {stamp}"))
            self.draw_readout(painter, area, lines)

    def draw_readout(self, painter, area, lines):
        metrics = painter.fontMetrics()
        row_height = metrics.height() + 4
        width = min(area.width(), max(metrics.horizontalAdvance(text) for _, text in lines) + 16)
        left = self.hover_x + 8
        if left + width > area.right():
            left = max(area.left(), self.hover_x - width - 8)
        box = QRectF(left, area.top() + 4, width, row_height * len(lines) + 8)
        painter.fillRect(box, self.palette().color(QPalette.ColorRole.Base))
        painter.setPen(self.palette().color(QPalette.ColorRole.Mid))
        painter.drawRect(box)
        for index, (color, text) in enumerate(lines):
            painter.setPen(color)
            row = QRectF(left + 8, box.top() + 4 + row_height * index, width - 16, row_height)
            painter.drawText(row, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                             metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, int(row.width())))
