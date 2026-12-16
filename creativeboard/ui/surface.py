"""DrawSurface - the interactive widget shared by Canvas mode and Screen Overlay mode."""
from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetricsF, QImage, QKeyEvent, QPainter,
                           QPen, QTransform)
from PySide6.QtWidgets import QPlainTextEdit, QWidget

from ..core.document import Document
from ..core.items import DEFAULT_FONT, Item, Text, item_from_dict
from ..core.render import paint_layers, setup_quality
from ..state import PALETTE, ToolSettings
from . import theme
from .tools import LaserTrail, ToolEvent, make_tools

LEFT = Qt.MouseButton.LeftButton
MIDDLE = Qt.MouseButton.MiddleButton
RIGHT = Qt.MouseButton.RightButton
CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier

_CLIPBOARD: list[dict] = []   # shared between canvas and overlay
_PASTE_N = 0

TOOL_KEYS = {
    Qt.Key.Key_V: "select", Qt.Key.Key_P: "pen", Qt.Key.Key_H: "highlighter",
    Qt.Key.Key_E: "eraser", Qt.Key.Key_L: "line", Qt.Key.Key_A: "arrow",
    Qt.Key.Key_R: "rect", Qt.Key.Key_O: "ellipse", Qt.Key.Key_T: "text",
    Qt.Key.Key_K: "laser", Qt.Key.Key_U: "triangle", Qt.Key.Key_D: "diamond",
}


class View:
    MIN_ZOOM, MAX_ZOOM = 0.05, 32.0

    def __init__(self):
        self.zoom = 1.0
        self.offset = QPointF(0, 0)

    def to_doc(self, pt: QPointF) -> QPointF:
        return QPointF((pt.x() - self.offset.x()) / self.zoom, (pt.y() - self.offset.y()) / self.zoom)

    def to_screen(self, pt: QPointF) -> QPointF:
        return QPointF(pt.x() * self.zoom + self.offset.x(), pt.y() * self.zoom + self.offset.y())

    def transform(self) -> QTransform:
        return QTransform(self.zoom, 0, 0, self.zoom, self.offset.x(), self.offset.y())

    def zoom_at(self, anchor: QPointF, new_zoom: float) -> None:
        new_zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, new_zoom))
        doc_pt = self.to_doc(anchor)
        self.zoom = new_zoom
        self.offset = QPointF(anchor.x() - doc_pt.x() * new_zoom, anchor.y() - doc_pt.y() * new_zoom)

    def fit(self, rect: QRectF, size: QSize, margin: float = 40.0) -> None:
        aw = max(10.0, size.width() - 2 * margin)
        ah = max(10.0, size.height() - 2 * margin)
        z = min(aw / max(rect.width(), 1), ah / max(rect.height(), 1))
        z = max(self.MIN_ZOOM, min(self.MAX_ZOOM, z))
        self.zoom = z
        self.offset = QPointF(size.width() / 2 - rect.center().x() * z,
                              size.height() / 2 - rect.center().y() * z)


class TextEditor(QPlainTextEdit):
    finished = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self._done = False

    def keyPressEvent(self, e: QKeyEvent):
        if e.key() == Qt.Key.Key_Escape or (
                e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and e.modifiers() & CTRL):
            self.finish()
            return
        super().keyPressEvent(e)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        QTimer.singleShot(0, self, self.finish)

    def finish(self):
        if not self._done:
            self._done = True
            self.finished.emit()


