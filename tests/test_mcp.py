import asyncio
import os
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from ipaddress import IPv4Interface
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
from PySide6.QtCore import QObject, QSettings, QTimer, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from mcp import Client
from mcp.types import ElicitResult
from mcp.client.stdio import StdioServerParameters

from bn_scout import local_ipc
from bn_scout.bacnet.ip import IPConnection
from bn_scout.bacnet.reader import PointScan
from bn_scout.changes import Setting
from bn_scout.explorer import Device, ObjectIdentifier, Point, Property
from bn_scout.ui.ai_access import AIAccess
from bn_scout.ui.window import ExplorerWindow


TOOLS = {
    "list_points", "configure_and_monitor",
    "discover", "list_devices", "scan_points", "read_point", "job_status", "cancel_job", "list_errors",
    "check_reachability", "list_monitoring", "monitor_point", "remove_monitored_point", "read_trend",
    "list_templates", "read_template", "capture_template", "save_template", "compare_template",
    "propose_settings", "review_changes",
}


def check_tool_metadata(tools):
    assert {tool.name for tool in tools} == TOOLS
    reads = {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint}
    assert reads == {
        "list_devices", "list_points", "list_monitoring", "list_errors", "job_status",
        "read_trend", "list_templates", "read_template",
    }
    for tool in tools:
        if tool.name in reads:
            assert tool.annotations.open_world_hint is False


def test_packaged_mcp_advertises_tools():
    executable = os.environ.get("BN_SCOUT_MCP_TEST_EXE")
    if not executable:
        pytest.skip("This check runs against the extracted release package.")

    async def exercise():
        async with Client(StdioServerParameters(command=executable), mode="legacy") as client:
            tools = await client.list_tools()
            check_tool_metadata(tools.tools)

    asyncio.run(asyncio.wait_for(exercise(), 35))


