"""Expose commissioning operations on the active explorer project."""

import sqlite3
from dataclasses import asdict
from functools import partial
from math import isfinite
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Slot
from PySide6.QtWidgets import QApplication

from bn_scout.bacnet.reader import DeviceProperties
from bn_scout.changes import Target, plan_settings, validate_point_write
from bn_scout.explorer import Device, ObjectIdentifier
from bn_scout.local_ipc import LocalEndpoint
from bn_scout.templates import Template, compare_template, make_template, transferable


def device_data(device):
    return {"instance": device.instance, "address": device.address, "name": device.name,
            "point_count": device.point_count, "last_seen": device.last_seen}


def property_data(prop):
    row = asdict(prop)
    if isinstance(prop.value, float) and not isfinite(prop.value):
        row["value"] = str(prop.value)
    return row


def point_data(point):
    return {"object_type": point.identifier.object_type, "object_instance": point.identifier.instance,
            "name": point.name, "description": point.description,
            "present_value": property_data(point.present_value) if point.present_value is not None else None}


def change_data(change):
    target = change.target
    return {"device": device_data(target.device), "point": point_data(target.point),
            "property_id": target.property_id, "priority": target.priority,
            "old": asdict(change.old), "new": asdict(change.new),
            "changed": change.old.value != change.new.value}


