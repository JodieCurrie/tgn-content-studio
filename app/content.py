"""
Campaign/output business logic — creation, detail assembly, updates.
Kept separate from routes/content.py (the blueprint) so scheduling.py can
call create_campaign_from_rule() without importing Flask request handling.
"""
import random
from datetime import date, timedelta

from . import db
from . import task_engine
from . import scheduling
from . import pipeline


# Fixed display order/labels/icons for the 4 content-type categories (Part
# 7/8/9's category restructuring) — shared by Admin > Content Types (grouped
# table) and the Calendar page's color key (grouped, click-to-expand legend),
# so both group and order categories the same way instead of each guessing.
CONTENT_TYPE_CATEGORIES = [
    ("targeted", "Targeted", "🎯"),
    ("filler", "Filler", "🧩"),
    ("monthly", "Monthly", "📅"),
    ("custom", "Custom", "✨"),
]


def group_content_types_by_category(types):
    """types: a list of dicts each having a 'category_key'. Returns an
    ordered list of {key, label, icon, types} groups (skipping any category
    with zero members), in CONTENT_TYPE_CATEGORIES order — any type whose
    category_key doesn't match one of the 4 known categories falls into a
    trailing 'Other' group rather than silently vanishing.

    Deliberately named 'types', not 'items': Jinja's dot-access on a dict
    falls back to a real attribute/method before the dict key, so a group
    dict with an 'items' key would render dict.items (a bound method)
    instead of the list whenever a template used group.items."""
    by_key = {}
    for t in types:
        by_key.setdefault(t.get("category_key"), []).append(t)
    groups = []
    for key, label, icon in CONTENT_TYPE_CATEGORIES:
        members = by_key.pop(key, [])
        if members:
            groups.append({"key": key, "label": label, "icon": icon, "types": members})
    for key, members in by_key.items():
        if members:
            groups.append({"key": key or "other", "label": (key or "Other").capitalize(), "icon": "📁", "types": members})
    return groups


def get_content_type(content_type_id):
    return db.row_to_dict(db.query_one("SELECT * FROM content_types WHERE id = ?", (content_type_id,)))


def get_content_type_by_key(key):
    return db.row_to_dict(db.query_one("SELECT * FROM content_types WHERE key = ?", (key,)))


def create_campaign_from_rule(rule, publish_date_iso):
    """Called by scheduling.materialize_rule() to turn one occurrence of a
    rule into a real Campaign (+ its outputs + its tasks). Ideas overhaul
    (Sept): before falling back to a generic placeholder title, check the
    Ideas bank for the oldest unscheduled idea tagged with this exact
    content type — if one exists, use it to fill this slot automatically
    (title/notes/links) instead of Jodie having to schedule it by hand."""
    ct = get_content_type(rule["content_type_id"])
    idea = _oldest_matching_idea(ct)
    title = idea["title"] if idea else (rule["default_title"] or ct["label"])
    notes = idea_notes_with_links(idea) if idea else ""

    campaign_id = db.execute(
        """INSERT INTO campaigns
           (title, notes, publish_date, status, primary_content_type_id,
            scheduling_rule_id, schedule_origin, source_idea_id, created_at, updated_at)
           VALUES (?, ?, ?, 'planned', ?, ?, 'rule', ?, datetime('now'), datetime('now'))""",
        (title, notes, publish_date_iso, ct["id"], rule["id"], idea["id"] if idea else None),
    )
    if idea:
        db.execute("UPDATE content_ideas SET scheduled_campaign_id = ? WHERE id = ?", (campaign_id, idea["id"]))

    add_output(campaign_id, ct["id"], publish_date_iso)
    task_engine.generate_tasks_for_campaign(campaign_id)
    _spawn_paired_and_followup_content(campaign_id, ct, publish_date_iso)

    return campaign_id


# Two Filler subtypes are never auto-scheduled by a recurring rule at all —
# there's nothing to shoot until a specific source clip exists — so they're
# deliberately left off every scheduling_rule (see scripts/seed.py
# CONTENT_TYPES). They can only ever reach the calendar via a matching idea
# that also carries a link to that source video/episode.
IDEA_REQUIRES_LINK_TYPE_KEYS = ("preaching_teaching", "podcast_additional_highlight")


def _oldest_matching_idea(ct):
    # Sept, per Jodie: keep auto-scheduling pulling from the Ideas bank as
    # the horizon rolls forward indefinitely, not just for Monthly/Filler —
    # her Targeted video topics live in the Ideas tab too (tagged with a
    # Targeted content type), so a newly materialized Targeted slot should
    # use one of those instead of the generic "New Targeted Campaign"
    # placeholder whenever a matching idea is waiting.
    if ct["category_key"] not in ("monthly", "filler", "targeted"):
        return None
    idea = db.row_to_dict(db.query_one(
        """SELECT * FROM content_ideas WHERE content_type_id = ? AND scheduled_campaign_id IS NULL
           ORDER BY created_at ASC LIMIT 1""",
        (ct["id"],),
    ))
    if not idea:
        return None
    if ct["key"] in IDEA_REQUIRES_LINK_TYPE_KEYS and not (idea["links"] or "").strip():
        return None
    return idea


# Sept, per Jodie ("can the filler posts please always pull from the ideas
# ... before generating new blank filler posts"): unlike Monthly/Targeted,
# a Filler gap day isn't tied to one specific content type — any eligible
# Filler subtype is interchangeable, chosen purely by rotation (see
# _pick_filler_type_for_gap). So a Filler idea shouldn't have to wait for
# the rotation to land on its exact tagged type; it should be used for the
# very next gap day, whatever type it's tagged as, ahead of any blank
# auto-generated post. Returns (idea, content_type) for the oldest
# still-unscheduled idea tagged with ANY eligible Filler type, or
# (None, None) once the Filler idea backlog is empty.
def _oldest_unscheduled_filler_idea():
    types = _eligible_autofill_filler_types()
    if not types:
        return None, None
    type_ids = [t["id"] for t in types]
    placeholder = ",".join("?" * len(type_ids))
    idea = db.row_to_dict(db.query_one(
        f"""SELECT * FROM content_ideas
            WHERE content_type_id IN ({placeholder}) AND scheduled_campaign_id IS NULL
            ORDER BY created_at ASC LIMIT 1""",
        tuple(type_ids),
    ))
    if not idea:
        return None, None
    ct = next(t for t in types if t["id"] == idea["content_type_id"])
    return idea, ct


# Sept, per Jodie ("its not pulling targeted campaigns from the ideas sheet
# automatically"): _oldest_matching_idea() above only ever runs at the
# moment a NEW occurrence gets materialized (materialize_rule() /
# fill_weekly_filler_gaps() in scheduling.py). But every scheduling rule
# materializes a full year of future Campaign rows up front (see
# scheduling.RULE_HORIZON_WEEKS) — so by the time Jodie actually gets
# around to tagging an idea, the next 52 weeks of slots for that content
# type usually already exist as real, still-generic-titled Campaign rows
# ("New Targeted Campaign", or the bare content-type label for a Filler
# autofill day). Those never get revisited, so a freshly-tagged idea would
# otherwise sit unscheduled for up to a year waiting for a brand new
# occurrence to be generated. This finds the SOONEST such still-untouched
# placeholder and swaps the idea into it directly instead.
def _soonest_matching_placeholder_slot(ct):
    """Targeted/Monthly: a placeholder's title is either the owning rule's
    default_title (rule-materialized slots) or the content type's own label
    (a Filler autofill day with no idea available at the time) — see
    create_campaign_from_rule() and _create_autofill_filler_campaign() above,
    the only two places that ever set a campaign's title from one of these
    two fallbacks. Only a slot already of this EXACT type counts — Targeted
    and Monthly slots follow real per-type scheduling rules, so a slot can't
    be repurposed to a different type the way a Filler one can."""
    rule = db.query_one("SELECT default_title FROM scheduling_rules WHERE content_type_id = ?", (ct["id"],))
    candidate_titles = {ct["label"]}
    if rule and rule["default_title"]:
        candidate_titles.add(rule["default_title"])
    candidate_titles = list(candidate_titles)

    placeholder_clause = " OR ".join(["title = ?"] * len(candidate_titles))
    return db.query_one(
        f"""SELECT id, title, primary_content_type_id FROM campaigns
            WHERE primary_content_type_id = ? AND source_idea_id IS NULL
              AND schedule_origin IN ('rule', 'manual') AND publish_date >= ?
              AND ({placeholder_clause})
            ORDER BY publish_date ASC LIMIT 1""",
        (ct["id"], date.today().isoformat(), *candidate_titles),
    )


