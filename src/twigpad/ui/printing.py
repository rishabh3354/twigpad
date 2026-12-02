# SPDX-License-Identifier: GPL-3.0-or-later
"""Printing notes: a font size for paper that is separate from the editor's,
and one or two columns per page."""
from __future__ import annotations

from typing import Dict, Optional

from PyQt5.QtCore import QRectF, QSizeF, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import (
    QAbstractTextDocumentLayout, QColor, QFont, QImage, QPainter, QPalette, QPen, QTextDocument,
)
from PyQt5.QtPrintSupport import QPrintPreviewWidget
from PyQt5.QtWidgets import QComboBox, QDoubleSpinBox, QHBoxLayout, QLabel, QMainWindow, QToolBar, QWidget

from ..i18n import tr

MARGIN_CM = 1.5      # white space round the text, inside the printer's own margins
GAP_CM = 0.8         # space between two columns
COLUMN_CHOICES = (1, 2)
MIN_PT, MAX_PT = 5.0, 36.0


def make_document(html: str, font: QFont, images: Dict[str, bytes], image_scheme: str) -> QTextDocument:
    document = QTextDocument()
    document.setDefaultFont(font)
    for name, data in images.items():
        image = QImage()
        if image.loadFromData(data):
            document.addResource(QTextDocument.ImageResource, QUrl(f"{image_scheme}:{name}"), image)
    document.setHtml(html)
    return document


def render(printer, document: QTextDocument, columns: int = 1) -> int:
    """Paint ``document`` on ``printer`` in 1 or 2 columns per sheet, with a
    page number at the foot of each sheet. Returns the number of sheets."""
    columns = columns if columns in COLUMN_CHOICES else 1
    painter = QPainter()
    if not painter.begin(printer):
        return 0
    try:
        dpi_x, dpi_y = printer.logicalDpiX(), printer.logicalDpiY()
        margin_x, margin_y = MARGIN_CM / 2.54 * dpi_x, MARGIN_CM / 2.54 * dpi_y
        gap = GAP_CM / 2.54 * dpi_x if columns > 1 else 0.0
        page = printer.pageRect()          # the painter's origin is its top left
        area = QRectF(margin_x, margin_y, page.width() - 2 * margin_x, page.height() - 2 * margin_y)
        col_w = (area.width() - gap * (columns - 1)) / columns
        col_h = area.height()

        # Lay the text out for the printer, one "page" per column.
        document.documentLayout().setPaintDevice(printer)
        document.setDocumentMargin(0)
        document.setPageSize(QSizeF(col_w, col_h))
        pages = max(1, document.pageCount())
        sheets = (pages + columns - 1) // columns

        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette.setColor(QPalette.Text, Qt.black)   # black on paper, whatever the theme
        number_font = QFont(document.defaultFont())
        number_font.setPointSizeF(max(MIN_PT, number_font.pointSizeF() * 0.8))

        for sheet in range(sheets):
            if sheet:
                printer.newPage()
            for col in range(columns):
                index = sheet * columns + col
                if index >= pages:
                    break
                x = area.left() + col * (col_w + gap)
                clip = QRectF(0, index * col_h, col_w, col_h)
                painter.save()
                painter.translate(x, area.top() - index * col_h)
                painter.setClipRect(clip)
                ctx.clip = clip
                document.documentLayout().draw(painter, ctx)
                painter.restore()
            if columns > 1:
                painter.save()
                pen = QPen(QColor(170, 170, 170))
                pen.setWidthF(max(1.0, dpi_x / 150))
                painter.setPen(pen)
                for col in range(1, columns):
                    lx = area.left() + col * (col_w + gap) - gap / 2
                    painter.drawLine(int(lx), int(area.top()), int(lx), int(area.bottom()))
                painter.restore()
            painter.save()
            painter.setFont(number_font)
            painter.setPen(QColor(90, 90, 90))
            foot = QRectF(area.left(), area.bottom(), area.width(), margin_y)
            painter.drawText(foot, Qt.AlignCenter, str(sheet + 1))
            painter.restore()
        return sheets
    finally:
        painter.end()


class PrintOptions(QWidget):
    """"Font size" and "Columns" for a print preview window. ``changed``
    fires first (to remember the choice), then the preview is redrawn."""

    changed = pyqtSignal(float, int)

    def __init__(self, dialog: QWidget, size: float, columns: int):
        super().__init__(dialog)
        self.setObjectName("print-options")
        self.dialog = dialog
        box = QHBoxLayout(self)
        box.setContentsMargins(8, 4, 8, 4)
        self.size_box = QDoubleSpinBox(self)
        self.size_box.setObjectName("print-font-size")
        self.size_box.setRange(MIN_PT, MAX_PT)
        self.size_box.setDecimals(1)
        self.size_box.setSingleStep(0.5)
        self.size_box.setSuffix(" pt")
        self.size_box.setValue(size)
        self.size_box.setKeyboardTracking(False)   # update when typing is done, not on every digit
        size_label = QLabel(tr("Font size:"), self)
        size_label.setBuddy(self.size_box)
        self.columns_box = QComboBox(self)
        self.columns_box.setObjectName("print-columns")
        for n in COLUMN_CHOICES:
            self.columns_box.addItem(tr("One") if n == 1 else tr("Two"), n)
        self.columns_box.setCurrentIndex(max(0, self.columns_box.findData(columns)))
        cols_label = QLabel(tr("Columns:"), self)
        cols_label.setBuddy(self.columns_box)
        self.size_box.valueChanged.connect(self._on_change)
        self.columns_box.currentIndexChanged.connect(self._on_change)
        for widget in (size_label, self.size_box):
            box.addWidget(widget)
        box.addSpacing(16)
        box.addWidget(cols_label)
        box.addWidget(self.columns_box)
        box.addStretch(1)

    def _on_change(self, *_args) -> None:
        self.changed.emit(self.size_box.value(), self.columns_box.currentData())
        preview = self.dialog.findChild(QPrintPreviewWidget)
        if preview is not None:
            preview.updatePreview()


def add_options(dialog: QWidget, size: float, columns: int) -> Optional[PrintOptions]:
    """Put a PrintOptions row under a print preview window's toolbar.
    Returns it, or None when the window has no layout to put it in."""
    layout = dialog.layout()
    inner = dialog.findChild(QMainWindow)
    if inner is None and layout is None:
        return None
    options = PrintOptions(dialog, size, columns)
    if inner is not None:
        # The preview keeps its toolbar in a main window inside the dialog:
        # the options go on a second toolbar row under it.
        bar = QToolBar(tr("Print Options"), inner)
        bar.setObjectName("print-options-bar")
        bar.setMovable(False)
        bar.addWidget(options)
        inner.addToolBarBreak(Qt.TopToolBarArea)
        inner.addToolBar(Qt.TopToolBarArea, bar)
    elif hasattr(layout, "insertWidget"):
        layout.insertWidget(0, options)
    else:
        layout.addWidget(options)
    return options
