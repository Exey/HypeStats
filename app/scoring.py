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
    ERV% = (forwards × FORWARD_WEIGHT + comments × 0.25 + reaction_wt
            + viral_excess × VIRAL_WEIGHT) / views × 100
    retention = min(views / followers, RETENTION_CAP) / RETENTION_CAP  # 0-1
    raw  = ERV% × 100 × (1 + RETENTION_WEIGHT × retention)
    gauge = raw / (raw + K) × 100 → onto the 0-1000 gauge, K=400 (this
            app's real per-post median raw score) so a typical post lands
            near the middle — a hard clamp would flatten most real posts
            at the ceiling (see the equivalent problem worked through for
            the old channel-level score).

Retention — how much of the channel's own audience saw the post (views ÷
followers) — multiplies the result, up to +RETENTION_WEIGHT when the post
reached every follower (RETENTION_CAP = 1: views beyond the follower count
come from outside the audience and earn nothing more). It is a content
signal: the people who follow the channel are the ones who looked, so a post
they all open held them in a way a high ratio from outside views does not.
It needs the channel's follower count, passed by the caller as `followers`;
without it (0) the term is skipped.

Numerator terms are weighted by how much each actually signals quality,
most to least: forwards (a deliberate, costly share — weighted 1.5, up from
1.0, so a repost counts for more) first, then comments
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
weighted at VIRAL_WEIGHT (halved from 0.2, then 0.15: beating the channel's
own average counts for less against the share/comment/reaction signals).
Left uncapped this term misbehaves: `views − avg_views`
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

FORWARD_WEIGHT = 1.5   # reposts: raised from 1.0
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
# ...and the bonus can never outweigh the post's own engagement: it is limited
# to VIRAL_SHARE_CAP × (forwards + comments + reactions, weighted). Without
# this, a post at 2x its channel's average views got a bonus several times its
# whole engagement — a 16 700-view post with 20 reposts scored higher than a
# 9 200-view one with 95 reposts, 505 reactions and 71 comments.
VIRAL_SHARE_CAP = 1.0

# Retention: the post's views as a share of the channel's followers, capped at
# RETENTION_CAP (1.0 = every follower), multiplies the raw score by up to
# 1 + RETENTION_WEIGHT. See the module docstring.
RETENTION_WEIGHT = 0.5
RETENTION_CAP = 1.0

# Recalibrated whenever the weights above change, so the Top-250 posts of this
# app's stored data keep the gauge level they had (580 -> 400 when the comment
# cap went 100 -> 200 and the viral weight dropped; 400 -> 620 when reposts went
# 1.0 -> 1.5 and retention was added; 620 -> 410 when the viral bonus was capped
# at the post's own engagement and the 600 scale tier + bonus came in). The last
# step set the plain curve for posts under the first scale tier's limits (see
# SUPER_TIERS: posts at or above them read from their band instead, so K only
# shapes the ~85% of posts below 7 000 views / 35 reposts — median ~200, none
# reaching 600). Re-derive after a weight change if that spread should move.
POST_GAUGE_K = 410.0

# "Super best" tier, 700-1000. The saturating curve alone bunches the very
# top together (the best post of the stored data reads ~750), so above
# GAUGE_SUPER_FROM the curve is replaced by a second, steeper saturating one
# that starts at the same point and spreads the rarest posts over the rest of
# the gauge: with GAUGE_SUPER_K = 220 (140 at K=400, scaled with K) the best
# stored posts land around 900-950 and a post can still only approach 1000. Continuous at the join,
# just steeper after it — 600-700 stays the "best" band, 700+ is the few that
# stand clear of even those.
GAUGE_SUPER_FROM = 700.0

