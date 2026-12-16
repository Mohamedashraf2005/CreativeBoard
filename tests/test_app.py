import os
import subprocess
import sys

import pytest
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from creativeboard.app import DEFAULT_HOTKEYS, CreativeBoardApp
from creativeboard.core.contexts import ContextKey
from creativeboard.core.items import Shape, Stroke
from creativeboard.core.render import render_image
from creativeboard.state import AppSettings
from creativeboard.single_instance import SingleInstance
from tests.helpers import drag, line_pts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("creativeboard.state.config_dir", lambda: str(tmp_path))
    a = CreativeBoardApp(QApplication.instance(), AppSettings(str(tmp_path / "s.ini")),
                         hotkeys=False, tray=False)
    a.overlay.capture_delay_ms = 5
    a.start()
    QTest.qWait(5)
    yield a
    a._quitting = True
    if a.canvas:
        a.canvas.doc.undo_stack.set_clean()
        a.canvas.close()
    a.overlay.shutdown()
    a.toolbar.close()


def test_startup_shows_toolbar_and_click_through_overlay(app):
    assert app.toolbar.isVisible() and app.overlay.window.isVisible()
    assert app.overlay.interact and app.toolbar.interact_mode


def test_toolbar_tool_pick_starts_drawing_and_draws(app):
    app.toolbar.set_mode("expanded")
    app.toolbar.tool_btns["rect"].click()
    assert not app.overlay.interact and not app.toolbar.interact_mode
    assert app.toolbar.tool_btns["rect"].isChecked()
    drag(app.overlay.window, [(200, 200), (400, 330)])
    assert app.overlay.doc.item_count() == 1
    assert app.toolbar.undo_btn.isEnabled()
    app.toolbar.undo_btn.click()
    assert app.overlay.doc.item_count() == 0 and not app.toolbar.undo_btn.isEnabled()
    app.toolbar.redo_btn.click()
    assert app.overlay.doc.item_count() == 1


def test_interact_button_returns_to_click_through(app):
    app.toolbar.set_mode("mini")
    app.toolbar.tool_btns["pen"].click()
    assert not app.overlay.interact
    app.toolbar.interact_btn.click()
    assert app.overlay.interact and app.overlay.window.click_through


def test_toolbar_stays_above_overlay_flags(app):
    assert app.toolbar.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert app.overlay.window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint


def test_clear_and_eye_buttons(app):
    app.toolbar.set_mode("expanded")
    app.overlay.doc.add_item(Stroke([QPointF(1, 1), QPointF(9, 9)]))
    app.toolbar.clear_btn.click()
    assert app.overlay.doc.item_count() == 0
    app.toolbar.eye_btn.click()
    assert not app.overlay.annotations_visible and not app.overlay.window.isVisible()
    app.toolbar.eye_btn.click()
    assert app.overlay.annotations_visible


def test_open_canvas_swaps_modes_and_returns(app):
    app.open_canvas()
    assert app.mode == "canvas" and app.canvas.isVisible()
    assert not app.toolbar.isVisible() and not app.overlay.window.isVisible()
    app.canvas.overlayRequested.emit()
    assert app.mode == "overlay" and app.toolbar.isVisible() and app.overlay.window.isVisible()
    assert app.canvas.isHidden()
    app.open_canvas()
    app.canvas.close()
    QTest.qWait(5)
    assert app.mode == "overlay" and app.toolbar.isVisible() and app.canvas is None


def test_canvas_and_overlay_share_tool_settings(app):
    app.open_canvas()
    app.canvas.rail_btns["ellipse"].click()
    assert app.tools.tool == "ellipse"
    app.tools.color = "#00ff00"
    assert app.canvas.props.hex_label.text() == "#00FF00"


def test_save_menu_actions_with_paths(app, tmp_path):
    app.overlay.doc.add_item(Shape("rect", QPointF(5, 5), QPointF(80, 60), color="#ff0000"))
    cbp, png = str(tmp_path / "a.cbp"), str(tmp_path / "a.png")
    app.save_annotations(cbp)
    app.export_annotations_png(png)
    assert os.path.exists(cbp) and os.path.exists(png)
    app.overlay.clear()
    app.open_annotations(cbp)
    assert app.overlay.doc.item_count() == 1


