"""Per-post content-quality scoring — shared by the High-Quality Posts view
(app.ui.content_quality_view, which ranks posts across many channels) and
the per-channel Dashboard (app.ui.dashboard_view, which uses the same
formula for its Quality trend line and its "recent posts" cards). Kept
here, not in either view, so neither has to import UI code from the other
to reuse it.

    comments      = min(comments, 200)   # capped — see below
    reaction_wt   = min(reactions, 1000) × 0.045
                  + max(0, min(reactions, 10000) − 1000) × 0.005
    viral_excess  = max(0, views − avg_views), then capped at
                    VIRAL_EXCESS_CAP_MULT × avg_views  # see below
    ERV% = (forwards × 1.0 + comments × 0.25 + reaction_wt
            + viral_excess × 0.1) / views × 100
    raw  = ERV% × 100
    gauge = raw / (raw + K) × 100 → onto the 0-1000 gauge, K=400 (this
            app's real per-post median raw score) so a typical post lands
            near the middle — a hard clamp would flatten most real posts
            at the ceiling (see the equivalent problem worked through for
            the old channel-level score).

Numerator terms are weighted by how much each actually signals quality,
most to least: forwards (a deliberate, costly share) first, then comments
(real engagement, but cheaper to leave than a share, and capped at 200 —
past that a post is clearly getting real discussion either way, and an
outlier discussion thread of 500+ comments shouldn't just keep dragging the
score up further), then reactions weighted lowest and in two brackets
instead of one flat rate — the first 1000 reactions count at 0.045 each,
anything from there up to 10 000 counts at only 0.005 each, and beyond
10 000 nothing more is added at all (some posts have anomalously high
reaction counts relative to their own views — Telegram's view count can lag
behind reactions, or reactions can accumulate from contexts views don't
capture — so a flat weight would let them dominate the score more than they
should; tapering in brackets keeps a post's first reactions meaningful
without letting a runaway count keep adding weight forever). A post that
beat its own channel's average views also earns a "viral excess" bonus
(floored at 0, so an under-average post gets neither bonus nor penalty),
weighted at 0.1 (halved from 0.2: beating the channel's own average counts
for half as much against the share/comment/reaction signals). Left uncapped this term misbehaves: `views − avg_views`
grows without limit, and because the stored `rows` pool is *selected* for
high views, on a channel with a low average almost every pool post beats it
several-fold, pinning the whole pool near the term's ~20%-of-ERV asymptote
and drowning out forwards/reactions entirely (one channel's whole grid
reading ~700). So `viral_excess` is capped at VIRAL_EXCESS_CAP_MULT ×
avg_views: a post is credited for beating its average by up to ~2× and no
more — past that it has gone *viral*, which is a channel-level signal
(`viral_post_share`, and the Rating's own virality term), not a mark of the
post's craft. With the cap the term peaks (~10% of ERV) around 2× average
and then fades as raw views climb, so forwards and reactions decide the
ranking among a channel's genuine hits. Views themselves stay the ratio's
denominator throughout, never a directly-weighted term. An earlier version
of the High-Quality Posts view scored whole *channels* on a "Virality Index"
(max_views / avg_views, trimmed to tame single-post outliers), dropped once
that view switched to scoring individual posts — this capped viral-excess
term is a deliberate, narrower reintroduction of the same avg_views
comparison at the per-post level.

A post with an inline keyboard (`row["has_buttons"]`, set by
app.tools.channel_stat from Telethon's `Message.reply_markup`) scores 0
outright, before any of the above — ad/CTA posts commonly attach one, and
whatever engagement they draw is being pulled by the button, not the
content, so they shouldn't surface as "high quality" regardless of their
raw numbers. A post forwarded in from another channel (`row["repost"]`, see
app.tools.channel_stat._is_repost) likewise scores 0 — its views and
reactions were earned by the original author, not by the channel reposting
it, so it isn't a signal of *this* channel's content quality. Checkpoints
fetched before these fields existed just don't have them, so nothing is
excluded there until refetched.
"""
from __future__ import annotations

GAUGE_MAX = 1000

FORWARD_WEIGHT = 1.0
COMMENT_WEIGHT = 0.25
COMMENT_CAP = 200   # comments beyond this count the same as exactly 200

