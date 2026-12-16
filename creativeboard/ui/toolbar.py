"""The floating toolbar: tiny, draggable, always on top, never steals focus."""
from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMenu, QVBoxLayout, QWidget

from ..state import AppSettings, ToolSettings
from ..platform import winapi
from . import theme
from .icons import draw_icon
from .widgets import ColorDot, ColorPopover, IconButton, MiniSlider

MINI, EXPANDED, COLLAPSED = "mini", "expanded", "collapsed"
MODES = (MINI, EXPANDED, COLLAPSED)

TOOL_BUTTONS = [
    ("select",      "Select — Move and resize annotations  (V)"),
    ("pen",         "Pen — Freehand drawing  (P)"),
    ("highlighter", "Highlighter — Semi-transparent marker  (H)"),
    ("eraser",      "Eraser — Erase strokes; hold Ctrl for whole object  (E)"),
    ("line",        "Line — Draw straight lines  (L)"),
    ("arrow",       "Arrow — Draw directional arrows  (A)"),
    ("rect",        "Rectangle — Draw rectangles and squares  (R)"),
    ("ellipse",     "Ellipse — Draw circles and ovals  (O)"),
    ("text",        "Text — Type text annotations  (T)"),
    ("laser",       "Laser Pointer — Temporary pointer for presenting  (K)"),
]
MINI_TOOLS = ("pen", "highlighter", "eraser")
WIDTH_RANGE = {"eraser": (4, 120), "text": (10, 140), "highlighter": (6, 70), "laser": (6, 40)}
BTN = 30
PAD = 7

# ---------------------------------------------------------------------------
# Action metadata registry — single source of truth for labels / icons / tips
# ---------------------------------------------------------------------------
# Format: key -> (icon_name, base_tooltip_text)
# Dynamic hotkey suffixes are appended at toolbar construction time.
_ACTION_REGISTRY: dict[str, tuple[str, str]] = {
    "interact":       ("interact", "Interaction Mode — Click through to your apps"),
    "draw":           ("draw",     "Drawing Mode — Annotate over your screen"),
    "undo":           ("undo",     "Undo last action"),
    "redo":           ("redo",     "Redo last action"),
    "clear":          ("trash",    "Clear all screen annotations"),
    "screenshot":     ("camera",   "Full Screen Capture — Save screenshot with annotations"),
    "region":         ("region",   "Region Capture — Capture a screen area to file/clipboard"),
    "region_canvas":  ("region",   "Screenshot to Canvas — Capture a screen area to edit in Canvas"),
    "save":           ("save",     "Save, export, or open annotations"),
    "canvas":         ("canvas",   "Open Canvas — Switch to standalone whiteboard workspace"),
    "eye":            ("eye",      "Show / Hide — Toggle annotation visibility"),
    "expand":         ("chev_r",   "Expand toolbar to show all tools"),
    "shrink":         ("chev_l",   "Shrink toolbar to mini mode"),
    "collapse":       ("minus",    "Collapse toolbar into a floating bubble"),
    "quit":           ("power",    "Quit CreativeBoard"),
}


def _build_tip(base: str, hotkey: str | None) -> str:
    """Append the active hotkey shortcut to a tooltip string."""
    if hotkey:
        return f"{base}  ({hotkey})"
    return base



