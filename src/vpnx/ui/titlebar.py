"""Shared title bar with platform-specific window decorations."""
import sys

from PySide6.QtCore import QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QGuiApplication, QKeySequence, QPainter, QPainterPath, QPen, QRegion, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QLabel, QToolButton, QWidget

from vpnx.app_info import APP_NAME
from vpnx.ui.icons import stroke_icon


MACOS = sys.platform == "darwin"


class AppLogo(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("appLogo")
        self.setFixedSize(22, 22)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self.window().windowIcon().paint(painter, self.rect())


class TitleBar(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("titleBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedHeight(46)
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 0, 8, 0)
        row.setSpacing(8)
        row.addWidget(AppLogo())
        name = QLabel(APP_NAME)
        name.setObjectName("titleBarName")
        row.addWidget(name)
        row.addStretch(1)

        controls = QHBoxLayout()
        controls.setSpacing(2)
        controls.addWidget(self.button("minimizeWindow", "最小化", "minimize", window.showMinimized))
        self.full_screen = self.button("fullScreenWindow", "全屏", "fullScreen", window.toggle_full_screen)
        controls.addWidget(self.full_screen)
        controls.addWidget(self.button("closeWindow", "关闭窗口", "close", window.close))
        row.addLayout(controls)

        shortcut = QShortcut(QKeySequence(Qt.Key.Key_F11), window)
        shortcut.setAutoRepeat(False)
        shortcut.activated.connect(window.toggle_full_screen)

    def button(self, object_name, description, icon, action):
        button = QToolButton(self)
        button.setObjectName(object_name)
        button.setToolTip(description)
        button.setAccessibleName(description)
        button.setIcon(stroke_icon(icon))
        button.setIconSize(QSize(18, 18))
        button.setFixedSize(40, 32)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.clicked.connect(action)
        return button

    def show_full_screen_state(self, full_screen):
        description = "退出全屏" if full_screen else "全屏"
        self.full_screen.setToolTip(description)
        self.full_screen.setAccessibleName(description)
        self.full_screen.setIcon(stroke_icon("exitFullScreen" if full_screen else "fullScreen"))

    def can_drag_at(self, point):
        return self.rect().contains(point) and not isinstance(self.childAt(point), QToolButton)


class QtWindowDecoration(QWidget):
    """Use compositor-managed movement and resizing for Linux's custom frame."""

    def __init__(self, window):
        super().__init__(window)
        self.setMouseTracking(True)
        self.drag_offset = None
        self.resize_start = None
        self.radius = 14 if QGuiApplication.platformName() == "xcb" else 0
        window.installEventFilter(self)
        window.title_bar.installEventFilter(self)

    def eventFilter(self, obj, event):
        window = self.parentWidget()
        kind = event.type()
        if obj is window:
            if kind in (QEvent.Type.Show, QEvent.Type.Resize, QEvent.Type.WindowStateChange):
                self.refresh_frame(window)
        elif kind == QEvent.Type.MouseButtonRelease:
            self.drag_offset = None
        elif kind == QEvent.Type.MouseMove and self.drag_offset is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                window.move(event.globalPosition().toPoint() - self.drag_offset)
                return True
        elif (kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
              and event.button() == Qt.MouseButton.LeftButton and not window.isFullScreen()
              and obj.can_drag_at(event.position().toPoint())):
            if kind == QEvent.Type.MouseButtonDblClick:
                self.drag_offset = None
                if window.isMaximized():
                    window.showNormal()
                else:
                    window.showMaximized()
            elif not window.windowHandle().startSystemMove() and not window.isMaximized():
                self.drag_offset = event.globalPosition().toPoint() - window.frameGeometry().topLeft()
            return True
        return super().eventFilter(obj, event)

    def refresh_frame(self, window):
        if window.isFullScreen() or window.isMaximized():
            self.resize_start = None
            if self.radius:
                window.clearMask()
            self.hide()
            return
        self.setGeometry(window.rect())
        if self.radius:
            outline = QPainterPath()
            outline.addRoundedRect(QRectF(self.rect()), self.radius, self.radius)
            window.setMask(QRegion(outline.toFillPolygon().toPolygon()))
        # Only intercept pointer events in a narrow band around the content.
        self.setMask(QRegion(self.rect()).subtracted(QRegion(self.rect().adjusted(6, 6, -6, -6))))
        self.raise_()
        self.show()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(self.palette().mid(), 1))
            frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.drawRoundedRect(frame, self.radius, self.radius)

    def edges_at(self, pos):
        edges = Qt.Edge(0)
        if pos.x() < 14:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - 14:
            edges |= Qt.Edge.RightEdge
        if pos.y() < 14:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - 14:
            edges |= Qt.Edge.BottomEdge
        return edges

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        window = self.parentWidget()
        edges = self.edges_at(event.position())
        if not window.windowHandle().startSystemResize(edges):
            # Some X11 window managers lack interactive system resizing.
            self.resize_start = edges, event.globalPosition().toPoint(), window.geometry()

    def mouseReleaseEvent(self, event):
        self.resize_start = None

    def mouseMoveEvent(self, event):
        if self.resize_start and event.buttons() & Qt.MouseButton.LeftButton:
            edges, start, original = self.resize_start
            delta = event.globalPosition().toPoint() - start
            window = self.parentWidget()
            rect = original.adjusted(delta.x() if edges & Qt.Edge.LeftEdge else 0,
                                     delta.y() if edges & Qt.Edge.TopEdge else 0,
                                     delta.x() if edges & Qt.Edge.RightEdge else 0,
                                     delta.y() if edges & Qt.Edge.BottomEdge else 0)
            rect.setSize(rect.size().expandedTo(window.minimumSize()).boundedTo(window.maximumSize()))
            if edges & Qt.Edge.LeftEdge:
                rect.moveRight(original.right())
            if edges & Qt.Edge.TopEdge:
                rect.moveBottom(original.bottom())
            window.setGeometry(rect)
            return

        edges = self.edges_at(event.position())
        if edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        elif edges in (Qt.Edge.TopEdge | Qt.Edge.LeftEdge, Qt.Edge.BottomEdge | Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)


if sys.platform == "win32":
    from vpnx.ui.titlebar_windows import WindowDecoration, window_frame_result
else:
    WindowDecoration = QtWindowDecoration

    def window_frame_result(window, title_bar, event_type, address):
        return None
