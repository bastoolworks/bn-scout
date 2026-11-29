"""Progress indicator with a moving segment when the scan size is unknown."""

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import QProgressBar


class ScanProgress(QProgressBar):
    def __init__(self):
        super().__init__()
        self.setAccessibleName("BACnet scan progress")
        self._phase = 0
        self._animation = QTimer(self)
        self._animation.setInterval(35)
        self._animation.timeout.connect(self._advance)

    def reset_scan(self):
        self._phase = 0
        self.setTextVisible(False)
        self.setRange(0, 0)
        if self.isVisible():
            self._animation.start()

    def set_work(self, completed, total):
        if total <= 0:
            return
        self._animation.stop()
        self.setRange(0, total)
        self.setValue(completed)
        self.setTextVisible(True)

    def _advance(self):
        self._phase = (self._phase + 1) % 48
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self.maximum() == 0:
            self._animation.start()

    def hideEvent(self, event):
        self._animation.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        track = self.rect().adjusted(1, 1, -1, -1)
        palette = self.palette()
        painter.fillRect(track, palette.color(QPalette.ColorRole.Base))
        painter.setPen(palette.color(QPalette.ColorRole.Mid))
        painter.drawRect(track.adjusted(0, 0, -1, -1))
        inside = track.adjusted(2, 2, -2, -2)
        fill = palette.color(QPalette.ColorRole.Highlight)
        fill.setAlphaF(0.32)
        if self.maximum() == 0:
            segment = max(1, inside.width() // 4)
            offset = round((inside.width() - segment) * min(self._phase, 48 - self._phase) / 24)
            painter.fillRect(QRect(inside.x() + offset, inside.y(), segment, inside.height()), fill)
        else:
            width = round(inside.width() * self.value() / self.maximum())
            painter.fillRect(QRect(inside.x(), inside.y(), width, inside.height()), fill)
            painter.setPen(palette.color(QPalette.ColorRole.Text))
            painter.drawText(inside.adjusted(0, 0, -5, 0),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.text())
