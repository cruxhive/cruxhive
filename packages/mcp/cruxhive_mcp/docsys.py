"""Docsys integration: rerank by source class, honour the pointer manifest,
dedupe working documents by register ID, and keep product rules out of the
CruxHive propose queue.

Docsys is the single source of truth for a project's product rules. It writes
generated pointer notes under `.llm/knowledge/` and (from docsys 0.13) a
manifest describing each per-item pointer. CruxHive's job here is to lead with
those pointers and never let older plans that restate a rule speak for it.

Manifest contract (`<knowledge_dir>/manifest.json`, all keys optional except
`items[].path`):

    {"schema": 1, "generator": "docsys 0.13.0", "generated_at": "2026-12-06",
     "freshness_days": 30,
     "items": [{"id": "ORP-BIL-R001", "path": ".llm/knowledge/items/ORP-BIL-R001.md",
                "status": "partial", "title": "...", "last_verified": "2026-11-30",
                "stale": false}]}

A listed pointer is dropped from retrieval when `stale` is true, when
`last_verified` is older than `freshness_days`, or when its status is retired.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3

from . import sources as _src

# ── Manifest ─────────────────────────────────────────────────────────────────

_MANIFEST_CACHE: dict[str, tuple[float, dict]] = {}


def load_manifest(prof: _src.Profile) -> dict[str, dict]:
    """{path: item} with a computed `_stale` flag. {} when there is no manifest."""
    path = os.path.join(prof.root, prof.manifest)
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return {}
    hit = _MANIFEST_CACHE.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except Exception:
        return {}  # a corrupt manifest must not break retrieval
    days = prof.freshness_days if prof.freshness_days is not None else data.get("freshness_days")
    today = datetime.date.today()
    out: dict[str, dict] = {}
    for it in data.get("items") or []:
        if not isinstance(it, dict) or not it.get("path"):
            continue
        stale = bool(it.get("stale"))
        if not stale and days and it.get("last_verified"):
            try:
                verified = datetime.date.fromisoformat(str(it["last_verified"])[:10])
                stale = (today - verified).days > int(days)
            except ValueError:
                pass
        out[str(it["path"])] = {**it, "_stale": stale}
    _MANIFEST_CACHE[path] = (mtime, out)
    return out


# ── Reranking (called from store.rrf_fuse) ───────────────────────────────────

def rerank(conn: sqlite3.Connection, root: str | None, by_path: dict, scores: dict, query: str) -> None:
    """Annotate, exclude and reweight fused candidates in place."""
    prof = _src.profile_for_root(root)
    if not prof or not prof.active or not by_path:
        return
    man = load_manifest(prof)
    paths = list(by_path)
    cols: dict[str, tuple] = {}
    try:
        ph = ",".join("?" * len(paths))
        for r in conn.execute(f"SELECT path, status, item_id FROM entries WHERE path IN ({ph})", paths):
            cols[r["path"]] = (r["status"], r["item_id"])
    except sqlite3.Error:
        pass
    for p in paths:
        kind = _src.classify(p, prof)
        status, item_id = cols.get(p, (None, None))
        m = man.get(p)
        if m:
            status = m.get("status") or status
            item_id = m.get("id") or item_id
        if (kind in prof.exclude_kinds
                or _src.status_word(status) in prof.exclude_status
                or (m and m["_stale"])):
            by_path.pop(p, None)
            scores.pop(p, None)
            continue
        item = by_path[p]
        item["_kind"] = kind
        item["_status"] = status
        item["_item_id"] = item_id
        item["_verified"] = (m or {}).get("last_verified")
        item["_title"] = (m or {}).get("title")
        item["_docsys"] = prof.docsys and kind == "pointer"
        scores[p] *= _src.weight(kind, prof, query)


# ── Dedupe by ID (prompt hook) ───────────────────────────────────────────────

def _ids(text: str, prof: _src.Profile) -> set[str]:
    return set(prof.id_re.findall(text or ""))


def pointer_index(conn: sqlite3.Connection, prof: _src.Profile) -> dict[str, str]:
    """{register ID: pointer path}. Manifest items first, then IDs listed as
    items (`- ID ...`) in app pointers, then any ID a pointer mentions."""
    man = load_manifest(prof)
    out: dict[str, str] = {}
    for path, it in man.items():
        if it.get("id") and not it["_stale"] and _src.status_word(it.get("status")) not in prof.exclude_status:
            out.setdefault(str(it["id"]), path)
    listed, mentioned = {}, {}
    item_line = re.compile(rf"^\s*-\s+({prof.id_pattern})", re.M)
    for r in conn.execute("SELECT path, content, status FROM entries"):
        p = r["path"]
        if _src.classify(p, prof) != "pointer" or (p in man and man[p]["_stale"]):
            continue
        if _src.status_word(r["status"]) in prof.exclude_status:
            continue
        for i in item_line.findall(r["content"] or ""):
            listed.setdefault(i, p)
        for i in _ids(r["content"], prof):
            mentioned.setdefault(i, p)
    for src in (listed, mentioned):
        for i, p in src.items():
            out.setdefault(i, p)
    return out


def _pointer_row(conn: sqlite3.Connection, path: str, item_id: str, prof: _src.Profile) -> dict | None:
    r = conn.execute(
        "SELECT path, type, topic, confidence, source, approved_by, valid_at, status, item_id, content "
        "FROM entries WHERE path=?", (path,)).fetchone()
    if not r:
        return None
    d = dict(r)
    content = d.pop("content") or ""
    line = next((ln for ln in content.splitlines() if item_id in ln), "")
    d["snippet"] = line.strip(" -") or content.strip()[:200]
    m = load_manifest(prof).get(path) or {}
    d.update(_kind="pointer", _docsys=prof.docsys, _status=m.get("status") or d.get("status"),
             _item_id=m.get("id") or d.get("item_id"), _verified=m.get("last_verified"),
             _title=m.get("title"), _substituted_for=item_id)
    return d


def dedupe_by_id(conn: sqlite3.Connection, prof: _src.Profile, hits: list[dict]) -> list[dict]:
    """Drop working documents (plans, slices, handoffs, pending) that cite a
    register ID owned by a pointer; put that pointer in their place."""
    if not prof.active:
        return hits
    try:
        owners = pointer_index(conn, prof)
    except sqlite3.Error:
        return hits
    if not owners:
        return hits
    out: list[dict] = []
    seen: set[str] = set()
    for h in hits:
        if h.get("_kind") not in prof.dedupe_kinds:
            if h["path"] not in seen:
                seen.add(h["path"])
                out.append(h)
            continue
        row = conn.execute("SELECT content FROM entries WHERE path=?", (h["path"],)).fetchone()
        cited = sorted(i for i in _ids(row["content"] if row else "", prof) if i in owners)
        if not cited:
            if h["path"] not in seen:
                seen.add(h["path"])
                out.append(h)
            continue
        for i in cited:  # restates a rule docsys owns: show the pointer instead
            p = owners[i]
            if p in seen:
                continue
            sub = _pointer_row(conn, p, i, prof)
            if sub:
                seen.add(p)
                out.append(sub)
    return out


def label(h: dict) -> str | None:
    """Hook label for a docsys pointer, or None for anything else."""
    if not h.get("_docsys"):
        return None
    parts = [h.get("_item_id") or h.get("topic") or os.path.splitext(os.path.basename(h["path"]))[0]]
    if h.get("_status"):
        parts.append(f"status: {h['_status']}")
    if h.get("_verified"):
        parts.append(f"verified {h['_verified']}")
    elif h.get("valid_at"):
        parts.append(f"generated {h['valid_at']}")
    parts.append("source: docsys")
    return " · ".join(parts)


# ── Propose redirect ─────────────────────────────────────────────────────────

RULE_TYPES = frozenset({"decision", "constraint", "fact", "pattern"})
_ENG = frozenset("""
deploy deployment ci pipeline pipelines docker compose container containers image images
migrate migration migrations database databases postgres sql redis celery git branch branches merge
hook hooks vault secret secrets ssh host hosts server servers release build builds lint pytest
package packages dependency dependencies woodpecker ghcr traefik cruxhive mcp agent agents worktree
worktrees gate prompt cli npm pypi uv venv terminal script scripts cache token tokens
""".split())
_VOCAB_STOP = frozenset({"and", "with", "area", "data", "the", "from", "what", "that", "this", "into"})


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") else w


def _words(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[a-z]+", (text or "").lower())}


def product_vocab(prof: _src.Profile) -> set[str]:
    """Product words from the pointers docsys generated: each pointer's file
    name and its `Also known as:` line (apps, areas and the synonyms the
    project configured)."""
    base = os.path.join(prof.root, prof.knowledge_dir)
    vocab: set[str] = set()
    for dirpath, _dirs, files in os.walk(base):
        for f in files:
            if not f.endswith(".md"):
                continue
            vocab |= _words(f[:-3].replace("_", " "))
            try:
                text = open(os.path.join(dirpath, f), encoding="utf-8", errors="replace").read(4000)
            except OSError:
                continue
            for m in re.finditer(r"^Also known as:\s*(.+)$", text, re.M):
                vocab |= _words(m.group(1))
    return {w for w in vocab if len(w) >= 4 and w not in _VOCAB_STOP}


def propose_redirect(root: str, etype: str, topic: str, content: str, scope: str = "project") -> str | None:
    """A message telling the agent to write a docsys draft item instead, when a
    proposal reads like a product rule of a docsys project; else None."""
    prof = _src.profile_for_root(root)
    if not prof or not prof.docsys or not prof.propose_redirect or etype not in RULE_TYPES:
        return None
    text = f"{topic}\n{content}"
    ids = sorted(i for i in _ids(text, prof)
                 if not prof.project_code or i.startswith(prof.project_code + "-") or i.startswith("DEC-"))
    reason = ""
    if ids:
        reason = "names register item " + ", ".join(ids[:3])
    elif (scope or "project") == "project":
        words = _words(text)
        product = sorted(words & product_vocab(prof))
        if len(product) >= 2 and not (words & _ENG):
            reason = "product terms: " + ", ".join(product[:5])
    if not reason:
        return None
    name = prof.project_code or os.path.basename(os.path.abspath(root))
    return (
        f"Not stored: this reads like a product rule ({reason}). {name} keeps product rules in docsys "
        f"(`{_src.DOCS_SYSTEM}`), the single source of truth, and CruxHive only holds generated pointers to it.\n\n"
        f"Add it as a draft item instead: edit `{prof.register_dir}/<COMPONENT>.yaml` (status: draft; "
        f"a D item if it needs an owner decision), then regenerate the pointers with "
        f"`docsys index --pointers-only`.\n\n"
        f"CruxHive keeps cross-project lessons and platform constraints. If this is one, re-propose it "
        f"with scope='org' and without product register IDs."
    )
