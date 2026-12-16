"""Application controller: wires toolbar, overlay, canvas, tray and global hotkeys together."""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys

from PySide6.QtCore import QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QGuiApplication, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QSystemTrayIcon

from . import APP_NAME, APP_ORG, __version__
from .core import io as cbio
from .platform import winapi
from .state import AppSettings, ToolSettings, config_dir
from .ui import theme
from .ui.appicon import make_app_icon
from .ui.canvas_window import CanvasWindow
from .ui.overlay import BACKGROUNDS, OverlayController
from .ui.toolbar import COLLAPSED, FloatingToolbar
from .ui.widgets import Toast

log = logging.getLogger("creativeboard")

DEFAULT_HOTKEYS = {
    "toggle_mode": "Ctrl+Alt+D",     # drawing <-> interaction
    "toggle_visible": "Ctrl+Alt+Q",  # show / hide annotations
    "clear": "Ctrl+Alt+C",
    "screenshot": "Ctrl+Alt+S",
    "undo": "Ctrl+Alt+Z",
    "laser": "Ctrl+Alt+L",
    "toolbar": "Ctrl+Alt+T",         # cycle mini / expanded / dot
}

CONTEXT_POLL_MS = 250   # how often the foreground window / tab is checked


def setup_logging() -> None:
    try:
        os.makedirs(config_dir(), exist_ok=True)
        h = logging.handlers.RotatingFileHandler(os.path.join(config_dir(), "creativeboard.log"),
                                                 maxBytes=256_000, backupCount=2, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
    except OSError:
        pass


class CreativeBoardApp(QObject):
    def __init__(self, qapp: QApplication, settings: AppSettings | None = None,
                 hotkeys: bool = True, tray: bool = True):
        super().__init__()
        self.qapp = qapp
        self.settings = settings or AppSettings()
        self.tools = ToolSettings(self.settings)
        self.mode = "overlay"
        self.canvas: CanvasWindow | None = None
        self._quitting = False
        # Reuse the icon that was already set on the QApplication at startup.
        self.icon = qapp.windowIcon()

        self.toolbar = FloatingToolbar(self.tools, self.settings)
        self.overlay = OverlayController(self.tools, self.settings, self.toolbar)
        self.toast = Toast()
        self._wire()

        self.hotkeys = winapi.HotkeyManager()
        if hotkeys:
            self._register_hotkeys()
        self._context_timer = QTimer(self)
        self._context_timer.setInterval(CONTEXT_POLL_MS)
        self._context_timer.timeout.connect(self._poll_context)
        self.tray: QSystemTrayIcon | None = None
        if tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._build_tray()

    # ------------------------------------------------------------------ #
    def _wire(self) -> None:
        tb, ov = self.toolbar, self.overlay
        tb.interactToggled.connect(ov.set_interact)
        tb.undoRequested.connect(ov.undo)
        tb.redoRequested.connect(ov.redo)
        tb.clearRequested.connect(ov.clear)
        tb.screenshotRequested.connect(ov.screenshot)
        tb.regionRequested.connect(ov.begin_region_screenshot)
        tb.regionToCanvasRequested.connect(self.region_to_canvas)
        tb.saveRequested.connect(self.show_save_menu)
        tb.canvasRequested.connect(self.open_canvas)
        tb.annotationsVisibleToggled.connect(ov.set_annotations_visible)
        tb.doubleClickExitToggled.connect(ov.set_double_click_exit)
        tb.set_double_click_exit(ov.double_click_exit)
        tb.quitRequested.connect(self.quit)
        ov.interactChanged.connect(tb.set_interact_mode)
        ov.annotationsVisibleChanged.connect(tb.set_annotations_visible)
        ov.notify.connect(self.notify)
        ov.historyChanged.connect(self._history)
        self._history()
        tb.set_interact_mode(ov.interact)

    def _history(self) -> None:
        st = self.overlay.doc.undo_stack
        self.toolbar.set_history_state(st.can_undo, st.can_redo)

    def notify(self, text: str) -> None:
        self.toast.show_message(text, self.toolbar)

    # ------------------------------------------------------------------ #
    # lifecycle / modes
    # ------------------------------------------------------------------ #
    def start(self, canvas: bool = False) -> None:
        if canvas:
            self.open_canvas()
        else:
            self.enter_overlay_mode()

    def enter_overlay_mode(self) -> None:
        self.mode = "overlay"
        self.toolbar.show()
        self.overlay.start()
        self.toolbar.raise_()
        self._context_timer.start()

    def _poll_context(self) -> None:
        """Follow the foreground window so each tab keeps its own annotations."""
        if self.mode != "overlay" or self._quitting:
            return
        self.overlay.track_foreground()

    def open_canvas(self) -> None:
        self._context_timer.stop()
        if self.canvas is None:
            self.canvas = CanvasWindow(self.tools, self.settings)
            self.canvas.setWindowIcon(self.icon)
            self.canvas.overlayRequested.connect(self.close_canvas_to_overlay)
            self.canvas.closed.connect(self._canvas_closed)
        self.mode = "canvas"
        self.overlay.set_interact(True)
        self.overlay.window.hide()
        self.toolbar.hide()
        self.canvas.show()
        self.canvas.raise_()
        self.canvas.activateWindow()

    def close_canvas_to_overlay(self) -> None:
        if self.canvas is not None and self.canvas.maybe_save():
            self.canvas.hide()
            self.enter_overlay_mode()

    def _canvas_closed(self) -> None:
        self.canvas = None
        if not self._quitting:
            self.enter_overlay_mode()

    def show_existing(self) -> None:
        """Second launch / tray click: bring whatever is active to the front."""
        if self.mode == "canvas" and self.canvas is not None:
            self.canvas.showNormal()
            self.canvas.raise_()
            self.canvas.activateWindow()
        else:
            self.toolbar.show()
            if self.toolbar.mode == COLLAPSED:
                self.toolbar.set_mode("mini")
            self.toolbar.raise_()

    def quit(self) -> None:
        if self._quitting:
            return
        if self.canvas is not None:
            # Include text that is still being edited in the save decision.
            self.canvas.surface.commit_text()
            if not self.canvas.maybe_save():
                return
        self._quitting = True
        self._context_timer.stop()
        try:
            self.overlay.autosave()
            self.toolbar.save_state()
            self.tools.save()
            self.settings.sync()
        finally:
            self.hotkeys.unregister_all()
            if self.tray:
                self.tray.hide()
            self.overlay.shutdown()
            if self.canvas is not None:
                # The save prompt was already handled above; do not ask again
                # when closeEvent() fires during shutdown.
                self.canvas.force_close()
                self.canvas.close()
            self.toolbar.close()
            self.qapp.quit()

    def emergency_release(self) -> None:
        """Called after an unexpected error: never leave the user locked behind the overlay."""
        try:
            self.overlay.set_interact(True)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # saving annotations
    # ------------------------------------------------------------------ #
    def show_save_menu(self) -> None:
        m = QMenu(self.toolbar)
        m.addAction("Save annotations…", self.save_annotations)
        m.addAction("Export annotations as PNG…", self.export_annotations_png)
        m.addAction("Open annotations…", self.open_annotations)
        m.addAction("Restore last session", self._restore_session)
        m.addSeparator()
        m.addAction("Edit annotations in Canvas", self.send_to_canvas)
        pos = self.toolbar.save_btn.mapToGlobal(QPoint(0, self.toolbar.save_btn.height() + 4))
        menu_h = m.sizeHint().height()
        if pos.y() + menu_h > self.toolbar.screen().availableGeometry().bottom():
            pos = self.toolbar.save_btn.mapToGlobal(QPoint(0, -(menu_h + 4)))
        m.exec(pos)

    def _ask_path(self, title, flt, save=True, default="annotations.cbp") -> str:
        folder = self.settings.get("overlay/last_dir") or os.path.expanduser("~")
        # Determine an appropriate parent window so the dialog appears on the right
        # monitor and above always-on-top windows.
        parent = self.canvas if (self.mode == "canvas" and self.canvas is not None) else self.toolbar
        # a plain top-level dialog needs the overlay out of the way
        was_draw = not self.overlay.interact
        self.overlay.set_interact(True)
        if save:
            path, _ = QFileDialog.getSaveFileName(parent, title, os.path.join(folder, default), flt)
        else:
            path, _ = QFileDialog.getOpenFileName(parent, title, folder, flt)
        if path:
            self.settings.set("overlay/last_dir", os.path.dirname(path))
        if was_draw:
            self.overlay.set_interact(False)
        return path

    def save_annotations(self, path: str | None = None) -> None:
        path = path or self._ask_path("Save annotations", "CreativeBoard annotations (*.cbp)")
        if path:
            self.overlay.save_project(path)

    def export_annotations_png(self, path: str | None = None) -> None:
        path = path or self._ask_path("Export annotations", "PNG image (*.png)", default="annotations.png")
        if path:
            self.overlay.export_png(path)

    def open_annotations(self, path: str | None = None) -> None:
        path = path or self._ask_path("Open annotations", "CreativeBoard annotations (*.cbp)", save=False)
        if path:
            try:
                self.overlay.load_project(path)
            except cbio.ProjectError as e:
                self.overlay.notify.emit(str(e))

    def _restore_session(self) -> None:
        if not self.overlay.restore_last_session():
            self.notify("No previous session found")

    def send_to_canvas(self) -> None:
        """Copy overlay annotations into Canvas mode with a white background.

        If Canvas is already open and has unsaved changes, the user is prompted
        to save (or discard) before the content is replaced.
        """
        if self.canvas is not None and self.canvas.doc.modified:
            if not self.canvas.maybe_save():
                return
        self.open_canvas()
        new_doc = self.overlay.doc.clone_with_background("#FFFFFF")
        self.canvas.doc.replace_with(new_doc)
        self.canvas.doc.path = None
        self.canvas.surface.fit_to_window()

    def open_image_in_canvas(self, image: QPixmap) -> None:
        """Open *image* as the editable background of the Canvas window.

        If Canvas is already open with unsaved work the user is asked to save
        first.  The Canvas window is shown/raised afterwards.
        """
        if self.canvas is not None and self.canvas.doc.modified:
            if not self.canvas.maybe_save():
                return
        self.open_canvas()
        self.canvas.load_background_image(image)

    def region_to_canvas(self) -> None:
        """Trigger a region-capture that routes the result into Canvas instead of a file."""
        self.overlay.begin_region_screenshot(callback=self.open_image_in_canvas)

    # ------------------------------------------------------------------ #
    # hotkeys & tray
    # ------------------------------------------------------------------ #
    def _hotkey_actions(self):
        ov = self.overlay

        def _guard_overlay(fn):
            """Wrap *fn* so it only executes when the overlay is the active mode.

            Overlay-specific actions (clear, undo, toggle annotations, laser)
            must not silently modify the hidden overlay while Canvas is open.
            """
            def guarded():
                if self.mode != "overlay":
                    return
                fn()
            return guarded

        def laser():
            self.tools.tool = "laser"
            ov.set_interact(False)

        return {
            "toggle_mode":    _guard_overlay(ov.toggle_mode),
            "toggle_visible": _guard_overlay(lambda: ov.set_annotations_visible(not ov.annotations_visible)),
            "clear":          _guard_overlay(ov.clear),
            "screenshot":     ov.screenshot,          # works in both modes
            "undo":           _guard_overlay(ov.undo),
            "laser":          _guard_overlay(laser),
            "toolbar":        self.toolbar.cycle_mode, # works in both modes
        }

    def _register_hotkeys(self) -> None:
        if self.hotkeys.supported:
            self.qapp.installNativeEventFilter(self.hotkeys)
        failed = []
        for name, fn in self._hotkey_actions().items():
            combo = self.settings.get(f"hotkeys/{name}", DEFAULT_HOTKEYS[name])
            if not self.hotkeys.register(name, combo, fn):
                failed.append(combo)
        if failed and self.hotkeys.supported:
            log.warning("hotkeys unavailable: %s", ", ".join(failed))
            # Show a one-time non-intrusive toast so the user knows why a
            # hotkey isn't responding (in addition to the log entry).
            msg = "Hotkey conflict: " + ", ".join(failed) + " unavailable"
            QTimer.singleShot(1500, lambda: self.notify(msg))

    def _build_tray(self) -> None:
        t = QSystemTrayIcon(self.icon, self)
        t.setToolTip(f"{APP_NAME} — click to show the toolbar")
        m = QMenu()
        m.addAction("Show toolbar", self.show_existing)
        m.addAction("Drawing / Interaction mode", self.overlay.toggle_mode)
        bg = m.addMenu("Whiteboard background")
        for name in BACKGROUNDS:
            bg.addAction(name.capitalize() if name != "none" else "Transparent (desktop)",
                         lambda _=False, n=name: self.overlay.set_background(n))
        m.addAction("Move overlay to next screen", self.overlay.next_screen)
        m.addSeparator()
        m.addAction("Screenshot", self.overlay.screenshot)
        m.addAction("Screenshot of a region", self.overlay.begin_region_screenshot)
        m.addAction("Open Canvas", self.open_canvas)
        m.addSeparator()
        m.addAction("Quit", self.quit)
        t.setContextMenu(m)
        t.activated.connect(lambda r: self.show_existing()
                            if r == QSystemTrayIcon.ActivationReason.Trigger else None)
        t.show()
        self.tray = t
        self._tray_menu = m


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--version" in argv:
        print(f"{APP_NAME} {__version__}")
        return 0
    setup_logging()
    winapi.set_app_user_model_id()
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    qapp = QApplication(sys.argv[:1] + argv)
    qapp.setApplicationName(APP_NAME)
    qapp.setOrganizationName(APP_ORG)
    qapp.setApplicationVersion(__version__)
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setStyle("Fusion")
    qapp.setStyleSheet(theme.STYLESHEET)
    qapp.setFont(theme.ui_font(9.5))
    qapp.setWindowIcon(make_app_icon())

    from .single_instance import SingleInstance
    guard = SingleInstance()
    if not guard.is_primary:
        return 0

    # A second launch can arrive while the app is still being constructed.
    # Buffer it instead of dropping the notification.
    app_ref: list[CreativeBoardApp | None] = [None]
    pending_show = [False]

    def _on_show(_msg: str = "show") -> None:
        if app_ref[0] is not None:
            app_ref[0].show_existing()
        else:
            pending_show[0] = True

    guard.messageReceived.connect(_on_show)

    settings = AppSettings()
    if "--reset-settings" in argv:
        settings.reset()
    app = CreativeBoardApp(qapp, settings, hotkeys="--no-hotkeys" not in argv)
    app_ref[0] = app
    if pending_show[0]:
        pending_show[0] = False
        app.show_existing()

    def excepthook(et, ev, tb):
        log.error("Unhandled exception", exc_info=(et, ev, tb))
        app.emergency_release()
        sys.__excepthook__(et, ev, tb)

    sys.excepthook = excepthook
    app.start(canvas="--canvas" in argv)
    quit_ms = os.environ.get("CB_QUIT_AFTER_MS")      # used by the automated smoke test
    if quit_ms and quit_ms.isdigit():
        QTimer.singleShot(int(quit_ms), app.quit)
    if app.hotkeys.supported:
        QTimer.singleShot(1200, lambda: app.notify("CreativeBoard ready — Ctrl+Alt+D toggles drawing"))
    code = qapp.exec()
    app.hotkeys.unregister_all()   # idempotent; quit() already calls this but guard for clean exits
    return code
