"""Title matching, scoped search and reference resolution."""
from __future__ import annotations

import difflib
import functools
import re
from typing import Dict, List, Optional, Sequence, Tuple
import session_ref_adapters as ad


# Agent aliases used in `agent:title` references (e.g. claude:hello).
AGENT_ALIASES: Dict[str, Tuple[str, ...]] = {
    "claude": ("claude-code",),
    "codex": ("codex",),
    "agy": ("antigravity-app", "antigravity-cli"),
    "antigravity": ("antigravity-app", "antigravity-cli"),
    "qoder": ("qoder",),
    "workbuddy": ("workbuddy",),
    "wb": ("workbuddy",),
    "kiro": ("kiro",),
    "grok": ("grok",),
    "zcode": ("zcode",),
    "opencode": ("opencode",),
    "deepseek": ("deepseek-harness",),
    "dsh": ("deepseek-harness",),
    "trae": ("trae",),
    "cursor": ("cursor",),
}
SOURCE_ALIASES: Dict[str, str] = {
    "claude-code": "claude",
    "antigravity-app": "agy",
    "antigravity-cli": "agy",
    "codex": "codex",
    "qoder": "qoder",
    "workbuddy": "workbuddy",
    "kiro": "kiro",
    "grok": "grok",
    "zcode": "zcode",
    "opencode": "opencode",
    "deepseek-harness": "deepseek",
    "trae": "trae",
    "cursor": "cursor",
}


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def agent_alias(source: str) -> str:
    return SOURCE_ALIASES.get(source, source)