def test_mcp_acknowledged_cancellation_takes_precedence_over_worker_error():
    class Job(QObject):
        finished = Signal()

    app = QApplication.instance() or QApplication([])
    access = AIAccess(None)
    job = Job()
    job.ai_id = "scan"
    job.ai_state = "failed"
    access.jobs[job.ai_id] = {"operation": "scan_points", "state": "cancelling", "error": "Read failed."}
    job.finished.connect(access.finished)
    job.finished.emit()
    assert access.job_status(job.ai_id) == {"operation": "scan_points", "state": "cancelled"}


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_stdio_mcp_uses_the_active_project_and_foreground_job_queue(tmp_path, monkeypatch, mode):
    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "mcp.ini"), QSettings.Format.IniFormat)
    device = Device(42, "Fixture FCU", (), "7", point_count=3)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))
    point = Point(ObjectIdentifier("analog-value", 1), "Setpoint", "")
    present = Property("Present value", 21.5, "°C", "present-value", "real")
    temperature = Point(ObjectIdentifier("analog-input", 7), "Temperature", "", present_value=present)
    output = Point(ObjectIdentifier("analog-output", 4), "AO4", "", present_value=present)
    slow_scan = Event()
    write_results_closed = Event()
    decisions = SimpleQueue()
    writes = []

    class AcceptedDialog:
        connection = IPConnection(IPv4Interface("192.0.2.5/24"), 47808)

        def __init__(self, _parent, _previous):
            pass

        def exec(self):
            return True

    class Adapter:
        label = "BACnet/IP"
        value = 21.5

        @asynccontextmanager
        async def client(self):
            yield self

        async def _multiple(self, _client, _device, _object, _properties):
            return {"vendor-identifier": 15, "model-name": "Fixture FCU", "firmware-revision": "1"}

        async def _read(self, _client, _device, _object, prop):
            assert prop == "object-name"
            return point.name

        async def read_across_links(self, devices, read):
            return tuple([await read(peer) for peer in devices])

        async def require_write_mode(self, _client, _target):
            pass

        async def read_setting(self, _client, target, *, fields=None):
            assert target.point.identifier == point.identifier
            return Setting(self.value, "real", "degrees-celsius")

        async def read_template_setting(self, client, target, expected, *, check_write_mode=True):
            return await self.read_setting(client, target)

        async def read_template_fields(self, _client, _target):
            return {"object-name": point.name}

        async def write_setting(self, _client, _target, setting):
            self.value = setting.value
            writes.append(setting.value)

        async def check_reachability(self, devices):
            return tuple((peer, True) for peer in devices)

        async def read_present_values(self, selection, publish):
            for index, _ in enumerate(selection):
                publish((index, Property("Present value", self.value, "°C", "present-value", "real")))

        async def discover(self, publish, *, publish_properties):
            publish(device)
            return (device,)

        async def scan_points(self, selected, publish, *, report_progress):
            assert (selected.instance, selected.address) == (device.instance, device.address)
            report_progress("inventory", 0, 3)
            while slow_scan.is_set():
                await asyncio.sleep(0.01)
            inventory = (point, temperature, output)
            for item in inventory:
                publish(item)
            report_progress("details", 3, 3)
            return PointScan(inventory, 3)

        async def read_properties(self, selected, requested):
            assert (selected.instance, selected.address, requested.identifier) == (
                device.instance, device.address, point.identifier,
            )
            return (Property("Object name", point.name, identifier="object-name"),
                    Property("Present value", 21.5, "°C", "present-value", "real"))

    with TemporaryDirectory(prefix="bn-scout-test-", dir="/tmp" if os.name != "nt" else None) as folder:
        address = "BN-Scout-test-" + uuid4().hex if os.name == "nt" else str(Path(folder) / "mcp.socket")
        monkeypatch.setattr(local_ipc, "endpoint", lambda: (Path(folder), address))
        script = (
            "import sys; from pathlib import Path; from bn_scout import local_ipc; "
            "local_ipc.endpoint = lambda: (Path(sys.argv[1]), sys.argv[2]); "
            "from bn_scout.mcp_server import main; main()"
        )
        transport = StdioServerParameters(command=sys.executable, args=["-c", script, folder, address])
        window = ExplorerWindow(settings=settings)
        adapter = window.live = Adapter()
        window.update_actions()
        access_width = window.ai_access_button.width()
        assert window.ai_access_button.text() == "AI Access Off"
        window.change_tools.library = tmp_path / "templates.sqlite3"

        def answer_preview():
            dialog = app.activeModalWidget()
            if dialog is None:
                return
            if dialog.windowTitle() == "Write results":
                dialog.accept()
                write_results_closed.set()
            elif dialog.windowTitle() == "Preview changes":
                try:
                    approve = decisions.get_nowait()
                except Empty:
                    return
                if approve:
                    next(button for button in dialog.findChildren(QPushButton) if button.text() == "Write changes").click()
                else:
                    dialog.reject()

        trust_requested, trust_enabled = Event(), Event()
        prompts = []

        async def confirm(_context, params):
            prompts.append(params.message)
            return ElicitResult(action="accept", content={"approve": decisions.get_nowait()})

        async def exercise():
            async with Client(transport, mode=mode, elicitation_callback=confirm) as client:
                tools = await client.list_tools()
                check_tool_metadata(tools.tools)

                async def call(tool, **arguments):
                    response = await client.call_tool(tool, arguments)
                    assert not response.is_error, response.content
                    return response.structured_content

                async def finish(job_id):
                    for _ in range(300):
                        result = await call("job_status", job_id=job_id)
                        if result["state"] not in {"running", "cancelling", "awaiting_approval"}:
                            return result
                        await asyncio.sleep(0.02)
                    raise AssertionError("Job did not finish")

                async def wait_for_write_results():
                    assert await asyncio.to_thread(write_results_closed.wait, 2)
                    write_results_closed.clear()

                assert (await client.call_tool("discover", {})).is_error
                enable_requested.set()
                while not enabled.is_set():
                    await asyncio.sleep(0.01)
                discovery = await call("discover")
                result = await finish(discovery["job_id"])
                assert result["state"] == "completed"
                assert result["items"][0]["address"] == "7"
                assert (await call("list_devices", limit=1))["items"][0]["instance"] == 42
                assert (await client.call_tool("scan_points", {"device_instance": 42, "address": "8"})).is_error
                target = {"device_instance": 42, "address": "7"}
                scan = await call("scan_points", **target)
                result = await finish(scan["job_id"])
                assert result["complete"] and result["items"][0]["object_type"] == "analog-value"
                inventory = await call("list_points", **target)
                assert {item["object_instance"] for item in inventory["items"]} == {1, 7, 4}
                assert inventory["next_offset"] is None
                point_target = dict(target, object_type="analog-value", object_instance=1)
                read = await call("read_point", **point_target)
                result = await finish(read["job_id"])
                assert result["state"] == "completed"
                assert result["items"][1]["value"] == 21.5
                assert (await call("list_errors"))["total"] == 0
                probe = await call("check_reachability", devices=[target])
                assert (await finish(probe["job_id"]))["items"][0]["reachable"] is True
                assert (await call("monitor_point", **point_target))["monitoring"]
                assert (await call("list_monitoring"))["total"] == 1
                for _ in range(30):
                    trend = await call("read_trend", **point_target)
                    if trend["items"]:
                        break
                    await asyncio.sleep(0.05)
                assert trend["items"][0]["value"] == 21.5
                assert not (await call("remove_monitored_point", **point_target))["monitoring"]

                capture = await call("capture_template", **target, name="Baseline",
                                     points=[{"object_type": "analog-value", "object_instance": 1}])
                draft = await finish(capture["job_id"])
                assert draft["items"][0]["setting"]["value"] == 21.5
                await call("save_template", **capture)
                assert (await call("list_templates"))["items"][0]["name"] == "Baseline"
                assert (await call("read_template", name="Baseline"))["items"][0]["property_id"] == "present-value"

                async def proposal():
                    return await call("propose_settings", changes=[
                        dict(point_target, property_id="present-value", value="22", units="degrees-celsius"),
                    ], source="Fixture manual, page 5")

                plan = await proposal()
                assert (await finish(plan["job_id"]))["items"][0]["new"]["value"] == 22
                assert (await call("review_changes", **plan))["state"] == "awaiting_approval"
                assert (await call("job_status", **plan))["state"] == "awaiting_approval"
                assert writes == []
                decisions.put(False)
                assert (await finish(plan["job_id"]))["state"] == "declined"
                assert writes == []

                point_id = {"object_type": "analog-value", "object_instance": 1}
                invalid = dict(target, points=[point_id, dict(point_id, object_instance=999)])
                assert (await client.call_tool("configure_and_monitor", invalid)).is_error
                assert (await call("list_monitoring"))["total"] == 0
                points = [point_id, {"object_type": "analog-input", "object_instance": 7},
                          {"object_type": "analog-output", "object_instance": 4}]
                async def combined(approve):
                    decisions.put(approve)
                    result = await call("configure_and_monitor", **target, points=[*points, point_id],
                                        changes=[dict(point_target, property_id="present-value", value="22")])
                    assert result["monitoring"] == 3
                    assert not result["pending"]
                    return result["settings"]

                assert (await combined(False))["state"] == "declined"
                assert writes == []
                outcome = await combined(True)
                assert outcome["operation"] == "apply_changes"
                assert outcome["items"][0]["outcome"] == "Verified"
                assert writes == [22]
                await wait_for_write_results()

                assert (await call("list_monitoring"))["total"] == 3
                for item in points:
                    await call("remove_monitored_point", **target, **item)
                comparison = await call("compare_template", name="Baseline", devices=[target])
                assert (await finish(comparison["job_id"]))["items"][0]["old"]["value"] == 22
                assert writes == [22]
                await call("review_changes", **comparison)
                decisions.put(True)
                assert (await finish(comparison["job_id"]))["items"][0]["outcome"] == "Verified"
                assert writes == [22, 21.5]
                await wait_for_write_results()

                plan = await proposal()
                await finish(plan["job_id"])
                adapter.value = 20.5
                await call("review_changes", **plan)
                decisions.put(True)
                assert (await finish(plan["job_id"]))["items"][0]["outcome"] == "Review again"
                assert writes == [22, 21.5]
                await wait_for_write_results()

                assert not prompts
                trust_requested.set()
                while not trust_enabled.is_set():
                    await asyncio.sleep(0.01)
                plan = await proposal()
                await finish(plan["job_id"])
                adapter.value = 20
                assert (await call("review_changes", **plan))["state"] == "running"
                assert (await finish(plan["job_id"]))["items"][0]["outcome"] == "Review again"
                assert writes == [22, 21.5]
                assert (await client.call_tool("review_changes", plan)).is_error
                result = await call("configure_and_monitor", **target, points=points,
                                    changes=[dict(point_target, property_id="present-value", value="22")])
                assert result["settings"]["items"][0]["outcome"] == "Verified"
                assert result["monitoring"] == 3
                assert writes == [22, 21.5, 22]
                comparison = await call("compare_template", name="Baseline", devices=[target])
                await finish(comparison["job_id"])
                await call("review_changes", **comparison)
                assert (await finish(comparison["job_id"]))["items"][0]["outcome"] == "Verified"
                assert writes == [22, 21.5, 22, 21.5]
                assert not prompts and not write_results_closed.is_set()

                slow_scan.set()
                running = await call("scan_points", **target)
                assert (await client.call_tool("discover", {})).is_error
                assert (await call("cancel_job", **running))["state"] == "cancelling"
                cancelled = await finish(running["job_id"])
                assert cancelled["state"] == "cancelled" and "error" not in cancelled, cancelled

        enable_requested, enabled = Event(), Event()
        dialog_timer = QTimer(window)
        dialog_timer.timeout.connect(answer_preview)
        dialog_timer.start(15)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, asyncio.wait_for(exercise(), 45))
            try:
                deadline = monotonic() + 47
                while not future.done() and monotonic() < deadline:
                    app.processEvents()
                    if enable_requested.is_set() and not enabled.is_set():
                        window.ai_access_button.click()
                        assert window.ai_access.endpoint.isListening()
                        assert window.ai_action.isChecked()
                        assert window.ai_access_button.text() == "AI Access On"
                        assert window.ai_access_button.width() == access_width
                        assert "Restart Codex or your AI app" in window.status.text()
                        enabled.set()
                    if trust_requested.is_set() and not trust_enabled.is_set():
                        assert not window.trust_agents.isChecked()
                        with monkeypatch.context() as patch:
                            patch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
                            window.trust_agents.trigger()
                        assert settings.value("ai/trust-writes", False, type=bool)
                        trust_enabled.set()
                    QTest.qWait(5)
                future.result(timeout=1)
                assert window.tree.topLevelItemCount() == 1
                assert window.selected_point() is None
                entry = tomllib.loads((codex_home / "config.toml").read_text())["mcp_servers"]["bn-scout"]
                assert entry == {"command": sys.executable, "args": ["-m", "bn_scout.mcp_server"]}
                window.disconnect_action.trigger()
                assert window.tree.topLevelItemCount() == 1
                assert window.trust_agents.isChecked()
                assert not window.ai_access.jobs
                assert not window.ai_access.endpoint.isListening()
                assert window.ai_access_button.isChecked() and not window.ai_access_button.isEnabled()
                assert window.ai_access_button.text() == "AI Access On"
                assert settings.value("ai/enabled", False, type=bool)
                window.clear_tree()
                standard_config = Path.home() / ".codex" / "config.toml"
                standard_config.unlink()
                window.connect_live(AcceptedDialog, lambda _connection: adapter, "ip")
                assert window.ai_access.endpoint.isListening()
                assert window.ai_access_button.isChecked() and window.ai_access_button.isEnabled()
                assert tomllib.loads(standard_config.read_text())["mcp_servers"]["bn-scout"] == entry
                assert "Restart Codex or your AI app" in window.status.text()
                window.ai_action.trigger()
                assert not window.ai_access_button.isChecked()
                assert window.ai_access_button.text() == "AI Access Off"
                assert window.ai_access_button.width() == access_width
                assert not window.ai_access.endpoint.isListening()
                assert not settings.value("ai/enabled", True, type=bool)
            finally:
                dialog_timer.stop()
                window.dirty = False
                window.close()
                app.processEvents()