# Scale decides the band, quality decides the place in it. SUPER_TIERS lists,
# lowest first, (band floor on the gauge, minimum views, minimum reposts): a post
# with at least 7 000 views AND 35 reposts is a 600+ post, 10 000 AND 100 a 700+
# post, 30 000 AND 300 an 800+ post, 60 000 AND 600 a 900+ post — meeting a tier's
# limits puts it at or above that tier's number, and missing the next tier's
# limits keeps it below the next number: bands [600, 700), [700, 800),
# [800, 900), [900, 1000). Where the post sits inside its
# band comes from its quality score (ERV, retention, extra) as
# p = q / (q + TIER_POSITION_SCALE), gauge = floor + (next floor - floor) x p.
# A post under the first tier's limits keeps the plain curve, squeezed under 600
# (starting at SUPER_SOFTCAP_FROM of the way up to it; order kept, never
# reaching it). The extra: a post breaking the 700 limits has its quality score
# grown by up to SUPER_EXTRA (25%), in proportion to how far over those limits the
# weaker of the two is (0 at exactly the limits, full at SUPER_EXTRA_FULL_AT = 3x,
# the 800+ limits), which moves it up within its band.
SUPER_MIN_VIEWS = 10_000     # the 700 tier's limits — also the base of the extra below
SUPER_MIN_FORWARDS = 100
SUPER_TIERS = ((600.0, 7_000, 35), (700.0, SUPER_MIN_VIEWS, SUPER_MIN_FORWARDS),
               (800.0, 30_000, 300), (900.0, 60_000, 600))
# q at which a post sits halfway up its band — the median quality score of this
# app's stored posts in each tier (238 / 312 / 474 / 678), per SUPER_TIERS entry.
TIER_POSITION_SCALE = (240.0, 310.0, 480.0, 680.0)
SUPER_EXTRA = 0.25
SUPER_EXTRA_FULL_AT = 3.0
SUPER_SOFTCAP_FROM = 0.9
GAUGE_SUPER_K = 146.0   # scales with POST_GAUGE_K (220 at K=620)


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


def post_score_raw(row: dict, avg_views: float, *, viral_excess: bool = True,
                   followers: int = 0) -> float:
    """ERV% × 100 × the retention multiplier for one post — see module
    docstring. `avg_views` is that post's own channel's average (checkpoint
    `stats.avg_views`); `followers` its member count (`info.members`) for the
    retention term — 0/omitted skips it (the score is then comparable only to
    other scores computed without it, so pass it everywhere).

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
        weighted += viral_bonus(views, avg_views, weighted)
    erv_pct = weighted / views * 100
    raw = erv_pct * 100 * retention_multiplier(views, followers)
    return apply_super_limits(raw, views, forwards)


def viral_bonus(views: int, avg_views: float, engagement: float) -> float:
    """The viral-excess term in the numerator: beating the channel's average
    views (capped, see VIRAL_EXCESS_CAP_MULT) × VIRAL_WEIGHT, but at most
    VIRAL_SHARE_CAP × the post's own weighted `engagement`."""
    return min(viral_excess_value(views, avg_views) * VIRAL_WEIGHT,
               VIRAL_SHARE_CAP * engagement)


def limits_overshoot(views: int, forwards: int) -> float:
    """How many times over both SUPER_MIN_* limits a post is: the smaller of
    views ÷ SUPER_MIN_VIEWS and forwards ÷ SUPER_MIN_FORWARDS. Below 1 means
    at least one limit isn't met."""
    return min(views / SUPER_MIN_VIEWS, forwards / SUPER_MIN_FORWARDS)


def super_extra_multiplier(views: int, forwards: int) -> float:
    """1.0 for a post under a limit or exactly at both; up to 1 + SUPER_EXTRA
    for one at SUPER_EXTRA_FULL_AT× both (linear in between)."""
    over = limits_overshoot(views, forwards)
    if over <= 1.0:
        return 1.0
    return 1.0 + SUPER_EXTRA * min(over - 1.0, SUPER_EXTRA_FULL_AT - 1.0) / (SUPER_EXTRA_FULL_AT - 1.0)