def clean_title(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def format_ref(row: dict) -> str:
    """Render the user-facing `agent:title` reference for a session row."""
    title = clean_title(row.get("title") or "") or row.get("session_id", "")
    return "%s:%s" % (agent_alias(row.get("source", "")), title)


def hook_ref(row: dict) -> str:
    ref = format_ref(row)
    if '"' in ref or len(ref.split(":", 1)[1]) > 160 or row.get("archived") or row.get("kind") == "subagent":
        ref = row["key"]
    if re.search(r"[^\w:\-]", ref):
        return '@"%s"' % ref
    return "@" + ref


def parse_ref(ref: str) -> Tuple[str, Optional[List[str]], str]:
    """Classify a reference.

    Returns (kind, sources, query) where kind is:
      - "source": `source:<sid_or_title>` — exact key first, then title
      - "alias": `alias:title` reference (sources matched by alias, query=title)
      - "bare": bare session id or title

    Agent names, aliases and display labels are matched case-insensitively and
    ignore spaces/hyphens (so `Claude Code:...` and `claude-code:...` both work).
    """
    s = clean_title(ref)
    if s.startswith("@"):
        s = s[1:].strip()
        if s.startswith('"') and s.endswith('"'):
            s = s[1:-1]
    if ":" in s:
        head, rest = s.split(":", 1)
        keys = source_keys_for(head)
        if keys:
            hf = _fold(head)
            if len(keys) == 1 and hf == _fold(keys[0]):
                return "source", [keys[0]], rest.strip()
            return "alias", keys, rest.strip()
    return "bare", None, s


_FOLD_RE = re.compile(r"[\s\-_/\\.,，。:：·|]+")


def _fold(text: str) -> str:
    """Case- and separator-insensitive form used for fuzzy title matching."""
    return _FOLD_RE.sub("", str(text or "").casefold())


def source_keys_for(token: str) -> List[str]:
    """Resolve an agent alias, source key or display label to canonical sources."""
    key = _fold(token)
    if not key:
        return []
    out: List[str] = []
    for alias, srcs in AGENT_ALIASES.items():
        if _fold(alias) == key:
            for s in srcs:
                if s not in out:
                    out.append(s)
    for src, label in ad.SOURCE_LABELS.items():
        if _fold(src) == key or _fold(label) == key:
            if src not in out:
                out.append(src)
    return out


def expand_source_filters(values: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Normalize `--source` values (aliases/labels allowed) to canonical source keys."""
    if not values:
        return None
    out: List[str] = []
    for raw in values:
        keys = source_keys_for(raw)
        if not keys:
            allowed = "、".join(list(AGENT_ALIASES.keys()) + ["claude-code", "antigravity-app", "antigravity-cli"])
            raise ValueError("未知来源或别名：%s（可用：%s）" % (raw, allowed))
        for k in keys:
            if k not in out:
                out.append(k)
    return out


def split_agent_query(query: str) -> Tuple[Optional[List[str]], str]:
    """Split an `agent:标题` or `@agent:标题` search query into (sources, text)."""
    text = clean_title(query)
    if text.startswith("@"):
        text = text[1:].strip()
        if text.startswith('"') and text.endswith('"'):
            text = text[1:-1]
    if ":" in text:
        head, rest = text.split(":", 1)
        keys = source_keys_for(head)
        if keys:
            return keys, rest.strip()
    return None, text


@functools.lru_cache(maxsize=8192)
def _partial_ratio(needle: str, hay: str) -> float:
    """Use matching runs as candidate alignment points instead of every offset."""
    if not needle or not hay:
        return 0.0
    if needle in hay:
        return 1.0
    if not set(needle).intersection(hay):
        return 0.0
    matcher = difflib.SequenceMatcher(None, needle, hay)
    n = len(needle)
    if n >= len(hay):
        return matcher.ratio()
    offsets = {min(len(hay) - n, max(0, b - a)) for a, b, k in matcher.get_matching_blocks() if k}
    return max((difflib.SequenceMatcher(None, needle, hay[i:i+n]).ratio() for i in offsets), default=0.0)


@functools.lru_cache(maxsize=65536)
def _edit_ratio(a: str, b: str) -> float:
    """Normalized Levenshtein similarity (1 - distance / max length)."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return 1.0 - prev[-1] / max(len(a), len(b))


def _title_parts(title: str) -> List[str]:
    parts = [_fold(p) for p in re.split(r"[\s/\\|,，。;；:：()（）\[\]【】_-]+", title or "") if p]
    return [p for p in parts if p]


def fuzzy_score(query: str, title: str) -> float:
    """Typo-tolerant similarity between a query and a session title (0..1)."""
    q = clean_title(query)
    t = clean_title(title)
    qf, tf = _fold(q), _fold(t)
    if not qf or not tf:
        return 0.0
    if qf == tf:
        return 1.0
    if qf in tf:
        return 0.95
    terms = [x for x in (_fold(p) for p in q.split()) if x]
    if not terms:
        return 0.0
    parts = _title_parts(t)
    coverage = 0.0
    for term in terms:
        if term in tf:
            best = 1.0
        elif len(term) <= 1:
            best = 0.0
        else:
            best = _partial_ratio(term, tf)
            if best < 0.999:
                for part in parts:
                    if len(part) >= 2 and 2 * min(len(term), len(part)) >= 0.62 * (len(term) + len(part)):
                        sm = difflib.SequenceMatcher(None, term, part).ratio()
                        best = max(best, _edit_ratio(term, part), sm)
                        if best >= 0.999:
                            break
        coverage += best
    coverage /= len(terms)
    phrase = _partial_ratio(qf, tf) if len(terms) > 1 else 0.0
    raw = max(phrase * 0.9, coverage)
    # Prefer concise titles when two candidates share the same similarity.
    penalty = min(0.06, max(0, len(tf) - len(qf)) * 0.002)
    return round(max(0.0, raw - penalty), 3)


def _title_rank(title, query, folded):
    if title.casefold() == query.casefold():
        return 4
    if folded and _fold(title) == folded:
        return 3
    if query.casefold() in title.casefold():
        return 2
    if folded and folded in _fold(title):
        return 1
    return 0


def _title_matches(store, sources, query):
    if not query:
        return []
    folded = _fold(query)
    rows = _filtered_rows(store, sources)
    best, matches = 0, []
    for row in rows:
        rank = _title_rank(row["title"], query, folded)
        if not rank and row["session_id"].casefold().startswith(query.casefold()):
            rank = 1
        if rank > best:
            best, matches = rank, []
        if rank and rank == best:
            matches.append(row)
    return matches


def _common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def disambiguate_prefix(store: "Store", sources: Optional[Sequence[str]],
                        query: str, extended_text: str) -> Tuple[Optional[dict], List[dict]]:
    """Disambiguate an unquoted `@alias:word ...` reference using trailing text.

    When an unquoted title contains spaces (e.g. `@codex:对 032-v0.2.0 ...`),
    initial token extraction only captures the first word and may return
    `ambiguous`. Comparing the folded trailing text against candidate titles
    recovers the intended session when one candidate has a strictly longer
    prefix match than all others.

    Returns (winner_row_or_None, narrowed_candidates).
    """
    q_fold = _fold(query)
    ext_fold = _fold(extended_text)
    if not q_fold or len(ext_fold) <= len(q_fold):
        return None, []
    cands = _title_matches(store, sources, query)
    if len(cands) <= 1:
        return None, []
    scored: List[Tuple[int, int, dict]] = []
    for row in cands:
        t_raw = clean_title(row.get("title") or "").rstrip("….")
        t_fold = _fold(t_raw)
        if not t_fold:
            continue
        lcp = _common_prefix_len(ext_fold, t_fold)
        if lcp > len(q_fold) and (lcp >= len(q_fold) + 2 or lcp == len(t_fold)):
            scored.append((lcp, row.get("updated_at") or 0, row))
    if not scored:
        return None, []
    scored.sort(key=lambda item: (-item[0], -item[1]))
    best_lcp = scored[0][0]
    tied = [item[2] for item in scored if item[0] == best_lcp]
    if len(tied) == 1:
        return tied[0], tied
    return None, tied[:5]


def _filtered_rows(store, sources=None, project="", since=None, until=None,
                   include_archived=False, include_subagents=False, terms=None):
    if sources is not None and not sources:
        return []
    sql = ["select s.* from sessions s where 1=1"]
    params = []
    if sources:
        sql.append("and source in (%s)" % ",".join("?" for _ in sources))
        params.extend(sources)
    if not include_archived:
        sql.append("and archived=0")
    if not include_subagents:
        sql.append("and kind!='subagent'")
    if since is not None:
        sql.append("and coalesce(updated_at,0)>=?")
        params.append(since)
    if until is not None:
        sql.append("and coalesce(updated_at,0)<=?")
        params.append(until)
    if project:
        sql.append("and project_key like ? escape '\\'")
        params.append("%" + _like_escape(ad.project_key(project)) + "%")
    for term in terms or ():
        pattern = "%" + _like_escape(term) + "%"
        sql.append("and (s.title like ? escape '\\' or instr(s.title_folded, nullif(?,''))>0 "
                   "or s.summary like ? escape '\\' or exists (select 1 from messages m "
                   "where m.session_key=s.key and m.text like ? escape '\\'))")
        params.extend([pattern, _fold(term), pattern, pattern])
    sql.append("order by coalesce(updated_at,0) desc, key")
    return [dict(r) for r in store.con.execute(" ".join(sql), params)]


def suggest_sessions(store: "Store", sources: Optional[Sequence[str]], query: str,
                     limit: int = 5, fallback_recent: bool = True,
                     min_score: float = 0.62, **filters) -> List[dict]:
    """Best-effort suggestions for a query that did not match exactly.

    Ranks by typo-tolerant title similarity (``fuzzy_score``). When nothing is
    similar enough, falls back to the most recent sessions only if
    ``fallback_recent`` is true (used by `get`/Hook missing-reference hints).
    """
    rows = _filtered_rows(store, sources, **filters)
    q = clean_title(query)
    scored: List[dict] = []
    if q:
        tokens = [t for t in re.split(r"[\s,，。:：/\\|_-]+", q) if t]
        # Bound expensive alignment work using cheap character overlap and bigrams.
        folded = _fold(q)
        chars = set(folded)
        pairs = {folded[i:i+2] for i in range(len(folded)-1)}
        def affinity(row):
            title = row["title_folded"]
            return (sum(p in title for p in pairs), len(chars.intersection(title)), -abs(len(folded)-len(title)))
        pool = [r for r in rows if chars.intersection(r["title_folded"])]
        for r in sorted(pool, key=affinity, reverse=True)[:max(64, limit * 4)]:
            title = r.get("title") or ""
            ratio = fuzzy_score(q, title)
            coverage = 0.0
            if tokens:
                coverage = sum(1 for t in tokens if t.casefold() in title.casefold()) / len(tokens)
            if ratio >= min_score or (coverage and coverage >= 1.0):
                r["_fuzzy_score"] = round(min(1.0, max(ratio, 0.9 * coverage + 0.1)), 3)
                scored.append(r)
    if scored:
        scored.sort(key=lambda r: (-r["_fuzzy_score"], -(r.get("updated_at") or 0)))
        return scored[:limit]
    if not fallback_recent:
        return []
    return rows[:limit]


def resolve_ref(store: "Store", ref: str, suggest=True) -> dict:
    """Resolve a `key`, `agent:title` or bare reference against the index.

    Returns dict: {"status": "ok"|"missing"|"deleted"|"ambiguous", "row", "candidates",
                   "multiple", "tombstone", "ref", "kind", "query"}.
    """
    kind, sources, query = parse_ref(ref)
    out = {"status": "missing", "row": None, "candidates": [], "multiple": False,
           "tombstone": None, "ref": ad.redact(ref.strip()), "kind": kind, "query": ad.redact(query)}
    if kind == "source":
        key = "%s:%s" % (sources[0], query)
        row = store.get_session(key)
        if row:
            out.update(status="ok", row=row, by_id=True)
            return out
        t = store.con.execute("select * from tombstones where key=?", (key,)).fetchone()
        if t:
            out.update(status="deleted", tombstone=dict(t))
            return out
        kind = "alias"
    if kind == "alias":
        cands = _title_matches(store, sources, query)
        if cands:
            if len(cands) > 1 and _title_rank(cands[0]["title"], query, _fold(query)) < 3:
                out.update(status="ambiguous", candidates=cands[:5], multiple=True)
                return out
            out.update(status="ok", row=cands[0], candidates=cands, multiple=len(cands) > 1)
            return out
        # deleted hint: tombstone with the same title from these sources
        t = store.con.execute(
            "select * from tombstones where source in (%s) and lower(title) = ? order by deleted_at desc limit 1"
            % ",".join("?" for _ in sources),
            list(sources) + [query.lower()],
        ).fetchone()
        if t:
            out.update(status="deleted", tombstone=dict(t))
            return out
        out["candidates"] = suggest_sessions(store, sources, query) if suggest else []
        return out
    # bare
    rows = store.con.execute(
        "select * from sessions where session_id=? or key=? order by coalesce(updated_at, 0) desc",
        (query, query),
    ).fetchall()
    if rows:
        out.update(status="ok", row=dict(rows[0]), by_id=True, candidates=[dict(r) for r in rows])
        return out
    rows = _title_matches(store, list(ad.SOURCE_LABELS.keys()), query)
    if rows:
        if len(rows) > 1 and _title_rank(rows[0]["title"], query, _fold(query)) < 3:
            out.update(status="ambiguous", candidates=rows[:5], multiple=True)
            return out
        out.update(status="ok", row=rows[0], candidates=rows, multiple=len(rows) > 1)
        return out
    out["candidates"] = suggest_sessions(store, None, query) if suggest else []
    return out


def search_sessions(store: Store, query: str, sources: Optional[List[str]] = None,
                    project: str = "", since: Optional[int] = None, until: Optional[int] = None,
                    include_archived: bool = False, include_subagents: bool = False,
                    limit: int = 8, deep: bool = False) -> List[dict]:
    """Search the session-title index.

    Default matches titles only (fast, matches the `agent:title` reference
    model). Pass ``deep=True`` to also match summaries and message bodies.
    Matching is case-insensitive and ignores space/hyphen differences
    (`claudecode` finds `Claude Code`); whitespace-separated terms are ANDed.
    A leading ``agent:`` / ``@agent:title`` prefix restricts the sources.
    Each hit carries ``_match``: exact | title | folded | deep | recent.
    """
    prefix_sources, text = split_agent_query(query or "")
    if prefix_sources:
        if sources:
            sources = [s for s in sources if s in prefix_sources]
            if not sources:
                return []
        else:
            sources = list(prefix_sources)
    terms = [t for t in re.split(r"\s+", clean_title(text)) if t]

    rows = _filtered_rows(store, sources, project, since, until, include_archived,
                          include_subagents, terms if deep else None)

    phrase_cf = clean_title(text).casefold()
    phrase_fold = _fold(text)
    hits: List[Tuple[int, float, dict]] = []
    for row in rows:
        title = row.get("title") or ""
        summary = row.get("summary") or ""
        tcf = title.casefold()
        tf = row["title_folded"]
        score = 0.0
        match_msg: Optional[dict] = None
        match_kind = "recent"
        msgs: List[dict] = []
        if terms:
            if deep:
                msgs = store.messages(row["key"])
            matched_all = True
            title_hit = False
            folded_only = False
            body_hit = False
            for term in terms:
                tc = term.casefold()
                tfold = _fold(term)
                term_score = 0.0
                if tc and tc in tcf:
                    term_score += 6 + (1 if tcf.startswith(tc) else 0)
                    title_hit = True
                elif tfold and tfold in tf:
                    term_score += 4
                    title_hit = True
                    folded_only = True
                if deep:
                    if tc and tc in summary.casefold():
                        term_score += 2
                        body_hit = True
                    c = 0
                    if tc:
                        for m in msgs:
                            if tc in (m.get("text") or "").casefold():
                                c += 1
                                if match_msg is None:
                                    match_msg = m
                    if c:
                        body_hit = True
                    term_score += min(c, 3)
                if term_score <= 0:
                    matched_all = False
                    break
                score += term_score
            if not matched_all:
                continue
            if phrase_fold and phrase_fold == tf:
                score += 12
            elif phrase_cf and phrase_cf in tcf:
                score += 5
            elif phrase_fold and phrase_fold in tf:
                score += 3
            if title_hit and not folded_only:
                match_kind = "title"
            elif title_hit:
                match_kind = "folded"
            elif body_hit:
                match_kind = "deep"
        rank = _title_rank(title, text, phrase_fold) if terms else 0
        if row.get("kind") == "subagent":
            score -= 2
        if row.get("archived"):
            score -= 1
        score += min(1.0, (row.get("updated_at") or 0) / 1e17)
        if match_msg:
            snippet = _snippet(match_msg["text"], terms[0])
        else:
            hint = summary or (msgs[0]["text"] if msgs else "") or title
            snippet = ad.derive_title(hint, 140)
        row["_score"] = round(score, 3)
        row["_snippet"] = snippet
        if not terms:
            row["_match"] = "recent"
        elif phrase_fold and tf == phrase_fold:
            row["_match"] = "exact"
        else:
            row["_match"] = match_kind
        hits.append((rank, score, row))
    hits.sort(key=lambda x: (-x[0], -x[1] if x[0] < 3 else 0, -(x[2].get("updated_at") or 0)))
    return [h[2] for h in hits[:limit]]


def _snippet(text: str, term: str, width: int = 90) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return ""
    pos = t.lower().find(term.lower()) if term else -1
    if pos < 0:
        return t[: width * 2] + ("…" if len(t) > width * 2 else "")
    start = max(0, pos - width)
    end = min(len(t), pos + len(term) + width)
    out = t[start:end]
    if start > 0:
        out = "…" + out
    if end < len(t):
        out = out + "…"
    return out
