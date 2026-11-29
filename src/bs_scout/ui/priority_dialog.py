"""Inspect and command BACnet output priorities."""

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QSizePolicy, QStackedWidget, QTableWidget, QTableWidgetItem,
)

from bs_scout.explorer import Property
from bs_scout.ui.property_editor import binary_choices


def priority_label(number):
    suffix = {1: " · Highest", 16: " · Lowest"}.get(number, "")
    return f"{number}{suffix}"


class PriorityDialog(QDialog):
    clear_priority = 2

    def __init__(self, parent, priority, entries):
        super().__init__(parent)
        self.entries = entries
        self.snapshots = {}
        self.loaded = False
        self.reference = None
        self.mixed_values = False
        self.setWindowTitle("BACnet command priority")
        form = QFormLayout(self)
        if len(entries) == 1:
            target, _ = entries[0]
            heading = QLabel(f"{target.device.name} ({target.device.instance}) · {target.point.label}")
        else:
            heading = QLabel(f"{len(entries)} items selected")
            font = heading.font()
            font.setBold(True)
            heading.setFont(font)
        heading.setWordWrap(True)
        form.addRow(heading)

        self.priorities = QComboBox()
        self.priorities.setAccessibleName("BACnet command priority")
        for number in range(1, 17):
            self.priorities.addItem(priority_label(number), number)
        self.priorities.setCurrentIndex(priority - 1)
        form.addRow("Write priority", self.priorities)

        self.states = QComboBox()
        self.text = QLineEdit()
        self.text.setPlaceholderText("Reading current value…")
        self.value_input = QStackedWidget()
        self.value_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.value_input.addWidget(self.text)
        self.value_input.addWidget(self.states)
        self.value_input.setEnabled(False)
        value_row = QHBoxLayout()
        value_row.addWidget(self.value_input, 1)
        self.units = QLabel()
        value_row.addWidget(self.units)
        form.addRow("Value", value_row)

        self.control = QLabel("Reading priorities…")
        self.control.setWordWrap(True)
        form.addRow(self.control)
        self.slots = QTableWidget(16, 3)
        self.slots.setHorizontalHeaderLabels(["Priority", "Value", "Status"])
        self.slots.setStyleSheet("QTableWidget { background-color: #f3f4f5; }")
        self.slots.setAccessibleName("Command priority array")
        self.slots.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slots.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.slots.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.slots.verticalHeader().hide()
        self.slots.verticalHeader().setDefaultSectionSize(22)
        self.slots.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.slots.horizontalHeader().setSectionsClickable(False)
        form.addRow(self.slots)

        self.buttons = QDialogButtonBox()
        self.write_button = self.buttons.addButton("Write", QDialogButtonBox.ButtonRole.AcceptRole)
        self.clear_button = self.buttons.addButton("Clear selected priority", QDialogButtonBox.ButtonRole.DestructiveRole)
        self.buttons.accepted.connect(self.accept)
        self.clear_button.clicked.connect(lambda: self.done(self.clear_priority))
        form.addRow(self.buttons)
        self.states.currentIndexChanged.connect(self.update_buttons)
        self.text.textChanged.connect(self.update_buttons)
        self.show_slots()
        self.update_buttons()
        self.resize(490, 535)

    @property
    def priority(self):
        return self.priorities.currentData()

    def proposed_value(self):
        if self.reference is None:
            return None
        if self.value_input.currentWidget() is self.states:
            value = self.states.currentData()
            if value is None:
                return None
        else:
            if self.mixed_values and not self.text.text():
                return None
            try:
                value = self.reference.parse(self.text.text())
            except ValueError:
                return None
        return replace(self.reference, value=value)

    def update_buttons(self):
        self.write_button.setEnabled(self.proposed_value() is not None)
        self.clear_button.setEnabled(self.loaded)

    def show_snapshots(self, snapshots):
        self.loaded = True
        self.snapshots = {target: (effective, slots, error) for target, effective, slots, error in snapshots}
        settings = tuple(effective for _, effective, _, _ in snapshots if effective is not None)
        self.configure_value(settings)
        self.show_slots()
        self.update_buttons()

    def configure_value(self, settings):
        self.text.setPlaceholderText("Current value unavailable")
        if not settings:
            return
        reference = settings[0]
        if any(not reference.compatible(other) for other in settings):
            self.text.setPlaceholderText("Selected points have incompatible datatypes, units or states")
            return
        self.reference = reference
        self.mixed_values = len(settings) != len(self.entries) or any(
            setting.value != reference.value for setting in settings
        )
        self.units.setText(Property("", "", units=reference.units).display_units)
        self.value_input.setEnabled(True)

        choices = ()
        if reference.states:
            binary = reference.kind == "enumerated" and len(reference.states) == 2
            labels = binary_choices(reference.states) if binary else reference.states
            choices = enumerate(labels, 0 if reference.kind == "enumerated" else 1)
        elif reference.kind == "boolean":
            choices = ((False, "False"), (True, "True"))
        if choices:
            self.states.clear()
            self.states.setPlaceholderText("Mixed or unavailable values")
            for state, label in choices:
                self.states.addItem(label, state)
            self.states.setCurrentIndex(-1 if self.mixed_values else self.states.findData(reference.value))
            self.value_input.setCurrentWidget(self.states)
        else:
            self.text.setPlaceholderText("Mixed or unavailable values")
            self.text.setText("" if self.mixed_values else reference.display_value)

    def show_slots(self):
        total = len(self.entries)
        arrays = [(effective, slots) for effective, slots, _ in self.snapshots.values() if slots is not None]
        winners = [next((index for index, state in enumerate(slots) if state is not None), None)
                   for _, slots in arrays]
        all_known = len(arrays) == total
        if self.loaded:
            if not arrays:
                self.control.setText("Priority array unavailable.")
            elif not all_known:
                self.control.setText(f"Priority arrays read for {len(arrays)} of {total} items.")
            elif len(set(winners)) > 1:
                self.control.setText("Controlling priority varies across selected items.")
            elif winners[0] is None:
                self.control.setText("Relinquish default controls the output.")
            else:
                self.control.setText(f"Priority {winners[0] + 1} controls the output.")
        self.control.setToolTip("\n".join(error for _, _, error in self.snapshots.values() if error))
        for index in range(16):
            commands = [replace(effective, value=slots[index])
                        for effective, slots in arrays if slots[index] is not None]
            occupied = len(commands)
            controlling = winners.count(index)
            if controlling == total:
                status = "Controlling"
            elif controlling:
                status = f"Controls {controlling}/{total}"
            elif occupied == total:
                status = "Occupied"
            elif occupied:
                status = f"Occupied {occupied}/{total}"
            elif all_known:
                status = "Empty"
            else:
                status = "Unavailable" if self.loaded else ""
            value = "—"
            if occupied == total and all(command == commands[0] for command in commands):
                value = commands[0].display_value
            elif occupied:
                value = "..."
            for column, text in enumerate((priority_label(index + 1), value, status)):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                if controlling:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                if total > 1 and occupied:
                    item.setToolTip(f"{occupied} of {total} occupied. Controls {controlling} of {total}.")
                self.slots.setItem(index, column, item)