def test_open_corrupt_annotations_notifies_not_crashes(app, tmp_path):
    bad = tmp_path / "bad.cbp"
    bad.write_text("nope")
    msgs = []
    app.overlay.notify.connect(msgs.append)
    app.open_annotations(str(bad))
    assert msgs and "Could not open" in msgs[-1]


def test_send_to_canvas_copies_annotations(app):
    app.overlay.doc.add_item(Shape("rect", QPointF(5, 5), QPointF(80, 60)))
    app.send_to_canvas()
    assert app.canvas.doc.item_count() == 1 and app.canvas.doc.path is None
    assert app.canvas.doc.background == "#ffffff"
    assert app.overlay.doc.item_count() == 1          # original untouched
    app.canvas.doc.undo_stack.set_clean()


def test_open_image_in_canvas_uses_image_as_background(app):
    img = QImage(64, 48, QImage.Format.Format_ARGB32)
    img.fill(QColor("#123456"))
    app.open_image_in_canvas(QPixmap.fromImage(img))
    assert app.mode == "canvas"
    assert (app.canvas.doc.page_width, app.canvas.doc.page_height) == (64, 48)
    assert app.canvas.doc.background is None and app.canvas.doc.background_image is not None
    assert not app.canvas.doc.modified
    assert QColor(render_image(app.canvas.doc).pixel(10, 10)).name() == "#123456"


def test_region_to_canvas_routes_capture_to_canvas(app, monkeypatch):
    captured = []
    monkeypatch.setattr(app.overlay, "begin_region_screenshot",
                        lambda callback=None: captured.append(callback))
    app.region_to_canvas()
    assert len(captured) == 1 and callable(captured[0])
    pix = QPixmap(20, 10)
    pix.fill(QColor("#00ff00"))
    captured[0](pix)
    assert app.mode == "canvas" and app.canvas.doc.background_image is not None


def test_open_image_in_canvas_cancelled_save_keeps_document(app, monkeypatch):
    app.open_canvas()
    app.canvas.doc.add_item(Shape("rect", QPointF(5, 5), QPointF(30, 30)))
    prompts = []
    monkeypatch.setattr(app.canvas, "maybe_save", lambda: prompts.append(True) or False)
    pix = QPixmap(20, 10)
    pix.fill(QColor("#00ff00"))
    app.open_image_in_canvas(pix)
    assert prompts == [True]
    assert app.canvas.doc.item_count() == 1 and app.canvas.doc.background_image is None


def test_overlay_hotkeys_are_guarded_in_canvas(app, monkeypatch):
    app.tools.tool = "pen"
    app.overlay.doc.add_item(Stroke([QPointF(1, 1), QPointF(30, 30)]))
    app.open_canvas()
    before_interact = app.overlay.interact
    screenshot_calls = []
    monkeypatch.setattr(app.overlay, "screenshot", lambda: screenshot_calls.append(True))
    acts = app._hotkey_actions()
    acts["clear"]()
    acts["undo"]()
    acts["toggle_mode"]()
    acts["laser"]()
    assert app.overlay.doc.item_count() == 1
    assert app.overlay.interact == before_interact
    assert app.tools.tool == "pen"
    acts["screenshot"]()
    assert screenshot_calls == [True]


def test_hotkey_conflict_notifies(app, monkeypatch):
    notifications = []
    monkeypatch.setattr(app, "notify", notifications.append)
    monkeypatch.setattr(app.hotkeys, "register", lambda *args: False)
    monkeypatch.setattr(type(app.hotkeys), "supported", property(lambda self: True))
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: fn())
    app._register_hotkeys()
    assert notifications and "Hotkey conflict" in notifications[-1]


def test_quit_saves_state_and_session(app, tmp_path):
    app.toolbar.set_mode("mini")
    app.tools.tool = "arrow"
    app.tools.color = "#abcdef"
    app.overlay.doc.add_item(Stroke([QPointF(1, 1), QPointF(30, 30)]))
    app.toolbar.move(321, 111)
    app.toolbar._save_position()
    app.qapp.quit = lambda: None            # don't stop the test runner
    app.quit()
    s2 = AppSettings(str(tmp_path / "s.ini"))
    assert s2.get("tools/current") == "arrow" and s2.get("tools/color_ink") == "#abcdef"
    assert s2.get("toolbar/mode") == "mini"
    assert os.path.exists(os.path.join(str(tmp_path), "last_session.cbp"))


