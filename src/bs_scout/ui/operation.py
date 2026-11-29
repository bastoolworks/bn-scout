"""Run a cancellable asynchronous adapter operation outside the Qt UI thread."""

import asyncio
from threading import Lock

from PySide6.QtCore import QThread, Signal



class Operation(QThread):
    received = Signal(object)
    failed = Signal(str)
    progress = Signal(object)

    def __init__(self, operation, parent=None, *, timeout=10):
        super().__init__(parent)
        self.operation = operation
        self.timeout = timeout
        self.generation = 0
        self._lock = Lock()
        self._task = None
        self._cancelled = False

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            if self._task is not None:
                self._task.get_loop().call_soon_threadsafe(self._task.cancel)

    async def _run_operation(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._task = asyncio.create_task(
                self.operation(self.progress.emit)
            )
        try:
            async with asyncio.timeout(self.timeout):
                self.received.emit(await self._task)
        except asyncio.CancelledError:
            return
        except TimeoutError as error:
            self.failed.emit(str(error) or "The operation timed out.")
        except Exception as error:
            self.failed.emit(str(error) or type(error).__name__)
        finally:
            with self._lock:
                self._task = None

    def run(self) -> None:
        asyncio.run(self._run_operation())
