"""A widget that draws a QR code, with the quiet zone the scanners need, in black on white whatever the app theme."""

from __future__ import annotations

from typing import List

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from transferd_gui.pairing import qr_matrix

QUIET_MODULES = 4


class QrWidget(QWidget):
    def __init__(self, size: int = 240, parent=None) -> None:
        super().__init__(parent)
        self._rows: List[List[bool]] = []
        self._size = size
        self.setFixedSize(QSize(size, size))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setVisible(False)

    @property
    def has_code(self) -> bool:
        return bool(self._rows)

    @property
    def module_count(self) -> int:
        return len(self._rows)

    def set_text(self, text: str) -> None:
        self._rows = qr_matrix(text) if text else []
        self.setVisible(bool(self._rows))
        self.update()

    def clear(self) -> None:
        self.set_text("")

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("white"))
        if not self._rows:
            return
        total = len(self._rows) + 2 * QUIET_MODULES
        cell = self._size / total
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("black"))
        for y, row in enumerate(self._rows):
            for x, dark in enumerate(row):
                if dark:
                    painter.drawRect(QRectF((x + QUIET_MODULES) * cell, (y + QUIET_MODULES) * cell, cell + 0.5, cell + 0.5))