def test_emergency_release_unlocks_overlay(app):
    app.overlay.set_interact(False)
    app.emergency_release()
    assert app.overlay.interact and app.overlay.window.click_through


def test_hotkey_actions_cover_all_defaults(app):
    acts = app._hotkey_actions()
    assert set(acts) == set(DEFAULT_HOTKEYS)
    acts["toggle_mode"]()
    assert not app.overlay.interact
    acts["toggle_mode"]()
    assert app.overlay.interact
    acts["laser"]()
    assert app.tools.tool == "laser" and not app.overlay.interact
    acts["toggle_visible"]()
    assert not app.overlay.annotations_visible
    acts["toggle_visible"]()
    before = app.toolbar.mode
    acts["toolbar"]()
    assert app.toolbar.mode != before


def test_show_existing_restores_collapsed_toolbar(app):
    app.toolbar.set_mode("collapsed")
    app.show_existing()
    assert app.toolbar.mode == "mini"


def test_single_instance_second_launch_notifies_first():
    key = f"cb-test-{os.getpid()}"
    first = SingleInstance(key)
    assert first.is_primary
    got = []
    first.messageReceived.connect(got.append)
    second = SingleInstance(key)
    assert not second.is_primary
    QTest.qWait(200)
    assert got == ["show"]
    first.server.close()


def test_single_instance_multiple_second_launches_all_notify():
    key = f"cb-test-multi-{os.getpid()}"
    first = SingleInstance(key)
    assert first.is_primary
    got = []
    first.messageReceived.connect(got.append)
    try:
        for _ in range(3):
            assert not SingleInstance(key).is_primary
        QTest.qWait(50)
        assert got == ["show", "show", "show"]
    finally:
        first.server.close()


def test_single_instance_framed_fragmented_message():
    key = f"cb-test-frag-{os.getpid()}"
    first = SingleInstance(key)
    assert first.is_primary
    got = []
    first.messageReceived.connect(got.append)
    sock = QLocalSocket()
    try:
        sock.connectToServer(key)
        assert sock.waitForConnected(1000)
        sock.write(b"sh")
        sock.flush()
        QTest.qWait(30)
        assert got == []
        sock.write(b"ow\n")
        sock.flush()
        QTest.qWait(100)
        assert got == ["show"]
    finally:
        sock.disconnectFromServer()
        first.server.close()


def test_foreground_switch_swaps_annotation_documents(app):
    ov = app.overlay
    ov.foreground_identity = lambda: (101, "Lecture 8.pdf - Microsoft Edge")
    app._poll_context()
    ov.set_interact(False)
    drag(ov.window, [(200, 200), (300, 300)])
    assert ov.doc.item_count() == 1
    lecture_8 = ov.doc

    ov.foreground_identity = lambda: (101, "Lecture 9.pdf - Microsoft Edge")
    app._poll_context()
    assert ov.doc is not lecture_8 and ov.doc.item_count() == 0
    assert not app.toolbar.undo_btn.isEnabled()      # history follows the new tab

    ov.foreground_identity = lambda: (101, "Lecture 8.pdf - Microsoft Edge")
    app._poll_context()
    assert ov.doc is lecture_8 and ov.doc.item_count() == 1
    assert app.toolbar.undo_btn.isEnabled()


def test_context_poll_only_runs_in_overlay_mode(app):
    ov = app.overlay
    ov.foreground_identity = lambda: (202, "Deck.pptx - PowerPoint")
    app.open_canvas()
    app._poll_context()
    assert ov.context == ContextKey()
    app.close_canvas_to_overlay()
    app._poll_context()
    assert ov.context == ContextKey(202, "Deck.pptx - PowerPoint")


def test_cli_version():
    out = subprocess.run([sys.executable, "-m", "creativeboard", "--version"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "CreativeBoard 1.1.0" in out.stdout


def test_full_app_launches_and_exits_cleanly(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", CB_QUIT_AFTER_MS="1500",
               APPDATA=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path))
    out = subprocess.run([sys.executable, "-m", "creativeboard", "--no-hotkeys"], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "Traceback" not in out.stderr
    assert os.path.exists(os.path.join(str(tmp_path), "CreativeBoard", "settings.ini"))
