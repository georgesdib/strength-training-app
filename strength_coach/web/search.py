"""Deterministic search over the web UI's views, panels, settings and docs.

Domain reason: "where can I see X?" and "where do I change Y?" are navigation questions, not
generation questions. The index is built from the files this server already serves -- the static
page, the settings registry and the public docs -- so a result can never point at a view, panel,
field or anchor that does not exist. Ranking is local and deterministic; no model is involved and
nothing is persisted.

The client never builds targets: it calls GET /api/search and activates whatever comes back.
"""

from __future__ import annotations

import html
import re
import threading
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from strength_coach import settings_registry
from strength_coach.utils import docs_manifest
from strength_coach.web import markdown

MAX_QUERY = 120
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

KIND_ORDER = {"setting": 0, "panel": 1, "view": 2, "doc": 3}

# Generic words that say "show me where", not "which thing". Dropping them keeps
# "where can I see the table of symptoms" focused on "symptoms".
STOPWORDS = frozenset({
    "a", "about", "adjust", "an", "and", "area", "are", "at", "be", "button", "can", "change",
    "config", "configure", "do", "does", "edit", "field", "find", "for", "from", "get", "go", "how",
    "i", "in", "into", "is", "it", "list", "located", "look", "looking", "me", "modify", "my", "need",
    "of", "on", "open", "option", "options", "or", "page", "screen", "section", "see", "set", "show",
    "table", "that", "the", "there", "this", "to", "tweak", "use", "used", "view", "want", "where",
    "which", "with",
})

# Everyday words for a surface, mapped to the vocabulary the UI actually uses. Aliases score
# below a direct hit so "resolver" never matches a "dwell" query more strongly than "dwell".
ALIASES = {
    "symptom": ("soreness", "niggle", "ache", "injury", "pain"),
    "dwell": ("resolver", "rotation", "exposure"),
    "remove": ("withdraw", "delete"),
    "delete": ("remove", "withdraw"),
    "revoke": ("withdraw",),
    "undo": ("withdraw",),
    "deload": ("backoff", "back-off", "reactive"),
}

#: Historical docs stay searchable but must not outrank the live UI.
ARCHIVE_PREFIX = "docs/archive/"

_ROOT = Path(__file__).resolve().parents[2]

_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"[a-z0-9]+")
_NON_ID = re.compile(r"[^A-Za-z0-9_-]")

_NAV = re.compile(r'<nav id="nav"[^>]*>(?P<body>.*?)</nav>', re.S)
_SECTION = re.compile(r'<section id="view-(?P<view>[a-z0-9-]+)"[^>]*>')
_PANEL = re.compile(r'<div class="(?P<classes>panel(?:\s[^"]*)?)"(?P<attrs>[^>]*)>')
_PANEL_ID = re.compile(r'id="(?P<id>[^"]+)"')
_PANEL_HEAD = re.compile(r'<div class="panel-head"[^>]*>(?P<body>.*?)</div>', re.S)
_PANEL_HEADING = re.compile(
    r"<h(?P<level>[23])[^>]*>(?P<title>.*?)</h(?P=level)>", re.S
)
_SECTION_HEADING = re.compile(r"<h3[^>]*>(?P<title>.*?)</h3>", re.S)
_HELP = re.compile(r'\s*<p class="section-help">(?P<body>.*?)</p>', re.S)
_ANY_ID = re.compile(r'id="(?P<id>[^"]+)"')

_HEADING = re.compile(r"^(?P<level>#{2,3})\s+(?P<title>.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(?:\x60{3}|~~~)")


@dataclass(frozen=True)
class Entry:
    """One searchable surface. Targets are DOM ids or doc anchors, never free text."""

    kind: str
    title: str
    subtitle: str = ""
    view: str = ""
    target: str = ""
    doc: str = ""
    anchor: str = ""
    body: str = ""

    def as_result(self, score: float) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "score": score,
            "title": self.title,
            "subtitle": self.subtitle,
            "view": self.view,
            "target": self.target,
            "doc": self.doc,
            "anchor": self.anchor,
        }


@dataclass(frozen=True)
class _Surface:
    """An entry with its fields lowercased once for one build of the index."""

    entry: Entry
    title: str
    subtitle_text: str
    body_text: str


def _clean(fragment: str) -> str:
    return _SPACE.sub(" ", html.unescape(_TAG.sub(" ", fragment))).strip()