# Sept, per Jodie ("then it can replace the scheduled ones"): a blank Filler
# day is generic by nature — its type was only ever picked by rotation (see
# _pick_filler_type_for_gap) for lack of anything better at the time — so a
# newly-tagged Filler idea should be able to claim the soonest blank Filler
# slot REGARDLESS of which eligible Filler type that slot happened to land
# on, not just a slot that already matches the idea's own type exactly.
def _soonest_blank_filler_slot(after_iso=None):
    # after_iso: only slots strictly later than that date (used when a post
    # that isn't going out today is rescheduled — see posting.reschedule_output).
    types = _eligible_autofill_filler_types()
    if not types:
        return None
    type_ids = [t["id"] for t in types]
    labels_by_id = {t["id"]: t["label"] for t in types}
    placeholder = ",".join("?" * len(type_ids))
    rows = db.rows_to_list(db.query(
        f"""SELECT id, title, publish_date, primary_content_type_id FROM campaigns
            WHERE primary_content_type_id IN ({placeholder}) AND source_idea_id IS NULL
              AND schedule_origin = 'manual' AND publish_date >= ?
              AND (? IS NULL OR publish_date > ?)
            ORDER BY publish_date ASC""",
        (*type_ids, date.today().isoformat(), after_iso, after_iso),
    ))
    for row in rows:
        # Only a still-blank slot (title never touched from its type's own
        # label) counts — a manually-retitled or otherwise-claimed Filler
        # post must never be clobbered.
        if row["title"] == labels_by_id.get(row["primary_content_type_id"]):
            return row
    return None


# Filler is the one category where a placeholder's content TYPE itself can
# change (see _soonest_blank_filler_slot above) — Targeted/Monthly slots
# never do. Swaps the campaign's own output/tasks over to the new type;
# safe because a still-blank Filler placeholder has never been worked on
# (no pairs/follow-ups ever spawn from a Filler type — see
# _spawn_paired_and_followup_content) so there's nothing else to migrate.
def _retype_blank_filler_campaign(campaign_id, new_ct, publish_date_iso):
    old_output_ids = [r["id"] for r in db.query(
        "SELECT id FROM content_outputs WHERE campaign_id = ?", (campaign_id,)
    )]
    for output_id in old_output_ids:
        db.execute("DELETE FROM content_outputs WHERE id = ?", (output_id,))  # cascades tasks/pipeline_stages
    db.execute(
        "UPDATE campaigns SET primary_content_type_id = ?, updated_at = datetime('now') WHERE id = ?",
        (new_ct["id"], campaign_id),
    )
    add_output(campaign_id, new_ct["id"], publish_date_iso)
    task_engine.generate_tasks_for_campaign(campaign_id)


# Sept, per Jodie ("its not pulling targeted campaigns from the ideas sheet
# automatically"): _oldest_matching_idea() above only ever runs at the
# moment a NEW occurrence gets materialized (materialize_rule() /
# fill_weekly_filler_gaps() in scheduling.py). But every scheduling rule
# materializes a full year of future Campaign rows up front (see
# scheduling.RULE_HORIZON_WEEKS) — so by the time Jodie actually gets
# around to tagging an idea, the next 52 weeks of slots for that content
# type usually already exist as real, still-generic-titled Campaign rows
# ("New Targeted Campaign", or the bare content-type label for a Filler
# autofill day). Those never get revisited, so a freshly-tagged idea would
# otherwise sit unscheduled for up to a year waiting for a brand new
# occurrence to be generated. This finds the SOONEST such still-untouched
# placeholder and swaps the idea into it directly instead.
def _backfill_idea_into_placeholder_slot(idea):
    if not idea or not idea.get("content_type_id") or idea.get("scheduled_campaign_id"):
        return None
    ct = get_content_type(idea["content_type_id"])
    if not ct or ct["category_key"] not in ("monthly", "filler", "targeted"):
        return None
    if ct["key"] in IDEA_REQUIRES_LINK_TYPE_KEYS and not (idea["links"] or "").strip():
        return None

    if ct["category_key"] == "filler":
        slot = _soonest_blank_filler_slot()
    else:
        slot = _soonest_matching_placeholder_slot(ct)
    if not slot:
        return None

    old_title = slot["title"]
    new_title = idea["title"]
    if slot["primary_content_type_id"] != ct["id"]:
        _retype_blank_filler_campaign(slot["id"], ct, slot["publish_date"])
    db.execute(
        "UPDATE campaigns SET title = ?, notes = ?, source_idea_id = ?, updated_at = datetime('now') WHERE id = ?",
        (new_title, idea_notes_with_links(idea), idea["id"], slot["id"]),
    )
    db.execute("UPDATE content_ideas SET scheduled_campaign_id = ? WHERE id = ?", (slot["id"], idea["id"]))
    _maybe_rename_dependents(slot["id"], old_title, new_title)
    db.execute(
        "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, NULL, ?)",
        (slot["id"], f"Filled from a matching idea already waiting in the Ideas bank: '{new_title}'."),
    )
    return slot["id"]


def backfill_unscheduled_ideas():
    """Sweeps every tagged-but-not-yet-scheduled idea and tries to place
    each into a matching placeholder slot (see
    _backfill_idea_into_placeholder_slot above). Safe to call repeatedly —
    an idea that finds no open placeholder just stays as it was, and one
    that gets placed is marked scheduled so it's never reconsidered.
    Called from the idea create/update API routes for immediate effect,
    and from scheduling.ensure_horizon_rolled_forward() as an ongoing
    safety net (e.g. an idea tagged right as the rule horizon rolls)."""
    ideas = db.rows_to_list(db.query(
        """SELECT * FROM content_ideas WHERE content_type_id IS NOT NULL AND scheduled_campaign_id IS NULL
           ORDER BY created_at ASC"""
    ))
    placed = []
    for idea in ideas:
        campaign_id = _backfill_idea_into_placeholder_slot(idea)
        if campaign_id:
            placed.append((idea["id"], campaign_id))
    return placed


def idea_notes_with_links(idea):
    notes = idea["notes"] or ""
    links = (idea["links"] or "").strip()
    if not links:
        return notes
    links_block = "Links from the idea:\n" + links
    return f"{notes}\n\n{links_block}" if notes else links_block


def _blank_placeholder_title(campaign, ct):
    """The title a slot gets when nothing's filling it — mirrors exactly how
    each origin creates a blank slot in the first place: create_campaign_from_rule()
    uses the rule's own default_title for a 'rule'-origin campaign,
    _create_autofill_filler_campaign() falls back to the content type's own
    label for a 'manual'-origin (Filler autofill) one. Used by
    unschedule_idea() below to put a slot back exactly the way it'd look if
    an idea had never claimed it."""
    if campaign["schedule_origin"] == "rule":
        rule = db.query_one("SELECT default_title FROM scheduling_rules WHERE content_type_id = ?", (ct["id"],))
        if rule and rule["default_title"]:
            return rule["default_title"]
    return ct["label"]


