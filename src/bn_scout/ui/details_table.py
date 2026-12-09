"""Responsive columns for the explorer's property table."""

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QHeaderView, QStyledItemDelegate, QStyleOptionViewItem, QTableWidget

from bn_scout.ui.property_editor import VALUE_ACTIONS_ROLE, value_action_rects


class PropertyNameDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.features &= ~QStyleOptionViewItem.ViewItemFeature.WrapText
        option.textElideMode = Qt.TextElideMode.ElideRight


class DetailsTable(QTableWidget):
    value_action_requested = Signal(str, object)
    minimum_property_width = 150
    minimum_value_width = 120

    def __init__(self):
        super().__init__(0, 3)
        self.preferred_property_width = 400
        self.preferred_units_width = 100
        self.fitting_columns = False
        self.setHorizontalHeaderLabels(["Property", "Value", "Units"])
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.setItemDelegateForColumn(0, PropertyNameDelegate(self))
        self.setColumnWidth(0, self.preferred_property_width)
        header.sectionResized.connect(self.remember_column_width)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        units = self.horizontalHeader().sectionSizeHint(2)
        scroll_width = self.verticalScrollBar().sizeHint().width()
        columns = self.minimum_property_width + self.minimum_value_width + units
        hint.setWidth(columns + 2 * self.frameWidth() + scroll_width)
        return hint

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.Resize:
            self.fit_columns(event.size().width())
        return super().viewportEvent(event)

    def value_action_at(self, position):
        index = self.indexAt(position)
        if index.column() == 1:
            actions = index.data(VALUE_ACTIONS_ROLE) or ()
            for action, rect in zip(actions, value_action_rects(self.visualRect(index), actions)):
                if rect.contains(position):
                    return action
        return None

    def mouseReleaseEvent(self, event):
        action = self.value_action_at(event.position().toPoint()) if event.button() == Qt.MouseButton.LeftButton else None
        super().mouseReleaseEvent(event)
        if action:
            self.value_action_requested.emit(*action)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.value_action_at(event.position().toPoint()):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        index = self.currentIndex()
        actions = index.data(VALUE_ACTIONS_ROLE) if index.column() == 1 else None
        if actions:
            action_name = {Qt.Key.Key_Return: "priority", Qt.Key.Key_Enter: "priority",
                           Qt.Key.Key_Space: "individual", Qt.Key.Key_M: "monitor"}.get(event.key())
            for action in actions:
                if action[0] == action_name:
                    self.value_action_requested.emit(*action)
                    event.accept()
                    return
        super().keyPressEvent(event)

    def fit_columns(self, width):
        units_minimum = self.horizontalHeader().sectionSizeHint(2)
        space = width - self.minimum_value_width
        property_width = max(self.minimum_property_width, min(self.preferred_property_width, space - units_minimum))
        units_width = max(units_minimum, min(self.preferred_units_width, space - property_width))
        self.fitting_columns = True
        try:
            self.setColumnWidth(0, property_width)
            self.setColumnWidth(1, max(self.minimum_value_width, width - property_width - units_width))
            self.setColumnWidth(2, units_width)
        finally:
            self.fitting_columns = False

    def remember_column_width(self, column, _previous, width):
        if self.fitting_columns or column == 2:
            return
        available = self.viewport().width()
        units_minimum = self.horizontalHeader().sectionSizeHint(2)
        if column == 0:
            limit = available - self.minimum_value_width - units_minimum
            self.preferred_property_width = max(self.minimum_property_width, min(width, limit))
        else:
            limit = available - self.columnWidth(0)
            self.preferred_units_width = max(units_minimum, limit - max(self.minimum_value_width, width))
        self.fit_columns(available)
