"""Overlay input pass-through: wheel scrolling (#2) and double-click exit (#4)."""
import sys

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from creativeboard.platform import winapi
from creativeboard.state import AppSettings, ToolSettings
from creativeboard.ui.overlay import OverlayController
from creativeboard.ui.surface import DrawSurface
from creativeboard.ui.toolbar import FloatingToolbar
from creativeboard.core.document import Document


@pytest.fixture
def ov(tmp_path):
    c = OverlayController(ToolSettings(), AppSettings(str(tmp_path / "s.ini")))
    c.capture_delay_ms = 5
    c.start()
    QTest.qWait(5)
    yield c
    c.shutdown()


def wheel(widget, dy, dx=0, pos=(300, 200), mods=Qt.KeyboardModifier.NoModifier):
    p = QPointF(*pos)
    ev = QWheelEvent(p, widget.mapToGlobal(QPoint(*pos)), QPoint(dx, dy), QPoint(dx, dy),
                     Qt.MouseButton.NoButton, mods, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)
    return ev


def double_click(widget, pos=(300, 200)):
    p = QPointF(*pos)
    ev = QMouseEvent(QEvent.Type.MouseButtonDblClick, p, widget.mapToGlobal(QPoint(*pos)),
                     Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, ev)
    return ev


# --------------------------------------------------------------------------- #
# wheel pass-through (#2)
# --------------------------------------------------------------------------- #
def test_overlay_wheel_is_forwarded_not_swallowed(ov):
    seen = []
    ov.window.wheel_forwarder = lambda dx, dy, pos: seen.append((dx, dy, pos)) or True
    wheel(ov.window, -120)
    assert len(seen) == 1
    assert seen[0][1] == -120 and seen[0][0] == 0
    assert seen[0][2] == QPointF(300, 200)
    assert ov.window.view.offset == QPointF(0, 0)      # the overlay itself never scrolls


def test_overlay_wheel_without_forwarder_is_ignored(ov):
    ov.window.wheel_forwarder = None
    ev = wheel(ov.window, -120)
    assert not ev.isAccepted()


def test_region_selection_does_not_forward_the_wheel(ov):
    seen = []
    ov.window.wheel_forwarder = lambda dx, dy, pos: seen.append(dy) or True
    ov.window.begin_region(lambda rect: None)
    wheel(ov.window, -120)
    assert seen == []


def test_canvas_wheel_still_pans():
    s = DrawSurface(Document(800, 600), ToolSettings(), "canvas")
    s.resize(900, 700)
    s.show()
    QTest.qWait(1)
    wheel(s, 120)
    assert s.view.offset != QPointF(0, 0)


def test_wheel_forwarding_returns_bool_and_never_raises():
    # Holds on every platform: forward_wheel reports whether the event was forwarded.
    assert isinstance(winapi.forward_wheel(0, -120, 10, 10), bool)
    assert isinstance(winapi.forward_wheel(0, 0, 10, 10), bool)
    assert isinstance(winapi.forward_wheel(0, -120, 10, 10, skip=[1, 2]), bool)


@pytest.mark.skipif(sys.platform == "win32",
                    reason="asserts the non-Windows fallback; on Windows the Win32 path runs")
def test_wheel_forwarding_is_safe_off_windows():
    assert winapi.forward_wheel(0, -120, 10, 10) is False
    assert winapi.forward_wheel(0, 0, 10, 10) is False
    assert winapi.forward_wheel(0, -120, 10, 10, skip=[1, 2]) is False


def test_window_title_of_null_handle_is_empty():
    # Cross-platform: a null handle has no title anywhere.
    assert winapi.get_window_title(0) == ""


@pytest.mark.skipif(sys.platform == "win32",
                    reason="asserts the non-Windows fallback; on Windows a real window is found")
def test_foreground_identity_is_none_off_windows():
    assert winapi.foreground_identity() is None


# --------------------------------------------------------------------------- #
# double-click exit to the OS cursor (#4)
# --------------------------------------------------------------------------- #
def test_double_click_exit_is_off_by_default(ov):
    assert not ov.double_click_exit and not ov.window.double_click_exits
    ov.set_interact(False)
    calls = []
    ov.window._tool.double_click = calls.append
    double_click(ov.window)
    assert len(calls) == 1 and not ov.interact      # the active tool still gets it


def test_double_click_leaves_drawing_mode_when_enabled(ov):
    ov.set_double_click_exit(True)
    ov.set_interact(False)
    calls = []
    ov.window._tool.double_click = calls.append
    double_click(ov.window)
    assert calls == []                              # the tool does not also act on it
    assert ov.interact and ov.window.click_through


def test_double_click_exit_leaves_the_select_tool_alone(ov):
    ov.set_double_click_exit(True)
    ov.tools.tool = "select"
    ov.set_interact(False)
    calls = []
    ov.window._tool.double_click = calls.append
    double_click(ov.window)
    assert len(calls) == 1 and not ov.interact      # select keeps its double-click (edit text)


def test_double_click_exit_is_remembered(tmp_path):
    path = str(tmp_path / "s.ini")
    c = OverlayController(ToolSettings(), AppSettings(path))
    c.set_double_click_exit(True)
    c.shutdown()
    again = OverlayController(ToolSettings(), AppSettings(path))
    try:
        assert again.double_click_exit and again.window.double_click_exits
    finally:
        again.shutdown()


def test_toolbar_toggle_reports_the_new_value(tmp_path):
    tb = FloatingToolbar(ToolSettings(), AppSettings(str(tmp_path / "s.ini")))
    try:
        seen = []
        tb.doubleClickExitToggled.connect(seen.append)
        assert tb.double_click_exit is False
        tb.toggle_double_click_exit()
        tb.toggle_double_click_exit()
        assert seen == [True, False] and tb.double_click_exit is False
    finally:
        tb.close()