# Sept, per Jodie ("no way to delete an idea... once scheduled... can we
# delete and then other content on the idea list is scheduled in its place,
# replaced with a blank content item"): tagging an idea hands its title to a
# calendar slot (see _backfill_idea_into_placeholder_slot), but deleting the
# idea afterward used to just remove the idea row and leave the slot stuck
# with that title forever. This reverses that hold — called right before the
# idea itself is deleted — so the slot goes back to being a plain refillable
# placeholder, exactly as if the idea had never claimed it. The caller is
# expected to run backfill_unscheduled_ideas() right afterward so the very
# next matching idea (if any) claims this freed slot immediately instead of
# waiting for the next horizon sweep.
def unschedule_idea(idea):
    campaign_id = idea.get("scheduled_campaign_id") if idea else None
    if not campaign_id:
        return None
    campaign = db.row_to_dict(db.query_one("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)))
    if not campaign:
        return None
    # Never rewrite something that's already happened.
    if campaign["publish_date"] < date.today().isoformat():
        return None
    # Only revert a slot THIS idea put its title on — if Jodie's since
    # retitled it herself, or a different idea has already taken it over,
    # deleting this idea must leave that alone.
    if campaign["source_idea_id"] != idea["id"]:
        return None

    ct = get_content_type(campaign["primary_content_type_id"])
    if not ct:
        return None

    old_title = campaign["title"]
    blank_title = _blank_placeholder_title(campaign, ct)
    db.execute(
        "UPDATE campaigns SET title = ?, notes = '', source_idea_id = NULL, updated_at = datetime('now') WHERE id = ?",
        (blank_title, campaign_id),
    )
    _maybe_rename_dependents(campaign_id, old_title, blank_title)
    db.execute(
        "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, NULL, ?)",
        (campaign_id, f"The idea behind this slot ('{old_title}') was deleted — reopened as a blank placeholder."),
    )
    return campaign_id


# ---------------------------------------------------------------------------
# Weekly filler gap-fill. Monthly + Targeted scheduling rules already cover
# some days each week on their own rhythm; this tops up every day in the
# horizon with extra Filler posts until it hits the daily posting target.
# Runs wherever the recurring-rule horizon already gets materialized (see
# scripts/seed.py and admin.py's scheduling-rule routes) since there's no
# background scheduler on Render's free tier to run it on its own.
#
# Nov 2026, per Jodie ("increase my posting to two times per day... no
# posting on Sundays"): bumped from "post on at least 4 DAYS a week" to
# "post TWICE a day, every day Monday-Saturday" — Saturday is now a posting
# day too, and Sunday stays completely off. The unit changed from
# days-per-week to posts-per-day: a day that already has one real post
# (e.g. Testimony's single Tuesday output) only needs ONE more to reach the
# target, not two. Whichever post tops a day up to the target and wasn't
# already there from a real scheduling rule or the original per-day pick is
# always a TikTok Style Reel specifically, per Jodie's request — see
# _daily_gap_slots.
# ---------------------------------------------------------------------------
POSTS_PER_DAY_TARGET = 2

# Sunday (Python Mon=0..Sun=6) is the only day that never auto-fills.
POSTING_EXCLUDED_WEEKDAYS = (6,)

# Nov 2026, per Jodie: Podcast Episode is now monthly, and at least this
# many Highlight/Question snippets get scattered across random days in that
# same month — see _spawn_podcast_highlight_followups.
PODCAST_HIGHLIGHT_MONTHLY_COUNT = 10

# Kept for the dashboard's "posting days" metric (analytics.py) and for the
# drag-rebalance path below, which still reasons in whole posting days
# rather than the finer per-day post count the main gap-fill uses — 6 now
# that Saturday counts as a posting day too (Nov 2026, was 4).
MIN_POSTING_DAYS_PER_WEEK = 6

# The TikTok Style Reel is the forced type for every "additional" post a day
# needs beyond its first (Nov 2026, per Jodie) — looked up by key rather
# than hardcoded since content_type ids vary per database.
TIKTOK_REEL_TYPE_KEY = "tiktok_style"

# The two "needs a source clip already in hand" filler types stay out of
# auto-fill, same as they're excluded from every recurring scheduling rule
# (see IDEA_REQUIRES_LINK_TYPE_KEYS above) — they only ever reach the
# calendar via a matching idea that already carries a link.
FILLER_AUTOFILL_EXCLUDED_TYPE_KEYS = IDEA_REQUIRES_LINK_TYPE_KEYS


# Nov 2026, per Jodie: the daily posting target only counts a post if it
# actually lands on Instagram or TikTok — a YouTube-only output (the
# Targeted Video — YouTube long-form, the full Podcast Episode) or a
# website-only one (the Blog Post itself, as opposed to its paired Blog Post
# Video) doesn't count, even though it's real scheduled content, so that day
# still needs another post to actually hit 2. Checked per OUTPUT via its own
# output_platforms rows (whatever the content type's own default platforms
# are, or whatever a person customised them to) rather than the content
# type generically, since that's the actual ground truth of where a given
# piece is really going out. A Custom Event (someone's off-time block) has
# no platforms at all, so it's excluded automatically — no separate
# category_key check needed any more.
COUNTED_PLATFORM_KEYS = ("instagram", "tiktok")
_COUNTED_PLATFORM_PLACEHOLDERS = ",".join("?" * len(COUNTED_PLATFORM_KEYS))


def posting_days_in_range(start, end):
    """The set of ISO dates in [start, end] that already have at least one
    output counting toward the daily posting target (see
    COUNTED_PLATFORM_KEYS) — the unit the dashboard and the drag-rebalance
    path reason in. Two counted outputs sharing a campaign (e.g. a Short +
    a highlight sharing its date) still just mean "this day has something,"
    same as before."""
    rows = db.query(
        f"""SELECT DISTINCT o.publish_date FROM content_outputs o
           JOIN output_platforms op ON op.output_id = o.id
           JOIN platforms p ON p.id = op.platform_id
           WHERE p.key IN ({_COUNTED_PLATFORM_PLACEHOLDERS}) AND o.publish_date BETWEEN ? AND ?""",
        COUNTED_PLATFORM_KEYS + (start.isoformat(), end.isoformat()),
    )
    return {r["publish_date"] for r in rows}


def _output_counts_by_day(start, end):
    """How many counted outputs (see COUNTED_PLATFORM_KEYS) already exist on
    each day in [start, end] — the finer unit _daily_gap_slots tops up to
    POSTS_PER_DAY_TARGET, one post at a time, as opposed to
    posting_days_in_range's coarser "does this day have anything at all"
    check used by the dashboard and the drag-rebalance path."""
    rows = db.rows_to_list(
        db.query(
            f"""SELECT o.publish_date AS d, COUNT(DISTINCT o.id) AS n
               FROM content_outputs o
               JOIN output_platforms op ON op.output_id = o.id
               JOIN platforms p ON p.id = op.platform_id
               WHERE p.key IN ({_COUNTED_PLATFORM_PLACEHOLDERS}) AND o.publish_date BETWEEN ? AND ?
               GROUP BY o.publish_date""",
            COUNTED_PLATFORM_KEYS + (start.isoformat(), end.isoformat()),
        )
    )
    return {r["d"]: r["n"] for r in rows}


def _eligible_autofill_filler_types():
    types = db.rows_to_list(
        db.query(
            """SELECT * FROM content_types
               WHERE is_filler = 1 AND archived = 0 AND category_key != 'custom'
               ORDER BY sort_order"""
        )
    )
    return [t for t in types if t["key"] not in FILLER_AUTOFILL_EXCLUDED_TYPE_KEYS]


# Nov 2026, per Jodie: she was seeing too many Quick Reels filling the
# calendar and is happy to see far more TikTok Style Reels instead — so the
# variety pick is now a weighted draw rather than a flat rotation. TikTok
# also stays a candidate even in a week it's technically "already used":
# the forced second-post-of-day slot (see _daily_gap_slots/POSTS_PER_DAY_TARGET)
# hands TikTok to almost every posting day already, so excluding it from the
# variety slot too (the normal "not used this week" dedup, below) would have
# kept it out of that slot almost entirely and defeated the point.
FILLER_TYPE_WEIGHTS = {"tiktok_style": 4, "quick_reel": 1}
FILLER_TYPE_DEFAULT_WEIGHT = 2
FILLER_TYPE_ALWAYS_ELIGIBLE_KEYS = ("tiktok_style",)


def _pick_filler_type_for_gap(used_type_ids_this_week):
    """Weighted pick across the eligible filler types. Among types not
    already used this week (for variety), weight the draw so TikTok Style
    Reel wins far more often than Quick Reel (FILLER_TYPE_WEIGHTS) — see the
    note above for why TikTok ignores the "not used this week" dedup that
    still applies to everything else."""
    types = _eligible_autofill_filler_types()
    if not types:
        return None
    fresh = [
        t for t in types
        if t["id"] not in used_type_ids_this_week or t["key"] in FILLER_TYPE_ALWAYS_ELIGIBLE_KEYS
    ]
    pool = fresh or types
    weights = [FILLER_TYPE_WEIGHTS.get(t["key"], FILLER_TYPE_DEFAULT_WEIGHT) for t in pool]
    return random.choices(pool, weights=weights, k=1)[0]


def _is_posting_weekday(d):
    """Nov 2026, per Jodie: every day except Sunday is now a posting day
    (Saturday included) — was Mon-Fri only."""
    return d.weekday() not in POSTING_EXCLUDED_WEEKDAYS


def _weekday_gap_candidates(week_start, week_end, today, existing_days):
    """Posting days (Mon-Sat) in this week that are today or later and don't
    already have something scheduled. Sunday is never used for auto-fill,
    and a day already in the past can't be scheduled into. Used by the
    coarser drag-rebalance path below — the main gap-fill uses the finer
    per-day _daily_gap_slots instead."""
    candidates = []
    d = week_start
    while d <= week_end:
        if _is_posting_weekday(d) and d >= today and d.isoformat() not in existing_days:
            candidates.append(d)
        d += timedelta(days=1)
    return candidates


def _spread_pick(candidates, count):
    """Choose `count` days out of the sorted `candidates`, spread evenly
    across the list rather than clustered at one end — so a new filler post
    lands *between* the days that already have content instead of piling up
    at the start or end of the week."""
    if count <= 0 or not candidates:
        return []
    if count >= len(candidates):
        return list(candidates)
    step = len(candidates) / count
    picked, used_idx = [], set()
    for i in range(count):
        idx = min(int(i * step), len(candidates) - 1)
        while idx in used_idx and idx < len(candidates) - 1:
            idx += 1
        used_idx.add(idx)
        picked.append(candidates[idx])
    return picked


def _create_autofill_filler_campaign(ct, publish_date_iso, idea=None, forced_tiktok=False):
    title = idea["title"] if idea else ct["label"]
    notes = idea_notes_with_links(idea) if idea else ""
    campaign_id = db.execute(
        """INSERT INTO campaigns
           (title, notes, publish_date, status, primary_content_type_id,
            schedule_origin, source_idea_id, created_at, updated_at)
           VALUES (?, ?, ?, 'planned', ?, 'manual', ?, datetime('now'), datetime('now'))""",
        (title, notes, publish_date_iso, ct["id"], idea["id"] if idea else None),
    )
    if idea:
        db.execute("UPDATE content_ideas SET scheduled_campaign_id = ? WHERE id = ?", (campaign_id, idea["id"]))
    add_output(campaign_id, ct["id"], publish_date_iso)
    task_engine.generate_tasks_for_campaign(campaign_id)
    _spawn_paired_and_followup_content(campaign_id, ct, publish_date_iso)
    note = (
        "Auto-scheduled as the extra TikTok Style Reel toward the 2-posts-a-day target."
        if forced_tiktok else
        "Auto-scheduled to fill a gap day toward the daily posting target."
    )
    db.execute(
        "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, NULL, ?)",
        (campaign_id, note),
    )
    return campaign_id


def _daily_gap_slots(week_start, week_end, today, counts_by_day):
    """Every post this week's posting days (Mon-Sat, today or later) still
    need to reach POSTS_PER_DAY_TARGET, as (day, forced_tiktok) pairs. A day
    starting from zero real posts gets one ordinary "variety" slot (the same
    rotate-through-filler-types pick this always used) plus one forced
    TikTok Style Reel slot; a day that already has at least one real post
    (from a scheduling rule, a paired companion output, or a prior fill)
    only needs the forced TikTok slot(s) to top it up — Jodie asked for the
    ADDITIONAL posts specifically to be TikTok Style Reels, not the ones
    already there."""
    slots = []
    d = week_start
    while d <= week_end:
        if _is_posting_weekday(d) and d >= today:
            existing = counts_by_day.get(d.isoformat(), 0)
            shortfall = POSTS_PER_DAY_TARGET - existing
            if shortfall > 0:
                if existing == 0:
                    slots.append((d, False))
                    shortfall -= 1
                slots.extend((d, True) for _ in range(shortfall))
        d += timedelta(days=1)
    return slots


def _oldest_unscheduled_tiktok_idea():
    tiktok_ct = get_content_type_by_key(TIKTOK_REEL_TYPE_KEY)
    if not tiktok_ct:
        return None, None
    idea = db.row_to_dict(
        db.query_one(
            """SELECT * FROM content_ideas WHERE content_type_id = ? AND scheduled_campaign_id IS NULL
               ORDER BY created_at ASC LIMIT 1""",
            (tiktok_ct["id"],),
        )
    )
    return idea, tiktok_ct


def _fill_gap_days_for_week(week_start, week_end, today):
    counts_by_day = _output_counts_by_day(week_start, week_end)
    slots = _daily_gap_slots(week_start, week_end, today, counts_by_day)
    if not slots:
        return []

    used_type_ids_this_week = {
        r["primary_content_type_id"]
        for r in db.query(
            "SELECT primary_content_type_id FROM campaigns WHERE publish_date BETWEEN ? AND ?",
            (week_start.isoformat(), week_end.isoformat()),
        )
        if r["primary_content_type_id"]
    }

    created = []
    for day, forced_tiktok in slots:
        if forced_tiktok:
            idea, ct = _oldest_unscheduled_tiktok_idea()
            if not ct:
                # TikTok Style Reel got archived/removed — fall back to the
                # usual variety pick rather than silently skipping the day.
                idea, ct = _oldest_unscheduled_filler_idea()
                if not ct:
                    ct = _pick_filler_type_for_gap(used_type_ids_this_week)
                    idea = None
        else:
            idea, ct = _oldest_unscheduled_filler_idea()
            if not ct:
                ct = _pick_filler_type_for_gap(used_type_ids_this_week)
                idea = None
        if not ct:
            continue
        campaign_id = _create_autofill_filler_campaign(ct, day.isoformat(), idea, forced_tiktok=forced_tiktok)
        created.append(campaign_id)
        used_type_ids_this_week.add(ct["id"])
    return created


def week_start_for(iso_date):
    d = date.fromisoformat(iso_date) if isinstance(iso_date, str) else iso_date
    return d - timedelta(days=d.weekday())


def weeks_between(start_date, end_date):
    """Monday week-start dates from start_date's week through end_date's
    week, inclusive. `start_date`/`end_date` may be ISO strings or date
    objects."""
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    if isinstance(end_date, str):
        end_date = date.fromisoformat(end_date)
    cursor = week_start_for(start_date)
    end_week = week_start_for(end_date)
    weeks = []
    while cursor <= end_week:
        weeks.append(cursor)
        cursor += timedelta(days=7)
    return weeks


def _find_surplus_filler_campaign(deficit_week_start, today, horizon_weeks=52):
    """Looks for an already-scheduled Filler campaign that can be relocated
    to backfill `deficit_week_start` — i.e. one sitting in a week that
    currently has MORE than MIN_POSTING_DAYS_PER_WEEK posting days, so
    pulling it out still leaves that week at the minimum. Searches outward
    from the deficit week (this week, then +/-1 week, +/-2 weeks, ...) so
    whichever post moves travels the shortest distance — least disruption to
    the rest of the schedule. `horizon_weeks` bounds how far outward from the
    deficit week itself the search goes — NOT how far from today, since the
    deficit week can legitimately sit far in the future (e.g. after a
    scheduling-rule shift) and still needs its own nearby weeks searched."""
    offsets = [0]
    for step in range(1, horizon_weeks + 2):
        offsets.append(7 * step)
        offsets.append(-7 * step)

    for off in offsets:
        week_start = deficit_week_start + timedelta(days=off)
        week_end = week_start + timedelta(days=6)
        if len(posting_days_in_range(week_start, week_end)) <= MIN_POSTING_DAYS_PER_WEEK:
            continue  # no surplus in this week
        filler = db.query_one(
            """SELECT c.id, c.publish_date FROM campaigns c
               JOIN content_types ct ON ct.id = c.primary_content_type_id
               WHERE ct.category_key = 'filler' AND c.publish_date BETWEEN ? AND ? AND c.publish_date >= ?
               ORDER BY c.publish_date DESC LIMIT 1""",
            (week_start.isoformat(), week_end.isoformat(), today.isoformat()),
        )
        if filler:
            return db.row_to_dict(filler)
    return None


def _rebalance_week(week_start, today, actor_id=None, reason=""):
    """Tops one week back up to MIN_POSTING_DAYS_PER_WEEK, preferring to
    relocate an existing Filler post from a week that has more than it needs
    before ever creating new filler content (see rebalance_filler_for_weeks)."""
    week_end = week_start + timedelta(days=6)
    existing_days = posting_days_in_range(week_start, week_end)
    needed = MIN_POSTING_DAYS_PER_WEEK - len(existing_days)
    if needed <= 0:
        return []

    candidates = _weekday_gap_candidates(week_start, week_end, today, existing_days)
    if not candidates:
        return []  # nothing left this week to schedule into

    chosen_days = _spread_pick(candidates, min(needed, len(candidates)))
    moved = []
    for day in chosen_days:
        source = _find_surplus_filler_campaign(week_start, today)
        if source:
            old_date = source["publish_date"]
            scheduling.move_campaign_to_date(source["id"], day.isoformat())
            db.execute(
                "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, ?, ?)",
                (
                    source["id"], actor_id,
                    f"Rescheduled from {old_date} to {day.isoformat()} to keep this week at the "
                    f"{MIN_POSTING_DAYS_PER_WEEK}-post minimum{reason}.",
                ),
            )
            moved.append(source["id"])
        else:
            # nothing anywhere in the horizon to borrow — fall back to
            # creating a fresh filler post, same as fill_weekly_filler_gaps.
            used_type_ids = {
                r["primary_content_type_id"]
                for r in db.query(
                    "SELECT primary_content_type_id FROM campaigns WHERE publish_date BETWEEN ? AND ?",
                    (week_start.isoformat(), week_end.isoformat()),
                )
                if r["primary_content_type_id"]
            }
            idea, ct = _oldest_unscheduled_filler_idea()
            if not ct:
                ct = _pick_filler_type_for_gap(used_type_ids)
                idea = None
            if not ct:
                continue
            moved.append(_create_autofill_filler_campaign(ct, day.isoformat(), idea))
    return moved


def rebalance_filler_for_weeks(week_starts, today=None, actor_id=None, reason=""):
    """Called right after a non-Filler campaign's schedule changes (see
    scheduling.apply_drag / push_content_type_forward) — re-checks every week
    touched by that move and, for any that's now short of the posting
    minimum, relocates existing Filler posts to cover the gap rather than
    leaving it for the next horizon sync. Safe to call with a wide or
    overlapping set of weeks; a week already at the minimum is a no-op."""
    today = today or date.today()
    moved = []
    for week_start in sorted(set(week_starts)):
        moved.extend(_rebalance_week(week_start, today, actor_id=actor_id, reason=reason))
    return moved


def fill_weekly_filler_gaps(today=None, horizon_weeks=52):
    """Tops up every day from today through the horizon with extra Filler
    posts until it has POSTS_PER_DAY_TARGET posts (Nov 2026: every day
    Monday-Saturday, Sunday always skipped — see _daily_gap_slots). Safe to
    call repeatedly — a day that already has enough posts is left alone.

    horizon_weeks defaults to a full year (Sept, per Jodie: the posting
    rhythm itself should keep auto-scheduling indefinitely, not stop after
    a short lookout window — only the task lists get a short 3-month
    declutter, see pipeline.DECLUTTER_MONTHS_AHEAD). Combined with
    scheduling.ensure_horizon_rolled_forward() re-running this on its own
    every HORIZON_REFRESH_HOURS, the visible year-ahead window keeps
    rolling forward day by day rather than ever going stale again."""
    today = today or date.today()
    week_start = today - timedelta(days=today.weekday())
    horizon_end = today + timedelta(days=7 * horizon_weeks)
    created = []
    while week_start <= horizon_end:
        week_end = week_start + timedelta(days=6)
        created.extend(_fill_gap_days_for_week(week_start, week_end, today))
        week_start += timedelta(days=7)
    return created


def _spawn_paired_and_followup_content(campaign_id, ct, publish_date_iso, actor_id=None):
    """The auto-pairing/follow-up rules that apply regardless of whether the
    campaign came from a recurring rule or a manual quick-create — kept in
    one place so both create_campaign_from_rule() and create_campaign() stay
    in sync (Part 7/9/11)."""
    # Targeted Video: Short auto-spawns its YouTube companion as a second
    # output on the SAME campaign (Part 7), then two highlight/snippet
    # follow-ups and the portrait "full episode" repost as dependent
    # campaigns the following week (Part 7's 5th targeted type).
    if ct["key"] == "targeted_short":
        long_ct = get_content_type_by_key("targeted_long")
        if long_ct and not db.query_one(
            "SELECT id FROM content_outputs WHERE campaign_id = ? AND content_type_id = ?",
            (campaign_id, long_ct["id"]),
        ):
            add_output(campaign_id, long_ct["id"], publish_date_iso)
            task_engine.generate_tasks_for_campaign(campaign_id, only_new_output_type=long_ct["id"])
        _spawn_targeted_followups(campaign_id, publish_date_iso, actor_id)

    # Blog Post pairs with Blog Post Video the same day — same pattern as
    # Targeted Short+YouTube, but with no highlight-snippet follow-ups (Part 9).
    if ct["key"] == "blog":
        video_ct = get_content_type_by_key("blog_video")
        if video_ct and not db.query_one(
            "SELECT id FROM content_outputs WHERE campaign_id = ? AND content_type_id = ?",
            (campaign_id, video_ct["id"]),
        ):
            add_output(campaign_id, video_ct["id"], publish_date_iso)
            task_engine.generate_tasks_for_campaign(campaign_id, only_new_output_type=video_ct["id"])

    # Podcast Episode (Nov 2026, now monthly — per Jodie) gets at least
    # PODCAST_HIGHLIGHT_MONTHLY_COUNT Highlight/Question snippets scattered
    # across random days in the same month that still have room.
    if ct["key"] == "podcast_episode":
        _spawn_podcast_highlight_followups(campaign_id, publish_date_iso, actor_id)


def _spawn_targeted_followups(parent_campaign_id, parent_publish_iso, actor_id=None):
    parent_date = date.fromisoformat(parent_publish_iso)
    parent_title = db.query_one("SELECT title FROM campaigns WHERE id = ?", (parent_campaign_id,))["title"]
    # Highlight/Snippet 1 & 2 land on the Monday and Friday of the following
    # week (offsets +5 and +9 days from a Wednesday anchor). Nov 2026, per
    # Jodie: the portrait "full episode" repost (posted to Instagram/TikTok,
    # so it counts toward the daily target unlike the YouTube original) now
    # lands in BETWEEN those two, on the Wednesday of that same following
    # week (offset +7) — was +12 (the Monday of the week after that, i.e.
    # right before the next targeted campaign), moved per her explicit
    # "2 snippets... the following week and the full youtube video... in
    # between those the following week."
    followups = (
        (5, "highlight_1", "Highlight/Snippet 1"),
        (7, "targeted_full_repost", "Full YouTube — Portrait Repost"),
        (9, "highlight_2", "Highlight/Snippet 2"),
    )
    for offset, type_key, label in followups:
        ct = get_content_type_by_key(type_key)
        if not ct:
            continue
        follow_date = (parent_date + timedelta(days=offset)).isoformat()
        dep_id = db.execute(
            """INSERT INTO campaigns
               (title, publish_date, status, primary_content_type_id,
                schedule_origin, depends_on_campaign_id, dependency_offset_days,
                created_at, updated_at)
               VALUES (?, ?, 'planned', ?, 'dependent', ?, ?, datetime('now'), datetime('now'))""",
            (f"{parent_title} — {label}", follow_date, ct["id"], parent_campaign_id, offset),
        )
        add_output(dep_id, ct["id"], follow_date)
        task_engine.generate_tasks_for_campaign(dep_id)
        db.execute(
            "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, ?, ?)",
            (dep_id, actor_id, f"Auto-created as a follow-up to '{parent_title}'."),
        )


def _spawn_podcast_highlight_followups(parent_campaign_id, parent_publish_iso, actor_id=None):
    """Nov 2026, per Jodie: Podcast Episode releases monthly now (was every
    3rd month) and, instead of 3 fixed follow-ups spread across 3 months,
    PODCAST_HIGHLIGHT_MONTHLY_COUNT snippets get carved out of the SAME
    month — scattered onto random posting days that still have room (fewer
    than POSTS_PER_DAY_TARGET counted outputs already), so each one lands as
    one of that day's real posts rather than overloading an already-full
    day. These count toward the daily target even though the episode itself
    doesn't (it's YouTube/Spotify-only)."""
    hl_ct = get_content_type_by_key("podcast_highlight")
    if not hl_ct:
        return
    parent_date = date.fromisoformat(parent_publish_iso)
    parent_title = db.query_one("SELECT title FROM campaigns WHERE id = ?", (parent_campaign_id,))["title"]

    month_start = parent_date.replace(day=1)
    next_month_y, next_month_m = scheduling.add_months_ym(month_start.year, month_start.month, 1)
    month_end = date(next_month_y, next_month_m, 1) - timedelta(days=1)

    counts = _output_counts_by_day(month_start, month_end)
    candidates = []
    d = month_start
    while d <= month_end:
        if _is_posting_weekday(d) and counts.get(d.isoformat(), 0) < POSTS_PER_DAY_TARGET:
            candidates.append(d)
        d += timedelta(days=1)

    random.shuffle(candidates)
    chosen = sorted(candidates[:PODCAST_HIGHLIGHT_MONTHLY_COUNT])

    for idx, occ_date in enumerate(chosen, start=1):
        follow_date = occ_date.isoformat()
        dep_id = db.execute(
            """INSERT INTO campaigns
               (title, publish_date, status, primary_content_type_id,
                schedule_origin, depends_on_campaign_id, dependency_offset_days,
                created_at, updated_at)
               VALUES (?, ?, 'planned', ?, 'dependent', ?, ?, datetime('now'), datetime('now'))""",
            (f"{parent_title} — Highlight/Question {idx}", follow_date, hl_ct["id"], parent_campaign_id,
             (occ_date - parent_date).days),
        )
        add_output(dep_id, hl_ct["id"], follow_date)
        task_engine.generate_tasks_for_campaign(dep_id)
        db.execute(
            "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, ?, ?)",
            (dep_id, actor_id,
             f"Auto-created — one of {len(chosen)} highlight/question posts scattered across this podcast's month."),
        )


def add_output(campaign_id, content_type_id, publish_date_iso, title=None, platform_ids=None,
                assigned_user_id=None, end_date_iso=None):
    ct = get_content_type(content_type_id)
    if platform_ids is None:
        platform_ids = db.from_json(ct["default_platform_ids"], [])
    output_id = db.execute(
        """INSERT INTO content_outputs (campaign_id, content_type_id, title, publish_date, end_date, status, assigned_user_id)
           VALUES (?, ?, ?, ?, ?, 'idea', ?)""",
        (campaign_id, content_type_id, title, publish_date_iso, end_date_iso, assigned_user_id),
    )
    for pid in platform_ids:
        db.execute(
            "INSERT OR IGNORE INTO output_platforms (output_id, platform_id) VALUES (?, ?)",
            (output_id, pid),
        )
    return output_id


def create_campaign(*, title, publish_date_iso, content_type_id, platform_ids=None, owner_id=None,
                     assigned_user_id=None, concept="", notes="", created_by=None, source_idea_id=None,
                     extra_output_type_ids=None, end_date_iso=None):
    """Used by the quick "+ Create Content" flow and the Ideas -> Schedule flow.

    end_date_iso (Nov 2026, Custom Events redesign): only meaningful for a
    'custom' type output — a multi-day team off-time/unavailable block —
    and left None for everything else, which keeps behaving as a single
    publish_date the same as before."""
    ct = get_content_type(content_type_id)
    campaign_id = db.execute(
        """INSERT INTO campaigns
           (title, concept, notes, publish_date, status, owner_id, primary_content_type_id,
            schedule_origin, source_idea_id, created_by, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'planned', ?, ?, 'manual', ?, ?, datetime('now'), datetime('now'))""",
        (title, concept, notes, publish_date_iso, owner_id, ct["id"], source_idea_id, created_by),
    )
    add_output(campaign_id, ct["id"], publish_date_iso, platform_ids=platform_ids,
               assigned_user_id=assigned_user_id, end_date_iso=end_date_iso)
    for extra_id in (extra_output_type_ids or []):
        add_output(campaign_id, extra_id, publish_date_iso, assigned_user_id=assigned_user_id)
    task_engine.generate_tasks_for_campaign(campaign_id)

    # Same auto-pairing/follow-up behaviour as rule-generated campaigns (Part
    # 7/9/11), so a manually-created Targeted Video, Blog Post or Podcast
    # Episode gets its companion output(s) too, not just the recurring ones.
    _spawn_paired_and_followup_content(campaign_id, ct, publish_date_iso, actor_id=created_by)

    return campaign_id


def get_campaign_detail(campaign_id):
    campaign = db.row_to_dict(
        db.query_one(
            """SELECT c.*, ct.label AS primary_type_label, ct.color AS primary_type_color,
                      ct.key AS primary_type_key, u.name AS owner_name
               FROM campaigns c
               LEFT JOIN content_types ct ON ct.id = c.primary_content_type_id
               LEFT JOIN users u ON u.id = c.owner_id
               WHERE c.id = ?""",
            (campaign_id,),
        )
    )
    if not campaign:
        return None

    outputs = db.rows_to_list(
        db.query(
            """SELECT o.*, ct.label AS type_label, ct.color AS type_color, ct.key AS type_key,
                      u.name AS assigned_name
               FROM content_outputs o
               JOIN content_types ct ON ct.id = o.content_type_id
               LEFT JOIN users u ON u.id = o.assigned_user_id
               WHERE o.campaign_id = ? ORDER BY o.publish_date, o.id""",
            (campaign_id,),
        )
    )
    for o in outputs:
        plats = db.rows_to_list(
            db.query(
                """SELECT p.key, p.label FROM output_platforms op
                   JOIN platforms p ON p.id = op.platform_id WHERE op.output_id = ?""",
                (o["id"],),
            )
        )
        o["platforms"] = plats
        # Targeted Video — Short/YouTube: the 7-stage production pipeline,
        # each stage with its own tasks (rendered separately from the
        # campaign's plain task list below). [] for every other type, unless
        # an opt-in type (Monthly/Filler) has started its own staged
        # pipeline — see is_opt_in_eligible, used by the panel to hint that
        # reassigning the flat "Create X" task is what starts it.
        o["pipeline_stages"] = pipeline.get_stages_with_status(o["id"])
        o["is_opt_in_eligible"] = pipeline.is_opt_in_pipeline_eligible(o["content_type_id"])

    tasks = db.rows_to_list(
        db.query(
            """SELECT t.*, u.name AS assigned_name FROM tasks t
               LEFT JOIN users u ON u.id = t.assigned_user_id
               WHERE t.campaign_id = ? ORDER BY t.due_date IS NULL, t.due_date, t.id""",
            (campaign_id,),
        )
    )
    inspiration = db.rows_to_list(
        db.query("SELECT * FROM inspiration_links WHERE campaign_id = ? ORDER BY id", (campaign_id,))
    )
    assets = db.rows_to_list(
        db.query("SELECT a.*, u.name AS uploaded_by_name FROM assets a LEFT JOIN users u ON u.id = a.uploaded_by WHERE a.campaign_id = ? ORDER BY a.id", (campaign_id,))
    )
    comments = db.rows_to_list(
        db.query(
            """SELECT c.*, u.name AS author_name FROM comments c
               LEFT JOIN users u ON u.id = c.author_id WHERE c.campaign_id = ? ORDER BY c.created_at""",
            (campaign_id,),
        )
    )
    activity = db.rows_to_list(
        db.query(
            """SELECT a.*, u.name AS actor_name FROM activity_log a
               LEFT JOIN users u ON u.id = a.actor_id WHERE a.campaign_id = ? ORDER BY a.created_at DESC LIMIT 20""",
            (campaign_id,),
        )
    )
    # Shared shoot-level tracker (Script/Concept/Film) — one per campaign,
    # rendered once above the per-output pipeline trackers. [] for a
    # campaign with no Targeted Video outputs.
    campaign["shoot_stages"] = pipeline.get_shoot_stages_with_status(campaign_id)

    dependents = db.rows_to_list(
        db.query(
            "SELECT id, title, publish_date, status FROM campaigns WHERE depends_on_campaign_id = ? ORDER BY publish_date",
            (campaign_id,),
        )
    )
    parent = None
    if campaign.get("depends_on_campaign_id"):
        parent = db.row_to_dict(
            db.query_one("SELECT id, title, publish_date FROM campaigns WHERE id = ?", (campaign["depends_on_campaign_id"],))
        )

    campaign["outputs"] = outputs
    # Pipeline-stage tasks are rendered under their own output's stage
    # tracker instead (see o["pipeline_stages"] above) — keep this flat
    # list to the tasks that aren't part of a pipeline.
    campaign["tasks"] = [t for t in tasks if not t.get("stage_key")]
    campaign["inspiration"] = inspiration
    campaign["assets"] = assets
    campaign["comments"] = comments
    campaign["activity"] = activity
    campaign["dependents"] = dependents
    campaign["parent_campaign"] = parent
    return campaign


CAMPAIGN_TEXT_FIELDS = {
    "title", "concept", "script", "script_youtube", "bible_references", "caption", "notes",
    "notes_to_videographer", "notes_to_musician", "owner_id",
}


def update_campaign_fields(campaign_id, fields):
    allowed = {k: v for k, v in fields.items() if k in CAMPAIGN_TEXT_FIELDS}
    if not allowed:
        return
    campaign = db.row_to_dict(db.query_one("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)))
    set_clause = ", ".join(f"{k} = ?" for k in allowed)
    params = list(allowed.values()) + [campaign_id]
    db.execute(f"UPDATE campaigns SET {set_clause}, updated_at = datetime('now') WHERE id = ?", params)
    if "title" in allowed and campaign and campaign.get("source_idea_id"):
        _maybe_release_idea_back_to_pool(campaign["source_idea_id"], campaign_id, allowed["title"])
    if "title" in allowed and campaign:
        _maybe_rename_dependents(campaign_id, campaign["title"], allowed["title"])
    for field_name, task_name in SCRIPT_FIELD_AUTO_COMPLETE_TASKS.items():
        if field_name in allowed and (allowed[field_name] or "").strip():
            _auto_complete_shoot_task(campaign_id, "script", task_name)


# Sept redesign ("uploads auto-advance the task, no manual status click"):
# filling in a script field is itself the deliverable for that task — Jodie
# shouldn't also have to separately check it off. The checkbox stays too,
# as a manual fallback (e.g. the outline lives somewhere else entirely).
SCRIPT_FIELD_AUTO_COMPLETE_TASKS = {
    "script": "Write Instagram Script",
    "script_youtube": "Write YouTube script",
}


def _auto_complete_shoot_task(campaign_id, stage_key, task_name):
    task = db.row_to_dict(db.query_one(
        "SELECT * FROM tasks WHERE campaign_id = ? AND output_id IS NULL AND stage_key = ? AND task_name = ?",
        (campaign_id, stage_key, task_name),
    ))
    if not task or task["status"] == "complete":
        return
    db.execute("UPDATE tasks SET status = 'complete', updated_at = datetime('now') WHERE id = ?", (task["id"],))
    pipeline.after_task_status_change(task["id"])


def _maybe_rename_dependents(parent_campaign_id, old_title, new_title):
    """Highlight/Snippet 1 & 2, the Full YouTube Portrait Repost, and Podcast
    Highlight/Question follow-ups (see _spawn_targeted_followups /
    _spawn_podcast_highlight_followups) get their titles baked in as
    "{parent title} — {label}" at the moment they're created — plain text,
    not a live reference. Retitling the parent later left them stale, which
    is exactly what Jodie ran into. Fix: whenever the parent's title
    changes, walk its dependents and re-prefix any whose title still
    literally starts with the OLD "{old_title} — " pattern, swapping in the
    new title but keeping whatever label/suffix follows it. A dependent
    Jodie has since retitled herself no longer matches that prefix, so it's
    deliberately left alone rather than clobbered."""
    if not old_title or old_title == new_title:
        return
    prefix = f"{old_title} — "
    dependents = db.rows_to_list(db.query(
        "SELECT id, title FROM campaigns WHERE depends_on_campaign_id = ?", (parent_campaign_id,)
    ))
    for dep in dependents:
        if not (dep["title"] or "").startswith(prefix):
            continue
        suffix = dep["title"][len(prefix):]
        new_dep_title = f"{new_title} — {suffix}"
        db.execute(
            "UPDATE campaigns SET title = ?, updated_at = datetime('now') WHERE id = ?",
            (new_dep_title, dep["id"]),
        )
        db.execute(
            "INSERT INTO activity_log (campaign_id, actor_id, message) VALUES (?, NULL, ?)",
            (dep["id"], f"Renamed to follow its parent campaign's new title ('{old_title}' → '{new_title}')."),
        )


def _maybe_release_idea_back_to_pool(idea_id, campaign_id, new_title):
    """Ideas overhaul (Sept): a campaign that was auto-filled from a
    matching idea (see _oldest_matching_idea) keeps its source_idea_id as
    long as Jodie leaves that title alone. The moment she retitles it
    herself — swapping in different content for the slot — the idea is no
    longer "used" here: unlink it from this campaign and drop it back into
    the unscheduled pool so a later slot can pick it up automatically
    instead of it being silently lost."""
    idea = db.row_to_dict(db.query_one("SELECT * FROM content_ideas WHERE id = ?", (idea_id,)))
    if not idea or idea["title"] == new_title:
        return
    db.execute("UPDATE campaigns SET source_idea_id = NULL WHERE id = ?", (campaign_id,))
    db.execute("UPDATE content_ideas SET scheduled_campaign_id = NULL WHERE id = ?", (idea_id,))


def delete_campaign(campaign_id):
    db.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))


# Admin "Reset test data" action (Sept, per Jodie): she wanted a genuinely
# blank calendar to test against with her own content instead of the demo
# ideas/campaigns this app ships with. Wipes every campaign (and everything
# that hangs off one — outputs, tasks, pipeline stages, activity log,
# comments, assets, inspiration links, all via the ON DELETE CASCADE chain
# on campaigns.id, the same mechanism delete_campaign above relies on) and
# every idea in the bank, while leaving the underlying structure (content
# types, task templates, scheduling rules, creation options, users, roles)
# exactly as configured. She chose to leave scheduling rules active rather
# than pause them, so this also forces an immediate re-materialization —
# clearing app_state's horizon_synced_at and calling
# scheduling.ensure_horizon_rolled_forward() — instead of leaving the
# calendar sitting empty until the next automatic horizon check.
def reset_all_scheduled_content():
    db.execute("DELETE FROM campaigns")
    db.execute("DELETE FROM content_ideas")
    db.execute("DELETE FROM app_state WHERE key = 'horizon_synced_at'")
    scheduling.ensure_horizon_rolled_forward()


def add_inspiration_link(campaign_id, url, label=""):
    return db.execute(
        "INSERT INTO inspiration_links (campaign_id, url, label) VALUES (?, ?, ?)",
        (campaign_id, url, label),
    )


def user_can_edit_campaign(user, campaign_id):
    if user is None:
        return False
    if user["role_is_admin"] or user["role_can_manage_all_content"]:
        return True
    assigned = db.query_one(
        """SELECT 1 FROM content_outputs WHERE campaign_id = ? AND assigned_user_id = ?
           UNION SELECT 1 FROM tasks WHERE campaign_id = ? AND assigned_user_id = ? LIMIT 1""",
        (campaign_id, user["id"], campaign_id, user["id"]),
    )
    return assigned is not None


def add_comment(campaign_id, author_id, body):
    return db.execute(
        "INSERT INTO comments (campaign_id, author_id, body) VALUES (?, ?, ?)",
        (campaign_id, author_id, body),
    )


# Nov 2026, per Jodie: when a missed campaign pair moves a week, the whole
# calendar has to re-flow to keep two counted posts on EVERY posting day
# (Mon-Sat), not just enough posting days per week — the week-level
# rebalancer above leaves one day at 3 and its neighbour at 1. This is the
# day-level pass: surplus Filler posts (blank placeholders first, then
# idea-carrying ones that have no final video yet) slide to the nearest day
# still short, then anything still short is topped up with new filler.
def even_out_daily_counts(today=None, horizon_days=371):
    today = today or date.today()
    end = today + timedelta(days=horizon_days)
    counts = _output_counts_by_day(today, end)
    posting_days = [
        today + timedelta(days=i) for i in range(horizon_days + 1)
        if _is_posting_weekday(today + timedelta(days=i))
    ]
    deficit_days = []
    for d in posting_days:
        for _ in range(max(0, POSTS_PER_DAY_TARGET - counts.get(d.isoformat(), 0))):
            deficit_days.append(d)

    blank_titles = {r["label"] for r in db.query("SELECT label FROM content_types")}
    moved = 0
    for d in posting_days:
        iso = d.isoformat()
        surplus = counts.get(iso, 0) - POSTS_PER_DAY_TARGET
        if surplus <= 0:
            continue
        movable = db.rows_to_list(db.query(
            f"""SELECT c.id, c.title,
                       (SELECT COUNT(DISTINCT o.id) FROM content_outputs o
                         JOIN output_platforms op ON op.output_id = o.id
                         JOIN platforms p ON p.id = op.platform_id
                        WHERE o.campaign_id = c.id AND p.key IN ({_COUNTED_PLATFORM_PLACEHOLDERS})) AS n_counted
                FROM campaigns c
                JOIN content_types ct ON ct.id = c.primary_content_type_id
                WHERE ct.category_key = 'filler' AND c.publish_date = ? AND c.depends_on_campaign_id IS NULL
                  AND NOT EXISTS (SELECT 1 FROM content_outputs o2 WHERE o2.campaign_id = c.id
                                  AND (o2.final_media_drive_id IS NOT NULL OR o2.posted_at IS NOT NULL))
                ORDER BY (c.title IN ({','.join('?' * len(blank_titles))})) DESC, c.id DESC""",
            (*COUNTED_PLATFORM_KEYS, iso, *blank_titles),
        ))
        for camp in movable:
            if surplus <= 0 or not deficit_days:
                break
            if not camp["n_counted"] or camp["n_counted"] > surplus:
                continue
            target = min(deficit_days, key=lambda x: (abs((x - d).days), x))
            if target == d:
                continue
            scheduling.move_campaign_to_date(camp["id"], target.isoformat())
            for _ in range(camp["n_counted"]):
                if target in deficit_days:
                    deficit_days.remove(target)
            counts[iso] = counts.get(iso, 0) - camp["n_counted"]
            counts[target.isoformat()] = counts.get(target.isoformat(), 0) + camp["n_counted"]
            surplus -= camp["n_counted"]
            moved += 1
    settled = settle_non_filler_collisions(today, horizon_days)
    created = fill_weekly_filler_gaps(today)
    return {"moved": moved, "settled": settled, "created": len(created)}


# Nov 2026, per Jodie: only Instagram/TikTok posts count towards the two a
# day (blogs and YouTube-only content sit outside it), and ANY of those posts
# can be moved to keep it at two — not just filler. Days that are still over
# once the filler has slid away are collisions between campaign content
# (a highlight / repost landing on a monthly item, say). The movable piece is
# pushed LATER to the nearest day that is short, or into the nearest blank
# filler slot (that empty placeholder is removed — the moved post now holds
# the slot). Highlights/reposts are moved before anything else, always stay
# after their parent and never jump past a sibling that should follow them.
SETTLE_WINDOW_DAYS = 28


def _blank_filler_on(iso, blank_titles):
    row = db.query_one(
        f"""SELECT c.id FROM campaigns c
            JOIN content_types ct ON ct.id = c.primary_content_type_id
           WHERE ct.category_key = 'filler' AND c.publish_date = ? AND c.depends_on_campaign_id IS NULL
             AND c.source_idea_id IS NULL
             AND c.title IN ({','.join('?' * len(blank_titles))})
             AND NOT EXISTS (SELECT 1 FROM content_outputs o WHERE o.campaign_id = c.id
                             AND (o.final_media_drive_id IS NOT NULL OR o.posted_at IS NOT NULL))
           ORDER BY c.id DESC LIMIT 1""",
        (iso, *blank_titles),
    )
    return row["id"] if row else None


def settle_non_filler_collisions(today=None, horizon_days=371):
    today = today or date.today()
    end = today + timedelta(days=horizon_days)
    counts = _output_counts_by_day(today, end + timedelta(days=SETTLE_WINDOW_DAYS))
    blank_titles = sorted({r["label"] for r in db.query("SELECT label FROM content_types")})
    moved = 0
    day = today
    while day <= end:
        iso = day.isoformat()
        guard = 0
        while counts.get(iso, 0) > POSTS_PER_DAY_TARGET and guard < 6:
            guard += 1
            cands = db.rows_to_list(db.query(
                f"""SELECT c.id, c.depends_on_campaign_id AS parent_id, ct.category_key,
                           (SELECT COUNT(DISTINCT o.id) FROM content_outputs o
                              JOIN output_platforms op ON op.output_id = o.id
                              JOIN platforms p ON p.id = op.platform_id
                             WHERE o.campaign_id = c.id AND p.key IN ({_COUNTED_PLATFORM_PLACEHOLDERS})) AS n_counted
                    FROM campaigns c JOIN content_types ct ON ct.id = c.primary_content_type_id
                   WHERE c.publish_date = ? AND ct.category_key != 'filler'
                     AND NOT EXISTS (SELECT 1 FROM content_outputs o2 WHERE o2.campaign_id = c.id AND o2.posted_at IS NOT NULL)""",
                (*COUNTED_PLATFORM_KEYS, iso),
            ))
            # Follow-ups first (they ride on a parent), then standalone monthly
            # items; a campaign root that others follow is left where it is.
            cands = [c for c in cands if c["n_counted"] and (
                c["parent_id"] or not db.query_one(
                    "SELECT 1 FROM campaigns WHERE depends_on_campaign_id = ?", (c["id"],)))]
            cands.sort(key=lambda c: (c["parent_id"] is None, -c["id"]))
            placed = False
            for cand in cands:
                limit = day + timedelta(days=SETTLE_WINDOW_DAYS)
                if cand["parent_id"]:
                    nxt = db.query_one(
                        """SELECT MIN(publish_date) AS d FROM campaigns
                           WHERE depends_on_campaign_id = ? AND id != ? AND publish_date >= ?""",
                        (cand["parent_id"], cand["id"], iso),
                    )
                    if nxt and nxt["d"]:
                        # strictly before the next sibling (which comes after this one)
                        limit = min(limit, date.fromisoformat(nxt["d"]) - timedelta(days=1))
                target = None
                probe = day + timedelta(days=1)
                while probe <= limit:
                    if _is_posting_weekday(probe):
                        pi = probe.isoformat()
                        if counts.get(pi, 0) + cand["n_counted"] <= POSTS_PER_DAY_TARGET:
                            target = probe
                            break
                        blank = _blank_filler_on(pi, blank_titles)
                        if blank and counts.get(pi, 0) - 1 + cand["n_counted"] <= POSTS_PER_DAY_TARGET:
                            delete_campaign(blank)
                            counts[pi] = counts.get(pi, 0) - 1
                            target = probe
                            break
                    probe += timedelta(days=1)
                if not target:
                    continue
                scheduling.move_campaign_to_date(cand["id"], target.isoformat())
                counts[iso] = counts.get(iso, 0) - cand["n_counted"]
                counts[target.isoformat()] = counts.get(target.isoformat(), 0) + cand["n_counted"]
                moved += 1
                placed = True
                break
            if not placed:
                break
        day += timedelta(days=1)
    return moved
