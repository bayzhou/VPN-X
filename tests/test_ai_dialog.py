import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from vpnx.app import Window
from vpnx.ui.transitions import PageTurnStack


class AIDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication(["vpn-x-tests", "-platform", "offscreen"])
        self.app.setStyle("Fusion")
        self.app.setFont(QFont("Microsoft YaHei UI", 10))

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        window = Window(Path(folder.name), start_background=False)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.hide)
        window.show()
        window.open_ai()
        self.dialog = window.ai_dialog
        QTest.qWait(self.dialog.turn.motion.duration() + 70)

    def test_window_controls_follow_desktop_conventions(self):
        dialog = self.dialog
        window = dialog.window
        native = sys.platform == "darwin"
        for widget, controls in ((window, ("titleBar", "closeWindow", "minimizeWindow", "fullScreenWindow")),
                                 (dialog, ("aiTitle", "aiClose"))):
            flags = widget.windowFlags()
            self.assertEqual(bool(flags & Qt.WindowType.FramelessWindowHint), not native)
            for name in controls:
                self.assertEqual(widget.findChild(QWidget, name) is None, native, name)
            if native:
                self.assertTrue(flags & Qt.WindowType.WindowTitleHint)
                self.assertTrue(flags & Qt.WindowType.WindowCloseButtonHint)
                self.assertTrue(widget.mask().isEmpty())
        if native:
            self.assertTrue(window.windowFlags() & Qt.WindowType.WindowMinimizeButtonHint)
            self.assertTrue(window.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint)
            self.assertTrue(window.windowFlags() & Qt.WindowType.WindowFullscreenButtonHint)
            # Qt maps ControlModifier to Command on macOS. Cmd+W must only
            # dismiss the active panel, never the parent behind it.
            QTest.keyClick(dialog.input, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
            self.assertFalse(dialog.isVisible())
            self.assertTrue(window.isVisible())

    def test_theme_follows_system_until_overridden_and_survives_settings_saves(self):
        window = self.dialog.window
        self.assertTrue(window.theme_buttons["system"].isChecked())
        hints = self.app.styleHints()
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        self.assertLess(self.app.palette().window().color().lightness(), 100)
        self.assertGreater(self.dialog.input.palette().text().color().lightness(), 180)
        self.dialog.input.setText("保留这条草稿")
        QTest.mouseClick(window.theme_buttons["light"], Qt.MouseButton.LeftButton)
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        self.assertGreater(self.app.palette().window().color().lightness(), 200)
        self.assertLess(self.dialog.input.palette().text().color().lightness(), 100)
        self.assertEqual(self.dialog.input.text(), "保留这条草稿")

        QTest.mouseClick(window.theme_buttons["dark"], Qt.MouseButton.LeftButton)
        window.save_settings(window.settings())
        stored = json.loads(window.config_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["theme"], "dark")
        self.assertNotIn("theme", window.settings())
        reopened = Window(window.config_file.parent, start_background=False)
        self.addCleanup(reopened.deleteLater)
        self.assertTrue(reopened.theme_buttons["dark"].isChecked())
        reopened.theme_buttons["system"].click()
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Light)
        self.assertGreater(self.app.palette().window().color().lightness(), 200)
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        self.assertLess(self.app.palette().window().color().lightness(), 100)
        self.assertEqual(json.loads(window.config_file.read_text(encoding="utf-8"))["theme"], "system")

    def test_first_open_keeps_welcome_bubble_at_content_height(self):
        bubbles = self.dialog.chat.findChildren(QWidget, "aiBubble")
        self.assertEqual(len(bubbles), 1)
        bubble = bubbles[0]
        sender = bubble.findChild(QLabel, "aiSender")
        self.assertTrue(bubble.isVisible())
        self.assertLessEqual(bubble.height(), bubble.sizeHint().height() + 2)
        self.assertLessEqual(sender.height(), sender.sizeHint().height() + 2)

    def test_enter_sends_only_in_chat_and_leaves_the_guide_alone(self):
        dialog = self.dialog
        for key, modifier in ((Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                              (Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)):
            with self.subTest(key=key):
                before = dialog.quota.remaining()
                dialog.input.setText("VPN-X 怎么用")
                QTest.keyClick(dialog.input, key, modifier)
                self.assertIs(dialog.pages.currentWidget(), dialog.chat_page)
                self.assertEqual(dialog.quota.remaining(), before - 1)
                self.assertEqual(dialog.input.text(), "")

        before = dialog.quota.remaining()
        QTest.keyClick(dialog.input, Qt.Key.Key_Return)
        self.assertEqual(dialog.quota.remaining(), before)
        self.assertIs(dialog.pages.currentWidget(), dialog.chat_page)

        dialog.input.setText("VPN-X 怎么用")
        dialog.guide_button.click()
        self.assertIs(dialog.pages.currentWidget(), dialog.guide_view)
        dialog.guide_button.setFocus()
        QTest.keyClick(dialog.guide_button, Qt.Key.Key_Return)
        self.assertIs(dialog.pages.currentWidget(), dialog.guide_view)
        self.assertEqual(dialog.quota.remaining(), before)
        self.assertEqual(dialog.input.text(), "VPN-X 怎么用")
        QTest.keyClick(dialog.guide_button, Qt.Key.Key_Space)
        self.assertIs(dialog.pages.currentWidget(), dialog.chat_page)

    def test_rapid_page_turn_starts_from_the_completed_visible_frame(self):
        stack = PageTurnStack()
        self.addCleanup(stack.close)
        stack.resize(240, 120)
        colors = [QColor(name) for name in ("#ad1428", "#245cad", "#16925c")]
        for color in colors:
            page = QWidget()
            palette = page.palette()
            palette.setColor(QPalette.ColorRole.Window, color)
            page.setPalette(palette)
            page.setAutoFillBackground(True)
            stack.addWidget(page)
        stack.show()

        def edges(sheet):
            frame = sheet.toImage()
            return [frame.pixelColor(x, frame.height() // 2) for x in (10, frame.width() - 10)]

        stack.turn_to(1)
        stack.turn.motion.pause()
        stack.turn.motion.setCurrentTime(stack.turn.motion.duration() // 2)
        self.assertEqual(edges(stack.grab()), colors[:2])

        stack.turn_to(2)
        self.assertEqual(edges(stack.turn.sheet), colors[:2])
        self.assertEqual(edges(stack.turn.revealed), [colors[2], colors[2]])
        stack.resize(280, 120)
        self.assertTrue(stack.turn.sheet.isNull())
        self.assertTrue(stack.turn.revealed.isNull())
        self.assertEqual(edges(stack.grab()), [colors[2], colors[2]])
