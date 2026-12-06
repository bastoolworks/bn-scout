"""Preview and verification UI for single edits, batches and templates."""

import json
import sqlite3
from dataclasses import replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from bn_scout import APP_NAME, LEGACY_APP_NAME
from bn_scout.changes import Change, Target, read_targets, verify_changes
from bn_scout.project import write_json
from bn_scout.templates import (
    Template, compare_template, list_templates, make_template, put_template, read_profile, template_value_property,
)
from bn_scout.ui.device_tree import TREE_ITEM_PADDING
from bn_scout.ui.property_editor import state_choices


def property_label(target):
    label = target.property_id.replace("-", " ").capitalize()
    return f"{label} · Priority {target.priority}" if target.priority is not None else label


class ChangeTools:
    def __init__(self, window):
        self.window = window
        location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        directory = Path(location)
        self.library = directory / "templates.sqlite3"
        if directory.name == APP_NAME and not self.library.exists():
            legacy_library = directory.with_name(LEGACY_APP_NAME) / self.library.name
            if legacy_library.is_file():
                self.library = legacy_library

    def select_targets(self):
        window = self.window
        items = window.tree.selectedItems()
        if not items:
            return ()
        roots = [item for item in items if window.point_for(item) is None]
        if roots and len(roots) != len(items):
            self.warn("Select either devices or points.")
            return ()
        if not roots:
            return tuple((window.device_for(item), window.point_for(item)) for item in items)
        if len(roots) == 1:
            item = roots[0]
            device = window.device_for(item)
            from bn_scout.explorer import Point, ObjectIdentifier
            return ((device, Point(ObjectIdentifier("device", device.instance), device.name, "")),)
        inventories = [
            {point.identifier: point for point in window.points_for(root)}
            for root in roots
        ]
        common = set(inventories[0]).intersection(*inventories[1:])
        common = sorted((identifier for identifier in common if identifier.object_type != "device"), key=str)
        if not common:
            self.warn("No common point IDs. Refresh the selected devices first.")
            return ()
        labels = [f"{inventories[0][identifier].name} · {identifier}" for identifier in common]
        choice, ok = QInputDialog.getItem(window, "Common points", "Choose a point on all selected devices",
                                         labels, editable=False)
        if not ok:
            return ()
        identifier = common[labels.index(choice)]
        return tuple((window.device_for(root), inventory[identifier])
                     for root, inventory in zip(roots, inventories, strict=True))

    def edit(self):
        window = self.window
        adapter = window.live
        if adapter is None or window.job is not None:
            return
        selected = self.select_targets()
        if not selected:
            return
        choices = ["Description"]
        kinds = {point.identifier.object_type for _, point in selected}
        value_types = {
            "analog-output", "analog-value", "binary-output", "binary-value", "multi-state-output",
            "multi-state-value", "integer-value", "positive-integer-value",
        }
        if kinds <= value_types:
            choices.extend(["Relinquish default", "Present value without priority",
                            "Present value at priority", "Relinquish priority"])
        mode, ok = QInputDialog.getItem(window, "Edit setting", "Property", choices, editable=False)
        if not ok:
            return
        prop = {"Description": "description", "Relinquish default": "relinquish-default"}.get(mode, "present-value")
        priority = None
        if mode in {"Present value at priority", "Relinquish priority"}:
            priority, ok = QInputDialog.getInt(window, "BACnet priority", "Priority (1–16)", 16, 1, 16)
            if not ok:
                return
        targets = [Target(device, point, prop, priority) for device, point in selected]

        def show_settings(rows):
            self.ask_edit(rows, mode == "Relinquish priority")

        window.start_operation("custom", lambda _publish: read_targets(adapter, targets),
                               "Reading current settings…", timeout=90, completed=show_settings)

    def ask_edit(self, rows, relinquish):
        window = self.window
        available = [(target, setting) for target, setting, _ in rows if setting is not None]
        details = [(target.device.name, target.point.label,
                    setting.display_value if setting else "—", error or "Read")
                   for target, setting, error in rows]
        if not available:
            self.table("Individual values", ("Device", "Point", "Actual value", "Status"), details)
            return
        reference = available[0][1]
        if any(not reference.compatible(setting) for _, setting in available):
            self.table("Incompatible settings", ("Device", "Point", "Actual value", "Status"), details,
                       note="Datatype, units, or state labels differ across the selected points.")
            return
        mixed = any(setting.value != reference.value for _, setting in available)
        if not self.table("Current settings", ("Device", "Point", "Actual value", "Status"), details,
                          note=f"Common value: {'…' if mixed else reference.display_value}", accept="Edit value"):
            return
        if relinquish:
            value = None
        elif reference.states:
            value = self.choose_state(reference, mixed)
            if value is None:
                return
        else:
            hint = f"New value ({reference.kind})"
            if reference.units:
                hint += f" · {reference.units}"
            default = "" if mixed or reference.value is None else str(reference.value)
            value, ok = QInputDialog.getText(window, "Edit setting", hint, text=default)
            if not ok:
                return
            try:
                value = reference.parse(value)
            except ValueError as error:
                self.warn(str(error))
                return
        self.confirm_changes(tuple(Change(target, old, replace(old, value=value)) for target, old in available),
                             tuple(f"{target.label} · {error}" for target, setting, error in rows if setting is None))

    def choose_state(self, reference, mixed):
        dialog = QDialog(self.window)
        dialog.setWindowTitle("Edit setting")
        layout = QVBoxLayout(dialog)
        picker = QComboBox()
        picker.setAccessibleName("New state")
        picker.setPlaceholderText("Choose a state")
        for number, label in state_choices(reference.states, 0 if reference.kind == "enumerated" else 1):
            picker.addItem(label, number)
        picker.setCurrentIndex(-1 if mixed else picker.findData(reference.value))
        layout.addWidget(picker)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(picker.currentIndex() >= 0)
        picker.currentIndexChanged.connect(lambda index: ok.setEnabled(index >= 0))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return picker.currentData() if dialog.exec() else None

    def confirm_changes(self, changes, blocked=(), template=None):
        window = self.window
        adapter = window.live
        if adapter is None:
            return
        changed = [change for change in changes if change.old.value != change.new.value]
        note = f"{len(changed)} changes · {len(changes) - len(changed)} unchanged · {len(blocked)} blocked"
        if blocked:
            note += "\n" + "\n".join(blocked)
        if not changed:
            self.warn(note)
            return
        targets = tuple(dict.fromkeys((c.target.device.instance, c.target.device.address, c.target.device.name)
                                     for c in changes))
        def point_key(change):
            target = change.target
            return target.point.identifier, target.point.name, target.property_id, target.priority, change.new

        references = {point_key(change): change for change in changed}
        values = {(point_key(change), change.target.device.instance, change.target.device.address): change.old
                  for change in changes}
        table_rows = []
        for key, reference in references.items():
            new = reference.new
            row = [reference.target.point.label, property_label(reference.target),
                   new.display_value if new.value is not None else "Relinquish"]
            for instance, address, _ in targets:
                previous = values.get((key, instance, address))
                row.append(previous.display_value if previous is not None else "—")
            table_rows.append(row)
        if not self.table("Preview changes", ("Point", "Property", "New value",
                          *(f"{name} ({instance})" for instance, _, name in targets)),
                          table_rows, note=note, accept="Write changes", fixed_columns=3, center_values=True):
            return
        if template:
            window.project_templates[template.name] = template
            window.dirty = True

        def results(rows):
            headers = ("Point", "Property", "Device", "Result", "Actual value")
            details = any(row.detail for row in rows)
            if details:
                headers += ("Details",)
            cells = []
            for row in rows:
                target = row.change.target
                cell = (target.point.label, property_label(target),
                        f"{target.device.name} ({target.device.instance})", row.state,
                        row.actual.display_value if row.actual is not None else "—")
                cells.append(cell + (row.detail,) if details else cell)
            self.table("Write results", headers, cells, center_values=True,
                       dismiss=QDialogButtonBox.StandardButton.Ok)

        completed = 0

        def row_progress(_row):
            nonlocal completed
            completed += 1
            window.scan_progress.set_work(completed, len(changed))
            window.scan_status.setText(f"Writing and verifying… {completed} of {len(changed)} processed.")

        async def validate(client, target):
            if await read_profile(adapter, client, target.device) != template.profile:
                raise ValueError("Device profile changed since preview.")
            observed = await adapter._read(client, target.device, str(target.point.identifier), "object-name")
            if str(observed) != target.point.name:
                raise ValueError("Object name changed since preview.")

        apply = partial(verify_changes, adapter, changed, validate=validate if template else None)
        window.start_operation("custom", apply,
                               "Writing and verifying changes…", timeout=max(90, len(changed) * 18),
                               completed=results, progress=row_progress, writing=True)
        window.scan_progress.set_work(0, len(changed))

    def capture(self):
        window = self.window
        if window.live is None or window.job is not None:
            return
        root = window.tree.currentItem()
        if root is None:
            return
        root = window.device_item(root)
        device = window.device_for(root)
        points = window.points_for(root)
        if not points:
            self.warn("Refresh the reference device before creating a template.")
            return
        name, ok = QInputDialog.getText(window, "New template", "Template name")
        if not ok or not name.strip():
            return
        denied = frozenset((identifier, prop) for instance, address, identifier, prop in window.read_only_properties
                           if (instance, address) == (device.instance, device.address))
        selected = self.choose_points(points, denied=denied)
        if not selected:
            return

        def save(result):
            template, skipped = result
            if not template.entries:
                self.warn("No transferable settings were read.\n" + "\n".join(skipped))
            elif self.table("Captured settings", ("Point", "Property", "Value"),
                            [(f"{e.identifier.short} · {e.point_name}", e.property_id, e.setting.display_value)
                             for e in template.entries],
                            note="\n".join(skipped), accept="Save template"):
                self.store_template(template)

        capture = partial(make_template, window.live, device, selected, name.strip(), denied=denied)
        window.start_operation("template-capture", capture, "Capturing template…",
                               timeout=max(180, len(selected) * 15), completed=save)

    def choose_points(self, points, *, denied=()):
        candidates = tuple(point for point in points if (prop := template_value_property(point)) is not None
                           and (point.identifier, prop) not in denied)
        if not candidates:
            self.warn("This device has no points eligible for template capture.")
            return ()
        dialog = QDialog(self.window)
        dialog.setWindowTitle("Select points to capture")
        dialog.resize(650, 540)
        layout = QVBoxLayout(dialog)
        listing = QTableWidget(len(candidates), 2)
        listing.setHorizontalHeaderLabels(["Point", "Current value"])
        listing.setStyleSheet(f"QTableWidget::item {{ padding: {TREE_ITEM_PADDING}; }}")
        listing.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        listing.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        listing.verticalHeader().hide()
        listing.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        listing.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        listing.setColumnWidth(1, 190)
        for row, point in enumerate(candidates):
            prop = point.present_value or next((entry for entry in point.properties if entry.identifier == "present-value"), None)
            value = f"{prop.display_value} {prop.display_units}".rstrip() if prop is not None else "—"
            for column, text in enumerate((point.label, value)):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                listing.setItem(row, column, item)
        actions = QHBoxLayout()
        for label, action in (("Select all", listing.selectAll), ("Clear selection", listing.clearSelection)):
            button = QPushButton(label)
            button.clicked.connect(action)
            actions.addWidget(button)
        layout.addWidget(listing)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            return tuple(candidates[index.row()] for index in sorted(listing.selectionModel().selectedRows(),
                                                                     key=lambda index: index.row()))
        return ()

    def show_library(self):
        window = self.window
        try:
            library_items = {item.name: item for item in list_templates(self.library)}
            items = window.project_templates | library_items
        except (sqlite3.Error, ValueError, OSError, KeyError, TypeError) as error:
            self.warn(str(error))
            return
        dialog = QDialog(window)
        dialog.setWindowTitle("Template library")
        dialog.resize(480, 330)
        layout = QVBoxLayout(dialog)
        listing = QListWidget()
        listing.addItems(sorted(items))
        layout.addWidget(listing)
        toolbar = QHBoxLayout()
        layout.addLayout(toolbar)
        action = {"name": ""}

        def choose(name):
            if name == "Import" or listing.currentItem() is not None:
                action["name"] = name
                dialog.accept()

        for mode in ("Rename", "Import", "Export", "Apply to selection"):
            button = QPushButton(mode)
            button.clicked.connect(lambda _, name=mode: choose(name))
            toolbar.addWidget(button)
        if not dialog.exec():
            return
        if action["name"] == "Import":
            self.import_template()
            return
        template = items[listing.currentItem().text()]
        if action["name"] == "Rename":
            self.rename_template(template, items, in_library=template.name in library_items)
        elif action["name"] == "Export":
            name, _ = QFileDialog.getSaveFileName(window, "Export template", "", "JSON (*.json)")
            if name:
                try:
                    write_json(Path(name), template.data())
                except OSError as error:
                    self.warn(str(error))
        else:
            devices = tuple(dict.fromkeys(window.device_for(item) for item in window.tree.selectedItems()))
            if window.live is None or not devices:
                self.warn("Connect and select target devices in the explorer.")
                return

            def preview(result):
                changes, blocked = result
                self.confirm_changes(changes, blocked, template)

            window.start_operation("custom", partial(compare_template, window.live, template, devices),
                                   "Comparing template to live settings…", timeout=180, completed=preview)

    def rename_template(self, template, items, *, in_library):
        window = self.window
        original = template.name
        name, ok = QInputDialog.getText(window, "Rename template", "Name", text=original)
        name = name.strip()
        if not ok or name == original:
            return
        if not name:
            self.warn("Enter a template name.")
            return
        if name in items:
            self.warn("A template with that name already exists.")
            return
        renamed = replace(template, name=name)
        if in_library:
            try:
                put_template(self.library, renamed, original=original)
            except (sqlite3.Error, OSError, ValueError) as error:
                self.warn(str(error))
                return
        if window.project_templates.get(original) == template:
            del window.project_templates[original]
            window.project_templates[name] = renamed
            window.dirty = True

    def import_template(self):
        name, _ = QFileDialog.getOpenFileName(self.window, "Import template", "", "JSON (*.json)")
        if not name:
            return
        try:
            self.store_template(Template.load(json.loads(Path(name).read_text(encoding="utf-8"))))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.warn(str(error))

    def store_template(self, template):
        try:
            put_template(self.library, template)
        except sqlite3.IntegrityError:
            action, ok = QInputDialog.getItem(self.window, "Template name already exists",
                                              "Choose how to save", ["Use another name", "Replace existing"],
                                              editable=False)
            if not ok:
                return
            if action == "Use another name":
                name, ok = QInputDialog.getText(self.window, "New template name", "Name")
                if ok:
                    self.store_template(replace(template, name=name))
            else:
                try:
                    put_template(self.library, template, replace=True)
                except (sqlite3.Error, OSError, ValueError) as error:
                    self.warn(str(error))
        except (sqlite3.Error, OSError, ValueError) as error:
            self.warn(str(error))

    def warn(self, text):
        QMessageBox.information(self.window, APP_NAME, text)

    def table(self, title, columns, rows, *, note="", accept=None, fixed_columns=0, center_values=False,
              dismiss=QDialogButtonBox.StandardButton.Close):
        dialog = QDialog(self.window)
        dialog.setWindowTitle(title)
        dialog.resize(900, 410)
        layout = QVBoxLayout(dialog)
        if note:
            if "\n" in note:
                detail = QPlainTextEdit(note)
                detail.setReadOnly(True)
                detail.setMaximumHeight(100)
            else:
                detail = QLabel(note)
                detail.setWordWrap(True)
            layout.addWidget(detail)

        def grid(start, end):
            table = QTableWidget(len(rows), end - start)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setHorizontalHeaderLabels(columns[start:end])
            table.verticalHeader().hide()
            table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            for i, row in enumerate(rows):
                for j, cell in enumerate(row[start:end]):
                    item = QTableWidgetItem(str(cell))
                    if center_values and start + j > 0:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    table.setItem(i, j, item)
            table.resizeColumnsToContents()
            return table

        if fixed_columns:
            left = grid(0, fixed_columns)
            right = grid(fixed_columns, len(columns))
            pinned_width = left.horizontalHeader().length() + 2 * left.frameWidth()
            left.setFixedWidth(max(260, min(500, pinned_width)))
            left.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            left.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            right.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            left.verticalScrollBar().valueChanged.connect(right.verticalScrollBar().setValue)
            right.verticalScrollBar().valueChanged.connect(left.verticalScrollBar().setValue)
            compare = QHBoxLayout()
            compare.addWidget(left)
            compare.addWidget(right, 1)
            layout.addLayout(compare)
        else:
            layout.addWidget(grid(0, len(columns)))
        buttons = QDialogButtonBox(dismiss)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        if accept is not None:
            buttons.addButton(accept, QDialogButtonBox.ButtonRole.AcceptRole)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted
