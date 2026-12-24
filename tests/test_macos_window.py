"""Exercise the macOS window lifecycle without starting the proxy or a native tray."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from vpnx.app import Window


@unittest.skipUnless(sys.platform == "darwin", "macOS application lifecycle")
class MacWindowTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication(["vpn-x-tests", "-platform", "offscreen"])
        self.addCleanup(self.app.setQuitOnLastWindowClosed, self.app.quitOnLastWindowClosed())
        self.app.setQuitOnLastWindowClosed(False)
        folder = self.enterContext(TemporaryDirectory())
        window = self.window = Window(Path(folder), start_background=False)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.hide)
        window.timer.start()
        window.show()
        window.setup_mac_menus(self.app)
        self.addCleanup(window.mac_menu_bar.deleteLater)
        self.addCleanup(self.app.applicationStateChanged.disconnect, window.mac_activation)
        self.app.processEvents()

    def test_dock_reopen_with_repeated_activation_and_minimize(self):
        window = self.window
        activate = self.app.applicationStateChanged.emit
        with patch.object(window, "show_window", wraps=window.show_window) as show:
            activate(Qt.ApplicationState.ApplicationActive)
            show.assert_not_called()
            self.assertTrue(window.close())
            self.assertTrue(window.isHidden())
            self.assertTrue(window.timer.isActive())
            self.assertTrue(window.events_timer.isActive())
            activate(Qt.ApplicationState.ApplicationInactive)
            self.assertTrue(window.isHidden())
            activate(Qt.ApplicationState.ApplicationActive)
            self.assertTrue(window.isVisible())
            show.assert_called_once()
            window.showMinimized()
            self.assertTrue(window.isMinimized())
            activate(Qt.ApplicationState.ApplicationActive)
            self.assertFalse(window.isMinimized())
            self.assertTrue(window.isVisible())
            window.close()
            window.exit_action = "quit"
            activate(Qt.ApplicationState.ApplicationActive)
            self.assertTrue(window.isHidden())

    def test_window_menu_reopens_and_quit_action_uses_normal_shutdown(self):
        window = self.window
        self.assertIsNone(window.mac_menu_bar.parent())
        menu = window.mac_menu_bar.actions()[0].menu()
        reopen, quit_app = menu.actions()
        QTest.keyClick(window.navigation, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(window.isHidden())
        reopen.trigger()
        self.assertTrue(window.isVisible())
        window.close()
        self.assertEqual(quit_app.menuRole(), QAction.MenuRole.QuitRole)
        with patch.object(window, "finish_exit") as finish:
            quit_app.trigger()
            finish.assert_called_once_with("quit")

    def test_tray_open_action_restores_closed_and_minimized_window(self):
        window = self.window
        # Only replace the system status item. Exercise the actual QMenu, QAction
        # and signal connection without relying on a separate Dock activation.
        with patch("vpnx.app.QSystemTrayIcon") as tray_class:
            tray_class.isSystemTrayAvailable.return_value = True
            window.setup_tray()
        tray = tray_class.return_value
        tray.show.assert_called_once_with()
        tray.setContextMenu.assert_called_once()
        menu, = tray.setContextMenu.call_args.args
        reopen, = [action for action in menu.actions() if action.text() == "打开 VPN-X"]
        for dismiss, check in ((window.close, window.isHidden), (window.showMinimized, window.isMinimized)):
            with self.subTest(action=dismiss.__name__):
                dismiss()
                self.assertTrue(check())
                reopen.trigger()
                self.assertTrue(window.isVisible())
                self.assertFalse(window.isMinimized())
                self.assertTrue(window.timer.isActive())
