"""Shared explorer rows and the individual-values control."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPainterPath, QPen, QPixmap

from bn_scout.changes import property_units


def selected_value(prop):
    return prop.state_number if prop.state_labels else prop.value


def common_entries(columns):
    """Intersect by BACnet property (or point key) and compatible units and states."""
    for key in columns[0]:
        if any(key not in column for column in columns[1:]):
            continue
        entries = tuple(column[key] for column in columns)
        props = [prop for _, prop in entries]
        first = props[0]
        if any((property_units(prop.units), prop.states, prop.state_text)
               != (property_units(first.units), first.states, first.state_text) for prop in props[1:]):
            continue
        if first.identifier == "units" and any(
            property_units(str(prop.value)) != property_units(str(first.value)) for prop in props[1:]
        ):
            continue
        yield entries


def eye_icon(color):
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(color, 1.4))
    outline = QPainterPath(QPointF(1.5, 8))
    outline.quadTo(8, 0, 14.5, 8)
    outline.quadTo(8, 16, 1.5, 8)
    painter.drawPath(outline)
    painter.drawEllipse(QRectF(6, 6, 4, 4))
    painter.end()
    return QIcon(pixmap)
