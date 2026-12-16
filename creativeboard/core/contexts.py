"""One annotation document per context (a tab, document or window).

The overlay covers the whole screen, but the user thinks in tabs: ink drawn over
"Lecture 8.pdf" should not float over "Lecture 9.pdf".  A context is identified
by the foreground window handle plus its title, because switching a browser tab
or an open document changes that title.

Each context keeps its own :class:`Document`, so it also keeps its own undo
history — swapping the documents over is enough, nothing is re-serialised.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Iterable

from .document import Document

MAX_CONTEXTS = 24


@dataclass(frozen=True)
class ContextKey:
    """Identity of the tab / document the overlay is drawing over."""

    hwnd: int = 0
    title: str = ""

    @classmethod
    def from_identity(cls, identity: tuple[int, str] | None) -> "ContextKey":
        if not identity:
            return cls()
        hwnd, title = identity
        return cls(int(hwnd or 0), (title or "").strip())

    @property
    def label(self) -> str:
        if self.title:
            return self.title
        return f"window {self.hwnd}" if self.hwnd else "screen"


class ContextStore:
    """Keeps one document per context, least recently used first."""

    def __init__(self, make_document: Callable[[], Document], limit: int = MAX_CONTEXTS):
        self._make = make_document
        self._limit = max(1, int(limit))
        self._docs: "OrderedDict[ContextKey, Document]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._docs)

    def __contains__(self, key: ContextKey) -> bool:
        return key in self._docs

    def keys(self) -> list[ContextKey]:
        return list(self._docs)

    def get(self, key: ContextKey) -> Document | None:
        return self._docs.get(key)

    def put(self, key: ContextKey, doc: Document) -> None:
        """Register *doc* as the document for *key* (most recently used)."""
        self._docs[key] = doc
        self._docs.move_to_end(key)
        self._trim(keep=key)

    def document_for(self, key: ContextKey) -> tuple[Document, bool]:
        """Return ``(document, created)`` for *key*, creating an empty one if needed."""
        doc = self._docs.get(key)
        created = doc is None
        if doc is None:
            doc = self._make()
            self._docs[key] = doc
        self._docs.move_to_end(key)
        self._trim(keep=key)
        return doc, created

    def _trim(self, keep: ContextKey) -> None:
        """Drop old contexts once the store is full; empty ones go first."""
        while len(self._docs) > self._limit:
            victims: Iterable[ContextKey] = [k for k in self._docs if k != keep]
            empty = next((k for k in victims if not self._docs[k].item_count()), None)
            victim = empty if empty is not None else next(iter(victims), None)
            if victim is None:
                return
            del self._docs[victim]