def tier_line_raw(gauge: float) -> float:
    """The raw score at which the gauge reaches `gauge` (700 or above): 700 is
    the plain curve's point, anything higher is on the "super best" tail."""
    if gauge <= GAUGE_SUPER_FROM:
        return POST_GAUGE_K * gauge / (GAUGE_MAX - gauge)
    q = (gauge - GAUGE_SUPER_FROM) / (GAUGE_MAX - GAUGE_SUPER_FROM)
    return super_from_raw() + GAUGE_SUPER_K * q / (1.0 - q)


def squeeze_start(gauge: float) -> float:
    """Raw score where a post missing the `gauge` tier's limits starts being
    squeezed toward that tier's line: SUPER_SOFTCAP_FROM of the way up from the
    previous tier's line (0 for the first tier)."""
    line = tier_line_raw(gauge)
    lower = [g for g, _v, _f in SUPER_TIERS if g < gauge]
    below = tier_line_raw(max(lower)) if lower else 0.0
    return below + SUPER_SOFTCAP_FROM * (line - below)


def unmet_tier(views: int, forwards: int) -> tuple[float, int, int] | None:
    """The lowest SUPER_TIERS entry whose views/reposts limits the post
    doesn't meet — the line its gauge can't cross — or None if it meets all."""
    for gauge, min_views, min_forwards in SUPER_TIERS:
        if views < min_views or forwards < min_forwards:
            return gauge, min_views, min_forwards
    return None


def tiers_met(views: int, forwards: int) -> int:
    """How many SUPER_TIERS (counted from the lowest) a post's views and
    reposts reach: 0 = under the first tier's limits."""
    met = 0
    for _gauge, min_views, min_forwards in SUPER_TIERS:
        if views < min_views or forwards < min_forwards:
            break
        met += 1
    return met


def band_gauge(quality_raw: float, met: int) -> float:
    """The gauge of a post that reaches `met` (>= 1) tiers, from its quality
    score: floor + (next floor − floor) × q/(q + scale), the next floor of the
    last tier being GAUGE_MAX."""
    floor = SUPER_TIERS[met - 1][0]
    ceiling = SUPER_TIERS[met][0] if met < len(SUPER_TIERS) else float(GAUGE_MAX)
    q = max(quality_raw, 0.0)
    return floor + (ceiling - floor) * q / (q + TIER_POSITION_SCALE[met - 1])


def apply_super_limits(raw: float, views: int, forwards: int) -> float:
    """Turns a post's quality score (`raw`, with retention) into the raw score
    whose gauge is the post's final value — see SUPER_TIERS. The post's tier
    follows from its views and reposts: from the first tier up, the gauge is
    band_gauge (inverted back to raw with tier_line_raw, so post_gauge_value of
    the returned score is exactly that gauge); under the first tier's limits the
    plain curve applies, with any raw score past SUPER_SOFTCAP_FROM of the way
    to the 600 line squeezed toward it —
    r' = f + w·x/(x+w), x = raw − f, f the squeeze start, w = line − f — which is
    continuous, keeps the order and stays strictly below the line."""
    raw *= super_extra_multiplier(views, forwards)
    met = tiers_met(views, forwards)
    if met >= 1:
        return tier_line_raw(band_gauge(raw, met))
    line = tier_line_raw(SUPER_TIERS[0][0])
    start = squeeze_start(SUPER_TIERS[0][0])
    if raw <= start:
        return raw
    width = line - start
    excess = raw - start
    return start + width * excess / (excess + width)


