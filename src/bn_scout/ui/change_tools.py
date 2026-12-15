"""Preview and verification UI for single edits, batches and templates."""

import json
import sqlite3
from dataclasses import replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QStyle, QStyledItemDelegate, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from bn_scout import APP_NAME, LEGACY_APP_NAME
from bn_scout.changes import Change, Target, read_targets, verify_changes
from bn_scout.explorer import Property
from bn_scout.project import write_json
from bn_scout.templates import (
    Template, compare_template, list_templates, make_template, put_template, remove_template, template_value_property,
    verify_template_changes,
)
from bn_scout.ui.device_tree import TREE_ITEM_PADDING
from bn_scout.ui.property_editor import state_choices


def property_label(target):
    label = target.property_id.replace("-", " ").capitalize()
    return f"{label} · Priority {target.priority}" if target.priority is not None else label


class TemplateTickDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.state & QStyle.StateFlag.State_HasFocus:
            option.state &= ~QStyle.StateFlag.State_HasFocus
            option.backgroundBrush = option.palette.alternateBase()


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

    def confirm_changes(self, changes, blocked=(), template=None, *, on_start=None, review_note="", validate=None):
        window = self.window
        adapter = window.live
        if adapter is None:
            return
        changed = [change for change in changes if change.old.value != change.new.value]
        note = f"{len(changed)} changes · {len(changes) - len(changed)} unchanged · {len(blocked)} blocked"
        if blocked:
            note += "\n" + "\n".join(blocked)
        if review_note:
            note = f"{review_note}\n\n{note}"
        if not changed:
            self.warn(note)
            return
        targets = tuple(dict.fromkeys((c.target.device.instance, c.target.device.address, c.target.device.name)
                                     for c in changes))
        def point_key(change):
            target = change.target
            return (target.point.identifier, target.point.name, target.property_id, target.priority,
                    None if template is not None else change.new)

        references = {point_key(change): change for change in changed}
        values = {(point_key(change), change.target.device.instance, change.target.device.address): change.old
                  for change in changes}
        saved = {(entry.identifier, entry.property_id): entry.setting for entry in template.entries} if template else {}
        table_rows = []
        for key, reference in references.items():
            new = saved.get((reference.target.point.identifier, reference.target.property_id), reference.new)
            row = [reference.target.point.label, property_label(reference.target),
                   new.display_value if new.value is not None else "Relinquish"]
            for instance, address, _ in targets:
                previous = values.get((key, instance, address))
                row.append(previous.display_value if previous is not None else "—")
            table_rows.append(row)
        selection = {"include_rows": True} if template is not None else {}
        picked = self.table("Preview changes", ("Point", "Property", "New value",
                            *(f"{name} ({instance}) · {address}" if review_note else f"{name} ({instance})"
                              for instance, address, name in targets)),
                            table_rows, note=note, accept="Write changes", fixed_columns=3, center_values=True,
                            **selection)
        if not picked:
            return
        if template is not None:
            keys = tuple(references)
            included = {keys[index] for index in picked}
            changed = tuple(change for change in changed if point_key(change) in included)
            window.project_templates[template.name] = template
            window.dirty = True

        return self.apply_changes(changed, template, on_start=on_start, validate=validate)

    def apply_changes(self, changed, template, *, on_start, validate, show_results=True):
        window = self.window
        adapter = window.live

        def results(rows):
            if not show_results:
                return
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

        apply = (partial(verify_template_changes, adapter, template, changed) if template is not None
                 else partial(verify_changes, adapter, changed, validate=validate))
        job = window.start_operation("custom", apply,
                               "Writing and verifying changes…", timeout=max(90, len(changed) * 18),
                               completed=results, progress=row_progress, writing=True, on_start=on_start)
        window.scan_progress.set_work(0, len(changed))
        return job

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
        key = (device.instance, device.address)
        if key in window.partial_inventories or (not points and key not in window.loaded_devices):
            def inventory_loaded(scan):
                if scan.complete:
                    self.capture_from(window.devices[key])
                else:
                    self.warn(f"Could not read the complete point list from {device.name}.")

            window.scan_points_for(root, completed=inventory_loaded)
            return
        self.capture_from(root)

    def capture_from(self, root):
        window = self.window
        device = window.device_for(root)
        points = window.points_for(root)
        candidates, denied = self.capture_candidates(device, points)
        if not candidates:
            self.warn("This device has no points eligible for template capture.")
            return
        try:
            names = set(window.project_templates) | {item.name for item in list_templates(self.library)}
        except (sqlite3.Error, ValueError, OSError, KeyError, TypeError) as error:
            self.warn(str(error))
            return
        source = f"{device.name} ({device.instance})"
        name, ok = QInputDialog.getItem(window, "New template", f"{source}\nTemplate name", ["", *sorted(names)],
                                        editable=True)
        name = name.strip()
        if not ok or not name:
            return

        def save(result):
            template, skipped = result
            if not template.entries:
                self.warn("No transferable settings were read.\n" + "\n".join(skipped))
                return
            selected = self.choose_points(device, candidates, template.entries)
            if not selected:
                return
            if not self.table("Captured settings", ("Point", "Property", "Value"),
                              [(f"{e.identifier.short} · {e.point_name}", e.property_id, e.setting.display_value)
                               for e in selected], note="\n".join((source, *skipped)), accept="Save template"):
                return
            overwrite = name in names
            if overwrite and QMessageBox.question(
                window, "Replace template", f'Replace the saved template "{name}"?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel,
            ) != QMessageBox.StandardButton.Yes:
                return
            self.store_template(replace(template, entries=selected), replace_existing=overwrite)

        capture = partial(make_template, window.live, device, candidates, name, denied=denied)
        window.start_operation("template-capture", capture, "Reading live template values…",
                               timeout=max(180, len(candidates) * 15), completed=save)

    def capture_candidates(self, device, points):
        denied = frozenset((identifier, prop) for instance, address, identifier, prop in self.window.read_only_properties
                           if (instance, address) == (device.instance, device.address))
        candidates = tuple(point for point in points if (prop := template_value_property(point)) is not None
                           and (point.identifier, prop) not in denied)
        return candidates, denied

    def templates(self):
        return self.window.project_templates | {item.name: item for item in list_templates(self.library)}

    def choose_points(self, device, candidates, entries):
        live = {entry.identifier: entry for entry in entries}
        dialog = QDialog(self.window)
        dialog.setWindowTitle("Select points to capture")
        dialog.resize(650, 540)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f"{device.name} ({device.instance})"))
        listing = QTableWidget(len(candidates), 3)
        listing.setHorizontalHeaderLabels(["Include", "Point", "Current value"])
        listing.setStyleSheet(f"QTableWidget::item {{ padding: {TREE_ITEM_PADDING}; }}")
        listing.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        listing.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        listing.setItemDelegateForColumn(0, TemplateTickDelegate(listing))
        listing.verticalHeader().hide()
        listing.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        listing.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        listing.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        listing.setColumnWidth(2, 190)
        ticks = []
        for row, point in enumerate(candidates):
            entry = live.get(point.identifier)
            tick = QTableWidgetItem()
            flags = Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
            tick.setFlags(flags | Qt.ItemFlag.ItemIsEnabled if entry is not None else Qt.ItemFlag.NoItemFlags)
            tick.setCheckState(Qt.CheckState.Unchecked)
            listing.setItem(row, 0, tick)
            label = point.label
            value = "Unavailable"
            if entry is not None:
                ticks.append((tick, entry))
                label = f"{entry.identifier.short} · {entry.point_name}"
                units = Property("", "", entry.setting.units).display_units
                value = f"{entry.setting.display_value} {units}".rstrip()
            tick.setData(Qt.ItemDataRole.AccessibleTextRole, f"Include {label}")
            for column, text in enumerate((label, value), 1):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if column == 2 and entry is not None:
                    item.setToolTip(entry.property_id.replace("-", " ").capitalize())
                listing.setItem(row, column, item)
        actions = QHBoxLayout()

        def set_all(state):
            for tick, _ in ticks:
                tick.setCheckState(state)

        for label, state in (("Select all", Qt.CheckState.Checked), ("Deselect all", Qt.CheckState.Unchecked)):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked, state=state: set_all(state))
            actions.addWidget(button)
        layout.addWidget(listing)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            return tuple(entry for tick, entry in ticks if tick.checkState() == Qt.CheckState.Checked)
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

        def remove_selected():
            selected = listing.currentItem()
            if selected is None:
                return
            name = selected.text()
            template = items[name]
            saved = name in library_items
            project_copy = window.project_templates.get(name) == template
            scope = "the library and the current project" if saved and project_copy else (
                "the library" if saved else "the current project"
            )
            answer = QMessageBox.question(
                dialog, "Remove template", f"Remove “{name}” from {scope}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            if saved:
                try:
                    remove_template(self.library, template)
                except (sqlite3.Error, OSError, ValueError) as error:
                    self.warn(str(error))
                    return
                del library_items[name]
            if project_copy:
                del window.project_templates[name]
                window.dirty = True
            if name in window.project_templates:
                items[name] = window.project_templates[name]
            else:
                del items[name]
                listing.takeItem(listing.row(selected))

        def choose(name):
            if name == "Import" or listing.currentItem() is not None:
                if name == "View template":
                    self.view_template(items[listing.currentItem().text()])
                    return
                action["name"] = name
                dialog.accept()

        for mode in ("View template", "Rename", "Remove", "Import", "Export", "Apply to selection"):
            button = QPushButton(mode)
            if mode == "Remove":
                button.setEnabled(False)
                listing.currentItemChanged.connect(lambda current, _previous, button=button: button.setEnabled(current is not None))
                button.clicked.connect(remove_selected)
            else:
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
                                   "Comparing template to live settings…",
                                   timeout=max(180, len(template.entries) * len(devices) * 3), completed=preview)

    def view_template(self, template):
        profile = template.profile
        rows = [(f"{entry.identifier.short} · {entry.point_name}",
                 entry.property_id.replace("-", " ").capitalize(), entry.setting.display_value, entry.setting.units)
                for entry in template.entries]
        self.table(template.name, ("Point", "Property", "Saved value", "Units"), rows,
                   note=f"Vendor {profile.vendor} · {profile.model} · Firmware {profile.firmware}")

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

    def store_template(self, template, *, replace_existing=False):
        try:
            put_template(self.library, template, replace=replace_existing)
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
                self.store_template(template, replace_existing=True)
        except (sqlite3.Error, OSError, ValueError) as error:
            self.warn(str(error))
        else:
            if replace_existing and template.name in self.window.project_templates:
                self.window.project_templates[template.name] = template
                self.window.dirty = True

    def warn(self, text):
        QMessageBox.information(self.window, APP_NAME, text)

    def table(self, title, columns, rows, *, note="", accept=None, fixed_columns=0, center_values=False, include_rows=False,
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

        ticks = []

        def grid(start, end):
            check_column = include_rows and start == 0
            table = QTableWidget(len(rows), end - start + check_column)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setHorizontalHeaderLabels(("Include", *columns[start:end]) if check_column else columns[start:end])
            table.verticalHeader().hide()
            table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            for i, row in enumerate(rows):
                if check_column:
                    tick = QTableWidgetItem()
                    tick.setCheckState(Qt.CheckState.Checked)
                    table.setItem(i, 0, tick)
                    ticks.append(tick)
                for j, cell in enumerate(row[start:end]):
                    item = QTableWidgetItem(str(cell))
                    if center_values and start + j > 0:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    table.setItem(i, j + check_column, item)
            table.resizeColumnsToContents()
            return table

        left = grid(0, fixed_columns or len(columns))
        if fixed_columns:
            right = grid(fixed_columns, len(columns))
            pinned_width = left.horizontalHeader().length() + 2 * left.frameWidth()
            left.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            left.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            right.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            left.verticalScrollBar().valueChanged.connect(right.verticalScrollBar().setValue)
            right.verticalScrollBar().valueChanged.connect(left.verticalScrollBar().setValue)
            compare = QSplitter(Qt.Orientation.Horizontal)
            compare.setChildrenCollapsible(False)
            compare.addWidget(left)
            compare.addWidget(right)
            compare.setStretchFactor(1, 1)
            left_width = min(pinned_width, dialog.width() - 180)
            compare.setSizes([left_width, dialog.width() - left_width])
            layout.addWidget(compare)
        else:
            layout.addWidget(left)
        buttons = QDialogButtonBox(dismiss)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        if accept is not None:
            write = buttons.addButton(accept, QDialogButtonBox.ButtonRole.AcceptRole)
            if include_rows:
                write.setEnabled(bool(ticks))
                left.itemChanged.connect(lambda _: write.setEnabled(
                    any(tick.checkState() == Qt.CheckState.Checked for tick in ticks)))
        layout.addWidget(buttons)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if include_rows:
            return tuple(index for index, tick in enumerate(ticks)
                         if accepted and tick.checkState() == Qt.CheckState.Checked)
        return accepted
