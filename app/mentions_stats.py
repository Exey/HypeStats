"""Aggregations behind the Folders & Tags view's two Mentions blocks —
"Most mentioned" (per mentions.md id, across channels) and "Ethics" (per
channel). Qt-free and disk-free: they read only the channel summaries
(app.store.ChannelStore.list), whose `mentions_by_id` etc. come from each
checkpoint's cached mentions stats (app.mentions.compute_channel_mentions_cache,
`by_id`). A channel whose cache predates `by_id` (or was never calculated) has
`mentions_by_id` None: it is left out of the numbers and counted as
"not calculated", which the blocks' Calculate button fills in.

`by_id[id] = [posts mentioning it, total mentions, sum of those posts' quality
gauge, [ids of those posts]]`; a "mention" is a name found in a post's text that resolves to the
mentions.md row, or a t.me link to its channel — the channel's own posts about
itself never count (see compute_channel_mentions_cache), which is how "exclude
her channel" holds for the average score too.
"""
from __future__ import annotations


def channel_label(summary: dict) -> str:
    username = summary.get("username") or ""
    return f"@{username}" if username else (summary.get("title") or summary.get("key", "?"))


def has_stats(summary: dict) -> bool:
    return summary.get("mentions_by_id") is not None


def most_mentioned(summaries: list[dict]) -> list[dict]:
    """One row per mentions.md id mentioned at least once anywhere in
    `summaries`: {"id", "channels" (how many channels mention it), "top_channel"
    (label of the one with the most mentions), "top_count", "posts" (distinct
    posts, all channels), "mentions" (total), "avg_score" (mean quality gauge
    of those posts)}. Unsorted — the table sorts."""
    agg: dict[str, dict] = {}
    for s in summaries:
        by_id = s.get("mentions_by_id")
        if not by_id:
            continue
        label = channel_label(s)
        for rid, (posts, total, gauge_sum, *_ids) in by_id.items():
            if not posts:
                continue
            a = agg.setdefault(rid, {"id": rid, "channels": 0, "posts": 0, "mentions": 0,
                                     "gauge": 0.0, "top_channel": "", "top_count": -1,
                                     "top_posts": -1})
            a["channels"] += 1
            a["posts"] += posts
            a["mentions"] += total
            a["gauge"] += gauge_sum
            if (total, posts) > (a["top_count"], a["top_posts"]):
                a["top_channel"], a["top_count"], a["top_posts"] = label, total, posts
    rows = []
    for a in agg.values():
        rows.append({"id": a["id"], "channels": a["channels"], "top_channel": a["top_channel"],
                     "top_count": a["top_count"], "posts": a["posts"], "mentions": a["mentions"],
                     "avg_score": a["gauge"] / a["posts"] if a["posts"] else 0.0})
    return rows


def mention_sources(summaries: list[dict], rid: str) -> list[dict]:
    """Where `rid` is mentioned: one {"label", "ref" (what to build post links
    from: the channel's @username/link/key), "post_ids"} per channel that
    mentions it, most-mentioning first."""
    out = []
    for s in summaries:
        entry = (s.get("mentions_by_id") or {}).get(rid)
        if not entry or not entry[0]:
            continue
        ids = sorted({i for i in (entry[3] if len(entry) > 3 else []) if i}, reverse=True)
        out.append({"label": channel_label(s), "count": entry[1], "posts": entry[0], "post_ids": ids,
                    "ref": s.get("channel") or s.get("username") or s.get("key", "")})
    out.sort(key=lambda o: (-o["count"], -o["posts"], o["label"].casefold()))
    return out


def ethics_rows(summaries: list[dict]) -> list[dict]:
    """One row per channel: {"key", "channel", "ethics" (% or None),
    "names" (distinct names found), "credit_posts" / "posts_total" (posts
    that credit a person by a caption rule, out of all stored posts),
    "mentions" (total resolved mentions),
    "most_mentioned" (the id named in the most distinct posts) and its post
    count, "most_frequent" (the id with the highest total mention count) and
    that count, "calculated" (whether the stats exist)}. The two id columns
    differ when a channel names one person in many posts once each and
    another fewer times but repeatedly within a post."""
    out = []
    for s in summaries:
        by_id = s.get("mentions_by_id")
        row = {"key": s.get("key", ""), "channel": channel_label(s),
               "ethics": s.get("mentions_fairness"), "names": s.get("mentions_names"),
               "mentions": s.get("mentions_total"), "calculated": by_id is not None,
               "credit_posts": s.get("mentions_credit_posts"),
               "posts_total": s.get("mentions_posts_total"),
               "most_mentioned": "", "most_mentioned_posts": 0,
               "most_frequent": "", "most_frequent_count": 0}
        if by_id:
            mm = max(by_id.items(), key=lambda kv: (kv[1][0], kv[1][1]))
            mf = max(by_id.items(), key=lambda kv: (kv[1][1], kv[1][0]))
            row.update(most_mentioned=mm[0], most_mentioned_posts=mm[1][0],
                       most_frequent=mf[0], most_frequent_count=mf[1][1])
        out.append(row)
    return out