def page(rows, offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Use an offset of 0 or more and a page size from 1 to 100.")
    return {"items": rows[offset:offset + limit], "total": len(rows),
            "next_offset": offset + limit if offset + limit < len(rows) else None}


class AIAccess(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.endpoint = LocalEndpoint(self.request, self)
        self.jobs = {}
        self.drafts = {}
        self.proposals = {}
        self.operations = {
            "discover": self.discover, "list_devices": self.list_devices, "scan_points": self.scan_points,
            "list_points": self.list_points, "configure_and_monitor": self.configure_and_monitor,
            "read_point": self.read_point, "job_status": self.job_status, "cancel_job": self.cancel_job,
            "list_errors": self.list_errors, "check_reachability": self.check_reachability,
            "list_monitoring": self.list_monitoring, "monitor_point": self.monitor_point,
            "remove_monitored_point": self.remove_monitored_point, "read_trend": self.read_trend,
            "list_templates": self.list_templates, "read_template": self.read_template,
            "capture_template": self.capture_template, "save_template": self.save_template,
            "compare_template": self.compare_template, "propose_settings": self.propose_settings,
            "review_changes": self.review_changes,
        }

    def request(self, message):
        operation = message.pop("operation", None)
        if not isinstance(operation, str) or operation not in self.operations:
            raise ValueError("BN-Scout does not offer that operation.")
        if operation != "job_status" and QApplication.activeModalWidget() is not None:
            raise ValueError("Finish the open BN-Scout dialog first.")
        return self.operations[operation](**message)

    def reset(self):
        self.jobs.clear()
        self.drafts.clear()
        self.proposals.clear()

    def stop(self):
        job = self.window.job
        if getattr(job, "ai_id", None) in self.jobs and not job.writing and self.jobs[job.ai_id]["state"] == "running":
            self.window.cancel_read()
        self.endpoint.stop()
        self.reset()

    def require_connection(self):
        if self.window.live is None:
            raise ValueError("Connect to BACnet in BN-Scout first.")
        if self.window.job is not None:
            raise ValueError("BN-Scout is busy. Wait for the current operation to finish.")

    def root(self, device_instance, address):
        if type(device_instance) is not int or not 0 <= device_instance < 4194303:
            raise ValueError("Specify a valid BACnet device instance.")
        if not isinstance(address, str):
            raise ValueError("Use the device address returned by discovery or list_devices.")
        root = self.window.devices.get((device_instance, address))
        if root is None:
            raise ValueError("The device and address were not found in the active project.")
        return root

    def discover(self):
        self.require_connection()
        job = self.window.discover(on_start=partial(self.watch, "discover"))
        return {"job_id": job.ai_id}

    def list_devices(self, offset=0, limit=50):
        rows = [dict(device_data(self.window.device_for(root)), status=root.text(1))
                for root in self.window.devices.values()]
        return page(rows, offset, limit)

    def list_points(self, device_instance, address, offset=0, limit=100):
        points = self.window.points_for(self.root(device_instance, address))
        result = page(points, offset, limit)
        result["items"] = [point_data(point) for point in result["items"]]
        return result

    def scan_points(self, device_instance, address):
        self.require_connection()
        root = self.root(device_instance, address)
        job = self.window.scan_points_for(root, on_start=partial(self.watch, "scan_points"))
        return {"job_id": job.ai_id}

    def read_point(self, device_instance, address, object_type, object_instance):
        self.require_connection()
        device, point = self.point(device_instance, address, object_type, object_instance)
        adapter = self.window.live
        job = self.window.start_operation(
            "mcp-read", lambda _publish: adapter.read_properties(device, point),
            f"Reading {point.label} from {device.name}…", timeout=45,
            completed=lambda result: self.cache_read(device, point, result),
            on_start=partial(self.watch, "read_point"),
        )
        return {"job_id": job.ai_id}

    def point(self, device_instance, address, object_type, object_instance):
        root = self.root(device_instance, address)
        if not isinstance(object_type, str) or type(object_instance) is not int:
            raise ValueError("Use the object type and instance returned by scan_points.")
        point = self.window.point_for(
            self.window.point_item(root, ObjectIdentifier(object_type, object_instance))
        )
        if point is None:
            raise ValueError("The point was not found. Scan this device's points first.")
        return self.window.device_for(root), point

    def start_job(self, operation, work, message, timeout=180, *, kind="custom", completed=None, progress=None):
        job = self.window.start_operation(kind, work, message, timeout=timeout, completed=completed,
                                          progress=progress, on_start=partial(self.watch, operation))
        return {"job_id": job.ai_id}

    def list_errors(self, offset=0, limit=50):
        return page([{"message": error} for error in self.window.errors_pane.errors.values()], offset, limit)

    def targets(self, devices):
        if not isinstance(devices, list) or not 1 <= len(devices) <= 32:
            raise ValueError("Select between 1 and 32 discovered devices.")
        roots = (self.root(row["device_instance"], row["address"]) for row in devices)
        return tuple(dict.fromkeys(self.window.device_for(root) for root in roots))

    def check_reachability(self, devices):
        self.require_connection()
        targets = self.targets(devices)
        adapter = self.window.live

        def complete(results):
            for device, online in results:
                self.window.apply_status_result(device, online)

        return self.start_job("check_reachability", lambda _: adapter.check_reachability(targets),
                              "Checking BACnet device reachability…", completed=complete,
                              timeout=max(90, len(targets) * 25))

    def list_monitoring(self, offset=0, limit=50):
        rows = [{"device": device_data(entry.device), **point_data(entry.point),
                 "display_value": entry.value.text(), "samples": len(entry.history)}
                for entry in self.window.monitoring.entries.values()]
        return page(rows, offset, limit)

    def monitor_point(self, device_instance, address, object_type, object_instance):
        self.configure_and_monitor(device_instance, address, [
            {"object_type": object_type, "object_instance": object_instance},
        ])
        return {"monitoring": True}

    def configure_and_monitor(self, device_instance, address, points, changes=None, source=""):
        self.require_connection()
        if not isinstance(points, list) or not 1 <= len(points) <= 100:
            raise ValueError("Select between 1 and 100 points for monitoring.")
        if self.window.monitoring_adapter() is None:
            raise ValueError("Monitoring is unavailable on the active connection.")
        entries = {}
        for row in points:
            device, point = self.point(device_instance, address, row["object_type"], row["object_instance"])
            present = self.window.monitored_present_value(point)
            if present is None:
                raise ValueError(f"Read the Present Value of {point.label} before adding it to monitoring.")
            entries[point.identifier] = (Target(device, point, "present-value"), present)

        result = {"monitoring": len(entries)}
        if changes:
            if any((row["device_instance"], row["address"]) != (device_instance, address) for row in changes):
                raise ValueError("Use the same device for monitoring and settings.")
            result.update(self.propose_settings(changes, source))
            self.jobs[result["job_id"]]["auto_review"] = True
        self.window.add_monitored_points(tuple(entries.values()))
        return result

    def monitor_entry(self, device_instance, address, object_type, object_instance):
        device, point = self.point(device_instance, address, object_type, object_instance)
        entry = self.window.monitoring.entries.get(self.window.monitoring.key(device, point))
        if entry is None:
            raise ValueError("The point is not being monitored.")
        return entry

    def remove_monitored_point(self, device_instance, address, object_type, object_instance):
        entry = self.monitor_entry(device_instance, address, object_type, object_instance)
        self.window.monitoring.remove(entry)
        return {"monitoring": False}

    def read_trend(self, device_instance, address, object_type, object_instance, offset=0, limit=50):
        entry = self.monitor_entry(device_instance, address, object_type, object_instance)
        return page([asdict(sample) for sample in entry.history], offset, limit)

    def templates(self):
        try:
            return self.window.change_tools.templates()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as error:
            raise ValueError(f"Could not read the template library. {error}") from error

    def list_templates(self, offset=0, limit=50):
        rows = [{"name": name, "profile": asdict(template.profile), "entries": len(template.entries)}
                for name, template in sorted(self.templates().items())]
        return page(rows, offset, limit)

    def template(self, name):
        template = self.templates().get(name)
        if template is None:
            raise ValueError("No saved template with that name was found.")
        return template

    def read_template(self, name, offset=0, limit=50):
        template = self.template(name)
        return {"name": template.name, "profile": asdict(template.profile),
                **page(list(template.data()["entries"]), offset, limit)}

    def capture_template(self, device_instance, address, name, points=None):
        self.require_connection()
        root = self.root(device_instance, address)
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("Enter a template name of up to 200 characters.")
        device = self.window.device_for(root)
        inventory = self.window.points_for(root)
        if (device.instance, device.address) in self.window.partial_inventories or not inventory:
            raise ValueError("Scan the device's complete point inventory before capturing a template.")
        candidates, denied = self.window.change_tools.capture_candidates(device, inventory)
        if points is not None:
            requested = {ObjectIdentifier(row["object_type"], row["object_instance"]) for row in points}
            candidates = tuple(point for point in candidates if point.identifier in requested)
            if {point.identifier for point in candidates} != requested:
                raise ValueError("Some requested points were not found or cannot be captured.")
        if not candidates:
            raise ValueError("No eligible points were selected.")
        return self.start_job("capture_template",
                              partial(make_template, self.window.live, device, candidates, name.strip(), denied=denied),
                              "Reading live template values…", max(180, len(candidates) * 15),
                              kind="template-capture", completed=lambda _: None)

    def save_template(self, job_id):
        record = self.current_job(job_id)
        if self.window.job is not None or record["state"] != "completed" or job_id not in self.drafts:
            raise ValueError("Wait for the template capture to finish before saving.")
        draft = self.drafts[job_id]
        if not draft.entries:
            raise ValueError("The draft contains no transferable settings.")
        if draft.name in self.templates():
            raise ValueError("A template already uses that name.")
        template = Template.load(draft.data())
        self.window.project_templates[template.name] = template
        self.window.dirty = True
        del self.drafts[job_id]
        return {"name": template.name, "entries": len(template.entries), "saved_to": "active project"}

    def compare_template(self, name, devices):
        self.require_connection()
        template = self.template(name)
        targets = self.targets(devices)
        job = self.start_job("compare_template", partial(compare_template, self.window.live, template, targets),
                             "Comparing template to live settings…", max(180, len(template.entries) * len(targets) * 3),
                             completed=lambda _: None)
        self.proposals[job["job_id"]] = (template, f"AI proposal from template {template.name}")
        return job

    def propose_settings(self, changes, source=""):
        self.require_connection()
        if not isinstance(changes, list) or not 1 <= len(changes) <= 100:
            raise ValueError("Propose between 1 and 100 settings at a time.")
        if not isinstance(source, str) or len(source) > 500:
            raise ValueError("Use a source reference of up to 500 characters.")
        requests = []
        seen = set()
        for row in changes:
            device, point = self.point(row["device_instance"], row["address"], row["object_type"], row["object_instance"])
            prop, priority, value = row["property_id"], row.get("priority"), row["value"]
            units = row.get("units")
            if point.identifier.object_type == "device" or not point.name_known:
                raise ValueError("Use a named point from the inventory.")
            output = point.identifier.object_type in {"analog-output", "binary-output", "multi-state-output"}
            if (prop != "description" and not transferable(point.identifier.object_type, prop)
                    and not (output and prop in {"present-value", "relinquish-default"})):
                raise ValueError("This point property cannot be proposed through AI.")
            if priority is not None and (type(priority) is not int or not 1 <= priority <= 16 or prop != "present-value"):
                raise ValueError("Priority must be from 1 to 16 and used with Present Value.")
            if not (isinstance(value, str) or value is None and priority is not None):
                raise ValueError("Specify a value as text, or null to relinquish an explicit priority.")
            if units is not None and not isinstance(units, str):
                raise ValueError("Specify units as text.")
            key = device.instance, device.address, point.identifier, prop
            if key in seen or key in self.window.read_only_properties:
                raise ValueError("The proposal contains a repeated or read-only property.")
            seen.add(key)
            requests.append((Target(device, point, prop, priority), value, units))
        job = self.start_job("propose_settings", partial(plan_settings, self.window.live, requests),
                             "Checking proposed point settings…", len(requests) * 15 + 45, completed=lambda _: None)
        self.proposals[job["job_id"]] = (None, f"AI proposal\n{source}".rstrip())
        return job

    def review_changes(self, job_id):
        self.require_connection()
        record = self.current_job(job_id)
        if record["state"] != "completed" or job_id not in self.proposals or "changes" not in record:
            raise ValueError("There is no pending proposal to review.")
        if not any(change.new.value != change.old.value for change in record["changes"]):
            raise ValueError("The proposal has no applicable changes.")
        if record["blocked"] and self.trusted():
            raise ValueError("Resolve blocked settings before applying this proposal.")
        self.queue_review(job_id, record)
        return {"job_id": job_id, "state": record["state"]}

    def queue_review(self, job_id, record):
        record["state"] = "running" if self.trusted() else "awaiting_approval"
        QTimer.singleShot(0, partial(self.open_review, job_id))

    def trusted(self):
        return self.window.settings.value("ai/trust-writes", False, type=bool)

    def open_review(self, job_id):
        record = self.jobs.get(job_id)
        if record is None or job_id not in self.proposals or record["state"] not in {"running", "awaiting_approval"}:
            return
        if self.window.job is not None or QApplication.activeModalWidget() is not None:
            record["state"] = "completed"
            return
        template, note = self.proposals.pop(job_id)
        if record["state"] == "running" and self.trusted() and not record["blocked"]:
            changed = tuple(c for c in record["changes"] if c.old.value != c.new.value)
            self.window.change_tools.apply_changes(
                changed, template, show_results=False, validate=partial(validate_point_write, self.window.live),
                on_start=partial(self.watch, "apply_changes", job_id=job_id),
            )
            return
        record["state"] = "awaiting_approval"
        job = self.window.change_tools.confirm_changes(
            record["changes"], record["blocked"], template, review_note=note,
            validate=partial(validate_point_write, self.window.live),
            on_start=partial(self.watch, "apply_changes", job_id=job_id),
        )
        if job is None:
            record["state"] = "declined"

    def cache_read(self, device, point, result):
        self.window.cache_point_properties(device, point, result)
        current = self.window.tree.currentItem()
        if self.window.selected_device() and self.window.selected_point() and (
            self.window.selected_device().address, self.window.selected_device().instance,
            self.window.selected_point().identifier
        ) == (device.address, device.instance, point.identifier):
            self.window.selection_changed(current, None, auto_read=False)

    def watch(self, kind, job, *, job_id=None):
        if job_id is None and len(self.jobs) >= 16:
            oldest = next(iter(self.jobs))
            self.jobs.pop(oldest)
            self.drafts.pop(oldest, None)
            self.proposals.pop(oldest, None)
        job.ai_id = job_id or uuid4().hex
        self.jobs[job.ai_id] = {"operation": kind, "state": "running"}
        job.progress.connect(self.progress)
        job.received.connect(self.received)
        job.failed.connect(self.failed)
        job.finished.connect(self.finished)

    def current_job(self, job_id):
        if not isinstance(job_id, str) or job_id not in self.jobs:
            raise ValueError("Unknown job in the active project.")
        return self.jobs[job_id]

    def job_status(self, job_id, offset=0, limit=50):
        record = dict(self.current_job(job_id))
        record.pop("changes", None)
        if "items" in record:
            record.update(page(record.pop("items"), offset, limit))
        return record

    def cancel_job(self, job_id):
        record = self.current_job(job_id)
        job = self.window.job
        if getattr(job, "ai_id", None) != job_id or record["state"] != "running":
            raise ValueError("This AI job is no longer running.")
        if job.writing:
            raise ValueError("An approved write must finish verification.")
        record["state"] = "cancelling"
        self.window.cancel_read()
        return {"state": "cancelling"}

    def record_for_sender(self):
        job = self.sender()
        if job.generation == self.window.generation:
            return self.jobs.get(job.ai_id)
        return None

    @Slot(object)
    def progress(self, event):
        record = self.record_for_sender()
        if record is None:
            return
        if record["operation"] == "scan_points" and isinstance(event, tuple):
            phase, done, total = event
            record["progress"] = {"phase": phase, "completed": done, "total": total}
        elif record["operation"] == "discover":
            if isinstance(event, DeviceProperties):
                record["progress"] = {"phase": "reading_device_properties"}
            elif isinstance(event, Device):
                record["progress"] = {"phase": "discovering_devices"}
        elif record["operation"] in {"capture_template", "propose_settings"}:
            done, total = event
            record["progress"] = {"completed": done, "total": total}
        elif record["operation"] == "compare_template":
            record["progress"] = {"last_device": event}
        elif record["operation"] == "apply_changes":
            progress = record.setdefault("progress", {"processed": 0})
            progress["processed"] += 1

    @Slot(object)
    def received(self, result):
        record = self.record_for_sender()
        if record is None:
            return
        kind = record["operation"]
        if kind == "discover":
            record["items"] = [device_data(device) for device in result]
        elif kind == "scan_points":
            record.update(complete=result.complete, expected=result.expected,
                          items=[point_data(point) for point in result.points])
        elif kind == "capture_template":
            draft, skipped = result
            self.drafts[self.sender().ai_id] = draft
            record.update(name=draft.name, profile=asdict(draft.profile), skipped=skipped,
                          items=list(draft.data()["entries"]))
        elif kind in {"compare_template", "propose_settings"}:
            changes, blocked = result
            record.update(changes=changes, blocked=blocked, items=[change_data(change) for change in changes])
        elif kind == "apply_changes":
            record["items"] = [dict(change_data(row.change), outcome=row.state, detail=row.detail,
                                    actual=asdict(row.actual) if row.actual is not None else None,
                                    effective=asdict(row.effective) if row.effective is not None else None)
                               for row in result]
        elif kind == "check_reachability":
            record["items"] = [dict(device_data(device), reachable=online) for device, online in result]
        else:
            record["items"] = [property_data(prop) for prop in result]
        self.sender().ai_state = "completed"

    @Slot(str)
    def failed(self, message):
        record = self.record_for_sender()
        if record is not None:
            record["error"] = message
            self.sender().ai_state = "failed"

    @Slot()
    def finished(self):
        job = self.sender()
        record = self.jobs.get(job.ai_id)
        if record is None:
            return
        if record["state"] == "cancelling":
            record["state"] = "cancelled"
            record.pop("error", None)
            record.pop("items", None)
        elif record["state"] == "running":
            record["state"] = getattr(job, "ai_state", "cancelled")
            if (record.pop("auto_review", False) and record["state"] == "completed"
                    and not record["blocked"] and any(row["changed"] for row in record["items"])):
                self.queue_review(job.ai_id, record)