def retention_multiplier(views: int, followers: int) -> float:
    """1 + RETENTION_WEIGHT × (views ÷ followers, capped at RETENTION_CAP,
    as a 0-1 share of the cap); 1.0 with no follower count."""
    if followers <= 0 or views <= 0:
        return 1.0
    return 1.0 + RETENTION_WEIGHT * min(views / followers, RETENTION_CAP) / RETENTION_CAP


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
                  raw_score: float, gauge_value: float, fmt_int,
                  followers: int = 0) -> str:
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
    forwards_total = forwards
    comments = min(int(row.get("comments", 0) or 0), COMMENT_CAP)
    rw = reaction_weighted(reactions)
    viral_excess = viral_excess_value(views, avg_views)
    header = tr("cqi_post_tooltip", label=label, score=f"{raw_score:.1f}")
    engagement = forwards * FORWARD_WEIGHT + comments * COMMENT_WEIGHT + rw
    viral_uncapped = viral_excess * VIRAL_WEIGHT
    viral_used = min(viral_uncapped, VIRAL_SHARE_CAP * engagement)
    erv_pct = ((engagement + viral_used) / views * 100) if views else 0.0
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
    if viral_uncapped > viral_used + 1e-9:
        formula += "\n" + tr(
            "cqi_post_tooltip_viral_cap", share=f"{VIRAL_SHARE_CAP:g}",
            used=f"{viral_used:.1f}", full=f"{viral_uncapped:.1f}")
    if followers > 0 and views > 0:
        ratio = min(views / followers, RETENTION_CAP)
        formula += "\n" + tr(
            "cqi_post_tooltip_retention", views=fmt_int(views), followers=fmt_int(followers),
            ratio=f"{views / followers:.2f}", cap=f"{RETENTION_CAP:g}", w=f"{RETENTION_WEIGHT:g}",
            mult=f"{retention_multiplier(views, followers):.2f}", used=f"{ratio:.2f}")
    if views > 0:
        over = limits_overshoot(views, forwards_total)
        mult = super_extra_multiplier(views, forwards_total)
        if over >= 1.0 and mult > 1.0:
            formula += "\n" + tr(
                "cqi_post_tooltip_limits_extra", mv=fmt_int(SUPER_MIN_VIEWS), mf=fmt_int(SUPER_MIN_FORWARDS),
                views=fmt_int(views), fwd=fmt_int(forwards_total), over=f"{over:.2f}",
                mult=f"{mult:.2f}")
        met = tiers_met(views, forwards_total)
        if met >= 1:
            quality = erv_pct * 100 * retention_multiplier(views, followers) * mult
            floor, _mv, _mf = SUPER_TIERS[met - 1]
            ceiling = SUPER_TIERS[met][0] if met < len(SUPER_TIERS) else float(GAUGE_MAX)
            formula += "\n" + tr(
                "cqi_post_tooltip_band", views=fmt_int(views), fwd=fmt_int(forwards_total),
                mv=fmt_int(SUPER_TIERS[met - 1][1]), mf=fmt_int(SUPER_TIERS[met - 1][2]),
                lo=f"{floor:g}", hi=f"{ceiling:g}", q=f"{quality:.0f}",
                pos=f"{quality / (quality + TIER_POSITION_SCALE[met - 1]) * 100:.0f}",
                gauge=round(band_gauge(quality, met)))
        elif raw_score > squeeze_start(SUPER_TIERS[0][0]):
            formula += "\n" + tr(
                "cqi_post_tooltip_limits_held", g=f"{SUPER_TIERS[0][0]:g}", mv=fmt_int(SUPER_TIERS[0][1]),
                mf=fmt_int(SUPER_TIERS[0][2]), views=fmt_int(views), fwd=fmt_int(forwards_total))
    if gauge_value > GAUGE_SUPER_FROM:
        formula += "\n" + tr(
            "cqi_post_tooltip_super", frm=f"{GAUGE_SUPER_FROM:g}", top=GAUGE_MAX,
            span=f"{GAUGE_MAX - GAUGE_SUPER_FROM:g}", r0=f"{super_from_raw():.0f}",
            sk=f"{GAUGE_SUPER_K:g}", gauge=round(gauge_value))
    return f"{header}\n\n{formula}"
