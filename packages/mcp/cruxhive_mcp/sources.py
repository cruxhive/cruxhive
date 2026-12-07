"""Source classes: what kind of document an indexed path is, per project.

A project's `.llm/` mixes very different material: generated docsys pointers
to the current rule, register notes, guides, and a long tail of plans, slices,
handoffs and archives that record how a rule came to be. Ranking them alike let
a 300-line plan outrank the one-line pointer to the rule it argued for.

The profile is built from, in order (later wins):
  1. built-in path rules (below);
  2. `.llm/docs-system.yaml` (docsys): its `paths:` and `knowledge.retire_dirs`;
  3. `.llm/cruxhive.toml`: `[sources.kinds]`, `[ranking]`, `[inject]`, `[docsys]`.

Reranking is ACTIVE only for a docsys project or one that opts in with
`[ranking] enabled = true`; every other project ranks exactly as before.
Docsys-specific ranking, manifest and propose rules live in `docsys.py`.
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field

DOCS_SYSTEM = ".llm/docs-system.yaml"
CONFIG = ".llm/cruxhive.toml"

#: Checked in this order; first match wins. Anything unmatched is "entry"
#: (curated knowledge: context, memory, personal layer, approved proposals).
KIND_ORDER = ("archive", "pending", "pointer", "register", "guide", "plan", "slice", "handoff")

DEFAULT_KINDS: dict[str, list[str]] = {
    "archive": ["*/archive/*"],
    "pending": [".llm/pending/*"],
    "pointer": [".llm/knowledge/*"],
    "register": [".llm/requirements/*"],
    "guide": ["docs/*"],
    "plan": [".llm/plans/*"],
    "slice": [".llm/slices/*"],
    "handoff": [".llm/handoff/*"],
}

#: Score multipliers for a product/rule question. Measured on Orphimuse
#: (see PR): pointers must clear a plan that is ~10x longer and matches more
#: terms, which needs roughly an order of magnitude between them.
DEFAULT_WEIGHTS: dict[str, float] = {
    "pointer": 4.0, "register": 3.0, "guide": 1.5, "entry": 1.0,
    "pending": 0.8, "plan": 0.25, "slice": 0.25, "handoff": 0.2,
}

#: A status (first word, lowercased) that takes a document out of retrieval.
DEFAULT_EXCLUDE_STATUS = frozenset({
    "retired", "superseded", "archived", "obsolete", "deprecated",
    "abandoned", "replaced", "withdrawn",
})

#: Words that mean the user is asking for history/plans, not the current rule.
#: When present, plan/slice/handoff are not demoted.
PLAN_INTENT = frozenset({
    "plan", "plans", "slice", "slices", "handoff", "handoffs", "roadmap",
    "history", "previously", "proposal",
})
WORKING_KINDS = frozenset({"plan", "slice", "handoff"})

DEFAULT_ID_PATTERN = r"\b[A-Z]{2,5}-[A-Z]{2,5}-[A-Z]\d{3}\b|\bDEC-\d{4}\b"


@dataclass
class Profile:
    root: str
    docsys: bool = False
    active: bool = False
    project_code: str = ""
    kinds: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_KINDS.items()})
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    exclude_kinds: set[str] = field(default_factory=lambda: {"archive"})
    exclude_status: set[str] = field(default_factory=lambda: set(DEFAULT_EXCLUDE_STATUS))
    dedupe_kinds: set[str] = field(default_factory=lambda: set(WORKING_KINDS) | {"pending"})
    max_items: int = 3
    register_dir: str = ".llm/requirements"
    knowledge_dir: str = ".llm/knowledge"
    manifest: str = ".llm/knowledge/manifest.json"
    freshness_days: int | None = None
    propose_redirect: bool = True
    id_pattern: str = DEFAULT_ID_PATTERN

    @property
    def id_re(self) -> re.Pattern:
        return re.compile(self.id_pattern)


def _docs_system(text: str) -> dict:
    """The few flat keys CruxHive needs from docs-system.yaml — no YAML dep.

    Reads `code:`, the `*_dir:` keys of `paths:` and `retire_dirs: [a, b]`.
    """
    out: dict = {}
    m = re.search(r"^\s+code\s*:\s*['\"]?([A-Za-z0-9]+)", text, re.M)
    if m:
        out["code"] = m.group(1)
    for key in ("knowledge_dir", "register_dir", "docs_dir", "plans_dir", "slices_dir"):
        m = re.search(rf"^\s+{key}\s*:\s*['\"]?([^\s'\"#]+)", text, re.M)
        if m:
            out[key] = m.group(1).rstrip("/")
    m = re.search(r"^\s+retire_dirs\s*:\s*\[([^\]]*)\]", text, re.M)
    if m:
        out["retire_dirs"] = [d.strip().strip("'\"").rstrip("/") for d in m.group(1).split(",") if d.strip()]
    return out


def _glob(d: str) -> str:
    return f"{d}/*"


def load_profile(root: str) -> Profile:
    prof = Profile(root=root)
    ds_path = os.path.join(root, DOCS_SYSTEM)
    if os.path.isfile(ds_path):
        try:
            ds = _docs_system(open(ds_path, encoding="utf-8", errors="replace").read())
        except OSError:
            ds = {}
        prof.docsys = prof.active = True
        prof.project_code = ds.get("code", "")
        for key, kind in (("knowledge_dir", "pointer"), ("register_dir", "register"),
                          ("docs_dir", "guide"), ("plans_dir", "plan"), ("slices_dir", "slice")):
            if ds.get(key):
                prof.kinds[kind] = [_glob(ds[key])]
        prof.register_dir = ds.get("register_dir", prof.register_dir)
        if ds.get("knowledge_dir"):
            prof.knowledge_dir = ds["knowledge_dir"]
            prof.manifest = f"{ds['knowledge_dir']}/manifest.json"
        if ds.get("retire_dirs"):
            prof.kinds["archive"] = DEFAULT_KINDS["archive"] + [_glob(d) for d in ds["retire_dirs"]]
    _apply_config(prof)
    return prof


def _apply_config(prof: Profile) -> None:
    path = os.path.join(prof.root, CONFIG)
    if not os.path.isfile(path):
        return
    try:
        import tomllib
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except Exception:
        return  # a broken config must never break retrieval
    src = cfg.get("sources", {})
    for kind, globs in (src.get("kinds") or {}).items():
        if isinstance(globs, list):
            prof.kinds[kind] = [str(g) for g in globs]
    if "id_pattern" in src:
        prof.id_pattern = str(src["id_pattern"])
    rk = cfg.get("ranking", {})
    if "enabled" in rk:
        prof.active = bool(rk["enabled"])
    prof.weights.update({k: float(v) for k, v in (rk.get("weights") or {}).items()})
    if "exclude_kinds" in rk:
        prof.exclude_kinds = set(rk["exclude_kinds"])
    if "exclude_status" in rk:
        prof.exclude_status = {s.lower() for s in rk["exclude_status"]}
    inj = cfg.get("inject", {})
    if "max_items" in inj:
        prof.max_items = max(1, int(inj["max_items"]))
    if "dedupe_kinds" in inj:
        prof.dedupe_kinds = set(inj["dedupe_kinds"])
    ds = cfg.get("docsys", {})
    if "manifest" in ds:
        prof.manifest = str(ds["manifest"])
    if "freshness_days" in ds:
        prof.freshness_days = int(ds["freshness_days"])
    if "propose_redirect" in ds:
        prof.propose_redirect = bool(ds["propose_redirect"])


def classify(path: str, prof: Profile) -> str:
    """Kind of an indexed path (as stored in entries.path)."""
    if path.startswith("personal:"):
        return "entry"
    order = list(KIND_ORDER) + [k for k in prof.kinds if k not in KIND_ORDER]
    for kind in order:
        for pat in prof.kinds.get(kind, ()):
            if fnmatch.fnmatchcase(path, pat):
                return kind
    return "entry"


def status_word(status: str | None) -> str:
    s = (status or "").strip().strip("'\"").lower()
    return re.split(r"[\s,;:(]", s, maxsplit=1)[0] if s else ""


def weight(kind: str, prof: Profile, query: str) -> float:
    w = prof.weights.get(kind, 1.0)
    if kind in WORKING_KINDS and w < 1.0:
        words = set(re.findall(r"[a-z]+", (query or "").lower()))
        if words & PLAN_INTENT:
            # Asking for the plan: rank it as a guide would rank, above the register.
            return max(prof.weights.get("register", 1.0) * 1.5, 1.0)
    return w


_CACHE: dict[str, tuple[tuple, Profile]] = {}


def profile_for_root(root: str | None) -> Profile | None:
    """Cached profile, refreshed when either config file changes."""
    if not root:
        return None
    key = []
    for rel in (DOCS_SYSTEM, CONFIG):
        try:
            key.append(os.stat(os.path.join(root, rel)).st_mtime)
        except OSError:
            key.append(None)
    hit = _CACHE.get(root)
    if hit and hit[0] == tuple(key):
        return hit[1]
    prof = load_profile(root)
    _CACHE[root] = (tuple(key), prof)
    return prof
