"""Private, per-user request transport between BN-Scout and its MCP helper."""

import json
import os
import stat
from hashlib import sha256
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QLockFile, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket


MAX_REQUEST = 16_384
MAX_RESPONSE = 2_097_152


def endpoint():
    if os.name == "nt":
        home = Path.home()
        directory = home / "AppData" / "Local" / "BN-Scout"
        account = sha256(str(home).casefold().encode()).hexdigest()[:24]
        name = f"BN-Scout-MCP-{account}"
    else:
        directory = Path("/tmp") / f"bn-scout-{os.getuid()}"
        name = str(directory / "mcp.socket")
    return directory, name


def encode(message):
    return json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b"\n"


class LocalEndpoint(QLocalServer):
    def __init__(self, request, parent=None):
        super().__init__(parent)
        self.request = request
        self.lock = None
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.setMaxPendingConnections(8)
        self.newConnection.connect(self.accept_clients)

    def start(self):
        if self.isListening():
            return
        directory, name = endpoint()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError("BN-Scout cannot use its private local directory.")
        lock = QLockFile(str(directory / "mcp.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise OSError("Another BN-Scout window already has AI access enabled.")
        if os.name != "nt":
            self.removeServer(name)
        if not self.listen(name):
            lock.unlock()
            raise OSError(self.errorString())
        self.lock = lock

    def stop(self):
        self.close()
        for socket in self.findChildren(QLocalSocket):
            socket.abort()
        if self.lock is not None:
            self.lock.unlock()
            self.lock = None

    def accept_clients(self):
        while self.hasPendingConnections():
            socket = self.nextPendingConnection()
            socket.setReadBufferSize(MAX_REQUEST + 1)
            socket.disconnected.connect(socket.deleteLater)
            timer = QTimer(socket)
            timer.setSingleShot(True)
            timer.timeout.connect(socket.abort)
            timer.start(5000)
            socket.readyRead.connect(lambda socket=socket: self.receive(socket))
            self.receive(socket)

    def receive(self, socket):
        if not self.isListening() or socket.bytesAvailable() > MAX_REQUEST:
            socket.abort()
            return
        if not socket.canReadLine():
            return
        try:
            message = json.loads(bytes(socket.readLine(MAX_REQUEST + 1)))
            if not isinstance(message, dict):
                raise ValueError("Invalid local request.")
            reply = encode({"result": self.request(message)})
            if len(reply) > MAX_RESPONSE:
                raise ValueError("The result is too large. Request a smaller page.")
        except (ValueError, TypeError, KeyError) as error:
            reply = encode({"error": str(error)})
        socket.write(reply)
        socket.disconnectFromServer()


def call(operation, **parameters):
    _, name = endpoint()
    socket = QLocalSocket()
    socket.setReadBufferSize(MAX_RESPONSE + 1)
    socket.connectToServer(name)
    try:
        if not socket.waitForConnected(1200):
            error = socket.error()
            if error == QLocalSocket.LocalSocketError.SocketAccessError:
                raise ValueError(
                    "This process is not allowed to connect to BN-Scout's local socket. "
                    "In Codex, use the configured BN-Scout MCP tools directly."
                )
            if error in (QLocalSocket.LocalSocketError.ServerNotFoundError,
                         QLocalSocket.LocalSocketError.ConnectionRefusedError):
                raise ValueError("Open BN-Scout, connect to BACnet, and turn on AI Access next to Connected.")
            raise ValueError(f"Could not connect to BN-Scout's local socket. {socket.errorString()}")
        request = encode({"operation": operation, **parameters})
        if len(request) > MAX_REQUEST:
            raise ValueError("The request is too large.")
        socket.write(request)
        socket.flush()
        deadline = monotonic() + 3
        while not socket.canReadLine():
            if socket.bytesAvailable() > MAX_RESPONSE:
                raise ValueError("BN-Scout returned an oversized reply.")
            remaining = int((deadline - monotonic()) * 1000)
            if remaining <= 0 or not socket.waitForReadyRead(remaining):
                if not socket.canReadLine():
                    raise ValueError("BN-Scout did not reply. Check that the app is responsive.")
        response = json.loads(bytes(socket.readLine(MAX_RESPONSE + 1)))
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]
    finally:
        socket.abort()
