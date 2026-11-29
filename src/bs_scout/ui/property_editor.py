"""Require explicit Enter before committing a live table edit."""

from PySide6.QtCore import QEvent, QRect, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QComboBox, QStyle, QStyledItemDelegate, QStyleOptionFocusRect, QStyleOptionViewItem

from bs_scout.explorer import DEFAULT_BINARY_STATES
from bs_scout.ui.multi_selection import eye_icon


VALUE_ACTIONS_ROLE = Qt.ItemDataRole.UserRole + 1
VALUE_PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 2


def value_action_rects(rect, actions):
    width = 23
    left = rect.right() + 1 - 3 - width * len(actions)
    return tuple(QRect(left + i * width, rect.top(), width, rect.height()) for i in range(len(actions)))


def binary_choices(states):
    if states[0].casefold() == states[1].casefold():
        return tuple(f"{label} ({state})" for label, state in zip(states, DEFAULT_BINARY_STATES))
    return states


class PropertyEditor(QStyledItemDelegate):
    def __init__(self, parent):
        super().__init__(parent)
        self._committing = None

    def paint(self, painter, option, index):
        actions = index.data(VALUE_ACTIONS_ROLE)
        if not actions:
            super().paint(painter, option, index)
            return
        display = QStyleOptionViewItem(option)
        self.initStyleOption(display, index)
        style = option.widget.style()
        background = QStyleOptionViewItem(display)
        background.text = ""
        background.state &= ~QStyle.StateFlag.State_HasFocus
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)

        rects = value_action_rects(option.rect, actions)
        text_rect = QRect(option.rect)
        text_rect.setRight(rects[0].left() - 1)
        display.rect = text_rect
        display.state &= ~QStyle.StateFlag.State_HasFocus
        if (priority := index.data(VALUE_PRIORITY_ROLE)) is not None:
            display.text = f"{display.text}   ·   Write priority {priority}"
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, display, painter, option.widget)

        role = QPalette.ColorRole.HighlightedText if option.state & QStyle.StateFlag.State_Selected else QPalette.ColorRole.Text
        color = option.palette.color(role)
        painter.save()
        painter.setPen(color)
        for (name, _), rect in zip(actions, rects):
            if name == "priority":
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "…")
            else:
                eye_icon(color).paint(painter, rect.adjusted(3, 2, -3, -2))
        painter.restore()
        if option.state & QStyle.StateFlag.State_HasFocus:
            focus = QStyleOptionFocusRect()
            focus.rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemFocusRect, background, option.widget)
            focus.state = option.state | QStyle.StateFlag.State_KeyboardFocusChange | QStyle.StateFlag.State_Item
            focus.palette = option.palette
            fill = QPalette.ColorRole.Highlight if option.state & QStyle.StateFlag.State_Selected else QPalette.ColorRole.Base
            focus.backgroundColor = option.palette.color(fill)
            style.drawPrimitive(QStyle.PrimitiveElement.PE_FrameFocusRect, focus, painter, option.widget)

    def createEditor(self, parent, option, index):
        edit = index.data(Qt.ItemDataRole.UserRole)
        if edit is not None and edit[1].states:
            editor = QComboBox(parent)
            editor.addItems(binary_choices(edit[1].states))
            return editor
        return super().createEditor(parent, option, index)

    def setEditorData(self, editor, index):
        if isinstance(editor, QComboBox):
            state = index.data(Qt.ItemDataRole.UserRole)[1].binary_state
            editor.setCurrentIndex(state if state is not None else -1)
        else:
            super().setEditorData(editor, index)

    def eventFilter(self, editor, event):
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._committing = editor
            try:
                self.commitData.emit(editor)
            finally:
                self._committing = None
            self.closeEditor.emit(editor)
            return True
        return super().eventFilter(editor, event)

    def setModelData(self, editor, model, index):
        if editor is not self._committing:
            return
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentIndex(), Qt.ItemDataRole.EditRole)
        else:
            super().setModelData(editor, model, index)
