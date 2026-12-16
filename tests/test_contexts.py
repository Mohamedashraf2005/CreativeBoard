"""Per-context annotation documents: one canvas per tab / document (issue #5)."""
import pytest
from PySide6.QtCore import QPointF
from PySide6.QtTest import QTest

from creativeboard.core.contexts import ContextKey, ContextStore
from creativeboard.core.document import Document
from creativeboard.core.items import Stroke
from creativeboard.state import AppSettings, ToolSettings
from creativeboard.ui.overlay import OverlayController
from tests.helpers import drag, line_pts

LECTURE_8 = ContextKey(11, "Lecture 8.pdf - Microsoft Edge")
LECTURE_9 = ContextKey(11, "Lecture 9.pdf - Microsoft Edge")


@pytest.fixture
def ov(tmp_path):
    c = OverlayController(ToolSettings(), AppSettings(str(tmp_path / "s.ini")))
    c.capture_delay_ms = 5
    c.start()
    QTest.qWait(5)
    yield c
    c.shutdown()


def stroke() -> Stroke:
    return Stroke([QPointF(1, 1), QPointF(9, 9)])


# --------------------------------------------------------------------------- #
# context identity
# --------------------------------------------------------------------------- #
def test_context_key_from_identity():
    assert ContextKey.from_identity((7, "  Lecture 8.pdf ")) == ContextKey(7, "Lecture 8.pdf")
    assert ContextKey.from_identity(None) == ContextKey(0, "")
    assert ContextKey.from_identity((0, "")).label == "screen"
    assert ContextKey.from_identity((42, "")).label == "window 42"
    assert ContextKey.from_identity((42, "Deck.pptx")).label == "Deck.pptx"


# --------------------------------------------------------------------------- #
# the store
# --------------------------------------------------------------------------- #
def test_store_keeps_one_document_per_context():
    store = ContextStore(lambda: Document(100, 50, None))
    a, created_a = store.document_for(LECTURE_8)
    b, created_b = store.document_for(LECTURE_9)
    again, created_again = store.document_for(LECTURE_8)
    assert created_a and created_b and not created_again
    assert a is not b and again is a
    assert len(store) == 2 and store.get(LECTURE_8) is a


def test_store_evicts_the_oldest_empty_context_first():
    store = ContextStore(lambda: Document(10, 10, None), limit=2)
    store.document_for(ContextKey(1, "A"))
    keep, _ = store.document_for(ContextKey(2, "B"))
    keep.add_item(stroke())
    store.document_for(ContextKey(3, "C"))
    assert ContextKey(1, "A") not in store.keys()
    assert ContextKey(2, "B") in store.keys() and ContextKey(3, "C") in store.keys()


def test_store_never_evicts_the_context_in_use():
    store = ContextStore(lambda: Document(10, 10, None), limit=1)
    first, _ = store.document_for(ContextKey(1, "A"))
    first.add_item(stroke())
    second, _ = store.document_for(ContextKey(2, "B"))
    assert store.keys() == [ContextKey(2, "B")] and store.get(ContextKey(2, "B")) is second


# --------------------------------------------------------------------------- #
# the overlay follows the foreground window
# --------------------------------------------------------------------------- #
def test_switching_tabs_keeps_annotations_apart(ov):
    ov.foreground_identity = lambda: (LECTURE_8.hwnd, LECTURE_8.title)
    assert ov.track_foreground()
    ov.set_interact(False)
    drag(ov.window, line_pts(100, 100, 300, 200))
    assert ov.doc.item_count() == 1
    tab_a = ov.doc

    ov.foreground_identity = lambda: (LECTURE_9.hwnd, LECTURE_9.title)
    assert ov.track_foreground()
    assert ov.doc is not tab_a and ov.doc.item_count() == 0     # clean canvas for tab B
    assert ov.window.doc is ov.doc

    ov.foreground_identity = lambda: (LECTURE_8.hwnd, LECTURE_8.title)
    assert ov.track_foreground()
    assert ov.doc is tab_a and ov.doc.item_count() == 1          # tab A restored


def test_each_context_keeps_its_own_undo_history(ov):
    ov.set_context(LECTURE_8)
    ov.set_interact(False)
    drag(ov.window, line_pts(100, 100, 200, 200))
    tab_a = ov.doc
    ov.set_context(LECTURE_9)
    ov.set_interact(False)
    drag(ov.window, line_pts(300, 300, 400, 400))
    ov.undo()
    assert ov.doc.item_count() == 0 and tab_a.item_count() == 1
    ov.set_context(LECTURE_8)
    assert ov.doc is tab_a and ov.doc.undo_stack.can_undo
    ov.undo()
    assert ov.doc.item_count() == 0


def test_switching_context_leaves_drawing_mode(ov):
    ov.set_context(LECTURE_8)
    ov.set_interact(False)
    assert not ov.interact
    ov.set_context(LECTURE_9)
    assert ov.interact and ov.window.click_through


def test_same_context_is_a_no_op(ov):
    assert ov.set_context(LECTURE_8)
    assert not ov.set_context(LECTURE_8)


def test_own_windows_are_not_a_context(ov):
    ov.set_context(LECTURE_8)
    hwnd = int(ov.window.winId())
    ov.foreground_identity = lambda: (hwnd, "CreativeBoard Overlay")
    assert not ov.track_foreground()
    assert ov.context == LECTURE_8


def test_unreadable_foreground_is_ignored(ov):
    ov.set_context(LECTURE_8)
    ov.foreground_identity = lambda: None
    assert not ov.track_foreground()
    assert ov.context == LECTURE_8


def test_restoring_a_context_with_annotations_reports_it(ov):
    msgs = []
    ov.notify.connect(msgs.append)
    ov.set_context(LECTURE_8)
    ov.doc.add_item(stroke())
    ov.set_context(LECTURE_9)
    assert msgs == []                                   # nothing to restore on a fresh tab
    ov.set_context(LECTURE_8)
    assert msgs and "Lecture 8" in msgs[-1]


def test_history_signal_follows_the_active_document(ov):
    seen = []
    ov.historyChanged.connect(lambda: seen.append(ov.doc.item_count()))
    ov.set_context(LECTURE_8)
    ov.doc.add_item(stroke())
    assert seen and seen[-1] == 1
    ov.set_context(LECTURE_9)
    assert seen[-1] == 0                                # toolbar undo state tracks the new tab


def test_new_context_matches_the_screen_size(ov):
    ov.set_context(LECTURE_8)
    assert (ov.doc.page_width, ov.doc.page_height) == (
        ov.screen.geometry().width(), ov.screen.geometry().height())
    assert ov.doc.background is None