class DrawSurface(QWidget):
    selection_changed = Signal()
    view_changed = Signal()
    message = Signal(str)
    cursor_moved = Signal(QPointF)
    escape_pressed = Signal()
    text_editing_changed = Signal(bool)
    exit_drawing_requested = Signal()   # overlay: double-click should leave drawing mode

    def __init__(self, doc: Document, tools: ToolSettings, mode: str = "canvas", parent=None):
        super().__init__(parent)
        assert mode in ("canvas", "overlay")
        self.doc = doc
        self.tools = tools
        self.mode = mode
        self.view = View()
        self.selection: list[Item] = []
        self.preview: Item | None = None
        self.show_grid = False
        self.overlay_background: QColor | None = None   # whiteboard / blackboard in overlay mode
        self.capture_input = True                      # overlay: paint ~invisible pixels to catch the mouse
        self.double_click_exits = False                # overlay: double-click leaves drawing mode
        self.wheel_forwarder: Callable[[int, int, QPointF], bool] | None = None

        self._cache: QImage | None = None
        self._cache_dirty = True
        self._hidden: set[int] = set()
        self._live: list[tuple[Item, float]] = []
        self._space = False
        self._panning = False
        self._pan_last = QPointF()
        self._fitted = False
        self._active_tool = None
        self._press_tool = None
        self._buttons_down = 0

        self._tool_objs = make_tools(self)
        self._tool = self._tool_objs[tools.tool]

        self._text_edit: TextEditor | None = None
        self._edit_item: Text | None = None
        self._edit_pos = QPointF()

        self.laser = LaserTrail()
        self._laser_pos: QPointF | None = None
        self._laser_timer = QTimer(self)
        self._laser_timer.setInterval(16)
        self._laser_timer.timeout.connect(self._laser_tick)
        self._laser_dirty = QRectF()

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, False)

        doc.changed.connect(self._on_doc_changed)
        doc.layers_changed.connect(self._on_doc_changed)
        tools.tool_changed.connect(self._on_tool_changed)
        tools.changed.connect(self._on_tool_prop)
        self._update_cursor()

    # ------------------------------------------------------------------ #
    # tools
    # ------------------------------------------------------------------ #
    @property
    def tool(self):
        return self._tool

    def _on_tool_changed(self, name: str) -> None:
        self.commit_text()
        self._tool.deactivate()
        self._tool = self._tool_objs[name]
        if name != "select":
            self.set_selection([])
        self._tool.activate()
        if name != "laser":
            self.laser.clear()
            self._laser_pos = None
            self._laser_timer.stop()
            self.update()
        self._update_cursor()

    def _on_tool_prop(self, prop: str) -> None:
        if prop in ("width", "tool", "color"):
            self._update_cursor()
        if self.selection and self.tools.tool == "select" and prop in ("color", "width", "opacity", "fill"):
            self.apply_style_to_selection(prop)

    def _update_cursor(self) -> None:
        if self._panning:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._space and self.mode == "canvas":
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(self._tool.cursor())

    def can_draw(self) -> bool:
        layer = self.doc.active_layer
        if layer.locked or not layer.visible:
            self.message.emit(f"“{layer.name}” is {'locked' if layer.locked else 'hidden'} — "
                              "pick another layer")
            return False
        return True

    # ------------------------------------------------------------------ #
    # cache / invalidation
    # ------------------------------------------------------------------ #
    def invalidate(self) -> None:
        self._cache_dirty = True

    def _on_doc_changed(self) -> None:
        self._cache_dirty = True
        before = len(self.selection)
        self.selection = [i for i in self.selection if self.doc.contains(i)]
        if len(self.selection) != before:
            self.selection_changed.emit()
        self.update()

    def set_document(self, doc: Document) -> None:
        """Point the surface at *doc* (per-context swap); the document keeps its history."""
        if doc is self.doc:
            return
        self.commit_text()
        self.doc.changed.disconnect(self._on_doc_changed)
        self.doc.layers_changed.disconnect(self._on_doc_changed)
        self.doc = doc
        doc.changed.connect(self._on_doc_changed)
        doc.layers_changed.connect(self._on_doc_changed)
        self.selection = []
        self._live = []
        self._hidden.clear()
        self._cache_dirty = True
        self.selection_changed.emit()
        self.update()

    def update_doc_rect(self, rect: QRectF) -> None:
        r = self.view.transform().mapRect(rect).toAlignedRect().adjusted(-3, -3, 3, 3)
        self.update(r)

    def set_live(self, items: list[Item]) -> None:
        """Draw *items* directly (above the cache) while they are being dragged."""
        self._live = []
        for it in items:
            layer = self.doc.find_layer(it)
            self._live.append((it, layer.opacity if layer else 1.0))
        self._cache_dirty = True

    def clear_live(self) -> None:
        self._live = []
        self._cache_dirty = True

    def _excluded(self) -> set[int]:
        ex = set(self._hidden)
        ex.update(id(i) for i, _ in self._live)
        return ex

    def _ensure_cache(self) -> QImage:
        dpr = self.devicePixelRatioF()
        size = QSize(max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr)))
        if self._cache is None or self._cache.size() != size:
            self._cache = QImage(size, QImage.Format.Format_ARGB32_Premultiplied)
            self._cache_dirty = True
        if self._cache_dirty:
            self._cache.setDevicePixelRatio(dpr)
            self._cache.fill(Qt.GlobalColor.transparent)
            p = QPainter(self._cache)
            setup_quality(p)
            p.setTransform(self.view.transform())
            vis = self.view.transform().inverted()[0].mapRect(QRectF(self.rect()))
            if self.mode == "canvas":
                p.setClipRect(self.doc.page_rect)
                vis = vis.intersected(self.doc.page_rect)
            paint_layers(self.doc, p, vis.adjusted(-8, -8, 8, 8), self._excluded())
            p.end()
            self._cache_dirty = False
        return self._cache

    # ------------------------------------------------------------------ #
    # painting
    # ------------------------------------------------------------------ #
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.mode == "canvas":
            self._paint_workspace(p)
        else:
            if self.overlay_background is not None:
                p.fillRect(self.rect(), self.overlay_background)
            elif self.capture_input:
                p.fillRect(e.rect(), QColor(0, 0, 0, 3))
        cache = self._ensure_cache()
        p.drawImage(QPointF(0, 0), cache)

        p.save()
        setup_quality(p)
        p.setTransform(self.view.transform())
        if self.mode == "canvas":
            p.setClipRect(self.doc.page_rect)
        for it, lop in self._live:
            p.setOpacity(lop)
            it.paint(p)
        p.setOpacity(1.0)
        if self.preview is not None:
            self.preview.paint(p)
        self._tool.paint_doc(p)
        p.restore()

        self._tool.paint_screen(p)
        if self.laser or self._laser_pos is not None:
            c = QColor(self.tools.color_for("laser"))
            self.laser.paint(p, c, self.tools.width_for("laser") / 2.0, self._laser_pos)

    def _paint_workspace(self, p: QPainter) -> None:
        p.fillRect(self.rect(), QColor(theme.WORKSPACE))
        page = self.view.transform().mapRect(self.doc.page_rect)
        # soft shadow
        for i, a in enumerate((10, 18, 28)):
            p.fillRect(page.translated(0, 2 + i * 2).adjusted(-i, -i, i, i), QColor(0, 0, 0, a))
        if self.doc.background:
            p.fillRect(page, QColor(self.doc.background))
        else:
            self._paint_checker(p, page)
        if self.doc.background_image is not None:
            p.save()
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawPixmap(page.toRect(), self.doc.background_image)
            p.restore()
        if self.show_grid and self.view.zoom >= 0.4:
            self._paint_grid(p, page)

    def _paint_checker(self, p, page: QRectF) -> None:
        area = page.intersected(QRectF(self.rect()))
        if area.isEmpty():
            return
        p.save()
        p.setClipRect(page)
        size = 12
        a, b = QColor("#FFFFFF"), QColor("#D9DBE0")
        ix0 = int((area.left() - page.left()) // size)
        iy0 = int((area.top() - page.top()) // size)
        ix1 = int((area.right() - page.left()) // size) + 1
        iy1 = int((area.bottom() - page.top()) // size) + 1
        for iy in range(iy0, iy1):
            y = page.top() + iy * size
            for ix in range(ix0, ix1):
                x = page.left() + ix * size
                p.fillRect(QRectF(x, y, size, size), a if (ix + iy) % 2 == 0 else b)
        p.restore()

    def _paint_grid(self, p, page: QRectF) -> None:
        step = 50 * self.view.zoom
        while step < 14:
            step *= 2
        area = page.intersected(QRectF(self.rect()))
        if area.isEmpty():
            return
        p.save()
        p.setClipRect(page)
        p.setPen(QPen(QColor(0, 0, 0, 30), 1))
        ix = math.ceil((area.left() - page.left()) / step)
        x = page.left() + ix * step
        while x <= area.right():
            p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            x += step
        iy = math.ceil((area.top() - page.top()) / step)
        y = page.top() + iy * step
        while y <= area.bottom():
            p.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            y += step
        p.restore()

    # ------------------------------------------------------------------ #
    # view
    # ------------------------------------------------------------------ #
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._cache_dirty = True
        if self.mode == "canvas" and not self._fitted and self.width() > 100 and self.height() > 100:
            self.fit_to_window()
            self._fitted = True

    def fit_to_window(self, margin: float = 48.0) -> None:
        if self.mode != "canvas":
            return
        self.commit_text()
        self.view.fit(self.doc.page_rect, self.size(), margin)
        self._view_changed()

    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        if self.mode != "canvas":
            return
        self.commit_text()
        if anchor is None:
            anchor = QPointF(self.width() / 2, self.height() / 2)
        self.view.zoom_at(anchor, zoom)
        self._view_changed()

    def zoom_by(self, factor: float, anchor: QPointF | None = None) -> None:
        self.set_zoom(self.view.zoom * factor, anchor)

    def pan_by(self, dx: float, dy: float) -> None:
        if self.mode != "canvas":
            return
        self.commit_text()
        self.view.offset = QPointF(self.view.offset.x() + dx, self.view.offset.y() + dy)
        self._view_changed()

    def _view_changed(self) -> None:
        self._cache_dirty = True
        self._update_cursor()
        self.update()
        self.view_changed.emit()

    # ------------------------------------------------------------------ #
    # mouse
    # ------------------------------------------------------------------ #
    def _event(self, e, button=None) -> ToolEvent:
        pos = e.position()
        return ToolEvent(self.view.to_doc(pos), QPointF(pos), button or e.button(), e.modifiers())

    def mousePressEvent(self, e):
        self.setFocus()
        self.commit_text()
        btn = e.button()
        self._buttons_down += 1
        if self.mode == "canvas" and (btn == MIDDLE or (btn == LEFT and (self._space or self.tools.tool == "hand"))):
            self._panning = True
            self._pan_last = QPointF(e.position())
            self._update_cursor()
            return
        tool = self._tool
        if btn == RIGHT and self.mode == "overlay":
            tool = self._tool_objs["eraser"]      # right button = quick eraser
        elif btn != LEFT:
            return
        self._press_tool = tool
        tool.press(self._event(e, LEFT if tool is not self._tool else None))

    def mouseMoveEvent(self, e):
        pos = e.position()
        if self._panning:
            d = pos - self._pan_last
            self._pan_last = QPointF(pos)
            self.view.offset = QPointF(self.view.offset.x() + d.x(), self.view.offset.y() + d.y())
            self._view_changed()
            return
        doc_pt = self.view.to_doc(pos)
        self.cursor_moved.emit(doc_pt)
        tool = self._press_tool if self._press_tool is not None else self._tool
        button = LEFT if self._press_tool is not None else Qt.MouseButton.NoButton
        tool.move(ToolEvent(doc_pt, QPointF(pos), button, e.modifiers()))

    def mouseReleaseEvent(self, e):
        self._buttons_down = max(0, self._buttons_down - 1)
        if self._panning and e.button() in (MIDDLE, LEFT):
            self._panning = False
            self._update_cursor()
            return
        tool = self._press_tool
        if tool is None:
            return
        if e.button() == LEFT or (e.button() == RIGHT and self.mode == "overlay"):
            self._press_tool = None
            tool.release(self._event(e, LEFT if tool is not self._tool else None))
            self._update_cursor()

    def mouseDoubleClickEvent(self, e):
        if e.button() != LEFT:
            return
        if self.double_click_exits and self.tools.is_drawing_tool:
            self.exit_drawing_requested.emit()
            return
        self._tool.double_click(self._event(e))

    def leaveEvent(self, e):
        if self._laser_pos is not None:
            self._laser_pos = None
            self.update()

    def wheelEvent(self, e):
        if self.mode != "canvas":
            # Overlay mode: the wheel belongs to the app underneath, never to us.
            if not self.forward_wheel(e):
                e.ignore()
            return
        dy = e.angleDelta().y()
        dx = e.angleDelta().x()
        if e.modifiers() & CTRL:
            self.zoom_by(1.0015 ** dy, e.position())
        elif e.modifiers() & SHIFT:
            self.pan_by(dy or dx, 0)
        else:
            self.pan_by(dx, dy)
        e.accept()

    def forward_wheel(self, e) -> bool:
        """Hand a wheel event to the window under the cursor.

        Returns True when it was passed on.  Plain surfaces have no forwarder and
        simply let the event go.
        """
        if self.wheel_forwarder is None:
            return False
        dx, dy = e.angleDelta().x(), e.angleDelta().y()
        if not dx and not dy:
            return False
        return bool(self.wheel_forwarder(dx, dy, QPointF(e.globalPosition())))

    def event(self, e):
        if e.type() == QEvent.Type.NativeGesture and self.mode == "canvas":
            if e.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self.zoom_by(1.0 + e.value(), e.position())
                return True
        return super().event(e)

    # ------------------------------------------------------------------ #
    # keyboard
    # ------------------------------------------------------------------ #
    def keyPressEvent(self, e: QKeyEvent):
        key, mods = e.key(), e.modifiers()
        ctrl = bool(mods & CTRL)
        if self._tool.key_press(e):
            return
        if key == Qt.Key.Key_Space and not e.isAutoRepeat() and self.mode == "canvas":
            self._space = True
            self._update_cursor()
            return
        if ctrl:
            if self._ctrl_key(key, mods):
                return
        elif key == Qt.Key.Key_Escape:
            if self.selection:
                self.set_selection([])
            else:
                self.escape_pressed.emit()
            return
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selection()
            return
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down) and self.selection:
            step = 10 if mods & SHIFT else 1
            dx = {Qt.Key.Key_Left: -step, Qt.Key.Key_Right: step}.get(key, 0)
            dy = {Qt.Key.Key_Up: -step, Qt.Key.Key_Down: step}.get(key, 0)
            self.nudge_selection(dx, dy)
            return
        elif not mods & ~SHIFT:
            if key in TOOL_KEYS:
                self.tools.tool = TOOL_KEYS[key]
                return
            if Qt.Key.Key_1 <= key <= Qt.Key.Key_9:
                self.tools.color = PALETTE[key - Qt.Key.Key_1]
                return
        super().keyPressEvent(e)

    def _ctrl_key(self, key, mods) -> bool:
        shift = bool(mods & SHIFT)
        if key == Qt.Key.Key_Z:
            self.doc.redo() if shift else self.doc.undo()
        elif key == Qt.Key.Key_Y:
            self.doc.redo()
        elif key == Qt.Key.Key_A:
            self.select_all()
        elif key == Qt.Key.Key_C:
            self.copy_selection()
        elif key == Qt.Key.Key_X:
            self.cut_selection()
        elif key == Qt.Key.Key_V:
            self.paste()
        elif key == Qt.Key.Key_D:
            self.duplicate_selection()
        elif key == Qt.Key.Key_BracketRight:
            self.arrange("front" if shift else "forward")
        elif key == Qt.Key.Key_BracketLeft:
            self.arrange("back" if shift else "backward")
        elif key == Qt.Key.Key_0 and self.mode == "canvas":
            self.fit_to_window()
        elif key == Qt.Key.Key_1 and self.mode == "canvas":
            self.set_zoom(1.0)
        elif key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal) and self.mode == "canvas":
            self.zoom_by(1.25)
        elif key == Qt.Key.Key_Minus and self.mode == "canvas":
            self.zoom_by(0.8)
        else:
            return False
        return True

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key.Key_Space and not e.isAutoRepeat() and self._space:
            self._space = False
            self._update_cursor()
            return
        super().keyReleaseEvent(e)

    # ------------------------------------------------------------------ #
    # selection & clipboard
    # ------------------------------------------------------------------ #
    def set_selection(self, items: list[Item]) -> None:
        if [id(i) for i in items] == [id(i) for i in self.selection]:
            return
        self.selection = list(items)
        self.update()
        self.selection_changed.emit()

    def select_all(self) -> None:
        self.tools.tool = "select"
        self.set_selection(self.doc.items_in_rect(QRectF(-1e9, -1e9, 2e9, 2e9)))

    def selection_bounds(self) -> QRectF | None:
        if not self.selection:
            return None
        r = QRectF(self.selection[0].bounds())
        for it in self.selection[1:]:
            r = r.united(it.bounds())
        return r

    def delete_selection(self) -> None:
        items = [i for i in self.selection if self.doc.is_editable(i)]
        if items:
            self.doc.delete_items(items)
            self.set_selection([])

    def nudge_selection(self, dx: float, dy: float) -> None:
        items = [i for i in self.selection if self.doc.is_editable(i)]
        if items:
            self.doc.change_items(items, lambda i: i.translate(dx, dy), "Nudge")

    def copy_selection(self) -> None:
        global _CLIPBOARD, _PASTE_N
        if self.selection:
            _CLIPBOARD = [i.to_dict() for i in self.selection]
            _PASTE_N = 0

    def cut_selection(self) -> None:
        self.copy_selection()
        self.delete_selection()

    def paste(self) -> None:
        global _PASTE_N
        if not _CLIPBOARD or not self.can_draw():
            return
        from ..core.items import new_id
        _PASTE_N += 1
        items = [item_from_dict(d) for d in _CLIPBOARD]
        for i in items:
            i.id = new_id()
            i.translate(20 * _PASTE_N, 20 * _PASTE_N)
        self.tools.tool = "select"
        self.doc.add_items(items, text="Paste")
        self.set_selection(items)

    def duplicate_selection(self) -> None:
        if not self.selection or not self.can_draw():
            return
        clones = []
        for i in self.selection:
            c = i.clone()
            c.translate(20, 20)
            clones.append(c)
        layer = self.doc.find_layer(self.selection[0]) or self.doc.active_layer
        self.doc.add_items(clones, layer, "Duplicate")
        self.set_selection(clones)

    def arrange(self, how: str) -> None:
        items = [i for i in self.selection if self.doc.is_editable(i)]
        if items:
            self.doc.reorder_items(items, how)

    def apply_style_to_selection(self, prop: str) -> None:
        t = self.tools
        items = [i for i in self.selection if self.doc.is_editable(i)]
        if not items:
            return

        def mutate(it: Item) -> None:
            from ..core.items import Shape
            if prop == "color":
                it.set_style(color=t.color)
                if isinstance(it, Shape) and it.fill:
                    it.fill = t.fill_color(t.color) or it.fill
            elif prop == "width":
                if not isinstance(it, Text):
                    it.set_style(width=t.width)
            elif prop == "opacity":
                it.set_style(opacity=t.opacity)
            elif prop == "fill" and isinstance(it, Shape) and it.closed:
                it.fill = t.fill_color(it.color)

        self.doc.change_items(items, mutate, "Style")

    # ------------------------------------------------------------------ #
    # text editing
    # ------------------------------------------------------------------ #
    def begin_text_edit(self, item: Text | None = None, pos: QPointF | None = None) -> None:
        self.commit_text()
        t = self.tools
        self._edit_item = item
        self._edit_pos = QPointF(item.pos if item else pos)
        size = item.size if item else t.width_for("text")
        color = item.color if item else t.color_for("text")
        bold = item.bold if item else t.bold
        italic = item.italic if item else t.italic
        family = item.family if item else DEFAULT_FONT
        self._edit_style = (size, color, bold, italic, family)
        ed = TextEditor(self)
        font = QFont(family)
        font.setPixelSize(max(6, int(round(size * self.view.zoom))))
        font.setBold(bold)
        font.setItalic(italic)
        ed.setFont(font)
        ed.setStyleSheet(f"QPlainTextEdit {{ background: rgba(0,0,0,38); color: {color}; "
                         f"border: 1px dashed {theme.ACCENT}; padding: 0px; "
                         f"selection-background-color: {theme.ACCENT}; }}")
        if item:
            ed.setPlainText(item.text)
            self._hidden.add(id(item))
            self._cache_dirty = True
        sp = self.view.to_screen(self._edit_pos)
        ed.move(int(sp.x()), int(sp.y()))
        ed.textChanged.connect(self._fit_editor)
        ed.finished.connect(self.commit_text)
        self._text_edit = ed
        self._fit_editor()
        ed.show()
        ed.setFocus()
        if item:
            ed.selectAll()
        self.text_editing_changed.emit(True)
        self.update()

    def _fit_editor(self) -> None:
        ed = self._text_edit
        if ed is None:
            return
        fm = QFontMetricsF(ed.font())
        lines = ed.toPlainText().split("\n")
        w = max([fm.horizontalAdvance(l) for l in lines] + [fm.horizontalAdvance("MMMM")]) + 6
        h = fm.lineSpacing() * len(lines) + 2
        ed.setFixedSize(int(w) + 2, int(h) + 2)

    def is_editing_text(self) -> bool:
        return self._text_edit is not None

    def commit_text(self) -> None:
        ed = self._text_edit
        if ed is None:
            return
        self._text_edit = None
        text = ed.toPlainText().rstrip()
        ed.hide()
        ed.deleteLater()
        item, self._edit_item = self._edit_item, None
        if item is not None:
            self._hidden.discard(id(item))
        self._cache_dirty = True
        size, color, bold, italic, family = self._edit_style
        if item is not None:
            if not text.strip():
                if self.doc.contains(item):
                    self.doc.delete_items([item])
            elif text != item.text:
                self.doc.change_items([item], lambda i: setattr(i, "text", text), "Edit text")
        elif text.strip():
            new = Text(self._edit_pos, text, size, bold, italic, family, color=color,
                       opacity=self.tools.opacity_for("text"))
            self.doc.add_item(new, text="Text")
        self.text_editing_changed.emit(False)
        self.setFocus()
        self.update()

    # ------------------------------------------------------------------ #
    # laser pointer
    # ------------------------------------------------------------------ #
    def laser_move(self, screen: QPointF) -> None:
        self._laser_pos = QPointF(screen)
        self.laser.add(screen)
        if not self._laser_timer.isActive():
            self._laser_timer.start()
        self._laser_repaint()

    def _laser_repaint(self) -> None:
        pad = self.tools.width_for("laser") * 3 + 6
        r = self.laser.bounds(pad) or QRectF()
        if self._laser_pos is not None:
            pr = QRectF(self._laser_pos.x() - pad, self._laser_pos.y() - pad, 2 * pad, 2 * pad)
            r = r.united(pr) if not r.isNull() else pr
        dirty = r.united(self._laser_dirty) if not self._laser_dirty.isNull() else r
        self._laser_dirty = QRectF(r)
        if not dirty.isNull():
            self.update(dirty.toAlignedRect())

    def _laser_tick(self) -> None:
        self.laser.prune()
        self._laser_repaint()
        if not self.laser:
            self._laser_timer.stop()

    # ------------------------------------------------------------------ #
    def sizeHint(self):
        return QSize(900, 600)
