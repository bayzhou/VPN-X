"""VPN-X application palette and shared Qt widget styles."""
from string import Template

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication, QComboBox, QSpinBox, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox,
)

from vpnx.ui.icons import stroke_icon


# Color pairs are light, dark. Custom painters use the same QPalette as Qt controls.
COLORS = {
    "surface": ("#ffffff", "#212121"),
    "panel": ("#f7f7f7", "#181818"),
    "alternate": ("#fafafa", "#252525"),
    "header": ("#f5f5f5", "#2b2b2b"),
    "text": ("#0d0d0d", "#f3f3f3"),
    "ink": ("#262626", "#e4e4e4"),
    "heading": ("#4d4d4d", "#d2d2d2"),
    "muted": ("#5d5d5d", "#b5b5b5"),
    "placeholder": ("#696969", "#a3a3a3"),
    "border": ("#dedede", "#484848"),
    "line": ("#e5e5e5", "#363636"),
    "divider": ("#ededed", "#323232"),
    "subtle": ("#f4f4f4", "#2e2e2e"),
    "bubble": ("#f2f2f2", "#2d2d2d"),
    "hover": ("#ededed", "#2b2b2b"),
    "hoverBorder": ("#c8c8c8", "#656565"),
    "pressed": ("#e3e3e3", "#424242"),
    "selected": ("#e6e6e6", "#383838"),
    "textSelection": ("#d5d5d5", "#565656"),
    "focus": ("#767676", "#979797"),
    "disabled": ("#eeeeee", "#2a2a2a"),
    "disabledText": ("#767676", "#929292"),
    "action": ("#0d0d0d", "#f3f3f3"),
    "actionText": ("#ffffff", "#151515"),
    "actionHover": ("#2f2f2f", "#dedede"),
    "actionPressed": ("#000000", "#c7c7c7"),
    "switchTrack": ("#eaeaea", "#262626"),
    "switchActive": ("#ffffff", "#484848"),
}


def apply_theme(mode, scheme):
    dark = mode == "dark" or (mode == "system" and scheme == Qt.ColorScheme.Dark)
    colors = {name: night if dark else day for name, (day, night) in COLORS.items()}
    palette = QPalette()
    roles = {
        "Window": "surface", "WindowText": "text", "Base": "surface", "AlternateBase": "alternate",
        "Text": "text", "Button": "subtle", "ButtonText": "ink", "Highlight": "selected",
        "HighlightedText": "text", "PlaceholderText": "placeholder", "Link": "ink", "LinkVisited": "heading",
        "ToolTipBase": "action", "ToolTipText": "actionText", "Mid": "border", "Midlight": "line",
        "Light": "subtle", "Dark": "hoverBorder", "Shadow": "divider", "Accent": "ink",
    }
    for role, color in roles.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(colors[color]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors["disabledText"]))
    app = QApplication.instance()
    app.setPalette(palette)
    app.setStyleSheet(STYLES.substitute(colors))


def paint_arrow(painter, bounds, direction, enabled):
    # The built-in QSS arrow images are always black, including on dark controls.
    target = QRect(0, 0, 15, 15)
    target.moveCenter(bounds.center())
    mode = QIcon.Mode.Normal if enabled else QIcon.Mode.Disabled
    stroke_icon(direction).paint(painter, target, Qt.AlignmentFlag.AlignCenter, mode)


class ComboBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        bounds = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                             QStyle.SubControl.SC_ComboBoxArrow, self)
        with QPainter(self) as painter:
            paint_arrow(painter, bounds, "chevronDown", self.isEnabled())


class SpinBox(QSpinBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        with QPainter(self) as painter:
            for area, icon, step in (
                    (QStyle.SubControl.SC_SpinBoxUp, "chevronUp", self.StepEnabledFlag.StepUpEnabled),
                    (QStyle.SubControl.SC_SpinBoxDown, "chevronDown", self.StepEnabledFlag.StepDownEnabled)):
                bounds = self.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, area, self)
                paint_arrow(painter, bounds, icon, self.isEnabled() and bool(option.stepEnabled & step))


