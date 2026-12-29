"""音库浏览状态。筛选只改变可见列表，勾选始终按音库原始编号保存。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .library import Track


@dataclass
class Browser:
    tracks: list[Track]
    cursor: int = 0
    start: int = 0
    selected: set[int] = field(default_factory=set)
    query: str = ""
    editing: bool = False
    visible: list[Track] = field(init=False)
    _origin: tuple[int, int] = (0, 0)

    def __post_init__(self) -> None:
        self.visible = self.tracks

    @property
    def current(self) -> Track | None:
        return self.visible[self.cursor] if self.visible else None

    def chosen(self) -> list[Track]:
        if self.selected:
            return [track for track in self.tracks if track.index in self.selected]
        return [self.current] if self.current else []

    def window(self, rows: int) -> list[Track]:
        self.start = max(0, min(self.start, self.cursor, len(self.visible) - rows))
        self.start = max(self.start, self.cursor - rows + 1)
        return self.visible[self.start:self.start + rows]

    def clear_search(self) -> None:
        self.editing = False
        self.query = ""
        self.visible = self.tracks
        self.cursor, self.start = self._origin

    def edit(self, key: str) -> None:
        if key == "ESC":
            self.clear_search()
            return
        if key in ("\r", "\n"):
            self.editing = False
            if not self.query:
                self.clear_search()
            return
        if key in ("\x7f", "\b"):
            self.query = self.query[:-1]
        elif key.startswith("PASTE:"):
            self.query += key[6:]
        elif len(key) == 1 and key.isprintable():
            self.query += key
        else:
            return

        needle = self.query.strip().casefold()
        self.visible = [
            t for t in self.tracks
            if any(needle in text.casefold() for text in (t.name, t.filename, *t.tags))
        ]
        self.cursor = self.start = 0

    def navigate(self, key: str) -> None:
        count = len(self.visible)
        if key == "/":
            if not self.query:
                self._origin = self.cursor, self.start
            self.editing = True
        elif key == "ESC" and self.query:
            self.clear_search()
        elif key == "c":
            self.selected.clear()
        elif key in "123456789" and len(key) == 1:
            if int(key) <= len(self.tracks):
                if self.query:
                    self.clear_search()
                self.cursor = int(key) - 1
        elif count:
            if key in ("UP", "k"):
                self.cursor = (self.cursor - 1) % count
            elif key in ("DOWN", "j"):
                self.cursor = (self.cursor + 1) % count
            elif key in ("HOME", "END"):
                self.cursor = count - 1 if key == "END" else 0
            elif key == " ":
                self.selected.symmetric_difference_update({self.visible[self.cursor].index})