class _Grip(QWidget):
    """Drag handle; ignores the mouse so the toolbar itself performs the drag."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(14, BTN)
        self.setCursor(Qt.CursorShape.SizeAllCursor)

    def paintEvent(self, e):
        p = QPainter(self)
        draw_icon(p, "grip", QRectF(self.rect()).adjusted(-4, 3, 4, -3), QColor(theme.TEXT_DIM))


class _Sep(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(9, BTN)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setPen(QPen(QColor(theme.BORDER), 1))
        x = self.width() // 2
        p.drawLine(x, 7, x, self.height() - 7)


class _Orb(QWidget):
    """Collapsed state: a small round 'CB' bubble."""

    clicked = Signal()

    def __init__(self):
        super().__init__()
        self.setFixedSize(BTN + 6, BTN + 6)
        self.active = False
        self._hover = False
        self.setToolTip("CreativeBoard — click to open")

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(theme.ACCENT) if self.active else QColor(theme.BG_RAISED))
        p.drawEllipse(r)
        p.setPen(QPen(QColor(theme.ACCENT_HOVER if self._hover else theme.BORDER), 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(r)
        p.setPen(QColor("white" if self.active else theme.TEXT))
        f = theme.ui_font(9.5, True)
        p.setFont(f)
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, "CB")


class FloatingToolbar(QWidget):
    # actions (handled by the app controller)
    interactToggled = Signal(bool)      # True = interaction (click-through) mode
    undoRequested = Signal()
    redoRequested = Signal()
    clearRequested = Signal()
    screenshotRequested = Signal()
    regionRequested = Signal()
    regionToCanvasRequested = Signal()  # capture a screen region and open it in Canvas
    saveRequested = Signal()
    canvasRequested = Signal()
    annotationsVisibleToggled = Signal(bool)
    doubleClickExitToggled = Signal(bool)   # double-click the screen to leave drawing mode
    quitRequested = Signal()
    modeChanged = Signal(str)

    def __init__(self, tools: ToolSettings, settings: AppSettings | None = None):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        self.setWindowTitle("CreativeBoard")
        self.tools = tools
        self.settings = settings
        self._mode = EXPANDED
        self._last_open_mode = MINI
        self._drag_off: QPoint | None = None
        self._drag_moved = False
        self._interact = True
        self._hover = False
        self._double_click_exit = (settings.get_bool("overlay/double_click_exit", False)
                                   if settings is not None else False)
        self._popover = ColorPopover()
        self._popover.colorPicked.connect(self._on_color_picked)
        self.animations = True
        # Build the per-action hotkey map so tooltips can include active shortcuts.
        self._hotkeys: dict[str, str] = {}
        if settings is not None:
            from ..app import DEFAULT_HOTKEYS
            for action, default in DEFAULT_HOTKEYS.items():
                self._hotkeys[action] = settings.get(f"hotkeys/{action}", default)

        self._vbox = QVBoxLayout(self)
        self._vbox.setSpacing(2)
        self._build_widgets()
        mode = settings.get("toolbar/mode", MINI) if settings else MINI
        self._mode = mode if mode in MODES else MINI
        if self._mode == COLLAPSED:
            self._last_open_mode = MINI
        else:
            self._last_open_mode = self._mode
        self._rebuild()
        self._restore_position()
        tools.changed.connect(self._sync)
        tools.tool_changed.connect(lambda _: self._sync("tool"))
        self._sync("tool")
        self.setWindowOpacity(0.9)

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    def _build_widgets(self) -> None:
        self.grip = _Grip()
        self.orb = _Orb()
        self.orb.hide()
        self.tool_btns: dict[str, IconButton] = {}
        for name, tip in TOOL_BUTTONS:
            b = IconButton(name, tip, BTN, checkable=True)
            b.clicked.connect(lambda _=False, n=name: self._pick_tool(n))
            b.doubleClicked.connect(lambda n=name: self._double_click_tool(n))
            self.tool_btns[name] = b
        self.color_btn = ColorDot(size=BTN)
        self.color_btn.clicked.connect(self._open_colors)
        self.slider = MiniSlider(1, 40, 4, width=84)
        self.slider.setToolTip("Size  (scroll to fine-tune)")
        self.slider.valueChanged.connect(self._on_width)
        self.fill_btn = IconButton("rect", "Shape fill: none / tint / solid", BTN, accent_checked=False)
        self.fill_btn.clicked.connect(self.tools.cycle_fill)
        hk_toggle = self._hotkeys.get("toggle_mode")
        self.interact_btn = IconButton("interact",
                                       _build_tip(_ACTION_REGISTRY["interact"][1], hk_toggle),
                                       BTN, icon_scale=0.66)
        self.interact_btn.clicked.connect(lambda: self.interactToggled.emit(not self._interact))
        hk_undo = None  # undo/redo use standard Ctrl+Z/Y inside canvas; overlay uses hotkeys
        self.undo_btn = IconButton("undo", "Undo  (Ctrl+Z)", BTN)
        self.undo_btn.clicked.connect(self.undoRequested)
        self.redo_btn = IconButton("redo", "Redo  (Ctrl+Y)", BTN)
        self.redo_btn.clicked.connect(self.redoRequested)
        self.clear_btn = IconButton("trash",
                                    _build_tip(_ACTION_REGISTRY["clear"][1],
                                               self._hotkeys.get("clear")),
                                    BTN, danger=True)
        self.clear_btn.clicked.connect(self.clearRequested)
        self.shot_btn = IconButton("camera",
                                   _build_tip(_ACTION_REGISTRY["screenshot"][1],
                                              self._hotkeys.get("screenshot")),
                                   BTN)
        self.shot_btn.clicked.connect(self.screenshotRequested)
        self.region_btn = IconButton("region",
                                     _build_tip(_ACTION_REGISTRY["region"][1], None),
                                     BTN)
        self.region_btn.clicked.connect(self.regionRequested)
        self.region_canvas_btn = IconButton("region",
                                            _build_tip(_ACTION_REGISTRY["region_canvas"][1], None),
                                            BTN, icon_scale=0.56)
        self.region_canvas_btn.clicked.connect(self.regionToCanvasRequested)
        self.save_btn = IconButton("save", _ACTION_REGISTRY["save"][1], BTN)
        self.save_btn.clicked.connect(self.saveRequested)
        self.canvas_btn = IconButton("canvas", _ACTION_REGISTRY["canvas"][1], BTN)
        self.canvas_btn.clicked.connect(self.canvasRequested)
        self.eye_btn = IconButton("eye",
                                  _build_tip(_ACTION_REGISTRY["eye"][1],
                                             self._hotkeys.get("toggle_visible")),
                                  BTN, checkable=True, accent_checked=False)
        self.eye_btn.clicked.connect(lambda: self._on_eye())
        self.more_btn = IconButton("chev_r", _ACTION_REGISTRY["expand"][1], BTN)
        self.more_btn.clicked.connect(lambda: self.set_mode(EXPANDED))
        self.less_btn = IconButton("chev_l", _ACTION_REGISTRY["shrink"][1], BTN)
        self.less_btn.clicked.connect(lambda: self.set_mode(MINI))
        self.collapse_btn = IconButton("minus", _ACTION_REGISTRY["collapse"][1], BTN)
        self.collapse_btn.clicked.connect(lambda: self.set_mode(COLLAPSED))
        self.quit_btn = IconButton("power", _ACTION_REGISTRY["quit"][1], BTN, danger=True)
        self.quit_btn.clicked.connect(self.quitRequested)
        self.orb.clicked.connect(lambda: self.set_mode(self._last_open_mode))
        self._seps = [_Sep() for _ in range(4)]
        self._spacer = _Spacer(14)
        self._all = ([self._spacer, self.grip, self.orb, self.color_btn, self.slider,
                      self.fill_btn, self.interact_btn, self.undo_btn, self.redo_btn,
                      self.clear_btn, self.shot_btn, self.region_btn, self.region_canvas_btn,
                      self.save_btn, self.canvas_btn, self.eye_btn, self.more_btn,
                      self.less_btn, self.collapse_btn, self.quit_btn]
                     + list(self.tool_btns.values()) + self._seps)
        for w in self._all:
            w.setParent(self)
            w.hide()

    def _clear_rows(self) -> None:
        while self._vbox.count():
            item = self._vbox.takeAt(0)
            lay = item.layout()
            if lay is not None:
                while lay.count():
                    lay.takeAt(0)       # widgets stay owned by the toolbar
                lay.deleteLater()
        for w in self._all:
            w.hide()

    def _add_row(self, widgets) -> None:
        row = QHBoxLayout()
        row.setSpacing(2)
        row.setContentsMargins(0, 0, 0, 0)
        for w in widgets:
            row.addWidget(w)
            w.show()
        self._vbox.addLayout(row)

    def _rebuild(self) -> None:
        self._clear_rows()
        tb, S = self.tool_btns, self._seps
        if self._mode == COLLAPSED:
            self._vbox.setContentsMargins(PAD - 3, PAD - 3, PAD - 3, PAD - 3)
            rows = [[self.orb]]
        elif self._mode == MINI:
            self._vbox.setContentsMargins(PAD + 3, PAD, PAD + 3, PAD)
            rows = [[self.grip, tb["pen"], tb["highlighter"], tb["eraser"], self.color_btn,
                     S[0], self.interact_btn, self.undo_btn, self.more_btn]]
        else:
            self._vbox.setContentsMargins(PAD + 3, PAD, PAD + 3, PAD)
            rows = [
                [self.grip] + [tb[n] for n, _ in TOOL_BUTTONS] + [S[0], self.interact_btn],
                [self._spacer, self.color_btn, self.slider, self.fill_btn, S[1], self.undo_btn,
                 self.redo_btn, self.clear_btn, S[2], self.shot_btn, self.region_btn,
                 self.region_canvas_btn, self.save_btn,
                 self.canvas_btn, S[3], self.eye_btn, self.less_btn, self.collapse_btn,
                 self.quit_btn],
            ]
        for r in rows:
            self._add_row(r)
        self._vbox.activate()
        self.setFixedSize(self._vbox.totalSizeHint())
        self.move(self._clamp(self.pos()))
        self.update()

    # ------------------------------------------------------------------ #
    # modes
    # ------------------------------------------------------------------ #
    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in MODES or mode == self._mode:
            return
        if mode != COLLAPSED:
            self._last_open_mode = mode
        self._mode = mode
        self._rebuild()
        self._sync("tool")
        if self.settings:
            self.settings.set("toolbar/mode", mode)
        self.modeChanged.emit(mode)

    def cycle_mode(self) -> None:
        order = [MINI, EXPANDED, COLLAPSED]
        self.set_mode(order[(order.index(self._mode) + 1) % 3])

    # ------------------------------------------------------------------ #
    # state sync
    # ------------------------------------------------------------------ #
    def set_interact_mode(self, interact: bool) -> None:
        self._interact = interact
        hk = self._hotkeys.get("toggle_mode")
        if interact:
            self.interact_btn.set_icon("draw")
            self.interact_btn.setToolTip(_build_tip(_ACTION_REGISTRY["draw"][1], hk))
        else:
            self.interact_btn.set_icon("interact")
            self.interact_btn.setToolTip(
                _build_tip(_ACTION_REGISTRY["interact"][1] + " — use your apps (Esc)", hk))
        self.orb.active = not interact
        self.orb.update()
        self._sync("tool")

    @property
    def interact_mode(self) -> bool:
        return self._interact

    def set_annotations_visible(self, visible: bool) -> None:
        self.eye_btn.setChecked(not visible)
        self.eye_btn.set_icon("eye" if visible else "eye_off")

    @property
    def double_click_exit(self) -> bool:
        return self._double_click_exit

    def set_double_click_exit(self, on: bool) -> None:
        self._double_click_exit = bool(on)

    def toggle_double_click_exit(self) -> None:
        self.set_double_click_exit(not self._double_click_exit)
        self.doubleClickExitToggled.emit(self._double_click_exit)

    def set_history_state(self, can_undo: bool, can_redo: bool) -> None:
        self.undo_btn.setEnabled(can_undo)
        self.redo_btn.setEnabled(can_redo)

    def _sync(self, prop: str) -> None:
        t = self.tools
        for name, b in self.tool_btns.items():
            b.setChecked(name == t.tool and not self._interact)
        self.color_btn.set_color(t.color)
        lo, hi = WIDTH_RANGE.get(t.width_category(t.tool), (1, 40))
        self.slider.set_range(lo, hi)
        self.slider.set_value(t.width, emit=False)
        self.fill_btn.set_icon({"none": "rect", "tint": "rect_fill", "solid": "rect_solid"}[t.fill_mode])
        shape_tool = t.tool in ("rect", "ellipse", "triangle", "diamond")
        self.fill_btn.setEnabled(shape_tool)

    def _pick_tool(self, name: str) -> None:
        self.tools.tool = name
        self._sync("tool")
        if self._interact:
            self.interactToggled.emit(False)    # choosing a tool starts drawing

    def _double_click_tool(self, name: str) -> None:
        """Double-clicking the active drawing tool exits drawing mode.

        Per the approved design (Option A): ``ToolSettings._tool`` is left
        unchanged so the tool is remembered for next time.  All tool buttons
        are unchecked and the app is pushed into interaction / click-through mode.
        """
        if self.tools.tool == name and not self._interact:
            # Force all buttons to unchecked appearance without changing _tool
            for b in self.tool_btns.values():
                b.setChecked(False)
            self.interactToggled.emit(True)

    def _on_width(self, v: float) -> None:
        self.tools.width = round(v)

    def _open_colors(self) -> None:
        self._popover.popup_at(self.color_btn, self.tools.color, self.tools.recent_colors)

    def _on_color_picked(self, c: str) -> None:
        self.tools.color = c

    def _on_eye(self) -> None:
        self.annotationsVisibleToggled.emit(not self.eye_btn.isChecked())

    # ------------------------------------------------------------------ #
    # painting
    # ------------------------------------------------------------------ #
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(4, 4, -4, -4)
        radius = r.height() / 2 if self._mode == COLLAPSED else 16
        for i, a in enumerate((8, 14, 22)):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, a))
            p.drawRoundedRect(r.adjusted(-3 + i, -3 + i + 1, 3 - i, 3 - i + 2), radius + 3 - i, radius + 3 - i)
        if self._mode != COLLAPSED:
            bg = QColor(theme.BG)
            bg.setAlpha(244)
            p.setBrush(bg)
            p.setPen(QPen(QColor(theme.BORDER), 1))
            p.drawRoundedRect(r, radius, radius)
            if not self._interact:      # thin accent line = drawing mode is live
                p.setPen(QPen(QColor(theme.ACCENT), 1.6))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # ------------------------------------------------------------------ #
    # dragging, snapping, position memory
    # ------------------------------------------------------------------ #
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_off = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._drag_moved = False
            e.accept()
        elif e.button() == Qt.MouseButton.RightButton:
            self._context_menu(e.globalPosition().toPoint())

    def mouseMoveEvent(self, e):
        if self._drag_off is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self._drag_moved = True
            self.move(self._snap(e.globalPosition().toPoint() - self._drag_off))

    def mouseReleaseEvent(self, e):
        if self._drag_off is not None:
            self._drag_off = None
            if self._drag_moved:
                self._save_position()
            elif self._mode == COLLAPSED:
                self.set_mode(self._last_open_mode)

    def mouseDoubleClickEvent(self, e):
        if self._mode == COLLAPSED:
            return
        self.set_mode(EXPANDED if self._mode == MINI else MINI)

    def enterEvent(self, e):
        self.setWindowOpacity(1.0)

    def leaveEvent(self, e):
        self.setWindowOpacity(0.78 if self._mode == COLLAPSED else 0.9)

    def _screen_geo(self, pt: QPoint | None = None) -> QRect:
        pt = pt or self.frameGeometry().center()
        scr = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _snap(self, top_left: QPoint, margin: int = 10) -> QPoint:
        geo = self._screen_geo(top_left + QPoint(self.width() // 2, self.height() // 2))
        x, y = top_left.x(), top_left.y()
        if abs(x - geo.left()) < 14:
            x = geo.left() + margin - 4
        if abs(x + self.width() - geo.right()) < 14:
            x = geo.right() - self.width() - margin + 4
        if abs(y - geo.top()) < 14:
            y = geo.top() + margin - 4
        if abs(y + self.height() - geo.bottom()) < 14:
            y = geo.bottom() - self.height() - margin + 4
        x = max(geo.left() - 4, min(x, geo.right() - self.width() + 4))
        y = max(geo.top() - 4, min(y, geo.bottom() - self.height() + 4))
        return QPoint(x, y)

    def _clamp(self, pt: QPoint) -> QPoint:
        geo = self._screen_geo(pt + QPoint(self.width() // 2, self.height() // 2))
        return QPoint(max(geo.left() - 4, min(pt.x(), geo.right() - self.width() + 4)),
                      max(geo.top() - 4, min(pt.y(), geo.bottom() - self.height() + 4)))

    def _save_position(self) -> None:
        if self.settings:
            self.settings.set_point("toolbar/pos", self.pos())
            self.settings.sync()

    def save_state(self) -> None:
        if self.settings:
            self.settings.set("toolbar/mode", self._mode)
            self._save_position()

    def _restore_position(self) -> None:
        pt = self.settings.get_point("toolbar/pos") if self.settings else None
        valid = False
        if pt is not None:
            for scr in QGuiApplication.screens():
                if scr.availableGeometry().adjusted(-20, -20, 20, 20).contains(pt):
                    valid = True
                    break
        if not valid:
            geo = QGuiApplication.primaryScreen().availableGeometry()
            pt = QPoint(geo.center().x() - self.width() // 2, geo.top() + 24)
        self.move(self._clamp(pt))

    def reset_position(self) -> None:
        geo = QGuiApplication.primaryScreen().availableGeometry()
        self.move(self._clamp(QPoint(geo.center().x() - self.width() // 2, geo.top() + 24)))
        self._save_position()

    # ------------------------------------------------------------------ #
    def _context_menu(self, global_pos: QPoint) -> None:
        m = QMenu(self)
        for label, mode in (("Mini", MINI), ("Expanded", EXPANDED), ("Collapsed (dot)", COLLAPSED)):
            a = m.addAction(label)
            a.setCheckable(True)
            a.setChecked(self._mode == mode)
            a.triggered.connect(lambda _=False, md=mode: self.set_mode(md))
        m.addSeparator()
        m.addAction("Interaction mode" if not self._interact else "Drawing mode",
                    lambda: self.interactToggled.emit(not self._interact))
        dbl = m.addAction("Double-click exits drawing mode")
        dbl.setCheckable(True)
        dbl.setChecked(self._double_click_exit)
        dbl.triggered.connect(self.toggle_double_click_exit)
        m.addAction("Open Canvas", self.canvasRequested)
        m.addAction("Reset position", self.reset_position)
        m.addSeparator()
        m.addAction("Quit CreativeBoard", self.quitRequested)
        m.exec(global_pos)

    def showEvent(self, e):
        super().showEvent(e)
        winapi.set_no_activate(self)


class _Spacer(QWidget):
    def __init__(self, w: int):
        super().__init__()
        self.setFixedSize(w, 1)