# Reactions are weighted in two brackets instead of one flat rate — see
# module docstring.
REACTION_TIER1_CAP = 1000
REACTION_TIER1_WEIGHT = 0.045
REACTION_TIER2_CAP = 10_000
REACTION_TIER2_WEIGHT = 0.005

# A post that pulled in more views than its own channel's average is
# rewarded for that too — see module docstring.
VIRAL_WEIGHT = 0.15
# ...but only for beating the average by up to this multiple; past that the
# post has gone viral (a channel-level signal), not shown better craft, and
# an uncapped `views − avg_views` otherwise pins a whole selected pool near
# the term's asymptote. See the module docstring.
VIRAL_EXCESS_CAP_MULT = 1.0

# Recalibrated (580 -> 400) after the comment cap went 100 -> 200 and the
# viral-excess weight 0.2 -> 0.1, which lowered every raw score: with 580 the
# best posts read 500-600. 400 puts the Top-250 cutoff of this app's stored
# posts at gauge 600 (raw ~600), so the best posts sit in the 600-700 band
# again (a handful of outliers a bit above) and a median post reads ~340.
# Re-derive it the same way after any further change to the weights above.
POST_GAUGE_K = 400.0

# "Super best" tier, 700-1000. The saturating curve alone bunches the very
# top together (the best post of the stored data reads ~750), so above
# GAUGE_SUPER_FROM the curve is replaced by a second, steeper saturating one
# that starts at the same point and spreads the rarest posts over the rest of
# the gauge: with GAUGE_SUPER_K = 140 the best stored posts land around
# 850-900 and a post can still only approach 1000. Continuous at the join,
# just steeper after it — 600-700 stays the "best" band, 700+ is the few that
# stand clear of even those.
GAUGE_SUPER_FROM = 700.0
GAUGE_SUPER_K = 140.0


def reaction_weighted(reactions: int) -> float:
    tier1 = min(reactions, REACTION_TIER1_CAP) * REACTION_TIER1_WEIGHT
    tier2 = max(0, min(reactions, REACTION_TIER2_CAP) - REACTION_TIER1_CAP) * REACTION_TIER2_WEIGHT
    return tier1 + tier2


def viral_excess_value(views: float, avg_views: float) -> float:
    """`max(0, views − avg_views)`, capped at VIRAL_EXCESS_CAP_MULT × avg_views
    so a genuine breakout is credited but a viral megahit isn't scored as
    ever-higher "quality" — see the module docstring. The cap is skipped when
    avg_views is unknown (0, a pre-`avg_views` checkpoint)."""
    excess = max(0.0, views - avg_views)
    if avg_views > 0:
        excess = min(excess, VIRAL_EXCESS_CAP_MULT * avg_views)
    return excess


def post_score_raw(row: dict, avg_views: float, *, viral_excess: bool = True) -> float:
    """ERV% × 100 for one post — see module docstring. `avg_views` is that
    post's own channel's average (checkpoint `stats.avg_views`).

    Scores 0 outright for a post with an inline keyboard (`has_buttons`) —
    an ad/CTA button is what's driving engagement there, not the content —
    or one forwarded in from another channel (`repost`, see
    app.tools.channel_stat._is_repost), whose engagement was earned by the
    original author rather than the reposting channel. Checkpoints fetched
    before those fields existed don't have them and so are never excluded
    until refetched.

    `viral_excess=False` drops the "beat your own channel's average views"
    bonus term (item 4 in the module docstring). app.rating passes this when
    it averages the gauge per channel for the composite Rating's *quality*
    term — that Rating already scores reach directly (its views term) and
    virality separately, so crediting a post's raw reach a third time inside
    "quality" just triple-counts the same signal. The standalone High-Quality
    Posts grid and the dashboard keep the term (the default)."""
    if row.get("has_buttons") or row.get("repost"):
        return 0.0
    views = int(row.get("views", 0) or 0)
    if not views:
        return 0.0
    reactions = int(row.get("reactions", 0) or 0)
    forwards = int(row.get("forwards", 0) or 0)
    comments = min(int(row.get("comments", 0) or 0), COMMENT_CAP)
    weighted = (forwards * FORWARD_WEIGHT + comments * COMMENT_WEIGHT
               + reaction_weighted(reactions))
    if viral_excess:
        weighted += viral_excess_value(views, avg_views) * VIRAL_WEIGHT
    erv_pct = weighted / views * 100
    return erv_pct * 100


