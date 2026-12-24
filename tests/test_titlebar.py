"""Exercise the Qt-only window frame without changing desktop settings."""
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QWindow
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow

from vpnx.ui.titlebar import QtWindowDecoration, TitleBar


class QtFrameTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication(["vpn-x-tests", "-platform", "offscreen"])
        window = self.window = QMainWindow(None, Qt.WindowType.FramelessWindowHint)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.hide)
        window.toggle_full_screen = window.showFullScreen
        window.title_bar = TitleBar(window)
        window.setMenuWidget(window.title_bar)
        window.setMinimumSize(200, 100)
        window.setGeometry(100, 100, 500, 300)
        self.frame = QtWindowDecoration(window)
        window.show()
        self.app.processEvents()

    def test_native_drag_resize_and_maximize(self):
        bar = self.window.title_bar
        self.assertFalse(bar.can_drag_at(bar.full_screen.geometry().center()))
        self.assertFalse(self.frame.mask().contains(QPoint(150, 120)))
        self.assertTrue(self.frame.mask().contains(QPoint(3, 100)))
        with (patch.object(QWindow, "startSystemMove", return_value=True) as move,
              patch.object(QWindow, "startSystemResize", return_value=True) as resize):
            QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(100, 20))
            QTest.mouseClick(self.frame, Qt.MouseButton.LeftButton, pos=QPoint(3, 4))
            move.assert_called_once()
            resize.assert_called_once_with(Qt.Edge.LeftEdge | Qt.Edge.TopEdge)
        for maximized in (True, False):
            QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(100, 20))
            self.app.processEvents()
            self.assertEqual(self.window.isMaximized(), maximized)
            self.assertEqual(self.frame.isHidden(), maximized)

    def test_resize_fallback_preserves_opposite_corner_at_minimum_size(self):
        original = self.window.geometry()
        with patch.object(QWindow, "startSystemResize", return_value=False):
            QTest.mousePress(self.frame, Qt.MouseButton.LeftButton, pos=QPoint(3, 4))
            QTest.mouseMove(self.frame, QPoint(420, 250))
            QTest.mouseRelease(self.frame, Qt.MouseButton.LeftButton, pos=QPoint(3, 4))
        self.assertEqual(self.window.geometry().bottomRight(), original.bottomRight())
        self.assertEqual(self.window.size(), self.window.minimumSize())