STYLES = Template("""
QMainWindow, QWidget#mainSurface, QDialog { background:$surface; }
QWidget { color:$text; }
QLabel[role="headline"] { font-size:23px; font-weight:700; }
QLabel[role="section"] { font-size:16px; font-weight:650; }
QLabel[role="muted"] { color:$muted; }
QLabel[role="warning"] { color:$ink; font-weight:600; }
QFrame#connectionCard, QFrame#settingsCard, QFrame#passwordCard {
    background:$panel; border:1px solid $line; border-radius:18px;
}
QPushButton {
    background:$surface; border:1px solid $border; border-radius:16px;
    padding:5px 16px; min-height:20px; font-weight:600;
}
QPushButton:hover { background:$subtle; border-color:$hoverBorder; }
QPushButton:pressed { background:$pressed; }
QPushButton:focus { border-color:$focus; }
QPushButton#proxyConfigLock:checked { background:$selected; }
QPushButton[primary="true"] { background:$action; color:$actionText; border-color:$action; min-width:74px; }
QPushButton[primary="true"]:hover { background:$actionHover; }
QPushButton[primary="true"]:pressed { background:$actionPressed; }
QPushButton[primary="true"]:focus { border-color:$focus; }
QPushButton:disabled, QPushButton[primary="true"]:disabled {
    background:$disabled; color:$disabledText; border-color:$line;
}
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {
    background:$surface; border:1px solid $border; border-radius:10px;
    padding:5px 9px; min-height:21px; selection-background-color:$textSelection; selection-color:$text;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus { border-color:$focus; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled { background:$bubble; color:$placeholder; }
QComboBox { padding-right:28px; }
QComboBox::drop-down {
    subcontrol-origin:padding; subcontrol-position:top right; width:25px; border:0;
}
QComboBox QAbstractItemView { background:$surface; border:1px solid $border; outline:0;
    selection-background-color:$selected; selection-color:$text; }
QSpinBox { padding-right:27px; }
QSpinBox::up-button, QSpinBox::down-button { subcontrol-origin:padding; width:23px; border:0; }
QSpinBox::up-button { subcontrol-position:top right; }
QSpinBox::down-button { subcontrol-position:bottom right; }
QWidget#sidebar, QWidget#titleBar { background:$panel; }
QWidget#sidebar { border-right:1px solid $line; }
QWidget#titleBar { border-bottom:1px solid $line; }
QLabel#titleBarName { font-size:15px; font-weight:700; }
QToolButton#minimizeWindow, QToolButton#fullScreenWindow, QToolButton#closeWindow {
    background:transparent; border:1px solid transparent; border-radius:8px; padding:0;
}
QToolButton#minimizeWindow:hover, QToolButton#fullScreenWindow:hover, QToolButton#closeWindow:hover {
    background:$hover;
}
QToolButton#minimizeWindow:pressed, QToolButton#fullScreenWindow:pressed, QToolButton#closeWindow:pressed {
    background:$pressed;
}
QToolButton#minimizeWindow:focus, QToolButton#fullScreenWindow:focus, QToolButton#closeWindow:focus {
    border-color:$focus;
}
QFrame#themeSwitch { background:$switchTrack; border-radius:16px; }
QFrame#themeSwitch QToolButton {
    background:transparent; border:1px solid transparent; border-radius:13px; padding:0;
}
QFrame#themeSwitch QToolButton:hover { background:$selected; }
QFrame#themeSwitch QToolButton:checked { background:$switchActive; }
QFrame#themeSwitch QToolButton:focus { border-color:$focus; }
QToolTip { background:$action; color:$actionText; border:0; padding:4px 7px; }
QMenu { background:$surface; border:1px solid $border; padding:4px; }
QMenu::item { padding:6px 18px; border-radius:5px; }
QMenu::item:selected { background:$selected; }
QMenu::item:disabled { color:$disabledText; }
QMenu::separator { height:1px; margin:4px; background:$line; }
QPushButton#askAI {
    text-align:left; background:transparent; border:1px solid $border; border-radius:11px;
    padding:7px 10px; color:$text; font-weight:550;
}
QPushButton#askAI:hover { background:$hover; border-color:$hoverBorder; }
QPushButton#askAI:pressed { background:$selected; }
QPushButton#askAI:focus { border-color:$focus; }
QListWidget#sidebarNav {
    background:transparent; border:0; outline:0; font-weight:550;
}
QListWidget#sidebarNav::item {
    background:transparent; border:1px solid transparent; border-radius:10px;
    color:$muted; padding:8px 11px; min-height:18px;
}
QListWidget#sidebarNav::item:hover { background:$hover; }
QListWidget#sidebarNav::item:selected { background:$selected; color:$text; }
QListWidget#sidebarNav::item:selected:focus { border-color:$focus; }
QTableWidget, QTableView {
    background:$surface; alternate-background-color:$alternate; border:1px solid $line;
    border-radius:14px; outline:0; selection-background-color:$selected; selection-color:$text;
}
QHeaderView { background:$surface; }
QHeaderView::section {
    background:$header; border:0; border-bottom:1px solid $line;
    color:$heading; padding:9px 10px; font-weight:600;
}
QHeaderView::section:first { border-top-left-radius:12px; }
QHeaderView::section:last { border-top-right-radius:12px; }
QFrame#nodeListFrame {
    background:qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 $header, stop:0.5 $header, stop:0.501 $surface, stop:1 $surface);
    border:1px solid $line; border-radius:14px;
}
QTableView#nodeList { border:0; border-radius:0; }
QTableView#nodeList QHeaderView { background:$header; }
QTableView#nodeList QHeaderView::section { border-radius:0; }
QTableWidget::item, QTableView::item { border-bottom:1px solid $divider; padding-left:9px; }
QStatusBar { background:$surface; color:$muted; border-top:1px solid $divider; }
QStatusBar::item { border:0; }
QProgressBar { background:$pressed; border:0; border-radius:4px; }
QProgressBar::chunk { background:$ink; border-radius:4px; }

QDialog#aiDialog[nativeFrame="false"] { background:transparent; }
QDialog#aiDialog[nativeFrame="false"] QWidget#aiShell {
    background:$surface; border:1px solid $line; border-radius:18px;
}
QLabel#aiTitle { color:$text; font-size:17px; font-weight:700; }
QLabel#aiMeta { color:$muted; font-size:11px; }
QPushButton#aiGuide, QPushButton#aiClose {
    background:$subtle; border:1px solid transparent; border-radius:9px;
    color:$ink; padding:4px 8px; font-weight:550;
}
QPushButton#aiClose { padding:0; }
QPushButton#aiGuide:hover, QPushButton#aiClose:hover { background:$selected; }
QPushButton#aiGuide:focus, QPushButton#aiClose:focus { border-color:$focus; }
QScrollArea#aiTranscript, QWidget#aiChatViewport, QWidget#aiMessages {
    background:transparent; border:0;
}
QWidget#aiBubble { background:$bubble; border-radius:10px; }
QWidget#aiBubble[mine="true"] { background:$selected; }
QLabel#aiSender { color:$muted; font-size:11px; font-weight:600; }
QTextEdit#aiMessage {
    background:transparent; border:0;
    selection-background-color:$textSelection; selection-color:$text;
}
QPushButton#aiExpand {
    background:transparent; color:$muted; border:1px solid transparent;
    border-radius:5px; padding:1px 3px; min-height:0; font-size:11px; font-weight:600;
}
QPushButton#aiExpand:hover { background:$pressed; }
QPushButton#aiExpand:focus { border-color:$focus; }
QTextBrowser#aiGuideText {
    background:$panel; border:0; border-radius:12px; padding:10px;
    selection-background-color:$textSelection; selection-color:$text;
}
QLineEdit#aiInput { background:$surface; border:1px solid $border; border-radius:10px; padding:8px 10px; }
QLineEdit#aiInput:focus { border-color:$focus; }
QPushButton#aiSend { background:$action; color:$actionText; border:0; border-radius:10px; padding:7px 14px; }
QPushButton#aiSend:hover { background:$actionHover; }
QPushButton#aiSend:pressed { background:$actionPressed; }
QPushButton#aiSend:disabled { background:$disabled; color:$disabledText; }
""")
