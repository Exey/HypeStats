"""App configuration: JSON file with named profiles + .env import/export.

Adapted from tg-super-admin. This app only needs the Telegram connection
fields plus a remembered last channel; per-channel results live in the
checkpoint store (see store.py), not here.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Kept as the project's original name on purpose -- it names the per-user data
# folder, and changing it would orphan existing checkpoints/sessions/settings.
APP_NAME = "TgChannelStat"

# Every field a profile stores (also drives .env import/export).
FIELDS = [
    "API_ID",
    "API_HASH",
    "PHONE_NUMBER",
    "PHONE_NUMBER_2",   # optional second account — see AccountStore / Lean Refresh
    "CHANNEL_ID",   # last channel typed into the fetch box (convenience only)
]

# Only these are shown on the Config view's connection form.
CONN_FIELDS = ["API_ID", "API_HASH", "PHONE_NUMBER", "PHONE_NUMBER_2"]

EMPTY_PROFILE = {f: "" for f in FIELDS}

# Follower-count caps, editable on Config -> "Followers Caps" and stored
# (app-wide, not per profile) under "caps" in config.json. Defaults here;
# Config.cap() falls back to them for a missing/invalid saved value.
#
#   followers_min        a channel under this many followers can't take one of
#                        a folder's top places in the Folders MD export (its
#                        exported Rating is capped), and at High-Quality Posts
#                        Top 250 it is limited to `hq250_small_posts` posts.
#   top_places           how many top places per folder in that export are
#                        reserved for channels at/above `followers_min`.
#   hq250_small_posts    High-Quality Posts, Top 250 only: the most posts a
#                        channel under `followers_min` can contribute.
#   hq_followers_caps    High-Quality Posts, Top 50+: [[under N followers,
#                        max posts], ...] — the most posts one channel adds,
#                        by its size; a channel above the last row is uncapped.
#   rating_modifiers     {"@username or id": +/- Rating points} — a hand-set
#                        correction added to that channel's Rating (see
#                        app.rating.rating_adjustment); edited on Folders &
#                        Tags -> Folders.
CAP_DEFAULTS: dict = {
    "followers_min": 3460,
    "top_places": 30,
    "hq250_small_posts": 4,
    "hq_followers_caps": [[2000, 5], [3000, 6], [4000, 7], [5000, 8], [7000, 9]],
    "rating_modifiers": {},
}
# (min, max) of each scalar cap, as the settings card allows.
CAP_LIMITS: dict = {
    "followers_min": (0, 10_000_000),
    "top_places": (1, 1000),
    "hq250_small_posts": (1, 250),
}
HQ_CAP_ROWS = len(CAP_DEFAULTS["hq_followers_caps"])
HQ_CAP_THRESHOLD_LIMITS = (1, 10_000_000)
HQ_CAP_POSTS_LIMITS = (1, 250)


def config_dir() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        return (Path(base) if base else home) / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else home / ".config") / APP_NAME


class Config:
    def __init__(self) -> None:
        self.path = config_dir() / "config.json"
        self.language: str = "en"
        self.theme: str = "system"   # "system" | "light" | "dark" | "black"
        self.accent: str = ""        # "" = the theme's own accent, else "#RRGGBB"
        self.zoom: str = "standard"  # "small" | "standard" | "large"
        self.current_profile: str = "default"
        self.profiles: dict[str, dict] = {"default": dict(EMPTY_PROFILE)}
        self.caps: dict = {}   # only what was changed from CAP_DEFAULTS
        self.load()

    # ------------------------------------------------------------- storage
    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.language = data.get("language", "en")
            self.theme = data.get("theme", "system")
            self.accent = data.get("accent", "") or ""
            self.zoom = data.get("zoom", "standard") or "standard"
            self.current_profile = data.get("current_profile", "default")
            saved_caps = data.get("caps")
            self.caps = dict(saved_caps) if isinstance(saved_caps, dict) else {}
            profiles = data.get("profiles") or {}
            self.profiles = {
                name: {**EMPTY_PROFILE, **(vals or {})}
                for name, vals in profiles.items()
            } or {"default": dict(EMPTY_PROFILE)}
            if self.current_profile not in self.profiles:
                self.current_profile = next(iter(self.profiles))
        except (OSError, json.JSONDecodeError, ValueError):
            pass  # first run / corrupted file -> keep defaults

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "language": self.language,
            "theme": self.theme,
            "accent": self.accent,
            "zoom": self.zoom,
            "current_profile": self.current_profile,
            "profiles": self.profiles,
            "caps": self.caps,
        }
        self.path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    # ---------------------------------------------------------------- caps
    def cap(self, key: str):
        """Current value of a CAP_DEFAULTS entry: the saved one if it is
        valid (an int within CAP_LIMITS; for `hq_followers_caps` a list of
        [threshold, posts] int pairs, sorted by threshold), else the default."""
        default = CAP_DEFAULTS[key]
        value = self.caps.get(key, default)
        if key == "rating_modifiers":
            try:
                return {str(k): int(v) for k, v in dict(value).items() if str(k).strip()}
            except (TypeError, ValueError):
                return {}
        try:
            if key == "hq_followers_caps":
                lo_t, hi_t = HQ_CAP_THRESHOLD_LIMITS
                lo_p, hi_p = HQ_CAP_POSTS_LIMITS
                pairs = [[int(t), int(n)] for t, n in value]
                if not pairs or any(not (lo_t <= t <= hi_t and lo_p <= n <= hi_p) for t, n in pairs):
                    return [list(p) for p in default]
                return sorted(pairs)
            lo, hi = CAP_LIMITS[key]
            value = int(value)
            return value if lo <= value <= hi else default
        except (TypeError, ValueError):
            return [list(p) for p in default] if key == "hq_followers_caps" else default

    def set_cap(self, key: str, value) -> None:
        """Store (and persist) one cap; a value equal to its default is
        dropped, so config.json only holds real changes."""
        if value == CAP_DEFAULTS[key]:
            self.caps.pop(key, None)
        else:
            self.caps[key] = value
        self.save()

    def reset_caps(self) -> None:
        self.caps = {}
        self.save()

    # ------------------------------------------------------------ profiles
    @property
    def profile(self) -> dict:
        return self.profiles.setdefault(self.current_profile, dict(EMPTY_PROFILE))

    def get(self, key: str) -> str:
        return str(self.profile.get(key, "") or "")

    def add_profile(self, name: str) -> bool:
        name = name.strip()
        if not name or name in self.profiles:
            return False
        self.profiles[name] = dict(EMPTY_PROFILE)
        self.current_profile = name
        return True

    def delete_profile(self, name: str) -> bool:
        if len(self.profiles) <= 1 or name not in self.profiles:
            return False
        del self.profiles[name]
        if self.current_profile == name:
            self.current_profile = next(iter(self.profiles))
        return True

    # ------------------------------------------------------------ paths
    def session_path(self, account: int = 1) -> str:
        """Telethon session file for the profile's first (default) or second
        account. The "." can't occur in `safe` (it's stripped to "_"), so
        the second account's file never collides with another profile's."""
        d = config_dir() / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_"
                       for c in self.current_profile)
        return str(d / (safe if account == 1 else f"{safe}.acct{account}"))

    def alt_conn(self, account: int = 1) -> dict | None:
        """The *other* account's connection dict, to fall back on when
        `account` hits a long FloodWait — None if that account has no phone
        set (nothing to fall back to). See app.worker.ToolWorker."""
        other = 2 if account == 1 else 1
        conn = self.conn(other)
        return conn if conn["phone"] and conn["api_id"] and conn["api_hash"] else None

    def has_second_account(self) -> bool:
        return bool(self.get("PHONE_NUMBER_2").strip())

    def conn(self, account: int = 1) -> dict:
        """Connection dict for app.worker.ToolWorker. Both accounts share the
        profile's API_ID/API_HASH (one Telegram app can serve any number of
        accounts); only the phone and the session file differ."""
        phone_key = "PHONE_NUMBER" if account == 1 else "PHONE_NUMBER_2"
        return {
            "api_id": self.get("API_ID").strip(),
            "api_hash": self.get("API_HASH").strip(),
            "phone": self.get(phone_key).strip(),
            "session": self.session_path(account),
        }

    # ------------------------------------------------------------- .env io
    def import_env(self, path: str) -> int:
        """Read KEY=VALUE lines into the current profile. Returns #imported.

        Also accepts tg-scraper's TG_API_ID / TG_API_HASH / TG_PHONE naming.
        """
        aliases = {"TG_API_ID": "API_ID", "TG_API_HASH": "API_HASH",
                   "TG_PHONE": "PHONE_NUMBER", "TG_PHONE_NUMBER": "PHONE_NUMBER"}
        count = 0
        for raw in Path(path).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = aliases.get(key.strip(), key.strip())
            if key in FIELDS:
                self.profile[key] = value.strip().strip('"').strip("'")
                count += 1
        return count

    def export_env(self, path: str) -> None:
        lines = [f"{k}={self.get(k)}" for k in FIELDS]
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
