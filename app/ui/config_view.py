"""Config screen: Telegram credentials + the "fetch a channel" card.

Combines tg-super-admin's Config tab (profiles, connection fields, QR / check
login, .env import-export) with a compact fetch panel that drives the
channel_stat tool in a background worker and emits the finished payload.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from PySide6.QtCore import QLocale, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QColorDialog, QComboBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..accounts import FIRST_ACCOUNT, SECOND_ACCOUNT, AccountStore
from ..activity import channel_activity_trend
from ..config import (
    CAP_LIMITS, CONN_FIELDS, HQ_CAP_POSTS_LIMITS, HQ_CAP_THRESHOLD_LIMITS, config_dir,
)
from ..errors import friendly_os_error
from ..folders import FolderStore
from ..periods import period_key_label, year_lag_last_month
from ..rating import (
    VIRAL_SHARE_DISPLAY_CAP, rating_adjustment, score_entries, set_custom_modifiers,
)
from ..scoring import post_gauge_value, post_score_raw
from ..store import ChannelStore
from ..tags import TagStore
from ..tools.channel_stat import run_channel_stat
from ..tools.comments_refresh import run_comments_refresh
from ..tools.lean_refresh import run_lean_refresh, run_recent_refresh
from ..tools.mentions_export import (
    run_mentions_stats_calculate,
    run_fairness_calculate, run_link_report_export, run_mentions_report_export,
)
from ..tools.mentions_refresh import run_mentions_refresh
from ..worker import CheckLoginWorker, ToolWorker
from .dashboard_view import fmt_int
from .folder_dialog import FolderManagerDialog
from .mentions_stats_cards import EthicsCard, MostMentionedCard
from .qr_login_dialog import QrLoginDialog
from .theme import ACCENT_PRESETS, COLORS, ZOOM_LEVELS, default_accent, fs
from .widgets import Card, SectionCard

PERIOD_KEYS = ["2y", "3y", "all"]
_MENTIONS_OLDEST_N = 10   # channels the "oldest mentions" button refreshes
_THEME_PREFS = ["system", "light", "dark", "black"]


def _channel_display_name(ch: dict) -> str:
    username = ch.get("username") or ""
    return f"@{username}" if username else (ch.get("title") or ch.get("key", "?"))


class _LeanTable(QTableWidget):
    """QTableWidget that remembers the keyboard modifiers of the last click
    or key press — a checkbox toggle surfaces only as `itemChanged`, which
    carries no modifiers, and the Lean refresh list needs to know whether
    Shift was held to tick a whole range (ConfigView._on_lean_item_changed)."""

    def __init__(self, rows: int, cols: int, parent=None) -> None:
        super().__init__(rows, cols, parent)
        self.last_modifiers = Qt.KeyboardModifier.NoModifier

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self.last_modifiers = event.modifiers()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self.last_modifiers = event.modifiers()   # the toggle lands in here
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        self.last_modifiers = event.modifiers()
        super().keyPressEvent(event)


class ConfigView(QWidget):
    channel_fetched = Signal(dict)   # full channel_stat payload
    folders_changed = Signal()
    tags_changed = Signal()
    checkpoints_changed = Signal()   # a folder's checkpoints were updated in place
    back_to_folder_stat = Signal()   # a Mentions-block job finished — return to Folders & Tags
    worker_started = Signal()        # a background job began — bring this screen up
    theme_change_requested = Signal(str)  # "system" | "light" | "dark" | "black"
    zoom_change_requested = Signal(str)   # "small" | "standard" | "large"
    accent_change_requested = Signal(str)  # "" (theme default) | "#RRGGBB"

    def __init__(self, cfg, i18n, folder_store: FolderStore, tag_store: TagStore,
                channel_store: ChannelStore, account_store: AccountStore,
                parent=None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.i18n = i18n
        self.folder_store = folder_store
        self.tag_store = tag_store
        self.channel_store = channel_store
        self.account_store = account_store
        self.worker: ToolWorker | None = None
        self.last_fetch_account = FIRST_ACCOUNT
        # Lean-refresh groups still to run after the current one — one per
        # Telegram account with channels assigned to it (see lean_refresh).
        self._lean_queue: list[tuple[int, list[str]]] = []
        self._lean_full_period: str | None = None
        self._lean_recent_only = False
        self._check_pending: list[int] = []
        self._check_lines: list[str] = []
        self._check_account = FIRST_ACCOUNT
        self._export_out_path: str | None = None  # set by a Mentions-export
                                                    # button click, read back
                                                    # in _finish_mentions_export
        self._build_ui()
        self._load_fields()

    def tr_(self, key: str, **kw) -> str:
        return self.i18n.tr(key, **kw)

    # --------------------------------------------------------------- build
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(34, 28, 40, 24)
        outer.setSpacing(18)

        header = QVBoxLayout()
        header.setSpacing(2)
        self.title_lbl = QLabel(self.tr_("nav_config"))
        self.title_lbl.setObjectName("pageTitle")
        header.addWidget(self.title_lbl)
        self.sub_lbl = QLabel(self.tr_("app_title"))
        self.sub_lbl.setObjectName("pageSub")
        header.addWidget(self.sub_lbl)
        outer.addLayout(header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(0, 0, 6, 0)
        root.setSpacing(18)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        root.addWidget(self._connection_card())
        root.addWidget(self._fetch_card())
        root.addWidget(self._caps_card())
        root.addWidget(self._instructions_card())
        root.addWidget(self._lean_refresh_card())
        root.addStretch()

        # Built here (this view owns all the folder/tag logic + the worker the
        # comments-refresh needs) but mounted at the top of the Folders & Tags
        # view — see MainWindow._build_ui / FolderStatView.mount_taxonomy_cards.
        # Built before _folders_card(): its own refresh_folders_list() call
        # at the end touches every folder-scoped combo, including this
        # card's — it has to exist first.
        self.mentions_export_card = self._mentions_export_card()
        self.folders_card = self._folders_card()
        self.tags_card = self._tags_card()

        # Every button that must be greyed out while a background worker runs
        # (the fetch/comments/lean jobs all share self.worker).
        self._busy_btns = [self.fetch_btn, self.refresh_mentions_btn, self.refresh_comments_btn,
                           self.lean_1mo_btn, self.lean_3mo_btn,
                           self.lean_selected_btn, self.lean_selected_2y_btn,
                           self.lean_selected_all_btn,
                           self.mentions_oldest_btn, self.mentions_selected_btn,
                           self.export_link_report_btn, self.export_mentions_report_btn,
                           self.most_mentioned_card.calc_btn, self.ethics_card.calc_btn, self.ethics_card.refresh_btn,
                           self.folders_export_md_btn]

    def _connection_card(self) -> Card:
        card = SectionCard("Telegram")

        prow = QHBoxLayout()
        self.profile_lbl = QLabel(self.tr_("profile"))
        prow.addWidget(self.profile_lbl)
        self.profile_combo = QComboBox()
        self.profile_combo.addItems(sorted(self.cfg.profiles))
        self.profile_combo.setCurrentText(self.cfg.current_profile)
        self.profile_combo.currentTextChanged.connect(self._switch_profile)
        prow.addWidget(self.profile_combo, 1)
        self.new_profile_btn = QPushButton(self.tr_("new_profile"))
        self.new_profile_btn.clicked.connect(self._new_profile)
        prow.addWidget(self.new_profile_btn)
        self.del_profile_btn = QPushButton(self.tr_("delete_profile"))
        self.del_profile_btn.clicked.connect(self._delete_profile)
        prow.addWidget(self.del_profile_btn)
        card.body.addLayout(prow)

        self.conn_form = QFormLayout()
        self.conn_form.setSpacing(10)
        self.edits: dict[str, QLineEdit] = {}
        for key in CONN_FIELDS:
            edit = QLineEdit()
            if key == "API_HASH":
                edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
            self.edits[key] = edit
            # Persist as soon as a field is left or Enter is pressed — not
            # only on "Save profile": the values are used by jobs (fetch,
            # Lean refresh, login) straight from the form, so a phone typed
            # and used without pressing Save was silently lost on restart.
            edit.editingFinished.connect(self._autosave_fields)
            self.conn_form.addRow(self.tr_(f"field_{key}"), edit)
        card.body.addLayout(self.conn_form)

        brow = QHBoxLayout()
        self.save_btn = QPushButton(self.tr_("save"))
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self._save)
        brow.addWidget(self.save_btn)
        self.qr_btn = QPushButton(self.tr_("qr_login_button"))
        self.qr_btn.clicked.connect(self._qr_login)
        brow.addWidget(self.qr_btn)
        self.qr2_btn = QPushButton(self.tr_("qr_login_button_2"))
        self.qr2_btn.setToolTip(self.tr_("qr_login_button_2_hint"))
        self.qr2_btn.clicked.connect(lambda: self._qr_login(SECOND_ACCOUNT))
        brow.addWidget(self.qr2_btn)
        self.check_login_btn = QPushButton(self.tr_("check_login_button"))
        self.check_login_btn.clicked.connect(self._check_login)
        brow.addWidget(self.check_login_btn)
        brow.addStretch()
        card.body.addLayout(brow)

        self.status = QLabel("")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        card.body.addWidget(self.status)

        theme_row = QHBoxLayout()
        self.theme_lbl = QLabel(self.tr_("menu_theme"))
        theme_row.addWidget(self.theme_lbl)
        self.theme_combo = QComboBox()
        self.theme_combo.addItems(
            [self.tr_(f"theme_{p}") for p in _THEME_PREFS])
        self.sync_theme_combo()
        self.theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)
        theme_row.addWidget(self.theme_combo, 1)
        card.body.addLayout(theme_row)

        zoom_row = QHBoxLayout()
        self.zoom_lbl = QLabel(self.tr_("zoom_label"))
        zoom_row.addWidget(self.zoom_lbl)
        self.zoom_combo = QComboBox()
        self.zoom_combo.addItems([self.tr_(f"zoom_{z}") for z in ZOOM_LEVELS])
        self.sync_zoom_combo()
        self.zoom_combo.currentIndexChanged.connect(self._on_zoom_combo_changed)
        zoom_row.addWidget(self.zoom_combo, 1)
        card.body.addLayout(zoom_row)

        # Accent colour, Telegram-style: a row of round swatches (the
        # reference themes' accents, see theme.ACCENT_PRESETS) plus the
        # theme's own default and a custom picker — applies to every theme.
        accent_row = QHBoxLayout()
        self.accent_lbl = QLabel(self.tr_("accent_label"))
        accent_row.addWidget(self.accent_lbl)
        accent_row.addSpacing(8)
        self.accent_swatches: list[tuple[str, QPushButton]] = []
        choices = [("", self.tr_("accent_default"), default_accent())]
        choices += [(hex_, name, hex_) for hex_, name in ACCENT_PRESETS]
        for value, name, shown in choices:
            btn = self._accent_swatch(value, name, shown)
            accent_row.addWidget(btn)
        self.accent_custom_btn = QPushButton("+")
        self.accent_custom_btn.setFixedSize(24, 24)
        self.accent_custom_btn.setToolTip(self.tr_("accent_custom"))
        self.accent_custom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.accent_custom_btn.clicked.connect(self._on_accent_custom_clicked)
        accent_row.addWidget(self.accent_custom_btn)
        accent_row.addStretch(1)
        card.body.addLayout(accent_row)
        self.sync_accent_swatches()

        loc_row = QHBoxLayout()
        self.loc_lbl = QLabel(self.tr_("config_location", path=str(self.cfg.path)))
        self.loc_lbl.setObjectName("hint")
        self.loc_lbl.setWordWrap(True)
        loc_row.addWidget(self.loc_lbl, 1)
        self.open_folder_btn = QPushButton(self.tr_("open_config_folder"))
        self.open_folder_btn.setObjectName("ghost")
        self.open_folder_btn.clicked.connect(self._open_config_folder)
        loc_row.addWidget(self.open_folder_btn)
        card.body.addLayout(loc_row)
        return card

    def _open_config_folder(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(config_dir())))

    def sync_theme_combo(self) -> None:
        pref = self.cfg.theme if self.cfg.theme in _THEME_PREFS else "system"
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(_THEME_PREFS.index(pref))
        self.theme_combo.blockSignals(False)

    def sync_zoom_combo(self) -> None:
        zoom = self.cfg.zoom if self.cfg.zoom in ZOOM_LEVELS else "standard"
        self.zoom_combo.blockSignals(True)
        self.zoom_combo.setCurrentIndex(ZOOM_LEVELS.index(zoom))
        self.zoom_combo.blockSignals(False)

    def _on_zoom_combo_changed(self, index: int) -> None:
        if 0 <= index < len(ZOOM_LEVELS):
            self.zoom_change_requested.emit(ZOOM_LEVELS[index])

    def _accent_swatch(self, value: str, name: str, shown: str) -> QPushButton:
        btn = QPushButton()
        btn.setFixedSize(24, 24)
        btn.setToolTip(name)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if not value:
            btn.setText("•")   # marks "the theme's own accent" apart from an identical preset
        btn.setProperty("accent_value", value)
        btn.setProperty("accent_shown", shown)
        btn.clicked.connect(lambda _=False, v=value: self.accent_change_requested.emit(v))
        self.accent_swatches.append((value, btn))
        return btn

    def _style_swatch(self, btn: QPushButton, selected: bool) -> None:
        shown = btn.property("accent_shown")
        ring = COLORS["text"] if selected else "transparent"
        btn.setStyleSheet(
            f"QPushButton {{ background: {shown}; border-radius: 12px; padding: 0px; "
            f"border: 2px solid {ring}; color: rgba(255, 255, 255, 200); font-size: 14px; }}"
            f"QPushButton:hover {{ border: 2px solid {COLORS['muted']}; }}")

    def sync_accent_swatches(self) -> None:
        """Ring the swatch matching cfg.accent; a custom colour (not one of
        the presets) gets shown on the "+" button instead."""
        current = (self.cfg.accent or "").upper()
        values = {v.upper() for v, _b in self.accent_swatches}
        for value, btn in self.accent_swatches:
            self._style_swatch(btn, value.upper() == current)
        custom = bool(current) and current not in values
        if custom:
            self.accent_custom_btn.setText("")
            self.accent_custom_btn.setStyleSheet(
                f"QPushButton {{ background: {current}; border-radius: 12px; padding: 0px; "
                f"border: 2px solid {COLORS['text']}; }}")
        else:
            self.accent_custom_btn.setText("+")
            self.accent_custom_btn.setStyleSheet(
                f"QPushButton {{ border: 1px dashed {COLORS['muted']}; border-radius: 12px; "
                f"padding: 0px; color: {COLORS['muted']}; font-weight: 700; }}")

    def _on_accent_custom_clicked(self) -> None:
        initial = QColor(self.cfg.accent) if self.cfg.accent else QColor(default_accent())
        color = QColorDialog.getColor(initial, self, self.tr_("accent_custom"))
        if color.isValid():
            self.accent_change_requested.emit(color.name().upper())

    def _on_theme_combo_changed(self, index: int) -> None:
        if 0 <= index < len(_THEME_PREFS):
            self.theme_change_requested.emit(_THEME_PREFS[index])

    def _fetch_card(self) -> Card:
        card = SectionCard(self.tr_("fetch_title"))
        self.fetch_card_ref = card

        self.fetch_help_lbl = QLabel(self.tr_("fetch_help"))
        self.fetch_help_lbl.setObjectName("hint")
        self.fetch_help_lbl.setWordWrap(True)
        card.body.addWidget(self.fetch_help_lbl)

        self.channel_lbl = QLabel(self.tr_("fetch_channel"))
        card.body.addWidget(self.channel_lbl)
        self.channel_edit = QLineEdit(self.cfg.get("CHANNEL_ID"))
        self.channel_edit.setPlaceholderText(self.tr_("fetch_channel_placeholder"))
        self.channel_edit.setClearButtonEnabled(True)
        card.body.addWidget(self.channel_edit)
        # Whether the typed channel is already tracked, and when it was last
        # fetched (see _update_channel_status).
        self.channel_status_lbl = QLabel("")
        self.channel_status_lbl.setObjectName("hint")
        self.channel_status_lbl.setWordWrap(True)
        card.body.addWidget(self.channel_status_lbl)
        self.channel_edit.textChanged.connect(lambda _t: self._update_channel_status())
        self._update_channel_status()

        self.fetch_form = QFormLayout()
        self.fetch_form.setSpacing(10)
        self.period_combo = QComboBox()
        self.period_combo.addItems([self.tr_(f"period_{k}") for k in PERIOD_KEYS])
        self.period_combo.setCurrentIndex(0)  # 2 years
        self.fetch_form.addRow(self.tr_("fetch_period"), self.period_combo)
        # Which Telegram account scans the channel — only shown once a second
        # phone is set (see _sync_account_combo). A private channel only one
        # of the accounts has joined is "not accessible" from the other.
        self.account_combo = QComboBox()
        self.account_combo.addItems(["", ""])
        self.fetch_form.addRow(self.tr_("fetch_account"), self.account_combo)
        self._sync_account_combo()
        card.body.addLayout(self.fetch_form)

        self.public_check = QCheckBox(self.tr_("fetch_public"))
        card.body.addWidget(self.public_check)

        brow = QHBoxLayout()
        self.fetch_btn = QPushButton(self.tr_("fetch_button"))
        self.fetch_btn.setObjectName("primary")
        self.fetch_btn.clicked.connect(self._on_fetch_clicked)
        brow.addWidget(self.fetch_btn)
        self.stop_btn = QPushButton(self.tr_("stop"))
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._on_stop)
        brow.addWidget(self.stop_btn)
        brow.addStretch()
        card.body.addLayout(brow)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setValue(0)
        card.body.addWidget(self.progress)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(4000)
        self.log_view.setFixedHeight(120)
        card.body.addWidget(self.log_view)
        return card

    def _caps_card(self) -> Card:
        """Config -> Followers Caps: every limit that depends on a channel's
        follower count, editable and saved as you change it (app-wide, in
        config.json — see app.config.CAP_DEFAULTS for what each one does and
        where it is used). Each cap carries a short description."""
        card = SectionCard(self.tr_("caps_title"))
        self.caps_card_ref = card
        self._caps_texts: list[tuple[QLabel, str]] = []   # (label, i18n key) for retranslate

        def _text(key: str, hint: bool = False, bold: bool = False) -> QLabel:
            lbl = QLabel(self.tr_(key))
            if hint:
                lbl.setObjectName("hint")
                lbl.setWordWrap(True)
            if bold:
                lbl.setStyleSheet("font-weight: 700;")
            self._caps_texts.append((lbl, key))
            return lbl

        card.body.addWidget(_text("caps_help", hint=True))

        def _scalar(key: str, label_key: str, hint_key: str) -> None:
            row = QHBoxLayout()
            lbl = _text(label_key, bold=True)
            row.addWidget(lbl, 1)
            spin = QSpinBox()
            lo, hi = CAP_LIMITS[key]
            spin.setRange(lo, hi)
            spin.setGroupSeparatorShown(True)
            spin.setValue(self.cfg.cap(key))
            spin.setFixedWidth(120)
            spin.valueChanged.connect(lambda v, k=key: self.cfg.set_cap(k, int(v)))
            self.caps_spins[key] = spin
            row.addWidget(spin)
            card.body.addLayout(row)
            card.body.addWidget(_text(hint_key, hint=True))

        self.caps_spins: dict[str, QSpinBox] = {}
        _scalar("followers_min", "caps_followers_min", "caps_followers_min_hint")
        _scalar("top_places", "caps_top_places", "caps_top_places_hint")
        _scalar("hq250_small_posts", "caps_hq250_small", "caps_hq250_small_hint")

        card.body.addWidget(_text("caps_hq_title", bold=True))
        card.body.addWidget(_text("caps_hq_hint", hint=True))
        self.caps_hq_rows: list[tuple[QSpinBox, QSpinBox]] = []
        for threshold, posts in self.cfg.cap("hq_followers_caps"):
            row = QHBoxLayout()
            row.addWidget(_text("caps_hq_under"))
            t_spin = QSpinBox()
            t_spin.setRange(*HQ_CAP_THRESHOLD_LIMITS)
            t_spin.setGroupSeparatorShown(True)
            t_spin.setValue(threshold)
            t_spin.setFixedWidth(120)
            row.addWidget(t_spin)
            row.addWidget(_text("caps_hq_max"))
            p_spin = QSpinBox()
            p_spin.setRange(*HQ_CAP_POSTS_LIMITS)
            p_spin.setValue(posts)
            p_spin.setFixedWidth(80)
            row.addWidget(p_spin)
            row.addWidget(_text("caps_hq_posts"))
            row.addStretch(1)
            card.body.addLayout(row)
            t_spin.valueChanged.connect(self._save_hq_caps)
            p_spin.valueChanged.connect(self._save_hq_caps)
            self.caps_hq_rows.append((t_spin, p_spin))

        brow = QHBoxLayout()
        self.caps_reset_btn = QPushButton(self.tr_("caps_reset"))
        self.caps_reset_btn.clicked.connect(self._reset_caps)
        brow.addWidget(self.caps_reset_btn)
        brow.addStretch(1)
        card.body.addLayout(brow)
        return card

    def _save_hq_caps(self, _value: int = 0) -> None:
        self.cfg.set_cap("hq_followers_caps",
                         [[t.value(), p.value()] for t, p in self.caps_hq_rows])

    def _reset_caps(self) -> None:
        """Back to the defaults — the spin boxes are refilled with signals
        blocked so the reset isn't saved row by row."""
        self.cfg.reset_caps()
        for key, spin in self.caps_spins.items():
            spin.blockSignals(True)
            spin.setValue(self.cfg.cap(key))
            spin.blockSignals(False)
        for (t_spin, p_spin), (threshold, posts) in zip(self.caps_hq_rows,
                                                        self.cfg.cap("hq_followers_caps")):
            for spin, value in ((t_spin, threshold), (p_spin, posts)):
                spin.blockSignals(True)
                spin.setValue(value)
                spin.blockSignals(False)

    def _instructions_card(self) -> QGroupBox:
        box = QGroupBox(self.tr_("instructions_title"))
        self.instructions_box = box
        box.setCheckable(True)
        box.setChecked(False)
        lay = QVBoxLayout(box)
        self.instructions_info = QLabel(self.tr_("instructions_text"))
        self.instructions_info.setWordWrap(True)
        self.instructions_info.setOpenExternalLinks(True)
        self.instructions_info.setTextFormat(Qt.TextFormat.RichText)
        self.instructions_info.setVisible(False)
        lay.addWidget(self.instructions_info)
        box.toggled.connect(self.instructions_info.setVisible)
        return box

    def _folders_card(self) -> Card:
        card = SectionCard(self.tr_("folder_section_title"))
        self.folders_card_ref = card

        self.folders_help_lbl = QLabel(self.tr_("folder_manage_help"))
        self.folders_help_lbl.setObjectName("hint")
        self.folders_help_lbl.setWordWrap(True)
        card.body.addWidget(self.folders_help_lbl)

        self.folders_list_lbl = QLabel()
        self.folders_list_lbl.setObjectName("hint")
        self.folders_list_lbl.setWordWrap(True)
        self.folders_list_lbl.setTextFormat(Qt.TextFormat.RichText)
        card.body.addWidget(self.folders_list_lbl)

        row = QHBoxLayout()
        self.folders_manage_btn = QPushButton(self.tr_("folder_manage"))
        self.folders_manage_btn.clicked.connect(self._open_folder_manager)
        row.addWidget(self.folders_manage_btn)
        row.addStretch()
        card.body.addLayout(row)

        export_row = QHBoxLayout()
        self.folders_export_md_btn = QPushButton(self.tr_("folder_export_md_btn"))
        self.folders_export_md_btn.setToolTip(self.tr_("folder_export_md_hint"))
        self.folders_export_md_btn.clicked.connect(self._on_export_folders_md)
        export_row.addWidget(self.folders_export_md_btn)
        self.folders_export_extra_chk = QCheckBox(self.tr_("folder_export_extra_cols"))
        self.folders_export_extra_chk.setToolTip(self.tr_("folder_export_extra_cols_hint"))
        self.folders_export_extra_chk.toggled.connect(
            lambda on: self.folders_export_period_combo.setEnabled(on))
        export_row.addWidget(self.folders_export_extra_chk)
        export_row.addStretch()
        # Which specific period Rating/Views/Viral share are computed over
        # — every Half-Year bucket across all tracked channels (newest
        # first), then every Season bucket the same way, then a trailing
        # "All time" entry (see _collect_export_periods/
        # _channel_period_metrics). No "Monthly" entries on purpose: a
        # single calendar month is too noisy a window for a per-channel
        # export meant to compare many channels at a glance.
        self.folders_export_period_combo = QComboBox()
        self.folders_export_period_combo.setToolTip(self.tr_("folder_export_period_hint"))
        self.folders_export_period_combo.setEnabled(self.folders_export_extra_chk.isChecked())
        self.refresh_export_periods()
        export_row.addWidget(self.folders_export_period_combo)
        card.body.addLayout(export_row)

        # "Calculate Ethics" — the export's own "Ethics" column (see
        # _build_folders_md) just reads each channel's *cached*
        # fairness_pct (empty if it's never been calculated — see
        # app.mentions.compute_channel_mentions_cache); this row is what
        # actually (re)calculates and caches it first, for whichever
        # channels the folder selector scopes to, before the MD gets
        # built — see _on_export_folders_md.
        ethics_row = QHBoxLayout()
        self.folders_export_ethics_chk = QCheckBox(self.tr_("folder_export_ethics_chk"))
        self.folders_export_ethics_chk.setToolTip(self.tr_("folder_export_ethics_hint"))
        self.folders_export_ethics_chk.toggled.connect(self._on_ethics_chk_toggled)
        ethics_row.addWidget(self.folders_export_ethics_chk)
        self.folders_export_ethics_folder_combo = QComboBox()
        self.folders_export_ethics_folder_combo.setToolTip(
            self.tr_("folder_export_ethics_folder_hint"))
        self.folders_export_ethics_folder_combo.setEnabled(
            self.folders_export_ethics_chk.isChecked())
        ethics_row.addWidget(self.folders_export_ethics_folder_combo, 1)
        # Further narrows the folder scope above to just its tagged
        # channels — e.g. "recalculate Ethics for this folder, but only
        # the ones I've actually tagged as worth tracking closely" rather
        # than every channel the folder happens to contain.
        self.folders_export_ethics_tags_chk = QCheckBox(self.tr_("folder_export_ethics_tags_chk"))
        self.folders_export_ethics_tags_chk.setToolTip(
            self.tr_("folder_export_ethics_tags_hint"))
        self.folders_export_ethics_tags_chk.setEnabled(
            self.folders_export_ethics_chk.isChecked())
        ethics_row.addWidget(self.folders_export_ethics_tags_chk)
        card.body.addLayout(ethics_row)

        # Per-channel hand-set Rating corrections (see app.rating).
        self.mod_title_lbl = QLabel(self.tr_("folder_mod_title"))
        self.mod_title_lbl.setStyleSheet("font-weight: 700;")
        card.body.addWidget(self.mod_title_lbl)
        self.mod_hint_lbl = QLabel(self.tr_("folder_mod_hint"))
        self.mod_hint_lbl.setObjectName("hint")
        self.mod_hint_lbl.setWordWrap(True)
        card.body.addWidget(self.mod_hint_lbl)
        self.mod_table = QTableWidget(0, 3)
        self.mod_table.verticalHeader().setVisible(False)
        self.mod_table.verticalHeader().setDefaultSectionSize(30)
        self.mod_table.horizontalHeader().setFixedHeight(34)
        self.mod_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.mod_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.mod_table.horizontalHeader().resizeSection(1, 130)
        self.mod_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.mod_table.setFixedHeight(34 + 5 * 30 + 2)   # 5 rows, then it scrolls
        self._mod_loading = False
        self._load_modifiers_table()
        self.mod_table.itemChanged.connect(self._on_modifier_changed)
        card.body.addWidget(self.mod_table)

        # Bulk move: every tracked channel into one folder at once, instead
        # of assigning them one by one from the sidebar's right-click menu —
        # handy right after creating a folder for a batch of channels
        # that were all fetched before any folders existed.
        self.danger_lbl = QLabel(self.tr_("folder_danger_zone"))
        self.danger_lbl.setStyleSheet(f"color: {COLORS['hot']}; font-weight: 700;")
        card.body.addWidget(self.danger_lbl)
        assign_all_row = QHBoxLayout()
        self.assign_all_lbl = QLabel(self.tr_("folder_assign_all_label"))
        assign_all_row.addWidget(self.assign_all_lbl)
        self.assign_all_combo = QComboBox()
        assign_all_row.addWidget(self.assign_all_combo, 1)
        self.assign_all_btn = QPushButton(self.tr_("folder_assign_all_btn"))
        self.assign_all_btn.setToolTip(self.tr_("folder_assign_all_hint"))
        self.assign_all_btn.clicked.connect(self._on_assign_all_clicked)
        assign_all_row.addWidget(self.assign_all_btn)
        card.body.addLayout(assign_all_row)

        # Keep the contents packed at the top — when this card is narrower
        # (and so taller) than the Tags card beside it, or vice-versa, the
        # shorter one shouldn't spread its rows to fill the leftover height.
        card.body.addStretch(1)

        self.refresh_folders_list()
        return card

    def _set_mod_headers(self) -> None:
        self.mod_table.setHorizontalHeaderLabels([
            self.tr_("folder_mod_col_channel"), self.tr_("folder_mod_col_value"),
            self.tr_("folder_mod_col_found")])

    def _load_modifiers_table(self) -> None:
        """Fill the Rating-modifier table from the saved caps (plus one blank
        row to type into) and install them for app.rating."""
        mods = self.cfg.cap("rating_modifiers")
        set_custom_modifiers(mods)
        self._mod_loading = True
        self.mod_table.setRowCount(0)
        for ident, value in mods.items():
            self._append_modifier_row(ident, str(value))
        self._append_modifier_row("", "")
        self._set_mod_headers()
        self._mod_loading = False

    def _append_modifier_row(self, ident: str, value: str) -> None:
        r = self.mod_table.rowCount()
        self.mod_table.insertRow(r)
        self.mod_table.setItem(r, 0, QTableWidgetItem(ident))
        val = QTableWidgetItem(value)
        val.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mod_table.setItem(r, 1, val)
        found = QTableWidgetItem("")
        found.setFlags(found.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.mod_table.setItem(r, 2, found)
        self._update_modifier_found(r)

    def _update_modifier_found(self, row: int) -> None:
        ident = (self.mod_table.item(row, 0).text() if self.mod_table.item(row, 0) else "").strip()
        found = self.channel_store.lookup(ident) if ident else None
        text = ""
        if ident:
            text = (found.get("title") or found["key"]) if found else self.tr_("folder_mod_not_found")
        self.mod_table.item(row, 2).setText(text)

    def _on_modifier_changed(self, item: QTableWidgetItem) -> None:
        """Any edit: re-read every non-blank row (a number in the value
        column — "-100", "+50" — and an id/@username), save, apply; keep one
        blank row at the end."""
        if self._mod_loading or item.column() == 2:
            return
        mods: dict[str, int] = {}
        for r in range(self.mod_table.rowCount()):
            ident = (self.mod_table.item(r, 0).text() or "").strip()
            raw = (self.mod_table.item(r, 1).text() or "").strip().replace("−", "-")
            try:
                value = int(raw)
            except ValueError:
                continue
            if ident and value:
                mods[ident] = value
        self._mod_loading = True
        self._update_modifier_found(item.row())
        last = self.mod_table.rowCount() - 1
        if (self.mod_table.item(last, 0).text().strip() or self.mod_table.item(last, 1).text().strip()):
            self._append_modifier_row("", "")
        self._mod_loading = False
        self.cfg.set_cap("rating_modifiers", mods)
        set_custom_modifiers(mods)

    def _tags_card(self) -> Card:
        card = SectionCard(self.tr_("tag_section_title"))
        self.tags_card_ref = card

        self.tags_help_lbl = QLabel(self.tr_("tag_manage_help"))
        self.tags_help_lbl.setObjectName("hint")
        self.tags_help_lbl.setWordWrap(True)
        card.body.addWidget(self.tags_help_lbl)

        self.tags_list_lbl = QLabel()
        self.tags_list_lbl.setObjectName("hint")
        self.tags_list_lbl.setWordWrap(True)
        self.tags_list_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.tags_list_lbl.setStyleSheet(f"font-size: {fs(14)}px;")
        card.body.addWidget(self.tags_list_lbl)

        row = QHBoxLayout()
        self.tags_load_btn = QPushButton(self.tr_("tag_load_md_btn"))
        self.tags_load_btn.setToolTip(self.tr_("tag_load_md_hint"))
        self.tags_load_btn.clicked.connect(self._on_load_tags_md)
        row.addWidget(self.tags_load_btn)
        row.addStretch()
        card.body.addLayout(row)
        card.body.addStretch(1)   # keep contents top-aligned — see _folders_card

        self.refresh_tags_list()
        return card

    def _mentions_export_card(self) -> Card:
        """Batch export of the Mentions view's own Link report / Mentions
        report (see app.ui.compare.mentions_view._open_link_report/
        _open_mentions_report) for a whole folder at once — one combined
        Markdown file, sections separated by channel title (see
        tools.mentions_export). Pure local computation over already-stored
        checkpoints, no live Telegram calls, but still routed through the
        same ToolWorker as every other batch action here (Mentions report
        runs full name extraction, real work for a large folder) — see
        _on_export_link_report_clicked/_on_export_mentions_report_clicked."""
        card = SectionCard(self.tr_("mentions_export_title"))
        self.mentions_export_card_ref = card

        self.mentions_export_help_lbl = QLabel(self.tr_("mentions_export_help"))
        self.mentions_export_help_lbl.setObjectName("hint")
        self.mentions_export_help_lbl.setWordWrap(True)
        card.body.addWidget(self.mentions_export_help_lbl)

        folder_row = QHBoxLayout()
        self.mentions_export_folder_lbl = QLabel(self.tr_("mentions_export_folder_label"))
        folder_row.addWidget(self.mentions_export_folder_lbl)
        self.mentions_export_folder_combo = QComboBox()
        folder_row.addWidget(self.mentions_export_folder_combo, 1)
        card.body.addLayout(folder_row)

        btn_row = QHBoxLayout()
        self.export_link_report_btn = QPushButton(self.tr_("mentions_export_link_btn"))
        self.export_link_report_btn.setToolTip(self.tr_("mentions_export_link_hint"))
        self.export_link_report_btn.clicked.connect(self._on_export_link_report_clicked)
        btn_row.addWidget(self.export_link_report_btn)
        self.export_mentions_report_btn = QPushButton(self.tr_("mentions_export_mentions_btn"))
        self.export_mentions_report_btn.setToolTip(self.tr_("mentions_export_mentions_hint"))
        self.export_mentions_report_btn.clicked.connect(self._on_export_mentions_report_clicked)
        btn_row.addWidget(self.export_mentions_report_btn)
        card.body.addLayout(btn_row)

        # Two sub-blocks under the buttons — see app.ui.mentions_stats_cards.
        self.most_mentioned_card = MostMentionedCard(
            self.i18n, self.folder_store, self.channel_store, self.mentions_stats_calculate)
        card.body.addWidget(self.most_mentioned_card)
        self.ethics_card = EthicsCard(
            self.i18n, self.folder_store, self.channel_store, self.mentions_stats_calculate)
        card.body.addWidget(self.ethics_card)

        self.mentions_export_empty_lbl = QLabel(self.tr_("folder_list_empty"))
        self.mentions_export_empty_lbl.setObjectName("hint")
        card.body.addWidget(self.mentions_export_empty_lbl)

        card.body.addStretch(1)   # keep contents top-aligned — see _folders_card
        return card

    # ------------------------------------------------------- lean refresh
    def _lean_refresh_card(self) -> Card:
        """Staleness list of every tracked channel plus one-click batch
        re-fetch of the stale ones — incremental, only the months since each
        was last fetched (see tools.lean_refresh). The batch buttons cover
        the common cases; per-row tick boxes + "Refresh selected" handle an
        arbitrary hand-picked set. The list defaults to oldest-fetch-first
        and re-sorts on any column-header click (_on_lean_header_clicked);
        it shows up to _LEAN_VISIBLE_ROWS rows before it scrolls. The
        folder-scoped "Refresh comments" control also lives here (moved from
        the Folders card)."""
        card = SectionCard(self.tr_("lean_refresh_title"))
        self.lean_card_ref = card

        self._lean_sort_col = 1        # Updated
        self._lean_sort_desc = False   # oldest fetch first

        self.lean_help_lbl = QLabel(self.tr_("lean_refresh_help") + " "
                                    + self.tr_("lean_refresh_account_help"))
        self.lean_help_lbl.setObjectName("hint")
        self.lean_help_lbl.setWordWrap(True)
        card.body.addWidget(self.lean_help_lbl)

        # "Refresh mentions": same lightweight partial re-fetch shape as
        # "Refresh comments" below, but patches `links` instead — only on
        # rows that already have text, since a post with no caption can't
        # carry a link either (see tools.mentions_refresh). For a folder
        # whose channels were fetched before link-extraction existed, or
        # whose posts' links have otherwise gone stale.
        mentions_row = QHBoxLayout()
        self.mentions_refresh_lbl = QLabel(self.tr_("folder_mentions_refresh_label"))
        mentions_row.addWidget(self.mentions_refresh_lbl)
        self.mentions_folder_combo = QComboBox()
        mentions_row.addWidget(self.mentions_folder_combo, 1)
        self.refresh_mentions_btn = QPushButton(self.tr_("folder_mentions_refresh_btn"))
        self.refresh_mentions_btn.setToolTip(self.tr_("folder_mentions_refresh_hint"))
        self.refresh_mentions_btn.clicked.connect(self._on_refresh_mentions_clicked)
        mentions_row.addWidget(self.refresh_mentions_btn)
        # Same folder as the combo: re-reads the mentions of that folder's
        # _MENTIONS_OLDEST_N least-recently-refreshed channels.
        self.mentions_oldest_btn = QPushButton(self.tr_("lean_mentions_oldest_btn", n=_MENTIONS_OLDEST_N))
        self.mentions_oldest_btn.setToolTip(self.tr_("lean_mentions_oldest_hint", n=_MENTIONS_OLDEST_N))
        self.mentions_oldest_btn.clicked.connect(self._on_mentions_oldest_clicked)
        mentions_row.addWidget(self.mentions_oldest_btn)
        # Same mentions job, for the rows ticked in the table below.
        self.mentions_selected_btn = QPushButton(self.tr_("lean_mentions_selected_btn"))
        self.mentions_selected_btn.setToolTip(self.tr_("lean_mentions_selected_hint"))
        self.mentions_selected_btn.clicked.connect(self._on_mentions_selected_clicked)
        mentions_row.addWidget(self.mentions_selected_btn)
        card.body.addLayout(mentions_row)

        # "Refresh comments" (moved here from the Folders card): a lightweight
        # partial re-fetch that only patches the `comments` field on each
        # channel's already-stored checkpoint rows (see tools.comments_refresh)
        # instead of a full re-scan — for a folder whose channels were fetched
        # before that field existed, or whose comment counts have gone stale.
        comments_row = QHBoxLayout()
        self.comments_refresh_lbl = QLabel(self.tr_("folder_comments_refresh_label"))
        comments_row.addWidget(self.comments_refresh_lbl)
        self.comments_folder_combo = QComboBox()
        comments_row.addWidget(self.comments_folder_combo, 1)
        self.refresh_comments_btn = QPushButton(self.tr_("folder_comments_refresh_btn"))
        self.refresh_comments_btn.setToolTip(self.tr_("folder_comments_refresh_hint"))
        self.refresh_comments_btn.clicked.connect(self._on_refresh_comments_clicked)
        comments_row.addWidget(self.refresh_comments_btn)
        card.body.addLayout(comments_row)

        btn_row = QHBoxLayout()
        # "Refresh selected" leads — it's the one used most; the batch
        # (by age) buttons, the heavier re-fetches and the mentions jobs
        # follow in their old order.
        self.lean_selected_btn = QPushButton(self.tr_("lean_refresh_selected_btn"))
        self.lean_selected_btn.setToolTip(self.tr_("lean_refresh_selected_hint"))
        self.lean_selected_btn.clicked.connect(self._on_lean_refresh_selected)
        btn_row.addWidget(self.lean_selected_btn)
        self.lean_1mo_btn = QPushButton(self.tr_("lean_refresh_1mo_btn"))
        self.lean_1mo_btn.setToolTip(self.tr_("lean_refresh_1mo_hint"))
        self.lean_1mo_btn.clicked.connect(lambda: self._on_lean_refresh_clicked("1mo"))
        btn_row.addWidget(self.lean_1mo_btn)
        self.lean_3mo_btn = QPushButton(self.tr_("lean_refresh_3mo_btn"))
        self.lean_3mo_btn.setToolTip(self.tr_("lean_refresh_3mo_hint"))
        self.lean_3mo_btn.clicked.connect(lambda: self._on_lean_refresh_clicked("3mo"))
        btn_row.addWidget(self.lean_3mo_btn)
        self.lean_selected_2y_btn = QPushButton(self.tr_("lean_refresh_selected_2y_btn"))
        self.lean_selected_2y_btn.setToolTip(self.tr_("lean_refresh_selected_2y_hint"))
        self.lean_selected_2y_btn.clicked.connect(self._on_lean_refresh_selected_2y)
        btn_row.addWidget(self.lean_selected_2y_btn)
        self.lean_selected_all_btn = QPushButton(self.tr_("lean_refresh_selected_all_btn"))
        self.lean_selected_all_btn.setToolTip(self.tr_("lean_refresh_selected_all_hint"))
        self.lean_selected_all_btn.clicked.connect(self._on_lean_refresh_selected_all)
        btn_row.addWidget(self.lean_selected_all_btn)
        btn_row.addStretch()
        card.body.addLayout(btn_row)


        self.lean_empty_lbl = QLabel(self.tr_("lean_refresh_empty"))
        self.lean_empty_lbl.setObjectName("hint")
        card.body.addWidget(self.lean_empty_lbl)

        # col 0 = a per-row tick for "Refresh selected"; the checkboxes live
        # in the cells (see refresh_lean_list), so edit triggers stay off but
        # the check state is still user-toggleable. Clicking any other column
        # header re-sorts the list (_on_lean_header_clicked).
        self.lean_table = _LeanTable(0, 7)
        # Last ticked row per checkbox column — the anchor a Shift-click
        # ranges from; reset whenever the list is rebuilt/re-sorted.
        self._lean_anchor: dict[int, int | None] = {0: None, self._LEAN_ACCOUNT_COL: None}
        self._set_lean_headers()
        self.lean_table.verticalHeader().setVisible(False)
        self.lean_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.lean_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        lean_header = self.lean_table.horizontalHeader()
        lean_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        lean_header.setSectionsClickable(True)
        lean_header.sectionClicked.connect(self._on_lean_header_clicked)
        self.lean_table.setColumnWidth(0, 34)
        self.lean_table.setColumnWidth(1, 150)
        self.lean_table.setColumnWidth(3, 140)
        self.lean_table.setColumnWidth(4, 110)
        self.lean_table.setColumnWidth(5, 96)
        self.lean_table.setColumnWidth(6, 130)
        self.lean_table.itemChanged.connect(self._on_lean_item_changed)
        card.body.addWidget(self.lean_table)

        self.refresh_lean_list()
        return card

    # Rows to keep visible before the list starts scrolling.
    _LEAN_VISIBLE_ROWS = 20
    # Table columns that re-sort the list when their header is clicked
    # (0 is the tick box). 4 (followers) defaults to descending, the rest asc.
    _LEAN_SORT_COLS = (1, 2, 3, 4, 5, 6)
    _LEAN_MENTIONS_COL = 6   # "<linked>/<names> (<days since refresh>d)"
    _LEAN_ACCOUNT_COL = 5   # tick = fetch this channel with the second account

    def _fit_lean_table_height(self, row_count: int) -> None:
        """Lock the table to show up to _LEAN_VISIBLE_ROWS rows, scrolling
        past that — the surrounding card would otherwise collapse it to a
        few rows."""
        shown = max(3, min(row_count, self._LEAN_VISIBLE_ROWS))
        row_h = self.lean_table.verticalHeader().defaultSectionSize()
        header_h = self.lean_table.horizontalHeader().height() or row_h
        self.lean_table.setFixedHeight(
            header_h + row_h * shown + 2 * self.lean_table.frameWidth())

    def _set_lean_headers(self) -> None:
        self.lean_table.setHorizontalHeaderLabels([
            "", self.tr_("lean_refresh_col_updated"),
            self.tr_("lean_refresh_col_channel"), self.tr_("folder_export_col_folder"),
            self.tr_("col_followers"), self.tr_("lean_refresh_col_account"),
            self.tr_("lean_refresh_col_mentions")])
        for col, key in ((self._LEAN_ACCOUNT_COL, "lean_refresh_col_account_hint"),
                         (self._LEAN_MENTIONS_COL, "lean_refresh_col_mentions_hint")):
            header_item = self.lean_table.horizontalHeaderItem(col)
            if header_item is not None:
                header_item.setToolTip(self.tr_(key))

    def _on_lean_item_changed(self, item: QTableWidgetItem) -> None:
        """A checkbox was toggled. With Shift held, every row between the
        last ticked one in that column and this one takes this box's new
        state (file-manager style range select). The account column also
        saves at once — it is routing metadata (see app.accounts), not part
        of a refresh's selection."""
        col, row = item.column(), item.row()
        if col not in self._lean_anchor:
            return
        state = item.checkState()
        anchor = self._lean_anchor[col]
        shift = bool(self.lean_table.last_modifiers & Qt.KeyboardModifier.ShiftModifier)
        rows = [row]
        if shift and anchor is not None and anchor != row:
            rows = list(range(min(anchor, row), max(anchor, row) + 1))
            self.lean_table.blockSignals(True)   # don't re-enter for each row
            for r in rows:
                other = self.lean_table.item(r, col)
                if other is not None:
                    other.setCheckState(state)
            self.lean_table.blockSignals(False)
        self._lean_anchor[col] = row
        if col == self._LEAN_ACCOUNT_COL:
            keys = [self.lean_table.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in rows]
            self.account_store.set_channels_account(
                keys, SECOND_ACCOUNT if state == Qt.CheckState.Checked else FIRST_ACCOUNT)

    def _on_lean_header_clicked(self, col: int) -> None:
        if col not in self._LEAN_SORT_COLS:
            return
        if col == self._lean_sort_col:
            self._lean_sort_desc = not self._lean_sort_desc
        else:
            self._lean_sort_col = col
            self._lean_sort_desc = col in (4, 5)   # followers / 2nd-account-first read best high-first; mentions: never/oldest first
        self.refresh_lean_list()

    def _lean_sort_value(self, ch: dict, folder: str):
        col = self._lean_sort_col
        if col == 2:
            return _channel_display_name(ch).casefold()
        if col == 3:
            return folder.casefold()
        if col == 4:
            return int(ch.get("members", 0) or 0)
        if col == 5:
            return self.account_store.account_for_channel(ch["key"])
        if col == 6:
            return ch.get("mentions_refreshed_at") or ""   # never refreshed sorts first
        return ch.get("fetched_at") or ""   # col 1 (Updated); missing sorts first

    def _mentions_cell(self, ch: dict, now: datetime) -> str:
        """"<linked>/<names> (<days>d)": names found in the channel's stored
        posts and how many of them sit next to a link (from the Ethics /
        Mentions cache), and days since "Refresh mentions" last re-read the
        links. "—" for any part not known yet."""
        linked, names = ch.get("mentions_linked"), ch.get("mentions_names")
        counts = f"{fmt_int(linked)}/{fmt_int(names)}" if linked is not None and names is not None else "—"
        at = self._parse_fetched_at(ch.get("mentions_refreshed_at", ""))
        days = f"{max(0, (now - at).days)}d" if at is not None else "—"
        return f"{counts} ({days})"

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _parse_fetched_at(value: str) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return dt.replace(tzinfo=None) if dt.tzinfo else dt

    def _lean_rows_sorted(self) -> list[dict]:
        """Every checkpoint summary, oldest fetch first (an unparseable /
        missing fetched_at sorts to the very top — most in need of a look).
        Fixed age order for the batch buttons; the table's own display order
        follows the clicked column header (see refresh_lean_list)."""
        return sorted(self.channel_store.list(), key=lambda d: d.get("fetched_at") or "")

    def _update_channel_status(self) -> None:
        """Under the Fetch card's channel field: "In the database: <title>,
        updated <date> (N days ago)" or "Not in the database yet"; blank
        while the field is empty."""
        text = self.channel_edit.text().strip()
        if not text:
            self.channel_status_lbl.setText("")
            return
        found = self.channel_store.lookup(text)
        if found is None:
            self.channel_status_lbl.setText(self.tr_("fetch_status_new"))
            self.channel_status_lbl.setStyleSheet(f"color: {COLORS['muted']};")
            return
        stamp = found.get("fetched_at") or ""
        when = self.tr_("fetch_status_unknown_date")
        try:
            dt = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
            days = (datetime.now(timezone.utc) - dt).days
            when = self.tr_("fetch_status_date", date=dt.strftime("%Y-%m-%d %H:%M"), days=max(days, 0))
        except ValueError:
            pass
        self.channel_status_lbl.setText(self.tr_(
            "fetch_status_have", title=found.get("title") or found.get("key", ""), when=when))
        self.channel_status_lbl.setStyleSheet(f"color: {COLORS['accent']};")

    def refresh_lean_list(self) -> None:
        self._update_channel_status()
        folder_names = {f["id"]: f["name"] for f in self.folder_store.list_folders()}
        folder_of = {ch["key"]: folder_names.get(
            self.folder_store.folder_for_channel(ch["key"]), "")
            for ch in self.channel_store.list()}
        rows = sorted(self.channel_store.list(),
                      key=lambda ch: self._lean_sort_value(ch, folder_of[ch["key"]]),
                      reverse=self._lean_sort_desc)
        self.account_store.prune({ch["key"] for ch in rows})
        self.lean_empty_lbl.setVisible(not rows)
        self.lean_table.setVisible(bool(rows))
        self.lean_table.blockSignals(True)   # itemChanged is for user ticks only
        self._lean_anchor = dict.fromkeys(self._lean_anchor)   # rows just moved
        self.lean_table.setRowCount(len(rows))
        now = self._utcnow()
        for i, ch in enumerate(rows):
            dt = self._parse_fetched_at(ch.get("fetched_at", ""))
            if dt is not None:
                updated = f"{dt:%Y-%m-%d} ({max(0, (now - dt).days)}d)"
            else:
                updated = ch.get("fetched_at") or "—"
            tick = QTableWidgetItem()
            tick.setFlags((tick.flags() & ~Qt.ItemFlag.ItemIsEditable)
                          | Qt.ItemFlag.ItemIsUserCheckable)
            tick.setCheckState(Qt.CheckState.Unchecked)
            tick.setData(Qt.ItemDataRole.UserRole, ch["key"])
            self.lean_table.setItem(i, 0, tick)
            self.lean_table.setItem(i, 1, QTableWidgetItem(updated))
            self.lean_table.setItem(i, 2, QTableWidgetItem(_channel_display_name(ch)))
            self.lean_table.setItem(i, 3, QTableWidgetItem(folder_of[ch["key"]]))
            self.lean_table.setItem(i, 4, QTableWidgetItem(fmt_int(ch.get("members", 0))))
            acct = QTableWidgetItem()
            acct.setFlags((acct.flags() & ~Qt.ItemFlag.ItemIsEditable)
                          | Qt.ItemFlag.ItemIsUserCheckable)
            acct.setCheckState(
                Qt.CheckState.Checked
                if self.account_store.account_for_channel(ch["key"]) == SECOND_ACCOUNT
                else Qt.CheckState.Unchecked)
            self.lean_table.setItem(i, self._LEAN_ACCOUNT_COL, acct)
            mentions_item = QTableWidgetItem(self._mentions_cell(ch, now))
            mentions_item.setToolTip(self.tr_("lean_refresh_col_mentions_hint"))
            self.lean_table.setItem(i, self._LEAN_MENTIONS_COL, mentions_item)
        self.lean_table.blockSignals(False)
        hdr = self.lean_table.horizontalHeader()
        hdr.setSortIndicatorShown(self._lean_sort_col in self._LEAN_SORT_COLS)
        hdr.setSortIndicator(
            self._lean_sort_col,
            Qt.SortOrder.DescendingOrder if self._lean_sort_desc
            else Qt.SortOrder.AscendingOrder)
        self._fit_lean_table_height(len(rows))

    def _lean_checked_keys(self) -> list[str]:
        out: list[str] = []
        for i in range(self.lean_table.rowCount()):
            item = self.lean_table.item(i, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(Qt.ItemDataRole.UserRole))
        return out

    def _lean_candidates(self, mode: str) -> list[dict]:
        rows = self._lean_rows_sorted()
        days = 30 if mode == "1mo" else 91
        cutoff = self._utcnow() - timedelta(days=days)
        out = []
        for ch in rows:
            dt = self._parse_fetched_at(ch.get("fetched_at", ""))
            if dt is None or dt < cutoff:
                out.append(ch)
        return out

    def _on_lean_refresh_clicked(self, mode: str) -> None:
        cands = self._lean_candidates(mode)
        if not cands:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("lean_refresh_none"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("lean_refresh_confirm", count=len(cands)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.lean_refresh([ch["key"] for ch in cands])

    def _on_lean_refresh_selected(self) -> None:
        keys = self._lean_checked_keys()
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("lean_refresh_none_selected"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("lean_refresh_confirm", count=len(keys)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.lean_refresh(keys)

    def _on_lean_refresh_selected_2y(self) -> None:
        keys = self._lean_checked_keys()
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("lean_refresh_none_selected"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("lean_refresh_full_confirm", count=len(keys)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.lean_refresh(keys, full_period="2y")

    def _on_lean_refresh_selected_all(self) -> None:
        keys = self._lean_checked_keys()
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("lean_refresh_none_selected"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("lean_refresh_all_confirm", count=len(keys)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        # "all" isn't a channel_stat.PERIOD_DAYS key, so period_cutoff()
        # falls through to its own no-cutoff default -- the same "any
        # unrecognized/empty key means all-time" rule the whole period
        # system already runs on, not a special case bolted on here.
        self.lean_refresh(keys, full_period="all")

    def lean_refresh(self, keys: list[str], full_period: str | None = None,
                     recent_only: bool = False) -> bool:
        """Start a lean (incremental) refresh of `keys` — the months since
        each was last fetched, merged in (see tools.lean_refresh). Shared by
        the Config card's batch buttons and the dashboard's Refresh button.
        With `full_period` (a channel_stat.PERIOD_DAYS key such as "2y", or
        "all" — deliberately not a real key, so period_cutoff() falls
        through to no cutoff at all) every key is instead fully re-scanned
        over that window — slower, but the only way to rebuild a channel's
        older history against current per-post fields. With `recent_only`,
        it instead re-reads just each channel's newest posts into its stored
        pool (see tools.lean_refresh.run_recent_refresh) — the dashboard's
        "Last 50 Posts" Refetch button. Returns True if a worker was
        started."""
        keys = [k for k in keys if k]
        if not keys:
            return False
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return False
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return False
        groups = self.account_store.group_by_account(keys)
        if any(acc == SECOND_ACCOUNT for acc, _ks in groups) \
                and not self.cfg.has_second_account():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn_2"))
            return False

        self.log_view.clear()
        self._lean_queue = groups
        self._lean_full_period = full_period
        self._lean_recent_only = recent_only
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self._start_next_lean_group()
        return True

    def _start_next_lean_group(self) -> None:
        """Runs the next account's channels. Each account is its own login
        and its own ToolWorker, one after the other — a Telegram client is
        one account — sharing this screen's log, progress bar and Stop."""
        account, keys = self._lean_queue.pop(0)
        if self.cfg.has_second_account():
            self._append_log(self.tr_("lean_refresh_account_log", account=account,
                                      count=len(keys)))
        tool = run_recent_refresh if self._lean_recent_only else run_lean_refresh
        self.worker = ToolWorker(tool,
                                 {"keys": keys, "full_period": self._lean_full_period},
                                 self.cfg.conn(account), parent=self,
                                 alt_conn=self.cfg.alt_conn(account))
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_lean_refresh_done)
        self.worker.start()

    def _on_lean_refresh_done(self, ok: bool, msg: str) -> None:
        if ok and self._lean_queue:
            # One account done, the next one still to go: keep the screen
            # busy, resync what was saved so far, and carry on.
            self.worker = None
            self.checkpoints_changed.emit()
            self.progress.setRange(0, 0)
            self._start_next_lean_group()
            return
        self._lean_queue = []
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        self.refresh_lean_list()
        if not ok:
            self._append_log(self.tr_("done_fail", msg=msg))
        # Each channel is saved as it finishes, so even a cancelled/failed
        # run has changed data on disk — always resync.
        self.checkpoints_changed.emit()

    def _set_busy(self, busy: bool) -> None:
        for btn in self._busy_btns:
            btn.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        if busy:
            # Bring the Config screen up so its progress bar / log are visible
            # even when the job was kicked off from another view's card.
            self.worker_started.emit()

    def refresh_tags_list(self) -> None:
        """One tag per line, biggest tag (most assigned channels) first,
        each followed by up to 3 of its biggest channels by followers — a
        quick "what's actually in this tag" glance without opening the
        sidebar's right-click menu on every channel."""
        tags = self.tag_store.list_tags()
        if not tags:
            self.tags_list_lbl.setText(self.tr_("tag_list_empty"))
            return
        summaries = {s["key"]: s for s in self.channel_store.list()}
        channels_by_tag: dict[str, list[dict]] = {}
        for key, name in self.tag_store.assignments.items():
            channels_by_tag.setdefault(name, []).append(summaries.get(key, {"key": key}))

        rows = []
        for t in tags:
            channels = sorted(channels_by_tag.get(t["name"], []),
                              key=lambda c: c.get("members", 0) or 0, reverse=True)
            rows.append((len(channels), t["name"], channels[:3]))
        rows.sort(key=lambda r: r[0], reverse=True)

        lines = []
        for count, name, top in rows:
            examples = ", ".join(html.escape(_channel_display_name(c)) for c in top)
            suffix = f" ({examples})" if examples else ""
            lines.append(f"{count} — {html.escape(name)}{suffix}")
        self.tags_list_lbl.setText("<br>".join(lines))

    def _on_load_tags_md(self) -> None:
        start_dir = str(Path(self.tag_store.source_path).parent) if self.tag_store.source_path \
            else str(Path.home() / "Desktop")
        path, _ = QFileDialog.getOpenFileName(
            self, self.tr_("tag_load_md_btn"), start_dir, "Markdown (*.md)")
        if not path:
            return
        try:
            n = self.tag_store.load_from_md(path)
        except OSError as exc:
            QMessageBox.warning(self, self.tr_("app_title"), friendly_os_error(exc))
            return
        if n == 0:
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("tag_load_md_empty"))
            return
        self.refresh_tags_list()
        self.tags_changed.emit()
        QMessageBox.information(self, self.tr_("app_title"), self.tr_("tag_load_md_done", n=n))

    def refresh_folders_list(self) -> None:
        if hasattr(self, "most_mentioned_card"):
            self.most_mentioned_card.refresh()
            self.ethics_card.refresh()
        current_mentions_folder_id = self.mentions_folder_combo.currentData()
        self.mentions_folder_combo.blockSignals(True)
        self.mentions_folder_combo.clear()
        for folder in self.folder_store.list_folders():
            self.mentions_folder_combo.addItem(folder["name"], folder["id"])
        if self.mentions_folder_combo.count():
            idx = self.mentions_folder_combo.findData(current_mentions_folder_id)
            self.mentions_folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.mentions_folder_combo.blockSignals(False)
        has_mentions_folders = self.mentions_folder_combo.count() > 0
        self.mentions_refresh_lbl.setVisible(has_mentions_folders)
        self.mentions_folder_combo.setVisible(has_mentions_folders)
        self.refresh_mentions_btn.setVisible(has_mentions_folders)

        current_folder_id = self.comments_folder_combo.currentData()
        self.comments_folder_combo.blockSignals(True)
        self.comments_folder_combo.clear()
        for folder in self.folder_store.list_folders():
            self.comments_folder_combo.addItem(folder["name"], folder["id"])
        if self.comments_folder_combo.count():
            idx = self.comments_folder_combo.findData(current_folder_id)
            self.comments_folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.comments_folder_combo.blockSignals(False)
        has_folders = self.comments_folder_combo.count() > 0
        self.comments_refresh_lbl.setVisible(has_folders)
        self.comments_folder_combo.setVisible(has_folders)
        self.refresh_comments_btn.setVisible(has_folders)

        current_assign_id = self.assign_all_combo.currentData()
        self.assign_all_combo.blockSignals(True)
        self.assign_all_combo.clear()
        for folder in self.folder_store.list_folders():
            self.assign_all_combo.addItem(folder["name"], folder["id"])
        if self.assign_all_combo.count():
            idx = self.assign_all_combo.findData(current_assign_id)
            self.assign_all_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.assign_all_combo.blockSignals(False)
        self.assign_all_lbl.setVisible(has_folders)
        self.assign_all_combo.setVisible(has_folders)
        self.assign_all_btn.setVisible(has_folders)

        current_export_folder_id = self.mentions_export_folder_combo.currentData()
        self.mentions_export_folder_combo.blockSignals(True)
        self.mentions_export_folder_combo.clear()
        for folder in self.folder_store.list_folders():
            self.mentions_export_folder_combo.addItem(folder["name"], folder["id"])
        if self.mentions_export_folder_combo.count():
            idx = self.mentions_export_folder_combo.findData(current_export_folder_id)
            self.mentions_export_folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.mentions_export_folder_combo.blockSignals(False)
        has_export_folders = self.mentions_export_folder_combo.count() > 0
        self.mentions_export_folder_lbl.setVisible(has_export_folders)
        self.mentions_export_folder_combo.setVisible(has_export_folders)
        self.export_link_report_btn.setVisible(has_export_folders)
        self.export_mentions_report_btn.setVisible(has_export_folders)
        self.mentions_export_empty_lbl.setVisible(not has_export_folders)

        # Unlike the other folder combos above, always populated (with a
        # leading "All folders" entry, data=None) rather than hidden when
        # there are no folders yet — "every tracked channel" stays a
        # meaningful scope for Ethics calculation regardless.
        current_ethics_folder_id = self.folders_export_ethics_folder_combo.currentData()
        self.folders_export_ethics_folder_combo.blockSignals(True)
        self.folders_export_ethics_folder_combo.clear()
        self.folders_export_ethics_folder_combo.addItem(self.tr_("folder_export_ethics_all"), "")
        for folder in self.folder_store.list_folders():
            self.folders_export_ethics_folder_combo.addItem(folder["name"], folder["id"])
        idx = self.folders_export_ethics_folder_combo.findData(current_ethics_folder_id)
        self.folders_export_ethics_folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.folders_export_ethics_folder_combo.blockSignals(False)

        self.refresh_export_periods()

        folders = self.folder_store.list_folders()
        if not folders:
            self.folders_list_lbl.setText(self.tr_("folder_list_empty"))
            return
        counts: dict[str, int] = {}
        for fid in self.folder_store.assignments.values():
            counts[fid] = counts.get(fid, 0) + 1
        chips = [
            f'<span style="color:{html.escape(f["color"])};">&#9679;</span> '
            f'{html.escape(f["name"])} ({counts.get(f["id"], 0)})'
            for f in folders
        ]
        self.folders_list_lbl.setText("&nbsp;&nbsp;&nbsp;".join(chips))

    def _collect_export_periods(self) -> list[tuple[str, str, tuple]]:
        """(label, mode, period_key) for every calendar-Year bucket across
        all tracked channels regardless of folder (newest first), then every
        Half-Year bucket, then every Season bucket the same way — matches FolderStatView's own period
        picker (see its _collect_all_period_keys), just flattened into one
        combo here instead of mode buttons on their own page."""
        def keys_for(mode: str) -> list[tuple[str, str, tuple]]:
            keys: dict[tuple, str] = {}
            for summary in self.channel_store.list():
                data = self.channel_store.load(summary["key"])
                if not data:
                    continue
                for m in data.get("distributions", {}).get("monthly") or []:
                    if not int(m.get("count", 0) or 0):
                        continue
                    try:
                        year, month = (int(x) for x in m.get("label", "").split("-"))
                    except ValueError:
                        continue
                    key, label = period_key_label(year, month, mode)
                    keys[key] = label
            if mode == "year":
                keys = {k: self._year_label(k[0], label) for k, label in keys.items()}
            return [(label, mode, key) for key, label in
                    sorted(keys.items(), key=lambda kv: kv[0], reverse=True)]

        # Whole calendar years first (the new option), then the half-years
        # and seasons that were already here.
        return keys_for("year") + keys_for("halfyear") + keys_for("season")

    def _year_label(self, year: int, label: str) -> str:
        """"2026" — or "2026 (Jan–Jul)" when the export's 2-month lag (see
        periods.YEAR_LAG_MONTHS) cuts the year short, so the combo says what
        it will actually analyze."""
        last_y, last_m = year_lag_last_month()
        if year < last_y or (year == last_y and last_m == 12):
            return label
        if year > last_y:
            return f"{label} (—)"   # nothing old enough yet
        names = QLocale(self.i18n.lang)
        first = names.monthName(1, QLocale.FormatType.ShortFormat).rstrip(".")
        last = names.monthName(last_m, QLocale.FormatType.ShortFormat).rstrip(".")
        return f"{label} ({first}–{last})" if last_m > 1 else f"{label} ({first})"

    def refresh_export_periods(self) -> None:
        current = self.folders_export_period_combo.currentData()
        self.folders_export_period_combo.blockSignals(True)
        self.folders_export_period_combo.clear()
        for label, mode, key in self._collect_export_periods():
            self.folders_export_period_combo.addItem(label, (mode, key))
        self.folders_export_period_combo.addItem(self.tr_("period_year_all"), ("all", None))
        # Not combo.findData(current) — PySide6 can't reliably match a
        # tuple-valued itemData (our (mode, period_key) pairs) through
        # QVariant equality, so it always misses and silently resets the
        # selection back to index 0. A plain Python == comparison over
        # itemData works correctly for tuples.
        idx = -1
        if current is not None:
            for i in range(self.folders_export_period_combo.count()):
                if self.folders_export_period_combo.itemData(i) == current:
                    idx = i
                    break
        self.folders_export_period_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.folders_export_period_combo.blockSignals(False)

    def _open_folder_manager(self) -> None:
        dlg = FolderManagerDialog(self.folder_store, self.i18n, self)
        dlg.exec()
        self.refresh_folders_list()
        self.folders_changed.emit()

    # ------------------------------------------------------- folders export
    def _build_folders_md(self) -> str:
        """One row per tracked channel, grouped/sorted exactly like the
        sidebar's "Sort Fols" toggle (see FolderStore.sorted_by_folder) —
        folder list order, unassigned channels last, followers descending
        within each group. Rating/Views/Viral share (see
        folders_export_extra_chk) reuse app.rating.score_entries so they
        come out numerically identical to what Folder Stats itself would
        show for the same folder/period — see _collect_export_metrics
        (which also folds each channel's year-over-year activity trend into
        its Rating, so a winding-down channel ranks lower)."""
        summaries = self.folder_store.sorted_by_folder(self.channel_store.list())
        folder_name = {f["id"]: f["name"] for f in self.folder_store.list_folders()}
        extra = self.folders_export_extra_chk.isChecked()

        headers = [self.tr_("folder_export_col_folder"), self.tr_("folder_export_col_followers"),
                  self.tr_("folder_export_col_id"), self.tr_("folder_export_col_tag"),
                  self.tr_("folder_export_col_ethics")]
        if extra:
            headers += [self.tr_("col_rating"), self.tr_("col_views"),
                       self.tr_("col_viral_share"), self.tr_("col_post_quality")]
        lines = ["| " + " | ".join(headers) + " |",
                 "| " + " | ".join(["---"] * len(headers)) + " |"]

        metrics_by_key: dict[str, tuple] = {}
        mode = "all"
        if extra:
            mode, target_key = self.folders_export_period_combo.currentData() or ("all", None)
            metrics_by_key = self._collect_export_metrics(summaries, mode, target_key)

        capped_ratings: dict[str, float] = {}
        if extra:
            summaries, capped_ratings = self._rank_export_rows(summaries, metrics_by_key)

        for ch in summaries:
            fid = self.folder_store.folder_for_channel(ch["key"])
            folder = folder_name.get(fid, self.tr_("folder_none"))
            username = ch.get("username") or ""
            if username:
                ident = f"@{username}"
            else:
                # No public username to link to — a title snippet reads
                # better in the exported table than the bare checkpoint
                # key, with the id still there in parens for a lookup.
                # "|" would otherwise be read as a column separator and
                # break the row, so it's stripped rather than escaped.
                title = (ch.get("title") or ch["key"]).replace("|", "")
                ident = f"{title[:18]}({ch['key']})"
            tag = self.tag_store.tag_for_channel(ch["key"]) or ""
            # Cached values only (see ChannelStore.list()) — never
            # recomputed here. Three distinct states: a "%" score,
            # "—" for a channel that WAS calculated but has no fair/fake
            # links to score, and blank for one never calculated at all
            # (which also differs from the "extra" columns' "not enabled"
            # placeholder).
            fairness_pct = ch.get("fairness_pct")
            if fairness_pct is not None:
                ethics = f"{fairness_pct}%"
            elif ch.get("mentions_calculated"):
                ethics = "—"
            else:
                ethics = ""

            row = [folder, fmt_int(ch.get("members", 0)), ident, tag, ethics]
            if extra:
                metrics = metrics_by_key.get(ch["key"])
                if metrics is None:
                    row += ["—", "—", "—", "—"]
                else:
                    score, views, viral_share, quality = metrics
                    score = capped_ratings.get(ch["key"], score)
                    row += [f"{score:.3f}", fmt_int(views), f"{viral_share:.1f}%",
                            str(round(quality))]
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines) + "\n"

    def _rank_export_rows(self, summaries: list[dict], metrics_by_key: dict
                          ) -> tuple[list[dict], dict[str, float]]:
        """(rows, capped_ratings). `summaries` (already in folder order) with
        each folder's channels ordered by Rating, best first — channels with
        no Rating last, ties by followers — except that a channel under
        the followers minimum (Config -> Followers Caps) is kept out of the
        folder's first `top_places`: those go to the best channels that are
        big enough, everyone else follows from the next place.

        Row order alone isn't enough — the site that reads this file
        (xyd/index.html) re-sorts each folder by the Rating column — so a
        small channel whose real Rating would still reach the top is also
        *capped*: `capped_ratings` maps its key to a Rating just below the
        lowest of the top places (in 0.001 steps, keeping the small channels'
        own order), and the export writes that instead. A channel whose Rating
        is already below the top places is untouched."""
        min_followers = self.cfg.cap("followers_min")
        top_places = self.cfg.cap("top_places")
        by_folder: dict = {}
        for ch in summaries:   # dict keeps the folder order sorted_by_folder gave
            by_folder.setdefault(self.folder_store.folder_for_channel(ch["key"]), []).append(ch)

        def _rating(ch: dict) -> tuple:
            m = metrics_by_key.get(ch["key"])
            return (m is not None, m[0] if m is not None else 0.0, int(ch.get("members", 0) or 0))

        out: list[dict] = []
        capped: dict[str, float] = {}
        for chans in by_folder.values():
            ranked = sorted(chans, key=_rating, reverse=True)
            top = [c for c in ranked if int(c.get("members", 0) or 0) >= min_followers][:top_places]
            chosen = {c["key"] for c in top}
            rest = [c for c in ranked if c["key"] not in chosen]
            out += top + rest
            if not top:
                continue
            # Last top place, floored to the 3 decimals the file shows, so the
            # cap is strictly lower once rounded.
            floor_rating = int(min(metrics_by_key[c["key"]][0] for c in top
                                   if c["key"] in metrics_by_key) * 1000) / 1000
            step = 0
            for c in rest:
                m = metrics_by_key.get(c["key"])
                if m is None or int(c.get("members", 0) or 0) >= min_followers:
                    continue
                if m[0] >= floor_rating:
                    step += 1
                    capped[c["key"]] = max(0.0, floor_rating - 0.001 * step)
        return out, capped

    def _collect_export_metrics(self, summaries: list[dict], mode: str,
                                target_key: tuple | None) -> dict[str, tuple]:
        """channel key -> (score, views, viral_share_pct, quality), scored
        exactly like FolderStatView's Periodic Stats: entries are grouped by folder
        (channels with no folder form their own group) and normalized
        against only their own group's peers for the same period, via
        app.rating.score_entries — that's what makes a channel's Rating
        here match what Folder Stats itself would show, unlike a
        channel-global metric which couldn't reproduce that per-folder
        normalization at all.

        One deliberate difference from Folder Stats: each entry also carries
        its `activity_trend` (app.activity.channel_activity_trend, computed
        over the channel's whole monthly history regardless of `mode`), so
        score_entries can dock the Rating of a channel that's slowing /
        stalling / abandoned — an export meant to be read at a glance
        shouldn't rank a winding-down channel like a live one."""
        groups: dict[str | None, list[str]] = {}
        for ch in summaries:
            fid = self.folder_store.folder_for_channel(ch["key"])
            groups.setdefault(fid, []).append(ch["key"])

        out: dict[str, tuple] = {}
        for keys in groups.values():
            entries = []
            for key in keys:
                data = self.channel_store.load(key) or {}
                totals = self._channel_bucket_totals(data, mode, target_key)
                if totals is None:
                    continue
                trend = channel_activity_trend(
                    (data.get("distributions") or {}).get("monthly"))
                entries.append({"key": key, "activity_trend": trend,
                                "rating_adjust": rating_adjustment(data),
                                "followers": int((data.get("info") or {}).get("members", 0) or 0),
                                **totals})
            if not entries:
                continue
            score_entries(entries)
            for e in entries:
                # quality_display (readable 0-1000 gauge), not the Rating's
                # internal quality term — see _channel_bucket_totals.
                out[e["key"]] = (e["score"], e["views"], e["viral_share"],
                                 e["quality_display"])
        return out

    @staticmethod
    def _channel_bucket_totals(data: dict, mode: str,
                               target_key: tuple | None) -> dict | None:
        """{"views","shares","reactions","posts","viral_share","repost_share",
        "quality","quality_display"} for one channel's full checkpoint, scoped
        to `mode` — "all" sums every scanned post ever
        (`distributions.monthly`); "halfyear"/"season" use just the one bucket
        matching `target_key`. None if the channel has no data in scope at all
        (empty monthly history for "all", or no bucket matching `target_key`),
        so the caller can tell "genuinely no data" apart from "scored zero".

        Two quality figures ride along, both app.scoring's 0-1000 gauge over
        the in-scope slice of the top-N `rows` pool (same caveat as Folder
        Stats — `rows` is a sample). `quality_display` is the standard gauge
        (viral_excess on, mean) — the readable "Post Quality" column, the
        same number the dashboard shows. `quality` is the Rating's own take:
        median (the pool skews to a channel's best posts) and
        `viral_excess=False` (the Rating already scores reach via its views +
        virality terms). Kept apart so tuning the Rating never makes the
        displayed column unrecognisable. `posts` (the period's post count)
        rides along so app.rating can score views/engagement per post.

        Reposts (posts forwarded in from another channel — see
        app.tools.channel_stat._is_repost) are excluded, exactly as in
        FolderStatView._collect_periods: the monthly `*_own` totals drop
        them, `_quality` skips `rows` entries flagged `repost`, and the
        returned `repost_share` (percent of the period's posts that were
        reposts) feeds app.rating's smooth repost-heavy score cut. Older
        checkpoints without those fields fall back to counting every post,
        report repost_share 0, and are unchanged until refetched."""
        monthly = data.get("distributions", {}).get("monthly") or []
        stats_ = data.get("stats", {})
        # Recent average where available (a grown channel shouldn't score
        # every recent post as a breakout — see channel_stat._recent_avg_views
        # / FolderStatView._channel_avg_views), lifetime otherwise.
        avg_views = float(stats_.get("avg_views_recent") or stats_.get("avg_views", 0) or 0)
        followers = int((data.get("info") or {}).get("members", 0) or 0)

        def _quality(rows: list[dict]) -> tuple[float, float]:
            """(rating_quality, display_quality) — see docstring."""
            rows = [r for r in rows if not r.get("repost")]
            if not rows:
                return 0.0, 0.0
            rating = median(post_gauge_value(post_score_raw(r, avg_views, viral_excess=False,
                                                           followers=followers))
                            for r in rows)
            display = sum(post_gauge_value(post_score_raw(r, avg_views, followers=followers))
                          for r in rows) / len(rows)
            return rating, display

        def _own(m: dict, field: str) -> int:
            return int(m.get(f"{field}_own", m.get(field, 0)) or 0)

        def _repost_share(own: int, total: int) -> float:
            return (total - own) / total * 100 if total else 0

        def _viral_share(viral: int, count: int) -> float:
            return min(viral / count * 100 if count else 0, VIRAL_SHARE_DISPLAY_CAP)

        if mode == "all":
            if not monthly:
                return None
            count = sum(_own(m, "count") for m in monthly)
            total = sum(int(m.get("count", 0) or 0) for m in monthly)
            viral_count = sum(_own(m, "viral_count") for m in monthly)
            quality, quality_display = _quality(data.get("rows", []) or [])
            return {
                "views": sum(_own(m, "views") for m in monthly),
                "shares": sum(_own(m, "shares") for m in monthly),
                "reactions": sum(_own(m, "reactions") for m in monthly),
                "posts": count,   # app.rating divides views/engagement by this
                "viral_share": _viral_share(viral_count, count),
                "repost_share": _repost_share(count, total),
                "quality": quality,
                "quality_display": quality_display,
            }

        buckets: dict[tuple, dict] = {}
        for m in monthly:
            count = int(m.get("count", 0) or 0)
            if not count:
                continue
            try:
                year, month = (int(x) for x in m.get("label", "").split("-"))
            except ValueError:
                continue
            if mode == "year" and (year, month) > year_lag_last_month():
                continue   # too recent to have gathered its views — see periods.YEAR_LAG_MONTHS
            key, _label = period_key_label(year, month, mode)
            b = buckets.setdefault(key, {"count": 0, "count_total": 0, "views": 0,
                                         "shares": 0, "reactions": 0, "viral_count": 0})
            b["count"] += _own(m, "count")
            b["count_total"] += count
            b["views"] += _own(m, "views")
            b["shares"] += _own(m, "shares")
            b["reactions"] += _own(m, "reactions")
            b["viral_count"] += _own(m, "viral_count")
        if target_key not in buckets:
            return None
        b = buckets[target_key]

        period_rows = []
        for r in data.get("rows", []) or []:
            try:
                dt = datetime.fromisoformat((r.get("date") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if mode == "year" and (dt.year, dt.month) > year_lag_last_month():
                continue   # same lag as the monthly totals above
            if period_key_label(dt.year, dt.month, mode)[0] == target_key:
                period_rows.append(r)
        quality, quality_display = _quality(period_rows)
        return {
            "views": b["views"], "shares": b["shares"], "reactions": b["reactions"],
            "posts": b["count"],   # app.rating divides views/engagement by this
            "viral_share": _viral_share(b["viral_count"], b["count"]),
            "repost_share": _repost_share(b["count"], b["count_total"]),
            "quality": quality,
            "quality_display": quality_display,
        }

    def _on_ethics_chk_toggled(self, on: bool) -> None:
        self.folders_export_ethics_folder_combo.setEnabled(on)
        self.folders_export_ethics_tags_chk.setEnabled(on)

    def _on_export_folders_md(self) -> None:
        """"Calculate Ethics" unchecked: exports immediately (fast — every
        column, including Ethics, just reads whatever's already cached/in
        each channel's summary, see _build_folders_md). Checked: runs
        tools.mentions_export.run_fairness_calculate first, scoped to the
        folder selector next to the checkbox (or every tracked channel),
        further narrowed to just tagged channels if "Only with Tags" is
        also checked (self.tag_store.tag_for_channel) — caching a fresh
        Ethics value to each one's checkpoint. The export itself only
        happens once that background job finishes (see
        _on_ethics_calc_then_export_md), since the whole point was to
        freshen the column before it gets read."""
        if not self.channel_store.list():
            QMessageBox.information(self, self.tr_("app_title"), self.tr_("report_empty"))
            return
        if not self.folders_export_ethics_chk.isChecked():
            self._save_folders_md()
            return

        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        folder_id = self.folders_export_ethics_folder_combo.currentData()
        if folder_id:
            keys = [k for k, fid in self.folder_store.assignments.items() if fid == folder_id]
        else:
            keys = [ch["key"] for ch in self.channel_store.list()]
        if self.folders_export_ethics_tags_chk.isChecked():
            keys = [k for k in keys if self.tag_store.tag_for_channel(k)]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("folder_stat_empty_channels"))
            return
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return

        self.log_view.clear()
        conn = {
            "api_id": self.cfg.get("API_ID").strip(),
            "api_hash": self.cfg.get("API_HASH").strip(),
            "phone": self.cfg.get("PHONE_NUMBER").strip(),
            "session": self.cfg.session_path(),
        }
        self.worker = ToolWorker(run_fairness_calculate, {"keys": keys}, conn, parent=self)
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_ethics_calc_then_export_md)
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()

    def _on_ethics_calc_then_export_md(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        if not ok:
            self._append_log(self.tr_("done_fail", msg=msg))
            return
        self.checkpoints_changed.emit()
        self._save_folders_md()

    def _save_folders_md(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr_("folder_export_md_btn"), "folders.md", "Markdown (*.md)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._build_folders_md())
        except OSError as exc:
            QMessageBox.warning(self, self.tr_("app_title"), friendly_os_error(exc))
            return
        QMessageBox.information(self, self.tr_("app_title"),
                                self.tr_("md_saved", path=path))

    # ---------------------------------------------------------- translate
    def retranslate(self) -> None:
        self.title_lbl.setText(self.tr_("nav_config"))
        self.sub_lbl.setText(self.tr_("app_title"))
        self.profile_lbl.setText(self.tr_("profile"))
        self.new_profile_btn.setText(self.tr_("new_profile"))
        self.del_profile_btn.setText(self.tr_("delete_profile"))
        for key, edit in self.edits.items():
            lbl = self.conn_form.labelForField(edit)
            if lbl:
                lbl.setText(self.tr_(f"field_{key}"))
        self.save_btn.setText(self.tr_("save"))
        self.qr_btn.setText(self.tr_("qr_login_button"))
        self.qr2_btn.setText(self.tr_("qr_login_button_2"))
        self.qr2_btn.setToolTip(self.tr_("qr_login_button_2_hint"))
        self.check_login_btn.setText(self.tr_("check_login_button"))
        self.loc_lbl.setText(self.tr_("config_location", path=str(self.cfg.path)))
        self.open_folder_btn.setText(self.tr_("open_config_folder"))
        self.theme_lbl.setText(self.tr_("menu_theme"))
        self.theme_combo.blockSignals(True)
        for i, p in enumerate(_THEME_PREFS):
            self.theme_combo.setItemText(i, self.tr_(f"theme_{p}"))
        self.theme_combo.blockSignals(False)
        self.sync_theme_combo()
        self.zoom_lbl.setText(self.tr_("zoom_label"))
        self.zoom_combo.blockSignals(True)
        for i, z in enumerate(ZOOM_LEVELS):
            self.zoom_combo.setItemText(i, self.tr_(f"zoom_{z}"))
        self.zoom_combo.blockSignals(False)
        self.accent_lbl.setText(self.tr_("accent_label"))
        self.accent_custom_btn.setToolTip(self.tr_("accent_custom"))
        self.accent_swatches[0][1].setToolTip(self.tr_("accent_default"))

        self.caps_card_ref.title_lbl.setText(self.tr_("caps_title"))
        for lbl, key in self._caps_texts:
            lbl.setText(self.tr_(key))
        self.caps_reset_btn.setText(self.tr_("caps_reset"))
        self.fetch_card_ref.title_lbl.setText(self.tr_("fetch_title"))
        self.fetch_help_lbl.setText(self.tr_("fetch_help"))
        self.channel_lbl.setText(self.tr_("fetch_channel"))
        self.channel_edit.setPlaceholderText(self.tr_("fetch_channel_placeholder"))
        self._update_channel_status()
        lbl = self.fetch_form.labelForField(self.period_combo)
        if lbl:
            lbl.setText(self.tr_("fetch_period"))
        for i, k in enumerate(PERIOD_KEYS):
            self.period_combo.setItemText(i, self.tr_(f"period_{k}"))
        self._sync_account_combo()
        lbl = self.fetch_form.labelForField(self.account_combo)
        if lbl:
            lbl.setText(self.tr_("fetch_account"))
        self.public_check.setText(self.tr_("fetch_public"))
        self.fetch_btn.setText(self.tr_("fetch_button"))
        self.stop_btn.setText(self.tr_("stop"))

        self.instructions_box.setTitle(self.tr_("instructions_title"))
        self.instructions_info.setText(self.tr_("instructions_text"))

        self.folders_card_ref.title_lbl.setText(self.tr_("folder_section_title"))
        self.folders_help_lbl.setText(self.tr_("folder_manage_help"))
        self.folders_manage_btn.setText(self.tr_("folder_manage"))
        self.folders_export_md_btn.setText(self.tr_("folder_export_md_btn"))
        self.folders_export_md_btn.setToolTip(self.tr_("folder_export_md_hint"))
        self.folders_export_extra_chk.setText(self.tr_("folder_export_extra_cols"))
        self.folders_export_extra_chk.setToolTip(self.tr_("folder_export_extra_cols_hint"))
        self.folders_export_period_combo.setToolTip(self.tr_("folder_export_period_hint"))
        self.refresh_export_periods()
        self.folders_export_ethics_chk.setText(self.tr_("folder_export_ethics_chk"))
        self.folders_export_ethics_chk.setToolTip(self.tr_("folder_export_ethics_hint"))
        self.folders_export_ethics_folder_combo.setToolTip(
            self.tr_("folder_export_ethics_folder_hint"))
        self.folders_export_ethics_folder_combo.setItemText(
            0, self.tr_("folder_export_ethics_all"))
        self.folders_export_ethics_tags_chk.setText(self.tr_("folder_export_ethics_tags_chk"))
        self.folders_export_ethics_tags_chk.setToolTip(
            self.tr_("folder_export_ethics_tags_hint"))
        self.comments_refresh_lbl.setText(self.tr_("folder_comments_refresh_label"))
        self.mentions_refresh_lbl.setText(self.tr_("folder_mentions_refresh_label"))
        self.refresh_mentions_btn.setText(self.tr_("folder_mentions_refresh_btn"))
        self.refresh_mentions_btn.setToolTip(self.tr_("folder_mentions_refresh_hint"))
        self.refresh_comments_btn.setText(self.tr_("folder_comments_refresh_btn"))
        self.refresh_comments_btn.setToolTip(self.tr_("folder_comments_refresh_hint"))
        self.danger_lbl.setText(self.tr_("folder_danger_zone"))
        self.mod_title_lbl.setText(self.tr_("folder_mod_title"))
        self.mod_hint_lbl.setText(self.tr_("folder_mod_hint"))
        self._set_mod_headers()
        self.most_mentioned_card.retranslate()
        self.ethics_card.retranslate()
        self.assign_all_lbl.setText(self.tr_("folder_assign_all_label"))
        self.assign_all_btn.setText(self.tr_("folder_assign_all_btn"))
        self.assign_all_btn.setToolTip(self.tr_("folder_assign_all_hint"))
        self.refresh_folders_list()

        self.tags_card_ref.title_lbl.setText(self.tr_("tag_section_title"))
        self.tags_help_lbl.setText(self.tr_("tag_manage_help"))
        self.tags_load_btn.setText(self.tr_("tag_load_md_btn"))
        self.tags_load_btn.setToolTip(self.tr_("tag_load_md_hint"))
        self.refresh_tags_list()

        self.lean_card_ref.title_lbl.setText(self.tr_("lean_refresh_title"))
        self.lean_help_lbl.setText(self.tr_("lean_refresh_help") + " "
                                   + self.tr_("lean_refresh_account_help"))
        self.lean_1mo_btn.setText(self.tr_("lean_refresh_1mo_btn"))
        self.lean_1mo_btn.setToolTip(self.tr_("lean_refresh_1mo_hint"))
        self.lean_3mo_btn.setText(self.tr_("lean_refresh_3mo_btn"))
        self.lean_3mo_btn.setToolTip(self.tr_("lean_refresh_3mo_hint"))
        self.lean_selected_btn.setText(self.tr_("lean_refresh_selected_btn"))
        self.lean_selected_btn.setToolTip(self.tr_("lean_refresh_selected_hint"))
        self.lean_selected_2y_btn.setText(self.tr_("lean_refresh_selected_2y_btn"))
        self.lean_selected_2y_btn.setToolTip(self.tr_("lean_refresh_selected_2y_hint"))
        self.lean_selected_all_btn.setText(self.tr_("lean_refresh_selected_all_btn"))
        self.lean_selected_all_btn.setToolTip(self.tr_("lean_refresh_selected_all_hint"))
        self.mentions_oldest_btn.setText(self.tr_("lean_mentions_oldest_btn", n=_MENTIONS_OLDEST_N))
        self.mentions_oldest_btn.setToolTip(self.tr_("lean_mentions_oldest_hint", n=_MENTIONS_OLDEST_N))
        self.mentions_selected_btn.setText(self.tr_("lean_mentions_selected_btn"))
        self.mentions_selected_btn.setToolTip(self.tr_("lean_mentions_selected_hint"))
        self.lean_empty_lbl.setText(self.tr_("lean_refresh_empty"))
        self._set_lean_headers()
        self.refresh_lean_list()

        self.mentions_export_card_ref.title_lbl.setText(self.tr_("mentions_export_title"))
        self.mentions_export_help_lbl.setText(self.tr_("mentions_export_help"))
        self.mentions_export_folder_lbl.setText(self.tr_("mentions_export_folder_label"))
        self.export_link_report_btn.setText(self.tr_("mentions_export_link_btn"))
        self.export_link_report_btn.setToolTip(self.tr_("mentions_export_link_hint"))
        self.export_mentions_report_btn.setText(self.tr_("mentions_export_mentions_btn"))
        self.export_mentions_report_btn.setToolTip(self.tr_("mentions_export_mentions_hint"))
        self.mentions_export_empty_lbl.setText(self.tr_("folder_list_empty"))
        self.refresh_folders_list()

    # ------------------------------------------------------ field helpers
    def _load_fields(self) -> None:
        for key, edit in self.edits.items():
            edit.setText(self.cfg.get(key))
        if hasattr(self, "account_combo"):
            self._sync_account_combo()

    def _store_fields(self) -> None:
        for key, edit in self.edits.items():
            self.cfg.profile[key] = edit.text().strip()

    def _autosave_fields(self) -> None:
        self._store_fields()
        self.cfg.save()
        self._sync_account_combo()

    def _save(self) -> None:
        self._store_fields()
        self.cfg.save()
        self.status.setText(self.tr_("saved"))

    def _has_conn(self) -> bool:
        return bool(self.cfg.get("API_ID").strip() and self.cfg.get("API_HASH").strip()
                    and self.cfg.get("PHONE_NUMBER").strip())

    # ------------------------------------------------------------- login
    def _qr_login(self, account: int = FIRST_ACCOUNT) -> None:
        self._store_fields()
        if not (self.cfg.get("API_ID") and self.cfg.get("API_HASH")):
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return
        QrLoginDialog(self.cfg, self.i18n, self, account=account).run_and_report()

    def _check_login(self) -> None:
        """Checks the stored session of the first account, then of the
        second one too if PHONE_NUMBER_2 is set — one status line each."""
        self._store_fields()
        if not (self.cfg.get("API_ID") and self.cfg.get("API_HASH")):
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return
        self.check_login_btn.setEnabled(False)
        self.status.setText(self.tr_("check_login_checking"))
        self._check_pending = [FIRST_ACCOUNT]
        if self.cfg.has_second_account():
            self._check_pending.append(SECOND_ACCOUNT)
        self._check_lines = []
        self._check_next()

    def _check_next(self) -> None:
        self._check_account = self._check_pending.pop(0)
        self._login_worker = CheckLoginWorker(
            self.cfg.get("API_ID"), self.cfg.get("API_HASH"),
            self.cfg.session_path(self._check_account), parent=self)
        self._login_worker.sig_done.connect(self._on_check_login_done)
        self._login_worker.start()

    def _on_check_login_done(self, ok: bool, name: str, phone: str) -> None:
        if ok:
            line = self.tr_("check_login_ok", name=name, phone=phone)
        elif name:
            line = self.tr_("done_fail", msg=name)
        elif self._check_account == SECOND_ACCOUNT:
            line = self.tr_("check_login_not_authorized_2")
        else:
            line = self.tr_("check_login_not_authorized")
        if self.cfg.has_second_account():
            line = f"[{self._check_account}] {line}"
        self._check_lines.append(line)
        if self._check_pending:
            self._check_next()
            return
        self.check_login_btn.setEnabled(True)
        self.status.setText("\n".join(self._check_lines))

    # ---------------------------------------------------------- profiles
    def _switch_profile(self, name: str) -> None:
        if not name or name == self.cfg.current_profile:
            return
        self._store_fields()
        self.cfg.current_profile = name
        self.cfg.save()
        self._load_fields()
        self.channel_edit.setText(self.cfg.get("CHANNEL_ID"))

    def _new_profile(self) -> None:
        name, ok = QInputDialog.getText(self, self.tr_("new_profile"),
                                        self.tr_("profile_name"))
        if not ok:
            return
        self._store_fields()
        if self.cfg.add_profile(name):
            self.cfg.save()
            self.profile_combo.blockSignals(True)
            self.profile_combo.addItem(name.strip())
            self.profile_combo.setCurrentText(name.strip())
            self.profile_combo.blockSignals(False)
            self._load_fields()

    def _delete_profile(self) -> None:
        name = self.profile_combo.currentText()
        if QMessageBox.question(self, self.tr_("delete_profile"),
                                self.tr_("delete_profile_confirm", name=name)) \
                != QMessageBox.StandardButton.Yes:
            return
        if self.cfg.delete_profile(name):
            self.cfg.save()
            self.profile_combo.blockSignals(True)
            self.profile_combo.removeItem(self.profile_combo.currentIndex())
            self.profile_combo.setCurrentText(self.cfg.current_profile)
            self.profile_combo.blockSignals(False)
            self._load_fields()

    # -------------------------------------------------------------- env io
    def import_env(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, self.tr_("import_env"), "",
                                              "env (*.env *.*)")
        if not path:
            return
        n = self.cfg.import_env(path)
        self._load_fields()
        self.cfg.save()
        self.status.setText(self.tr_("env_imported", n=n))

    def export_env(self) -> None:
        self._store_fields()
        path, _ = QFileDialog.getSaveFileName(self, self.tr_("export_env"), ".env",
                                              "env (*.env *.*)")
        if not path:
            return
        self.cfg.export_env(path)
        self.status.setText(path)

    # --------------------------------------------------------------- fetch
    def is_running(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _on_fetch_clicked(self) -> None:
        channel = self.channel_edit.text().strip()
        if not channel:
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("fetch_channel"))
            return
        params = {
            "channel": channel,
            "period": PERIOD_KEYS[self.period_combo.currentIndex()],
            "fetch_public": self.public_check.isChecked(),
            "account": self._fetch_account_choice(),
        }
        self.fetch(params)

    def _fetch_account_choice(self) -> int:
        """1 or 2 — what the Account combo says (always 1 while it's hidden
        because there is no second phone)."""
        return int(self.account_combo.currentData() or FIRST_ACCOUNT) \
            if self.cfg.has_second_account() else FIRST_ACCOUNT

    def _sync_account_combo(self) -> None:
        """Label the two accounts with their phones and show the row only
        when a second phone is set."""
        have_two = self.cfg.has_second_account()
        phones = (self.edits["PHONE_NUMBER"].text().strip() if hasattr(self, "edits")
                  and "PHONE_NUMBER" in self.edits else self.cfg.get("PHONE_NUMBER"),
                  self.edits["PHONE_NUMBER_2"].text().strip() if hasattr(self, "edits")
                  and "PHONE_NUMBER_2" in self.edits else self.cfg.get("PHONE_NUMBER_2"))
        current = self.account_combo.currentData()
        self.account_combo.blockSignals(True)
        for i, (acc, phone) in enumerate(((FIRST_ACCOUNT, phones[0]), (SECOND_ACCOUNT, phones[1]))):
            text = self.tr_("fetch_account_n", n=acc) + (f" · {phone}" if phone else "")
            if self.account_combo.itemData(i) is None:
                self.account_combo.setItemData(i, acc)
            self.account_combo.setItemText(i, text)
        idx = self.account_combo.findData(current) if current else 0
        self.account_combo.setCurrentIndex(max(0, idx))
        self.account_combo.blockSignals(False)
        label = self.fetch_form.labelForField(self.account_combo)
        for w in (label, self.account_combo):
            if w is not None:
                w.setVisible(have_two)

    def fetch(self, params: dict) -> None:
        """Start a channel scan. Reused by the dashboard's Re-fetch button."""
        params = dict(params)
        account = int(params.pop("account", 0) or self._fetch_account_choice())
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return
        if account == SECOND_ACCOUNT and not self.cfg.has_second_account():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn_2"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        # Reflect params into the form so the UI matches what's running.
        self.channel_edit.setText(params["channel"])
        if params.get("period") in PERIOD_KEYS:
            self.period_combo.setCurrentIndex(PERIOD_KEYS.index(params["period"]))
        self.public_check.setChecked(bool(params.get("fetch_public")))

        self.cfg.profile["CHANNEL_ID"] = params["channel"]
        self.cfg.save()

        self.log_view.clear()
        self.last_fetch_account = account   # read by MainWindow._on_channel_fetched
        self.worker = ToolWorker(run_channel_stat, params, self.cfg.conn(account), parent=self,
                                 alt_conn=self.cfg.alt_conn(account))
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_fetch_done)

        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()

    def _on_stop(self) -> None:
        self._lean_queue = []   # a stop ends the whole run, not just this account
        if self.worker:
            self._append_log(self.tr_("cancelled"))
            self.worker.request_cancel()
            self.stop_btn.setEnabled(False)

    def _append_log(self, msg: str) -> None:
        self.log_view.appendPlainText(msg)

    def _on_progress(self, done: int, total: int) -> None:
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
        else:
            self.progress.setRange(0, 0)

    def _on_ask(self, kind: str, _prompt: str) -> None:
        if kind == "password":
            prompt = self.tr_("login_password_prompt")
            echo = QLineEdit.EchoMode.Password
        else:
            prompt = self.tr_("login_code_prompt")
            echo = QLineEdit.EchoMode.Normal
        if self.worker and self.cfg.has_second_account():
            # Two accounts can each need a login — say which phone is asking.
            prompt = f"{prompt}\n{self.worker.conn.get('phone', '')}"
        text, ok = QInputDialog.getText(self, self.tr_("login_title"), prompt, echo)
        if not self.worker:
            return
        if ok and text.strip():
            self.worker.provide_answer(text.strip())
        else:
            self.worker.request_cancel()

    def _on_fetch_done(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        payload = None
        if ok:
            try:
                payload = json.loads(msg)
            except (ValueError, TypeError):
                ok = False
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None

        if ok and payload is not None:
            self._append_log(self.tr_("fetch_done",
                                      title=payload.get("title", ""),
                                      n=len(payload.get("rows", [])),
                                      scanned=payload.get("scanned", 0)))
            self.channel_edit.clear()
            self.channel_fetched.emit(payload)
        else:
            self._append_log(self.tr_("done_fail", msg=msg))
            if self.cfg.has_second_account() and "not accessible" in (msg or ""):
                self._append_log(self.tr_("fetch_try_other_account"))

    # --------------------------------------------------- refresh comments
    def _on_assign_all_clicked(self) -> None:
        folder_id = self.assign_all_combo.currentData()
        if not folder_id:
            return
        keys = [ch["key"] for ch in self.channel_store.list()]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                    self.tr_("folder_assign_all_none"))
            return
        folder_name = self.assign_all_combo.currentText()
        # A warning, not a plain question: this overwrites every channel's
        # current folder. Default button is No.
        box = QMessageBox(QMessageBox.Icon.Warning, self.tr_("folder_danger_title"),
                          self.tr_("folder_assign_all_sure", count=len(keys), folder=folder_name),
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.setEscapeButton(QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self.folder_store.assign_all(folder_id, keys)
        self.refresh_folders_list()
        self.folders_changed.emit()

    def _on_refresh_comments_clicked(self) -> None:
        folder_id = self.comments_folder_combo.currentData()
        if not folder_id:
            return
        keys = [k for k, fid in self.folder_store.assignments.items() if fid == folder_id]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                    self.tr_("folder_stat_empty_channels"))
            return
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return

        self.log_view.clear()
        conn = {
            "api_id": self.cfg.get("API_ID").strip(),
            "api_hash": self.cfg.get("API_HASH").strip(),
            "phone": self.cfg.get("PHONE_NUMBER").strip(),
            "session": self.cfg.session_path(),
        }
        self.worker = ToolWorker(run_comments_refresh, {"keys": keys}, conn, parent=self,
                                 alt_conn=self.cfg.alt_conn(1))
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_refresh_comments_done)

        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()

    def _on_refresh_comments_done(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        self.refresh_lean_list()
        if ok:
            self.checkpoints_changed.emit()
        else:
            self._append_log(self.tr_("done_fail", msg=msg))

    # --------------------------------------------------- refresh mentions
    def _on_refresh_mentions_clicked(self) -> None:
        folder_id = self.mentions_folder_combo.currentData()
        if not folder_id:
            return
        keys = [k for k, fid in self.folder_store.assignments.items() if fid == folder_id]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                    self.tr_("folder_stat_empty_channels"))
            return
        self.mentions_refresh(keys)

    def _mentions_oldest_keys(self, folder_id: str | None = None,
                              n: int = _MENTIONS_OLDEST_N) -> list[str]:
        """The `n` channels (of `folder_id`'s, when given) whose mentions
        were refreshed longest ago. A
        channel never refreshed (no `mentions_refreshed_at`) counts as the
        oldest of all, and those go biggest-first (followers) — so with no
        history yet this starts with the largest channels."""
        rows = self.channel_store.list()
        if folder_id:
            rows = [r for r in rows if self.folder_store.folder_for_channel(r["key"]) == folder_id]
        never = sorted((r for r in rows if not r.get("mentions_refreshed_at")),
                       key=lambda r: int(r.get("members", 0) or 0), reverse=True)
        stamped = sorted((r for r in rows if r.get("mentions_refreshed_at")),
                         key=lambda r: r["mentions_refreshed_at"])
        return [r["key"] for r in (never + stamped)[:n]]

    def _on_mentions_selected_clicked(self) -> None:
        """Mentions refresh (tools.mentions_refresh — links only, no post
        re-scan) for the rows ticked in the Lean refresh table."""
        keys = self._lean_checked_keys()
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                    self.tr_("lean_refresh_none_selected"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("mentions_refresh_confirm", count=len(keys)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.mentions_refresh(keys)

    def _on_mentions_oldest_clicked(self) -> None:
        folder_id = self.mentions_folder_combo.currentData()
        if not folder_id:
            return
        keys = self._mentions_oldest_keys(folder_id)
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                    self.tr_("folder_stat_empty_channels"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        reply = QMessageBox.question(
            self, self.tr_("app_title"),
            self.tr_("mentions_refresh_confirm", count=len(keys)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.mentions_refresh(keys)

    def mentions_refresh(self, keys: list[str]) -> bool:
        """Start a links-only refetch of `keys` (see tools.mentions_refresh)
        — shared by the folder-scoped "Refresh mentions for:" row and the
        Lean refresh table's checkbox-based "Refetch Mentions" button.
        Returns True if a worker was started."""
        keys = [k for k in keys if k]
        if not keys:
            return False
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return False
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return False

        self.log_view.clear()
        conn = {
            "api_id": self.cfg.get("API_ID").strip(),
            "api_hash": self.cfg.get("API_HASH").strip(),
            "phone": self.cfg.get("PHONE_NUMBER").strip(),
            "session": self.cfg.session_path(),
        }
        self.worker = ToolWorker(run_mentions_refresh, {"keys": keys}, conn, parent=self,
                                 alt_conn=self.cfg.alt_conn(1))
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_refresh_mentions_done)

        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()
        return True

    def mentions_stats_calculate(self, keys: list[str], force: bool = False) -> bool:
        """Calculate (and cache) the per-id mention stats + Ethics for `keys`
        — the Mentions blocks' Calculate buttons (tools.mentions_export.
        run_mentions_stats_calculate). Local computation, run on the shared
        worker like every other batch job here. True if a worker started."""
        keys = [k for k in keys if k]
        if not keys:
            return False
        self._store_fields()
        if not self._has_conn():
            # Local computation, but every batch job here goes through
            # ToolWorker, which signs in to Telegram first.
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return False
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return False
        self.log_view.clear()
        conn = {"api_id": self.cfg.get("API_ID").strip(), "api_hash": self.cfg.get("API_HASH").strip(),
                "phone": self.cfg.get("PHONE_NUMBER").strip(), "session": self.cfg.session_path()}
        self.worker = ToolWorker(run_mentions_stats_calculate, {"keys": keys, "force": force}, conn, parent=self)
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(self._on_mentions_stats_done)
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()
        return True

    def _on_mentions_stats_done(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        if not ok:
            self._append_log(self.tr_("done_fail", msg=msg))
        # Channels are saved as each finishes, so resync even after a stop.
        self.checkpoints_changed.emit()
        self.most_mentioned_card.refresh()
        self.ethics_card.refresh()
        if ok:   # the job was started from those cards: go back to them (a failure stays on the log)
            self.back_to_folder_stat.emit()

    def _on_refresh_mentions_done(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        if ok:
            # Bring what was just refreshed to the top: the table is long
            # (20 rows visible) and the refreshed channels — typically the
            # biggest — sit far down the default oldest-update order, so the
            # new Mentions values would be there but off-screen.
            self._lean_sort_col, self._lean_sort_desc = self._LEAN_MENTIONS_COL, True
        self.refresh_lean_list()
        self.lean_table.scrollToTop()
        if ok:
            self.checkpoints_changed.emit()
        else:
            self._append_log(self.tr_("done_fail", msg=msg))

    # ------------------------------------------------------ mentions export
    def _on_export_link_report_clicked(self) -> None:
        self._start_mentions_export(run_link_report_export, "link_report_all.md",
                                    "mentions_export_link_btn", self._on_mentions_export_done)

    def _on_export_mentions_report_clicked(self) -> None:
        self._start_mentions_export(
            run_mentions_report_export, "mentions_report_all.md",
            "mentions_export_mentions_btn", self._on_mentions_export_done)

    def _start_mentions_export(self, tool_func, default_name: str, title_key: str,
                               done_slot) -> None:
        """Shared by both Mentions-export buttons — resolve the selected
        folder to channel keys, ask where to save (same native save dialog
        every other export in this app uses, see _on_export_folders_md),
        then run `tool_func` (tools.mentions_export's two entry points) in
        the background the same way every other batch job here does."""
        folder_id = self.mentions_export_folder_combo.currentData()
        if not folder_id:
            return
        keys = [k for k, fid in self.folder_store.assignments.items() if fid == folder_id]
        if not keys:
            QMessageBox.information(self, self.tr_("app_title"),
                                   self.tr_("folder_stat_empty_channels"))
            return
        if self.is_running():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("worker_running"))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr_(title_key), default_name, "Markdown (*.md)")
        if not path:
            return
        self._store_fields()
        if not self._has_conn():
            QMessageBox.warning(self, self.tr_("app_title"), self.tr_("missing_conn"))
            return

        self.log_view.clear()
        conn = {
            "api_id": self.cfg.get("API_ID").strip(),
            "api_hash": self.cfg.get("API_HASH").strip(),
            "phone": self.cfg.get("PHONE_NUMBER").strip(),
            "session": self.cfg.session_path(),
        }
        self._export_out_path = path
        self.worker = ToolWorker(tool_func, {"keys": keys, "out_path": path}, conn, parent=self)
        self.worker.sig_log.connect(self._append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_ask.connect(self._on_ask)
        self.worker.sig_done.connect(done_slot)
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.worker.start()

    def _on_mentions_export_done(self, ok: bool, msg: str) -> None:
        self._set_busy(False)
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(1 if ok else 0)
        self.worker = None
        path, self._export_out_path = self._export_out_path, None
        if not ok:
            self._append_log(self.tr_("done_fail", msg=msg))
        elif msg == "ok":
            QMessageBox.information(self, self.tr_("app_title"), self.tr_("md_saved", path=path))
        else:
            # A real run that still had nothing to write (e.g. every
            # checkpoint in the folder was missing/unreadable) — `msg`
            # already explains why (see tools.mentions_export._run_export).
            QMessageBox.information(self, self.tr_("app_title"), msg)