def test_combined_request_returns_pending_job_without_repeating(monkeypatch):
    from bn_scout import mcp_server

    times = iter([0, 43])
    calls = []

    def request(operation, **parameters):
        calls.append(operation)
        if operation == "configure_and_monitor":
            return {"monitoring": 1, "job_id": "pending"}
        assert parameters == {"job_id": "pending", "limit": 100}
        return {"state": "awaiting_approval"}

    monkeypatch.setattr(mcp_server, "monotonic", lambda: next(times))
    monkeypatch.setattr(mcp_server, "request", request)
    result = asyncio.run(mcp_server.configure_and_monitor(
        42, "7", [{"object_type": "analog-value", "object_instance": 1}],
    ))
    assert calls == ["configure_and_monitor", "job_status"]
    assert result["pending"] and result["job_id"] == "pending"
    assert result["settings"]["state"] == "awaiting_approval"


def test_agent_trust_is_opt_in_persistent_and_revocable(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    path = str(tmp_path / "trust.ini")
    for phase in ("enable", "revoke", "check"):
        settings = QSettings(path, QSettings.Format.IniFormat)
        window = ExplorerWindow(settings=settings)
        try:
            assert window.trust_agents.isChecked() == (phase == "revoke")
            assert window.ai_access.trusted() == (phase == "revoke")
            assert not window.ai_access.endpoint.isListening()
            if phase == "enable":
                monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
                window.trust_agents.trigger()
                assert not window.ai_access.trusted() and not window.trust_agents.isChecked()
                monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
                window.trust_agents.trigger()
                assert window.ai_access.trusted()
            elif phase == "revoke":
                window.trust_agents.trigger()
                assert not window.ai_access.trusted()
        finally:
            window.close()
            app.processEvents()