class _NavParser(HTMLParser):
    """Collect nav buttons with the label of their nearest enclosing summary.

    Why not a regex: the Administration group nests Athlete and Settings as submenus, and a
    non-greedy `<details>.*?</details>` match stops at the first closing tag, silently losing
    every button after it. This walker keeps a stack, so nesting is just a deeper label.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._details: list[str] = []
        self._summary: list[str] | None = None
        self._button: dict[str, Any] | None = None
        self.entries: dict[str, tuple[str, str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "details":
            self._details.append("")
        elif tag == "summary":
            self._summary = []
        elif tag == "button" and attributes.get("data-view"):
            self._button = {"view": str(attributes["data-view"]), "text": []}

    def handle_endtag(self, tag: str) -> None:
        if tag == "details":
            if self._details:
                self._details.pop()
        elif tag == "summary":
            if self._summary is not None and self._details:
                self._details[-1] = " ".join("".join(self._summary).split())
            self._summary = None
        elif tag == "button" and self._button is not None:
            label = " ".join("".join(self._button["text"]).split())
            group = next((item for item in reversed(self._details) if item), "Home")
            self.entries[str(self._button["view"])] = (label, group)
            self._button = None

    def handle_data(self, data: str) -> None:
        if self._summary is not None:
            self._summary.append(data)
        if self._button is not None:
            self._button["text"].append(data)


def _nav_entries(text: str) -> dict[str, tuple[str, str]]:
    """Map a view id to its nav label and nearest enclosing group."""
    block = _NAV.search(text)
    if block is None:
        return {}
    parser = _NavParser()
    parser.feed(block.group("body"))
    parser.close()
    return {
        view: (_clean(label), _clean(group))
        for view, (label, group) in parser.entries.items()
    }


def _view_entries(text: str) -> list[Entry]:
    nav = _nav_entries(text)
    entries = []
    for match in _SECTION.finditer(text):
        view = match.group("view")
        label, group = nav.get(view, (view.replace("-", " ").title(), ""))
        entries.append(
            Entry(kind="view", title=label, subtitle=group, view=view, target="view-" + view)
        )
    return entries


def _panel_entries(text: str) -> list[Entry]:
    sections = [(match.start(), match.group("view")) for match in _SECTION.finditer(text)]
    starts = [match.start() for match in _PANEL.finditer(text)]
    nav = _nav_entries(text)
    entries = []
    for position, match in enumerate(_PANEL.finditer(text)):
        end = starts[position + 1] if position + 1 < len(starts) else len(text)
        slice_ = text[match.end():end]
        view = ""
        for start, name in sections:
            if start <= match.start():
                view = name
        if not view:
            continue
        head = _PANEL_HEAD.search(slice_)
        if head is None:
            continue
        heading = _PANEL_HEADING.search(head.group("body"))
        if heading is None:
            continue
        title = _clean(heading.group("title"))
        if not title:
            continue
        help_match = _HELP.match(slice_[head.end():])
        body = _clean(help_match.group("body")) if help_match else ""
        own_id = _PANEL_ID.search(match.group("attrs"))
        target = own_id.group("id") if own_id else ""
        if not target:
            inner = _ANY_ID.search(slice_)
            target = inner.group("id") if inner else ""
        label = nav.get(view, (view.replace("-", " ").title(), ""))[0]
        entries.append(
            Entry(
                kind="panel",
                title=title,
                subtitle=label,
                view=view,
                target=target,
                body=body,
            )
        )
        entries.extend(_section_entries(slice_, head, view, label, title, target))
    return entries


def _section_entries(
    slice_: str,
    panel_head: re.Match[str],
    view: str,
    label: str,
    panel_title: str,
    fallback: str,
) -> list[Entry]:
    """Index an h3 sub-section of a panel, with its own help text and anchor."""
    entries: list[Entry] = []
    for head in _PANEL_HEAD.finditer(slice_):
        if head.start() <= panel_head.start():
            continue
        heading = _SECTION_HEADING.search(head.group("body"))
        if heading is None:
            continue
        title = _clean(heading.group("title"))
        if not title or title.casefold() == panel_title.casefold():
            continue
        help_match = _HELP.match(slice_[head.end():])
        body = _clean(help_match.group("body")) if help_match else ""
        own_id = _ANY_ID.search(head.group("body"))
        target = own_id.group("id") if own_id else ""
        if not target:
            following = _ANY_ID.search(slice_[head.end():])
            target = following.group("id") if following else fallback
        # Do not repeat a page name that is also the panel's own heading (Settings → Resolver
        # holds a panel also called Resolver).
        subtitle = label if label == panel_title else label + " · " + panel_title
        entries.append(
            Entry(
                kind="panel",
                title=title,
                subtitle=subtitle,
                view=view,
                target=target,
                body=body,
            )
        )
    return entries


def _doc_entries(root: Path) -> list[Entry]:
    entries: list[Entry] = []
    for doc in docs_manifest.public_docs():
        try:
            text = (root / doc.path).read_text(encoding="utf-8")
        except OSError:
            continue
        entries.append(Entry(kind="doc", title=doc.title, subtitle=doc.path, doc=doc.path))
        used: dict[str, int] = {}
        fenced = False
        for line in text.splitlines():
            if _FENCE.match(line):
                fenced = not fenced
                continue
            if fenced:
                continue
            match = _HEADING.match(line)
            if match is None:
                continue
            title = match.group("title").strip()
            if not title:
                continue
            base = markdown.slug(title)
            used[base] = used.get(base, 0) + 1
            anchor = base if used[base] == 1 else f"{base}-{used[base]}"
            entries.append(
                Entry(
                    kind="doc",
                    title=title,
                    subtitle=doc.title,
                    doc=doc.path,
                    anchor=anchor,
                )
            )
    return entries


#: Actions that only exist in generated markup: the static page has no heading for them, so the
#: index would never see the words a person uses. Each entry keeps its real container id, and
#: tests/test_ui_search.py checks that the id and view exist, so a curated entry cannot dangle.
ACTION_TARGETS = (
    {
        "title": "Withdraw or remove an e1RM override",
        "subtitle": "Athlete · e1RM overrides",
        "view": "state-metrics",
        "target": "state-forms-metrics",
        "body": (
            "remove, delete, revoke, cancel or undo an e1RM override; the ledger is append-only, "
            "so withdrawing records a dated tombstone and keeps the row"
        ),
    },
    {
        "title": "Add or edit a constraint",
        "subtitle": "Athlete · Constraints",
        "view": "state-limits",
        "target": "state-forms-limits",
        "body": "constraints, goals and injuries kept as athlete state rather than prompt text",
    },
    {
        "title": "Rate an exercise's suitability",
        "subtitle": "Athlete · Constraints",
        "view": "state-limits",
        "target": "state-forms-limits",
        "body": "suitability ratings the resolver uses to prefer or avoid an exercise",
    },
    {
        "title": "Declare a break",
        "subtitle": "Athlete · Events",
        "view": "state-events",
        "target": "state-forms-events",
        "body": "declare a holiday, deload or test-week break as an append-only date range",
    },
    {
        "title": "Edit the athlete profile",
        "subtitle": "Athlete · Profile",
        "view": "state-profile",
        "target": "state-forms-profile",
        "body": (
            "change competition date, sessions per week, session minutes, block start, "
            "volume budget, main-lift policy or exposure trim; appends a new profile version"
        ),
    },
    {
        "title": "Set the block start date",
        "subtitle": "Athlete · Events",
        "view": "state-events",
        "target": "state-forms-events",
        "body": (
            "declare the block anchor that resets the erector ramp and the DUP week count; "
            "record a break here too"
        ),
    },
    {
        "title": "Log a symptom or pain reading",
        "subtitle": "Athlete · Symptoms",
        "view": "state-symptoms",
        "target": "state-forms-symptoms",
        "body": (
            "pre-session symptom reading per region, with optional character, side and "
            "session attribution"
        ),
    },
    {
        "title": "Edit a past session or its sets",
        "subtitle": "History",
        "view": "history",
        "target": "history-edit-panel",
        "body": "edit or correct a recorded session: sets, reps, load, RIR, velocity and notes",
    },
    {
        "title": "Import training CSV",
        "subtitle": "Import",
        "view": "import",
        "target": "import-form",
        "body": "upload a training CSV and review the import summary",
    },
    {
        "title": "Configure relative strength ratios",
        "subtitle": "Performance",
        "view": "performance",
        "target": "performance-ratios",
        "body": "add or manage configured relative-strength pairs and their local overrides",
    },
    {
        "title": "Rate resolver generation suggestions",
        "subtitle": "Settings · Resolver",
        "view": "settings-resolver",
        "target": "settings-resolver-preview",
        "body": "rate suggestions can-do, will-not-do or feels-bad before starting a workout",
    },
    {
        "title": "Volume headroom",
        "subtitle": "Longevity",
        "view": "longevity",
        "target": "longevity-details",
        "body": (
            "optional per-pattern training-volume headroom from the configured budget; "
            "context only, not a strength-preservation claim"
        ),
    },
    {
        "title": "Add constraint",
        "subtitle": "Athlete · Constraints & suitability",
        "view": "state-limits",
        "target": "state-forms-limits",
        "body": (
            "record a constraint; a replacement or retirement appends a new row and never edits "
            "the old one"
        ),
    },
    {
        "title": "Rate suitability",
        "subtitle": "Athlete · Constraints & suitability",
        "view": "state-limits",
        "target": "state-forms-limits",
        "body": (
            "record can-do, will-do and feels-bad so the resolver can prefer or avoid an exercise"
        ),
    },
    {
        "title": "All e1RM overrides",
        "subtitle": "Athlete · e1RM & tests",
        "view": "state-metrics",
        "target": "state-forms-metrics",
        "body": "append-only override ledger with status, effective dates and dated withdrawals",
    },
    {
        "title": "Strength test",
        "subtitle": "Athlete · e1RM & tests",
        "view": "state-metrics",
        "target": "state-forms-metrics",
        "body": "record a measured e1RM; exposure is automatic and it is not volume",
    },
    {
        "title": "Configured relative strength",
        "subtitle": "Performance",
        "view": "performance",
        "target": "performance-ratios",
        "body": "current ratio for each configured pair with its dates and observation count",
    },
    {
        "title": "Manage configured pairs",
        "subtitle": "Performance",
        "view": "performance",
        "target": "performance-ratios",
        "body": (
            "edit or hide configured relative-strength pairs as local overrides; the canonical "
            "YAML is never edited"
        ),
    },
    {
        "title": "Dose by session",
        "subtitle": "Performance",
        "view": "performance",
        "target": "performance-dose",
        "body": "working sets, hard sets and tonnage for each session in the selected range",
    },
    {
        "title": "Hard sets vs subsequent e1RM",
        "subtitle": "Performance",
        "view": "performance",
        "target": "monitoring-analysis-result",
        "body": (
            "descriptive lagged association between session dose and the next session best; "
            "not causal"
        ),
    },
    {
        "title": "External dose",
        "subtitle": "Workout",
        "view": "workout",
        "target": "workout-ended-summary",
        "body": "per-exercise sets, reps, tonnage and effort counts from the completed session",
    },
    {
        "title": "Historical comparison",
        "subtitle": "Workout",
        "view": "workout",
        "target": "workout-ended-summary",
        "body": "median of prior comparable sessions for working sets, hard sets and tonnage",
    },
    {
        "title": "Record an e1RM",
        "subtitle": "Workout",
        "view": "workout",
        "target": "workout-ended",
        "body": "optional post-workout strength test; it registers a high-intensity exposure",
    },
    {
        "title": "Form context",
        "subtitle": "Review",
        "view": "review",
        "target": "review-result",
        "body": (
            "this session's form rating beside each lift's prior average and latest rating"
        ),
    },
    {
        "title": "Prior hard sets → next eligible e1RM",
        "subtitle": "Progress",
        "view": "progress",
        "target": "progress-load-association",
        "body": "read-only lagged association for one lift; no model or prediction",
    },
    {
        "title": "Prior session load → next eligible e1RM",
        "subtitle": "Progress",
        "view": "progress",
        "target": "progress-load-association",
        "body": "read-only lagged association for one lift; no model or prediction",
    },
    {
        "title": "Latest",
        "subtitle": "Measures",
        "view": "measures",
        "target": "measure-result",
        "body": "latest value, change and entry count per measurement metric",
    },
    {
        "title": "Recorded trends",
        "subtitle": "Measures",
        "view": "measures",
        "target": "measure-result",
        "body": "one method-separated chart per metric with a selectable window",
    },
    {
        "title": "Recent entries",
        "subtitle": "Measures",
        "view": "measures",
        "target": "measure-result",
        "body": "newest recorded measurement entries, filterable by metric",
    },
    {
        "title": "Time in zone",
        "subtitle": "Longevity",
        "view": "longevity",
        "target": "longevity-summary",
        "body": "optional elapsed time in zone for the selected workouts; training-volume context",
    },
    {
        "title": "What the assessment says",
        "subtitle": "Longevity",
        "view": "longevity",
        "target": "longevity-summary",
        "body": "the deterministic longevity classification and its coverage limits",
    },
)


def _action_entries() -> list[Entry]:
    return [
        Entry(
            kind="panel",
            title=item["title"],
            subtitle=item["subtitle"],
            view=item["view"],
            target=item["target"],
            body=item["body"],
        )
        for item in ACTION_TARGETS
    ]


def _setting_entries() -> list[Entry]:
    entries = []
    for setting in settings_registry.SETTINGS:
        entries.append(
            Entry(
                kind="setting",
                title=setting.label,
                subtitle="Settings · " + setting.group,
                # Every profile field lives in the Settings → Profile & cache sub-page.
                view="settings-profile",
                target="profile-" + _NON_ID.sub("-", setting.key),
                body=setting.description,
            )
        )
    return entries


def build_index(root: Path | None = None) -> tuple[Entry, ...]:
    """Build the index from the working tree (tests and cold starts use this)."""
    base = (root or _ROOT).resolve()
    text = (base / "strength_coach/web/static/index.html").read_text(encoding="utf-8")
    entries: list[Entry] = []
    entries.extend(_action_entries())
    entries.extend(_setting_entries())
    entries.extend(_view_entries(text))
    entries.extend(_panel_entries(text))
    entries.extend(_doc_entries(base))
    return tuple(entries)


def panels_index(root: Path | None = None) -> dict[str, Any]:
    """Every indexed panel, grouped by sidebar area and view, in sidebar order.

    The Panels page and the search palette read one index: a panel added to the page is listed
    here without a second hand-kept directory, and the Panels page itself is not listed.
    """
    base = (root or _ROOT).resolve()
    text = (base / "strength_coach/web/static/index.html").read_text(encoding="utf-8")
    nav = _nav_entries(text)
    by_view: dict[str, list[dict[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for surface in _surfaces(base):
        entry = surface.entry
        if entry.kind != "panel" or not entry.view or not entry.target:
            continue
        if entry.view == "settings-panels":
            continue
        key = (entry.view, entry.target, entry.title)
        if key in seen:
            continue
        seen.add(key)
        by_view.setdefault(entry.view, []).append(
            {"title": entry.title, "target": entry.target, "body": entry.body}
        )

    groups: list[dict[str, Any]] = []
    index_by_group: dict[str, dict[str, Any]] = {}
    for view, (label, group_label) in nav.items():
        panels = by_view.pop(view, [])
        if not panels:
            continue
        group = index_by_group.get(group_label)
        if group is None:
            group = {"label": group_label, "views": []}
            index_by_group[group_label] = group
            groups.append(group)
        group["views"].append({"view": view, "label": label, "panels": panels})
    # A panel whose view has no nav button still appears rather than silently disappearing.
    leftovers = [
        {"view": view, "label": view.replace("-", " ").title(), "panels": panels}
        for view, panels in by_view.items()
    ]
    if leftovers:
        groups.append({"label": "Other", "views": leftovers})
    count = sum(len(view["panels"]) for group in groups for view in group["views"])
    return {"groups": groups, "panel_count": count}


def _prepare(entries: tuple[Entry, ...] | list[Entry]) -> tuple[_Surface, ...]:
    return tuple(
        _Surface(
            entry=entry,
            title=entry.title.lower(),
            subtitle_text=entry.subtitle.lower(),
            body_text=entry.body.lower(),
        )
        for entry in entries
    )


_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"signature": None, "surfaces": ()}


def _signature(root: Path) -> tuple:
    parts: list[Any] = []
    for relative in (
        "strength_coach/web/static/index.html",
        "strength_coach/settings_registry.py",
        "config/settings-registry.v1.yaml",
        "docs/manifest.yaml",
    ):
        path = root / relative
        try:
            stat = path.stat()
            parts.append((relative, stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((relative, 0, 0))
    try:
        docs = tuple(
            sorted((path.name, path.stat().st_mtime_ns) for path in (root / "docs").rglob("*.md"))
        )
    except OSError:
        docs = ()
    parts.append(docs)
    return tuple(parts)


def _surfaces(root: Path | None = None) -> tuple[_Surface, ...]:
    base = (root or _ROOT).resolve()
    signature = _signature(base)
    with _LOCK:
        if _CACHE["signature"] == signature and _CACHE["surfaces"]:
            return _CACHE["surfaces"]
    surfaces = _prepare(build_index(base))
    with _LOCK:
        _CACHE["signature"] = signature
        _CACHE["surfaces"] = surfaces
    return surfaces


def clear_cache() -> None:
    """Drop the cached index (tests and long-lived processes after a deploy)."""
    with _LOCK:
        _CACHE["signature"] = None
        _CACHE["surfaces"] = ()


def _tokens(query: str) -> list[str]:
    return [
        word for word in _WORD.findall(query.lower()) if len(word) >= 2 and word not in STOPWORDS
    ]


def _forms(token: str) -> tuple[str, ...]:
    """Light morphology so 'symptoms' and 'symptom' are the same word."""
    forms = [token]
    if len(token) > 4 and token.endswith("s"):
        forms.append(token[:-1])
    elif len(token) >= 3:
        forms.append(token + "s")
    return tuple(forms)


def _hit(form: str, text: str) -> bool:
    """True when form starts a word in text (so 'rate' does not match 'moderate')."""
    start = text.find(form)
    while start != -1:
        if start == 0 or not text[start - 1].isalnum():
            return True
        start = text.find(form, start + 1)
    return False


def _present(forms: tuple[str, ...], text: str) -> bool:
    return any(_hit(form, text) for form in forms)


def _field_score(forms: tuple[str, ...], aliases: tuple[str, ...], text: str) -> float:
    if _present(forms, text):
        return 1.0
    if aliases and _present(aliases, text):
        return 0.5
    return 0.0


def _score(surface: _Surface, term: tuple[tuple[str, ...], tuple[str, ...]]) -> float:
    forms, aliases = term
    best = 3 * _field_score(forms, aliases, surface.title)
    if best >= 3.0:
        return best
    if surface.subtitle_text:
        best = max(best, 2 * _field_score(forms, aliases, surface.subtitle_text))
        if best >= 2.0:
            return best
    if surface.body_text:
        best = max(best, _field_score(forms, aliases, surface.body_text))
    return best


def _terms(tokens: list[str]) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    terms = []
    for token in tokens:
        forms = tuple(form for form in _forms(token) if len(form) >= 3)
        aliases = tuple(
            form
            for alias in ALIASES.get(token, ())
            for form in _forms(alias)
            if len(form) >= 3
        )
        terms.append((forms, aliases))
    return terms


def _rank(surfaces: tuple[_Surface, ...], query: str) -> list[tuple[Entry, float]]:
    text = query.strip()
    tokens = _tokens(text)
    if not tokens:
        return []
    normalised = " ".join(_WORD.findall(text.lower()))
    terms = _terms(tokens)
    ranked: list[tuple[Entry, float]] = []
    for surface in surfaces:
        entry = surface.entry
        if normalised and normalised == surface.title:
            ranked.append((entry, 1.0))
            continue
        total = 0.0
        matched = 0
        for term in terms:
            best = _score(surface, term)
            total += best
            if best:
                matched += 1
        if not matched or matched / len(tokens) < 0.5:
            continue
        score = total / (3 * len(tokens))
        if matched == len(tokens) and (
            surface.title.startswith(normalised) or normalised.startswith(surface.title)
        ):
            score = max(score, 0.9)
        if entry.doc.startswith(ARCHIVE_PREFIX):
            score *= 0.7
        ranked.append((entry, round(score, 3)))
    ranked.sort(
        key=lambda item: (
            -item[1],
            KIND_ORDER[item[0].kind],
            len(item[0].title),
            item[0].title,
        )
    )
    return ranked


def rank(
    entries: tuple[Entry, ...] | list[Entry], query: str
) -> list[tuple[Entry, float]]:
    """Score entries for one query. Only entries matching at least half the terms are kept."""
    return _rank(_prepare(entries), query)


def search(query: str, *, limit: int = DEFAULT_LIMIT, root: Path | None = None) -> dict[str, Any]:
    """Return ranked results for one query. Raises ValueError for an unusable query."""
    text = (query or "").strip()
    if not text:
        raise ValueError("search needs a query")
    if len(text) > MAX_QUERY:
        raise ValueError(f"search is limited to {MAX_QUERY} characters")
    limit = max(1, min(MAX_LIMIT, int(limit)))
    ranked = _rank(_surfaces(root), text)
    return {
        "query": text,
        "total": len(ranked),
        "results": [entry.as_result(score) for entry, score in ranked[:limit]],
    }