def saturate(raw: float, k: float) -> float:
    """Map an unbounded-above non-negative value onto [0, 100) via
    raw/(raw+k) — see the module docstring for why a hard clamp is worse."""
    if raw <= 0:
        return 0.0
    return 100.0 * raw / (raw + k)


def super_from_raw() -> float:
    """The raw score at which the gauge reaches GAUGE_SUPER_FROM."""
    return POST_GAUGE_K * GAUGE_SUPER_FROM / (GAUGE_MAX - GAUGE_SUPER_FROM)


def post_gauge_value(raw_score: float) -> float:
    """Map an unbounded raw post score onto 0-1000 for the gauge: the
    saturating raw/(raw+K) curve, then — from GAUGE_SUPER_FROM up — the
    steeper "super best" tail (see GAUGE_SUPER_K)."""
    value = GAUGE_MAX / 100.0 * saturate(raw_score, POST_GAUGE_K)
    if value <= GAUGE_SUPER_FROM:
        return value
    excess = raw_score - super_from_raw()
    return GAUGE_SUPER_FROM + (GAUGE_MAX - GAUGE_SUPER_FROM) * excess / (excess + GAUGE_SUPER_K)


def score_tooltip(tr, label: str, row: dict, avg_views: float,
                  raw_score: float, gauge_value: float, fmt_int) -> str:
    """Header (label + final score) plus the actual numbers plugged into
    post_score_raw's formula for this specific post — so hovering a card
    answers "why this score" without needing to open this module's
    docstring. `tr` is the caller's i18n.tr-style callable (needs the
    "cqi_post_tooltip"/"cqi_post_tooltip_formula" keys); `fmt_int` is
    dashboard_view.fmt_int (thousands-grouped int formatting), passed in
    rather than imported to avoid a UI->UI import here."""
    views = int(row.get("views", 0) or 0)
    reactions = int(row.get("reactions", 0) or 0)
    forwards = int(row.get("forwards", 0) or 0)
    comments = min(int(row.get("comments", 0) or 0), COMMENT_CAP)
    rw = reaction_weighted(reactions)
    viral_excess = viral_excess_value(views, avg_views)
    header = tr("cqi_post_tooltip", label=label, score=f"{raw_score:.1f}")
    erv_pct = (
        (forwards * FORWARD_WEIGHT + comments * COMMENT_WEIGHT + rw
         + viral_excess * VIRAL_WEIGHT) / views * 100
    ) if views else 0.0
    formula = tr(
        "cqi_post_tooltip_formula",
        fwd_w=f"{FORWARD_WEIGHT:g}", cmt_w=f"{COMMENT_WEIGHT:g}", cmt_cap=COMMENT_CAP,
        t1cap=fmt_int(REACTION_TIER1_CAP), t1w=f"{REACTION_TIER1_WEIGHT:g}",
        t2cap=fmt_int(REACTION_TIER2_CAP), t2w=f"{REACTION_TIER2_WEIGHT:g}",
        vrl_w=f"{VIRAL_WEIGHT:g}", forwards=fmt_int(forwards),
        comments=fmt_int(comments), reactions=fmt_int(reactions),
        reaction_weighted=f"{rw:.2f}", avg_views=fmt_int(round(avg_views)),
        viral_excess=fmt_int(round(viral_excess)),
        views=fmt_int(views), erv=f"{erv_pct:.2f}", raw=f"{raw_score:.1f}",
        k=f"{POST_GAUGE_K:g}",
        # the plain curve's value on this line; the tail's own line follows
        gauge=round(GAUGE_MAX * raw_score / (raw_score + POST_GAUGE_K)) if raw_score > 0 else 0)
    if gauge_value > GAUGE_SUPER_FROM:
        formula += "\n" + tr(
            "cqi_post_tooltip_super", frm=f"{GAUGE_SUPER_FROM:g}", top=GAUGE_MAX,
            span=f"{GAUGE_MAX - GAUGE_SUPER_FROM:g}", r0=f"{super_from_raw():.0f}",
            sk=f"{GAUGE_SUPER_K:g}", gauge=round(gauge_value))
    return f"{header}\n\n{formula}"
