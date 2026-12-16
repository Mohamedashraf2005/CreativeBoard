"""Screen Overlay mode: a transparent drawing layer above every other window."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Callable

from PySide6.QtCore import QObject, QPointF, QRect, QRectF, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPen, QPixmap, QScreen
from PySide6.QtWidgets import QApplication

from ..core import io as cbio
from ..core.contexts import ContextKey, ContextStore
from ..core.document import Document
from ..core.render import paint_layers, setup_quality
from ..platform import winapi
from ..state import AppSettings, ToolSettings
from . import theme
from .surface import DrawSurface

BACKGROUNDS = {"none": None, "white": QColor("#FFFFFF"), "black": QColor("#101114"),
               "green": QColor("#1F3B2D")}


def pictures_dir() -> str:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation) \
        or os.path.expanduser("~")
    return os.path.join(base, "CreativeBoard")


def default_grabber(screen: QScreen) -> QImage:
    return screen.grabWindow(0).toImage()


class OverlayWindow(DrawSurface):
    """Frameless, translucent, always-on-top window covering one screen."""

    def __init__(self, doc: Document, tools: ToolSettings):
        super().__init__(doc, tools, "overlay")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setWindowTitle("CreativeBoard Overlay")
        self._region_cb: Callable[[QRect | None], None] | None = None
        self._region_start: QPointF | None = None
        self._region_rect = QRectF()
        self.click_through = False

    # -- geometry -------------------------------------------------------- #
    def cover(self, screen: QScreen) -> None:
        self.setGeometry(screen.geometry())

    def set_click_through(self, on: bool) -> None:
        self.click_through = on
        self.capture_input = not on
        winapi.set_click_through(self, on)
        self.update()

    def forward_wheel(self, e) -> bool:
        # While a region is being selected the wheel must not scroll the app below.
        if self.selecting_region:
            return False
        return super().forward_wheel(e)

    # -- region selection (for region screenshots) ---------------------- #
    @property
    def selecting_region(self) -> bool:
        return self._region_cb is not None

    def begin_region(self, callback: Callable[[QRect | None], None]) -> None:
        self._region_cb = callback
        self._region_start = None
        self._region_rect = QRectF()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocus()
        self.update()

    def _end_region(self, rect: QRect | None) -> None:
        cb, self._region_cb = self._region_cb, None
        self._region_start = None
        self._region_rect = QRectF()
        self._update_cursor()
        self.update()
        if cb:
            cb(rect)

    def mousePressEvent(self, e):
        if self.selecting_region:
            if e.button() == Qt.MouseButton.LeftButton:
                self._region_start = QPointF(e.position())
                self._region_rect = QRectF(self._region_start, self._region_start)
            else:
                self._end_region(None)
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self.selecting_region:
            if self._region_start is not None:
                self._region_rect = QRectF(self._region_start, e.position()).normalized()
                self.update()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self.selecting_region:
            if self._region_start is not None:
                r = self._region_rect.toAlignedRect()
                self._end_region(r if r.width() > 4 and r.height() > 4 else None)
            return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):
        if self.selecting_region and e.key() == Qt.Key.Key_Escape:
            self._end_region(None)
            return
        super().keyPressEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if self.selecting_region:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            dim = QColor(0, 0, 0, 110)
            r = self._region_rect
            if r.isNull():
                p.fillRect(self.rect(), dim)
                p.setPen(QColor("white"))
                p.setFont(theme.ui_font(12, True))
                p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                           "Drag to choose a region  ·  Esc to cancel")
            else:
                outer = QRectF(self.rect())
                p.fillRect(QRectF(0, 0, outer.width(), r.top()), dim)
                p.fillRect(QRectF(0, r.bottom(), outer.width(), outer.height() - r.bottom()), dim)
                p.fillRect(QRectF(0, r.top(), r.left(), r.height()), dim)
                p.fillRect(QRectF(r.right(), r.top(), outer.width() - r.right(), r.height()), dim)
                p.setPen(QPen(QColor(theme.ACCENT), 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)
                p.setPen(QColor("white"))
                p.setFont(theme.ui_font(9.5, True))
                p.drawText(QPointF(r.left() + 4, max(14, r.top() - 8)),
                           f"{int(r.width())} × {int(r.height())}")


class OverlayController(QObject):
    """Owns the overlay document + window and the Interaction / Drawing mode logic."""

    interactChanged = Signal(bool)
    annotationsVisibleChanged = Signal(bool)
    historyChanged = Signal()          # undo / redo availability of the active document
    notify = Signal(str)
    screenshotSaved = Signal(str)
    regionCaptured = Signal(object)   # carries QPixmap; emitted after a region capture

    def __init__(self, tools: ToolSettings, settings: AppSettings | None = None,
                 toolbar=None, parent=None):
        super().__init__(parent)
        self.tools = tools
        self.settings = settings
        self.toolbar = toolbar
        self.screen = QGuiApplication.primaryScreen()
        geo = self.screen.geometry()
        self.doc = Document(geo.width(), geo.height(), background=None)
        self.window = OverlayWindow(self.doc, tools)
        self.window.cover(self.screen)
        self.window.escape_pressed.connect(lambda: self.set_interact(True))
        self.window.message.connect(self.notify)
        self.window.exit_drawing_requested.connect(self._leave_drawing_mode)
        self.window.wheel_forwarder = self._forward_wheel
        self.interact = True
        self.annotations_visible = True
        self.background_name = "none"
        self.grabber: Callable[[QScreen], QImage] = default_grabber
        self.capture_delay_ms = 180
        self._prev_foreground = 0
        self._shot_busy = False
        self.contexts = ContextStore(self._new_context_document)
        self.context = ContextKey()
        self.contexts.put(self.context, self.doc)
        self.foreground_identity: Callable[[], tuple[int, str] | None] = winapi.foreground_identity
        self.double_click_exit = (bool(settings.get_bool("overlay/double_click_exit", False))
                                  if settings is not None else False)
        self.window.double_click_exits = self.double_click_exit
        self._bind_document(self.doc)
        tools.tool_changed.connect(self._on_tool_changed)

    # ------------------------------------------------------------------ #
    # modes
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        self.window.cover(self.screen)
        self.window.show()
        self.window.set_click_through(True)   # after show(): Qt must not reset the style
        self._raise_toolbar()

    def _on_tool_changed(self, name: str) -> None:
        if self.interact and self.annotations_visible and name != "select":
            pass  # the toolbar decides when to enter drawing mode (see App)

    def set_interact(self, on: bool, restore_focus: bool = True) -> None:
        """Interaction mode = click-through (use your apps); Drawing mode = capture input."""
        if on == self.interact and self.window.isVisible():
            return
        self.window.commit_text()
        self.interact = on
        if on:
            self.window.set_click_through(True)
            if restore_focus:
                winapi.set_foreground(self._prev_foreground)
            self._prev_foreground = 0
        else:
            if not self.annotations_visible:
                self.set_annotations_visible(True)
            self._prev_foreground = winapi.get_foreground()
            self.window.cover(self.screen)
            self.window.show()
            self.window.set_click_through(False)
            self.window.activateWindow()
            self.window.raise_()
            self.window.setFocus()
        self._raise_toolbar()
        self.interactChanged.emit(on)

    def toggle_mode(self) -> None:
        self.set_interact(not self.interact)

    def set_annotations_visible(self, visible: bool) -> None:
        self.annotations_visible = visible
        if visible:
            if not self.window.isVisible():
                self.window.show()
            self.window.set_click_through(self.interact)
        else:
            if not self.interact:
                self.set_interact(True)
            self.window.hide()
        self.annotationsVisibleChanged.emit(visible)
        self._raise_toolbar()

    def set_background(self, name: str) -> None:
        if name not in BACKGROUNDS:
            raise ValueError(name)
        self.background_name = name
        self.window.overlay_background = BACKGROUNDS[name]
        self.window.update()

    def move_to_screen(self, screen: QScreen) -> None:
        self.screen = screen
        self.window.cover(screen)
        self._raise_toolbar()

    def next_screen(self) -> None:
        screens = QGuiApplication.screens()
        if len(screens) > 1:
            i = screens.index(self.screen) if self.screen in screens else 0
            self.move_to_screen(screens[(i + 1) % len(screens)])
            self.notify.emit(f"Overlay moved to screen {screens.index(self.screen) + 1}")

    def _raise_toolbar(self) -> None:
        if self.toolbar is not None and self.toolbar.isVisible():
            self.toolbar.raise_()

    # ------------------------------------------------------------------ #
    # per-context annotations (one canvas per tab / document)
    # ------------------------------------------------------------------ #
    def _new_context_document(self) -> Document:
        geo = self.screen.geometry()
        return Document(geo.width(), geo.height(), background=None)

    def _bind_document(self, doc: Document) -> None:
        doc.changed.connect(self._on_document_changed)

    def _on_document_changed(self) -> None:
        self.historyChanged.emit()

    def own_windows(self) -> set[int]:
        """Handles of CreativeBoard's own windows; they never count as a context."""
        out: set[int] = set()
        for w in (self.window, self.toolbar):
            if w is not None:
                try:
                    out.add(int(w.winId()))
                except RuntimeError:
                    pass
        return out

    def set_context(self, key: ContextKey, notify: bool = True) -> bool:
        """Show *key*'s annotations, freezing the ones of the current context."""
        if key == self.context:
            return False
        self.window.commit_text()
        doc, created = self.contexts.document_for(key)
        self.context = key
        self._adopt_document(doc)
        if not self.interact:
            # The user moved to another tab, so that tab must be usable again.
            self.set_interact(True, restore_focus=False)
        if notify and not created and doc.item_count():
            self.notify.emit(f"Restored annotations for “{key.label[:60]}”")
        return True

    def track_foreground(self) -> bool:
        """Follow the foreground window / tab; True when the context changed."""
        identity = self.foreground_identity()
        if not identity:
            return False
        hwnd = int(identity[0] or 0)
        if hwnd and hwnd in self.own_windows():
            return False
        return self.set_context(ContextKey.from_identity(identity))

    def _adopt_document(self, doc: Document) -> None:
        if doc is self.doc:
            return
        self.doc.changed.disconnect(self._on_document_changed)
        self.doc = doc
        self._bind_document(doc)
        geo = self.screen.geometry()
        doc.page_width, doc.page_height = geo.width(), geo.height()
        self.window.set_document(doc)
        self.historyChanged.emit()

    def set_double_click_exit(self, on: bool) -> None:
        """Double-clicking the screen leaves drawing mode for the OS cursor."""
        self.double_click_exit = bool(on)
        self.window.double_click_exits = self.double_click_exit
        if self.settings is not None:
            self.settings.set("overlay/double_click_exit", self.double_click_exit)
            self.settings.sync()

    def _leave_drawing_mode(self) -> None:
        self.set_interact(True)

    def _forward_wheel(self, dx: int, dy: int, pos: QPointF) -> bool:
        return winapi.forward_wheel(dx, dy, int(pos.x()), int(pos.y()), self.own_windows())

    # ------------------------------------------------------------------ #
    # editing shortcuts used by toolbar / hotkeys
    # ------------------------------------------------------------------ #
    def undo(self) -> None:
        self.doc.undo()

    def redo(self) -> None:
        self.doc.redo()

    def clear(self) -> None:
        self.window.commit_text()
        if self.doc.item_count():
            self.doc.clear_all()
            self.notify.emit("Annotations cleared — Ctrl+Z to bring them back")

    # ------------------------------------------------------------------ #
    # saving
    # ------------------------------------------------------------------ #
    def save_project(self, path: str) -> None:
        cbio.save_project(self.doc, path)
        self.notify.emit(f"Annotations saved: {os.path.basename(path)}")

    def export_png(self, path: str) -> None:
        """Annotations only, on a transparent background, at native screen resolution."""
        scale = self.screen.devicePixelRatio()
        cbio.export_png(self.doc, path, scale=scale, transparent=True)
        self.notify.emit(f"Saved {os.path.basename(path)}")

    def load_project(self, path: str) -> None:
        other = cbio.load_project(path)
        # keep the overlay document size tied to the screen
        other.page_width, other.page_height = self.doc.page_width, self.doc.page_height
        other.background = None
        self.doc.replace_with(other)
        self.notify.emit(f"Loaded {os.path.basename(path)}")

    def autosave_path(self) -> str:
        from ..state import config_dir
        return os.path.join(config_dir(), "last_session.cbp")

    def autosave(self) -> None:
        # Make sure an in-progress text edit is part of the saved session.
        self.window.commit_text()
        if not self.doc.item_count():
            return
        if not self.doc.modified:
            # Nothing changed since the last save; skip the write to avoid
            # unnecessary I/O on shutdown / periodic autosave calls.
            return
        try:
            cbio.save_project(self.doc, self.autosave_path())
            self.doc.path = None
        except OSError:
            pass

    def restore_last_session(self) -> bool:
        path = self.autosave_path()
        if os.path.exists(path):
            self.load_project(path)
            return True
        return False

    # ------------------------------------------------------------------ #
    # screenshots
    # ------------------------------------------------------------------ #
    def screenshot(self, region: QRect | None = None, directory: str | None = None) -> None:
        """Capture the screen *with* annotations.  The overlay/toolbar are hidden for an instant so
        the desktop is grabbed cleanly, then the annotations are composited on top."""
        if self._shot_busy:
            return
        self._shot_busy = True
        was_visible = self.window.isVisible()
        tb_visible = self.toolbar is not None and self.toolbar.isVisible()
        self.window.hide()
        if tb_visible:
            self.toolbar.hide()
        QTimer.singleShot(self.capture_delay_ms,
                          lambda: self._finish_screenshot(region, directory, was_visible, tb_visible))

    def _finish_screenshot(self, region, directory, was_visible, tb_visible) -> None:
        try:
            img = self.compose_screenshot(region)
            folder = directory or pictures_dir()
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, datetime.now().strftime("CB_%Y%m%d_%H%M%S.png"))
            n = 1
            while os.path.exists(path):
                path = path.replace(".png", f"_{n}.png")
                n += 1
            ok = img.save(path, "PNG")
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setImage(img)
            if ok:
                self.notify.emit("Screenshot saved & copied to clipboard")
                self.screenshotSaved.emit(path)
            else:
                self.notify.emit("Could not save the screenshot")
        finally:
            self._shot_busy = False
            if was_visible and self.annotations_visible:
                self.window.show()
                self.window.set_click_through(self.interact)
            if tb_visible:
                self.toolbar.show()
            self._raise_toolbar()

    def compose_screenshot(self, region: QRect | None = None) -> QImage:
        raw = self.grabber(self.screen)
        dpr = self.screen.devicePixelRatio()
        geo = self.screen.geometry()
        if raw.isNull():
            raw = QImage(int(geo.width() * dpr), int(geo.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            raw.fill(QColor("#202020"))
        img = raw.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        sx = img.width() / max(1, geo.width())
        sy = img.height() / max(1, geo.height())
        if self.annotations_visible:
            p = QPainter(img)
            setup_quality(p)
            p.scale(sx, sy)
            bg = BACKGROUNDS.get(self.background_name)
            if bg is not None:
                p.fillRect(QRectF(0, 0, geo.width(), geo.height()), bg)
            paint_layers(self.doc, p)
            p.end()
        if region is not None:
            r = QRect(int(region.x() * sx), int(region.y() * sy),
                      int(region.width() * sx), int(region.height() * sy)).intersected(img.rect())
            img = img.copy(r)
        return img

    def begin_region_screenshot(self, callback: Callable[[QPixmap], None] | None = None) -> None:
        """Let the user drag a rectangle, then capture just that area.

        When *callback* is ``None`` (default) the captured region is saved to
        disk and copied to the clipboard exactly as a full screenshot would be.

        When *callback* is provided the region is converted to a ``QPixmap``
        and passed directly to *callback* instead of being saved.  This is
        used by the “Region → Canvas” workflow so the image can be opened as
        an editable canvas background without touching the filesystem.
        """
        prev_interact = self.interact
        self.window.show()
        self.window.set_click_through(False)
        self.window.activateWindow()

        def done(rect: QRect | None) -> None:
            self.window.set_click_through(prev_interact)
            if rect is None:
                self.notify.emit("Screenshot cancelled")
                return
            if callback is not None:
                # Route pixmap directly to the caller; skip save/clipboard.
                img = self.compose_screenshot(rect)
                px = QPixmap.fromImage(img)
                self.regionCaptured.emit(px)
                callback(px)
            else:
                self.screenshot(rect)

        self.window.begin_region(done)
        self._raise_toolbar()

    def shutdown(self) -> None:
        self.window.commit_text()
        self.window.hide()
        self.window.close()
