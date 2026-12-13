"""The two Mentions blocks of the Folders & Tags view (below the Mentions
card's export buttons): "Most mentioned" — every mentions.md id, how many
channels mention it, the channel mentioning it most, and the average quality of
the posts that mention it (her own channel excluded) — and "Ethics" — one row
per channel with its Ethics score, names found, mentions, and its most
mentioned / most frequent id.

Both read the cached per-channel mention stats (see app.mentions_stats and
app.mentions.compute_channel_mentions_cache); a channel not calculated yet is
left out and counted in the status line, and each block's Calculate button
runs the (cached) calculation for the channels in its folder scope. Every
column of both tables sorts on a click — numbers numerically; an unknown
value (not calculated yet) counts as the lowest.
"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from ..folders import FolderStore
from ..mentions_stats import ethics_rows, has_stats, mention_sources, most_mentioned
from ..store import ChannelStore
from .dashboard_view import build_post_link, fmt_int
from .theme import COLORS
from .widgets import SectionCard

_ALL = "__all__"
_VISIBLE_ROWS = 20   # rows each block's table shows before it scrolls
_ROW_H = 30
_HEADER_H = 36
_PUBLIC_ID = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,}$")   # a public channel/profile username


def _public_url(rid: str) -> str:
    """t.me link for a mentions.md id that is a public @username, else ''."""
    return f"https://t.me/{rid[1:]}" if _PUBLIC_ID.match(rid or "") else ""


class _ModTable(QTableWidget):
    """QTableWidget remembering the modifiers of the last click/key — a
    checkbox toggle only surfaces as itemChanged, which carries none, and
    the Ethics list needs to know whether Shift was held (range select)."""

    def __init__(self, rows: int, cols: int, parent=None) -> None:
        super().__init__(rows, cols, parent)
        self.last_modifiers = Qt.KeyboardModifier.NoModifier

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self.last_modifiers = event.modifiers()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self.last_modifiers = event.modifiers()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        self.last_modifiers = event.modifiers()
        super().keyPressEvent(event)


class MentionLinksDialog(QDialog):
    """Plain-text list of the posts that mention one id (grouped by channel,
    one t.me link per line) with a Copy button."""

    def __init__(self, i18n, rid: str, sources: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("mstats_links_title", id=rid))
        self.resize(560, 460)
        lay = QVBoxLayout(self)
        self.edit = QPlainTextEdit()
        self.edit.setReadOnly(True)
        self.edit.setPlainText(self.build_text(sources))
        lay.addWidget(self.edit, 1)
        row = QHBoxLayout()
        self.status = QLabel("")
        self.status.setObjectName("hint")
        row.addWidget(self.status, 1)
        self.copy_btn = QPushButton(i18n.tr("mstats_links_copy"))
        self.copy_btn.clicked.connect(lambda: self._copy(i18n))
        row.addWidget(self.copy_btn)
        close = QPushButton(i18n.tr("mstats_links_close"))
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)

    @staticmethod
    def build_text(sources: list[dict]) -> str:
        blocks = []
        for src in sources:
            lines = [f"{src['label']} ({src['posts']})"]
            lines += [build_post_link(src["ref"], pid) for pid in src["post_ids"]]
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _copy(self, i18n) -> None:
        QGuiApplication.clipboard().setText(self.edit.toPlainText())
        self.status.setText(i18n.tr("mstats_links_copied"))


class _SortItem(QTableWidgetItem):
    """A cell that sorts by `key` (a number, or text) rather than by its
    displayed text; an unknown value (None) counts as the lowest."""

    def __init__(self, text: str, key=None) -> None:
        super().__init__(text)
        self._key = key

    def __lt__(self, other) -> bool:  # noqa: D401 (Qt sort hook)
        a, b = self._key, getattr(other, "_key", None)
        if a is None or b is None:
            return a is None and b is not None   # None first when ascending
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


class _MentionsBlock(SectionCard):
    """Shared shape: folder selector + Calculate + status line + table."""

    COLUMNS: tuple[str, ...] = ()
    DEFAULT_FOLDER_FIRST = False   # open on "photographers"/the first folder, not "All folders"
    _default_applied = False

    def __init__(self, i18n, folder_store: FolderStore, channel_store: ChannelStore,
                 on_calculate, title_key: str, hint_key: str) -> None:
        super().__init__(i18n.tr(title_key))
        self.i18n = i18n
        self.folder_store = folder_store
        self.channel_store = channel_store
        self._on_calculate = on_calculate
        self._title_key, self._hint_key = title_key, hint_key
        self._dirty = True
        self._summaries: list[dict] = []

        self.hint_lbl = QLabel(self.tr_(hint_key))
        self.hint_lbl.setObjectName("hint")
        self.hint_lbl.setWordWrap(True)
        self.body.addWidget(self.hint_lbl)

        row = self.btn_row = QHBoxLayout()
        self.folder_combo = QComboBox()
        self.folder_combo.currentIndexChanged.connect(lambda _i: self._rebuild())
        row.addWidget(self.folder_combo, 1)
        self.calc_btn = QPushButton(self.tr_("mstats_calc_btn"))
        self.calc_btn.setToolTip(self.tr_("mstats_calc_hint"))
        self.calc_btn.clicked.connect(self._calculate_clicked)
        row.addWidget(self.calc_btn)
        self.body.addLayout(row)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("hint")
        self.status_lbl.setWordWrap(True)
        self.body.addWidget(self.status_lbl)

        self.table = _ModTable(0, len(self.COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(_ROW_H)
        self.table.horizontalHeader().setFixedHeight(_HEADER_H)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        # First column takes the spare width; the rest fit their header/cells,
        # so no header is clipped ("Top channel (mentions)" etc.).
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(60)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, len(self.COLUMNS)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSortingEnabled(True)
        # Shows exactly _VISIBLE_ROWS rows and scrolls inside the block, so a
        # long list doesn't stretch the page.
        self.table.setFixedHeight(_HEADER_H + _VISIBLE_ROWS * _ROW_H + 2)
        self.table.setMouseTracking(True)
        self.table.cellEntered.connect(self._hover_cell)
        self.table.cellClicked.connect(self._cell_clicked)
        self.body.addWidget(self.table)
        self._set_headers()

    def tr_(self, key: str, **kw) -> str:
        return self.i18n.tr(key, **kw)

    def _is_clickable(self, row: int, col: int) -> bool:
        item = self.table.item(row, col)
        return item is not None and bool(item.data(Qt.ItemDataRole.UserRole))

    def _hover_cell(self, row: int, col: int) -> None:
        self.table.viewport().setCursor(Qt.CursorShape.PointingHandCursor
                                        if self._is_clickable(row, col) else Qt.CursorShape.ArrowCursor)

    def _cell_clicked(self, row: int, col: int) -> None:
        """Subclasses act on a click in a cell carrying UserRole data."""

    # ------------------------------------------------------------ plumbing
    def _set_headers(self) -> None:
        # The checkbox / links-icon columns have no title.
        self.table.setHorizontalHeaderLabels(
            ["" if k in ("mstats_col_check", "mstats_col_links") else self.tr_(k)
             for k in self.COLUMNS])

    def retranslate(self) -> None:
        self.title_lbl.setText(self.tr_(self._title_key))
        self.hint_lbl.setText(self.tr_(self._hint_key))
        self.calc_btn.setText(self.tr_("mstats_calc_btn"))
        self.calc_btn.setToolTip(self.tr_("mstats_calc_hint"))
        self._set_headers()
        if self.folder_combo.count():
            self.folder_combo.setItemText(0, self.tr_("mstats_all_folders"))
        self._rebuild()

    def refresh(self) -> None:
        """Channels/folders/caches changed: reload lazily (now if visible)."""
        self._dirty = True
        if self.isVisible():
            self._reload()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().showEvent(event)
        if self._dirty:
            self._reload()

    def _reload(self) -> None:
        self._dirty = False
        self._summaries = self.channel_store.list()
        current = self.folder_combo.currentData()
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        self.folder_combo.addItem(self.tr_("mstats_all_folders"), _ALL)
        for folder in self.folder_store.list_folders():
            self.folder_combo.addItem(folder["name"], folder["id"])
        idx = self.folder_combo.findData(current) if current else 0
        if self.DEFAULT_FOLDER_FIRST and not self._default_applied and self.folder_combo.count() > 1:
            # First load: open on "photographers" (else the first folder)
            # instead of "All folders"; after that the user's pick sticks.
            self._default_applied = True
            names = [self.folder_combo.itemText(i).casefold() for i in range(self.folder_combo.count())]
            idx = names.index("photographers") if "photographers" in names else 1
        self.folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.folder_combo.blockSignals(False)
        self._rebuild()

    def _scoped(self) -> list[dict]:
        folder_id = self.folder_combo.currentData()
        if folder_id in (None, _ALL):
            return self._summaries
        return [s for s in self._summaries
                if self.folder_store.folder_for_channel(s["key"]) == folder_id]

    def _calculate_clicked(self) -> None:
        keys = [s["key"] for s in self._scoped() if not has_stats(s)]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"), self.tr_("mstats_all_done"))
            return
        self._on_calculate(keys)

    def set_busy(self, busy: bool) -> None:
        self.calc_btn.setEnabled(not busy)

    def _status(self, scoped: list[dict]) -> None:
        missing = sum(1 for s in scoped if not has_stats(s))
        text = self.tr_("mstats_status", done=len(scoped) - missing, total=len(scoped))
        if missing:
            text += " " + self.tr_("mstats_missing", n=missing)
        self.status_lbl.setText(text)

    def _fill(self, rows: list[list[_SortItem]], sort_col: int, descending: bool) -> None:
        """Replaces the table's rows, keeping the user's clicked sort (or
        `sort_col` desc on the first fill)."""
        header = self.table.horizontalHeader()
        col = header.sortIndicatorSection() if self._sorted_once else sort_col
        order = header.sortIndicatorOrder() if self._sorted_once else (
            Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        for r, cells in enumerate(rows):
            for c, item in enumerate(cells):
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(True)
        self.table.sortItems(col, order)
        self._sorted_once = True

    _sorted_once = False

    def _rebuild(self) -> None:
        raise NotImplementedError


class MostMentionedCard(_MentionsBlock):
    COLUMNS = ("mstats_col_id", "mstats_col_channels", "mstats_col_top_channel",
               "mstats_col_avg_score", "mstats_col_links")
    _ID_COL, _LINKS_COL = 0, 4

    def __init__(self, i18n, folder_store, channel_store, on_calculate) -> None:
        super().__init__(i18n, folder_store, channel_store, on_calculate,
                         "mstats_most_title", "mstats_most_hint")
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(self._LINKS_COL, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(self._LINKS_COL, 48)

    def _rebuild(self) -> None:
        scoped = self._scoped()
        self._status(scoped)
        link_color = QColor(COLORS["accent"])
        rows = []
        for m in most_mentioned(scoped):
            model = _SortItem(m["id"], m["id"].casefold())
            tip = self.tr_("mstats_model_tip", posts=fmt_int(m["posts"]),
                           mentions=fmt_int(m["mentions"]))
            url = _public_url(m["id"])
            if url:   # a public channel: the id opens it
                font = QFont(model.font())
                font.setUnderline(True)
                model.setFont(font)
                model.setForeground(link_color)
                model.setData(Qt.ItemDataRole.UserRole, url)
                tip += "\n" + self.tr_("mstats_open_tip", url=url)
            model.setToolTip(tip)
            top = _SortItem(f"{m['top_channel']} ({fmt_int(m['top_count'])})", m["top_count"])
            top.setToolTip(self.tr_("mstats_top_tip"))
            links = _SortItem("🔗", None)
            links.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            links.setData(Qt.ItemDataRole.UserRole, m["id"])
            links.setToolTip(self.tr_("mstats_links_tip"))
            rows.append([model, _SortItem(fmt_int(m["channels"]), m["channels"]), top,
                         _SortItem(f"{m['avg_score']:.0f}", m["avg_score"]), links])
        self._fill(rows, sort_col=1, descending=True)

    def _cell_clicked(self, row: int, col: int) -> None:
        item = self.table.item(row, col)
        value = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not value:
            return
        if col == self._ID_COL:
            QDesktopServices.openUrl(QUrl(value))
        elif col == self._LINKS_COL:
            MentionLinksDialog(self.i18n, value, mention_sources(self._scoped(), value),
                               self).exec()


class EthicsCard(_MentionsBlock):
    COLUMNS = ("mstats_col_check", "mstats_col_channel", "mstats_col_ethics", "mstats_col_names",
               "mstats_col_credit", "mstats_col_mentions", "mstats_col_most_mentioned", "mstats_col_most_frequent")
    DEFAULT_FOLDER_FIRST = True
    _CHECK_COL = 0
    _KEY_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, i18n, folder_store, channel_store, on_calculate) -> None:
        super().__init__(i18n, folder_store, channel_store, on_calculate,
                         "mstats_ethics_title", "mstats_ethics_hint")
        self._checked: set[str] = set()      # ticked channel keys (survive re-sorts/rebuilds)
        self._anchor: int | None = None      # last toggled visual row, for Shift ranges
        self._filling = False
        self.refresh_btn = QPushButton(self.tr_("mstats_refresh_btn"))
        self.refresh_btn.setToolTip(self.tr_("mstats_refresh_hint"))
        self.refresh_btn.clicked.connect(self._refresh_clicked)
        self.btn_row.insertWidget(self.btn_row.indexOf(self.calc_btn), self.refresh_btn)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(self._CHECK_COL, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(self._CHECK_COL, 36)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._on_item_changed)

    def retranslate(self) -> None:
        self.refresh_btn.setText(self.tr_("mstats_refresh_btn"))
        self.refresh_btn.setToolTip(self.tr_("mstats_refresh_hint"))
        super().retranslate()

    def set_busy(self, busy: bool) -> None:
        super().set_busy(busy)
        self.refresh_btn.setEnabled(not busy)

    def checked_keys(self) -> list[str]:
        """Ticked channels that are in the current folder scope."""
        in_scope = {s["key"] for s in self._scoped()}
        return [k for k in self._checked if k in in_scope]

    def _refresh_clicked(self) -> None:
        keys = self.checked_keys()
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"), self.tr_("mstats_refresh_none"))
            return
        self._on_calculate(keys, True)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """A checkbox was toggled. With Shift held, every visible row between
        the last toggled one and this one takes its new state."""
        if self._filling or item.column() != self._CHECK_COL:
            return
        row, state = item.row(), item.checkState()
        shift = bool(self.table.last_modifiers & Qt.KeyboardModifier.ShiftModifier)
        rows = [row]
        if shift and self._anchor is not None and self._anchor != row:
            rows = list(range(min(self._anchor, row), max(self._anchor, row) + 1))
            self.table.blockSignals(True)   # don't re-enter for each row
            for r in rows:
                other = self.table.item(r, self._CHECK_COL)
                if other is not None:
                    other.setCheckState(state)
            self.table.blockSignals(False)
        self._anchor = row
        for r in rows:
            cell = self.table.item(r, self._CHECK_COL)
            key = cell.data(self._KEY_ROLE) if cell is not None else None
            if key:
                (self._checked.add if state == Qt.CheckState.Checked else self._checked.discard)(key)

    def _fill(self, rows, sort_col, descending) -> None:
        self._filling = True
        try:
            super()._fill(rows, sort_col, descending)
        finally:
            self._filling = False
        self._anchor = None   # rows just moved

    def _rebuild(self) -> None:
        scoped = self._scoped()
        self._status(scoped)
        rows = []
        for e in ethics_rows(scoped):
            def num(value):
                return _SortItem("—" if value is None else fmt_int(value), value)
            check = _SortItem("", None)
            check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Checked if e["key"] in self._checked
                                else Qt.CheckState.Unchecked)
            check.setData(self._KEY_ROLE, e["key"])
            ethics = _SortItem("—" if e["ethics"] is None else f"{e['ethics']}%", e["ethics"])
            most = (_SortItem(f"{e['most_mentioned']} ({fmt_int(e['most_mentioned_posts'])})",
                              e["most_mentioned_posts"]) if e["calculated"] and e["most_mentioned"]
                    else _SortItem("—", None))
            freq = (_SortItem(f"{e['most_frequent']} ({fmt_int(e['most_frequent_count'])})",
                              e["most_frequent_count"]) if e["calculated"] and e["most_frequent"]
                    else _SortItem("—", None))
            most.setToolTip(self.tr_("mstats_most_tip"))
            freq.setToolTip(self.tr_("mstats_freq_tip"))
            cp, pt = e["credit_posts"], e["posts_total"]
            credit = (_SortItem(f"{fmt_int(cp)} ({cp * 100 // pt}%)" if pt else fmt_int(cp), cp)
                      if cp is not None else _SortItem("—", None))
            credit.setToolTip(self.tr_("mstats_credit_tip"))
            rows.append([check, _SortItem(e["channel"], e["channel"].casefold()), ethics,
                         num(e["names"]), credit, num(e["mentions"]), most, freq])
        self._fill(rows, sort_col=5, descending=True)
