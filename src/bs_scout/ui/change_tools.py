"""Preview and verification UI for single edits, batches and templates."""

import json
import sqlite3
from dataclasses import replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from bs_scout.changes import Change, Target, read_targets, verify_changes
from bs_scout.project import write_json
from bs_scout.templates import (
    Template, compare_template, list_templates, make_template, put_template, read_profile, template_value_property,
)
from bs_scout.ui.device_tree import TREE_ITEM_PADDING


class ChangeTools:
    def __init__(self, window):
        self.window = window
        location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        self.library = Path(location) / "templates.sqlite3"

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
            from bs_scout.explorer import Point, ObjectIdentifier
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
        details = [(target.device.name, str(target.point.identifier),
                    str(setting.value) if setting else "", error or "Read")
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
                          note=f"Common value: {'…' if mixed else reference.value}", accept="Edit value"):
            return
        if relinquish:
            value = None
        else:
            hint = f"New value ({reference.kind})"
            if reference.units:
                hint += f" · {reference.units}"
            if reference.states:
                base = 0 if reference.kind == "enumerated" else 1
                hint += "\n" + ", ".join(f"{i}: {state}" for i, state in enumerate(reference.states, base))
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
        point_keys = tuple(dict.fromkeys((c.target.point.identifier, c.target.property_id, c.new.value)
                                        for c in changed))
        values = {(c.target.point.identifier, c.target.property_id, c.new.value,
                   c.target.device.instance, c.target.device.address): c for c in changes}
        table_rows = []
        for identifier, prop, new in point_keys:
            row = [f"{identifier} · {prop}", str(new) if new is not None else "Relinquish"]
            for instance, address, _ in targets:
                change = values.get((identifier, prop, new, instance, address))
                row.append(str(change.old.value) if change else "—")
            table_rows.append(row)
        if not self.table("Preview changes", ("Point / property", "New value",
                          *(f"Old · {name} ({instance})" for instance, _, name in targets)),
                          table_rows, note=note, accept="Write changes", fixed_columns=2):
            return
        if template:
            window.project_templates[template.name] = template
            window.dirty = True

        def results(rows):
            self.table("Write results", ("Target", "Result", "Actual value", "Details"),
                       [(row.change.target.label, row.state,
                         str(row.actual.value) if row.actual else "", row.detail) for row in rows])

        def row_progress(row):
            window.status.setText(f"{row.change.target.label} · {row.state}")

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
            value = f"{prop.display_state_value} {prop.display_units}".rstrip() if prop is not None else "—"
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
            items = {item.name: item for item in list_templates(self.library)}
            for name, item in window.project_templates.items():
                items.setdefault(name, item)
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

        for mode in ("View / edit", "Import", "Export", "Preview on selection"):
            button = QPushButton(mode)
            button.clicked.connect(lambda _, name=mode: choose(name))
            toolbar.addWidget(button)
        if not dialog.exec():
            return
        if action["name"] == "Import":
            self.import_template()
            return
        template = items[listing.currentItem().text()]
        if action["name"] == "View / edit":
            self.edit_template(template)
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

    def edit_template(self, template):
        names = [f"{entry.point_name} · {entry.property_id}" for entry in template.entries]
        modes = ["Rename template", *names]
        choice, ok = QInputDialog.getItem(self.window, f"{template.name} · {template.profile.model}",
                                          "Select a setting to view or edit", modes, editable=False)
        if not ok:
            return
        if choice == modes[0]:
            name, ok = QInputDialog.getText(self.window, "Rename template", "Name", text=template.name)
            if ok:
                self.store_template(replace(template, name=name), original=template.name)
            return
        index = names.index(choice)
        entry = template.entries[index]
        text, ok = QInputDialog.getText(self.window, "Template setting", choice,
                                        text=str(entry.setting.value))
        if ok:
            try:
                edited = replace(entry, setting=replace(entry.setting, value=entry.setting.parse(text)))
                entries = list(template.entries)
                entries[index] = edited
                self.store_template(replace(template, entries=tuple(entries)), original=template.name)
            except ValueError as error:
                self.warn(str(error))

    def import_template(self):
        name, _ = QFileDialog.getOpenFileName(self.window, "Import template", "", "JSON (*.json)")
        if not name:
            return
        try:
            self.store_template(Template.load(json.loads(Path(name).read_text(encoding="utf-8"))))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.warn(str(error))

    def store_template(self, template, *, original=None):
        try:
            put_template(self.library, template, original=original)
        except sqlite3.IntegrityError:
            action, ok = QInputDialog.getItem(self.window, "Template name already exists",
                                              "Choose how to save", ["Use another name", "Replace existing"],
                                              editable=False)
            if not ok:
                return
            if action == "Use another name":
                name, ok = QInputDialog.getText(self.window, "New template name", "Name")
                if ok:
                    self.store_template(replace(template, name=name), original=original)
            else:
                try:
                    put_template(self.library, template, original=original, replace=True)
                except (sqlite3.Error, OSError, ValueError) as error:
                    self.warn(str(error))
        except (sqlite3.Error, OSError, ValueError) as error:
            self.warn(str(error))

    def warn(self, text):
        QMessageBox.information(self.window, "BS-Scout", text)

    def table(self, title, columns, rows, *, note="", accept=None, fixed_columns=0):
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
                    table.setItem(i, j, QTableWidgetItem(str(cell)))
            table.resizeColumnsToContents()
            return table

        if fixed_columns:
            left = grid(0, fixed_columns)
            right = grid(fixed_columns, len(columns))
            left.setMinimumWidth(260)
            left.setMaximumWidth(440)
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
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        if accept is not None:
            button = buttons.addButton(accept, QDialogButtonBox.ButtonRole.AcceptRole)
            button.clicked.connect(dialog.accept)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted
