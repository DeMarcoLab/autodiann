"""The GO hierarchy, for showing how enriched GO terms nest.

go-basic.obo (is_a and part_of links, none across the three ontologies) is
downloaded by the app (not the cluster, which may have no internet) into the
app's settings folder and reused; after MAX_AGE days a fresh copy is fetched
in the background while the old one stays in use.

tree(ids) gives the terms as a tree for the UI: each shown term hangs under
its nearest shown ancestor, with GO terms in between left out ("via"), and
ancestors that are not shown are kept only where they join two or more
branches no single shown term covers ("context" terms).
"""

import os
import threading
import time
import urllib.request
from pathlib import Path

from .store import config_dir

URLS = ["https://current.geneontology.org/ontology/go-basic.obo",
        "https://purl.obolibrary.org/obo/go/go-basic.obo"]
MAX_AGE = 30 * 86400
ROOTS = {"biological_process": "GO:0008150", "molecular_function": "GO:0003674",
         "cellular_component": "GO:0005575"}
ASPECT = {"biological_process": "biological process", "molecular_function": "molecular function",
          "cellular_component": "cellular component"}


def parse(lines):
    """{"release", "terms": id -> {name, ns, parents, obsolete}, "alt": alt id -> id}
    from the lines of an OBO file (is_a and part_of parents)."""
    release, terms, alt = "", {}, {}
    cur = None
    for raw in lines:
        line = raw.rstrip("\n")
        if line.startswith("["):
            cur = None
            if line == "[Term]":
                cur = {"name": "", "ns": "", "parents": [], "obsolete": False, "replaced_by": ""}
            continue
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(": ")
        if cur is None:
            if key == "data-version" and not terms:
                release = val.strip().rsplit("/", 1)[-1]
            continue
        val = val.split(" ! ", 1)[0].strip()
        if key == "id":
            terms[val] = cur
            cur["id"] = val
        elif key == "name":
            cur["name"] = val
        elif key == "namespace":
            cur["ns"] = val
        elif key == "is_a":
            cur["parents"].append(val.split()[0])
        elif key == "relationship":
            rel, _, target = val.partition(" ")
            if rel == "part_of":
                cur["parents"].append(target.split()[0])
        elif key == "alt_id":
            alt[val] = cur
        elif key == "is_obsolete" and val == "true":
            cur["obsolete"] = True
        elif key == "replaced_by" and not cur["replaced_by"]:
            cur["replaced_by"] = val
    return {"release": release, "terms": {k: v for k, v in terms.items() if "id" in v},
            "alt": {k: v["id"] for k, v in alt.items() if "id" in v}}


class Ontology:
    """GO terms with their ancestors (looked up once per term)."""

    def __init__(self, parsed):
        self.release = parsed["release"]
        self.terms = parsed["terms"]
        self.alt = parsed["alt"]
        self._anc, self._depth = {}, {}

    def resolve(self, tid):
        """The current id of tid (alt ids and obsolete terms' replacements
        followed), or None if unknown or obsolete with no replacement."""
        for _ in range(5):
            tid = self.alt.get(tid, tid)
            t = self.terms.get(tid)
            if not t:
                return None
            if not t["obsolete"]:
                return tid
            tid = t["replaced_by"]
        return None

    def parents(self, tid):
        return [p for p in self.terms[tid]["parents"] if p in self.terms]

    def ancestors(self, tid):
        """All ancestors of tid (not tid itself)."""
        got = self._anc.get(tid)
        if got is None:
            got, stack = set(), list(self.parents(tid))
            while stack:
                p = stack.pop()
                if p not in got:
                    got.add(p)
                    stack.extend(self.parents(p))
            self._anc[tid] = got = frozenset(got)
        return got

    def depth(self, tid):
        """The longest path from tid up to its ontology's root."""
        d = self._depth.get(tid)
        if d is None:
            order, seen = [], set()
            stack = [(tid, False)]
            while stack:  # parents first, without recursion
                x, done = stack.pop()
                if done:
                    order.append(x)
                elif x not in seen and x not in self._depth:
                    seen.add(x)
                    stack.append((x, True))
                    stack.extend((p, False) for p in self.parents(x))
            for x in order:
                self._depth[x] = 1 + max((self._depth[p] for p in self.parents(x)), default=-1)
            d = self._depth[tid]
        return d

    def tree(self, ids, context=True):
        """The terms of ids as a tree (see the module doc): {"release",
        "roots": [node], "unknown": [ids not in GO]}, a node {id, name, ns,
        shown, depth, n (shown terms in its branch), via [names of the GO
        terms left out above it], also [other parents' names], ref (a shown
        term drawn again under another shown parent: its branch is drawn
        at its first place), children}."""
        shown, unknown, given = [], [], {}
        for raw in ids:
            tid = self.resolve(raw)
            if not tid:
                if raw not in unknown:
                    unknown.append(raw)
            elif tid not in given:
                given[tid] = raw
                shown.append(tid)
        S = set(shown)
        anc = {t: self.ancestors(t) for t in S}
        cover = {}  # term -> the shown terms in its branch
        for t in S:
            for a in anc[t] | {t}:
                cover.setdefault(a, set()).add(t)
        keep = set(S)
        if context:
            # Of the ancestors covering one set of shown terms, the most specific;
            # none when a shown term covers that set itself.
            own = {frozenset(cover[t]) for t in S}
            best = {}
            for a, c in cover.items():
                if a in S or len(c) < 2:
                    continue
                c = frozenset(c)
                if c in own:
                    continue
                if c not in best or (self.depth(a), self.terms[a]["name"]) > (self.depth(best[c]), self.terms[best[c]]["name"]):
                    best[c] = a
            keep |= set(best.values())
        keep |= {ROOTS[self.terms[t]["ns"]] for t in S if self.terms[t]["ns"] in ROOTS}
        keep = {k for k in keep if k in self.terms}

        def nearest(k):  # the kept ancestors of k nothing kept separates from it
            up = self.ancestors(k) & keep
            return [a for a in up if not any(a in self.ancestors(b) for b in up if b != a)]

        name = lambda t: self.terms[t]["name"]
        nodes, kids = {}, {}
        for k in keep:
            ps = sorted(nearest(k), key=lambda p: (-self.depth(p), name(p)))
            nodes[k] = {"id": k, "name": name(k), "ns": ASPECT.get(self.terms[k]["ns"], self.terms[k]["ns"]),
                        "shown": k in S, "depth": self.depth(k), "n": len(cover.get(k, ())),
                        "given": given.get(k, k), "via": [], "also": [name(p) for p in ps[1:]],
                        "ref": False, "children": []}
            if ps:
                p = ps[0]
                nodes[k]["via"] = [name(x) for x in sorted(self.ancestors(k) - self.ancestors(p) - {p},
                                                           key=self.depth, reverse=True) if p in self.ancestors(x)]
                kids.setdefault(p, []).append(k)
                if k in S:  # drawn again under its other shown parents
                    for q in ps[1:]:
                        if q in S:
                            kids.setdefault(q, []).append(("ref", k))
        for p, ks in kids.items():
            for k in ks:
                if isinstance(k, tuple):
                    n = dict(nodes[k[1]], ref=True, children=[], via=[], also=[])
                    nodes[p]["children"].append(n)
                else:
                    nodes[p]["children"].append(nodes[k])
        def prune(n, top=False):
            # A context term left with fewer than two branches (its shown terms
            # hang under more specific parents) gives way to what is under it.
            kept = []
            for c in n["children"]:
                kept.extend(prune(c))
            kept.sort(key=lambda c: (c["ref"], c["name"].lower()))
            n["children"] = kept
            if top or n["shown"] or sum(not c["ref"] for c in kept) >= 2:
                return [n]
            for c in kept:
                c["via"] = c["via"] + [n["name"]] + n["via"]
            return kept

        roots = [nodes[r] for r in ROOTS.values() if r in nodes]
        for r in roots:
            prune(r, top=True)
        return {"release": self.release, "roots": roots, "unknown": unknown}


_onto = None
_lock = threading.Lock()
_refreshing = threading.Event()


def obo_path():
    return config_dir() / "go" / "go-basic.obo"


def download(path, timeout=180, opener=None):
    """Fetch go-basic.obo into path (through a temporary file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    err = None
    for url in URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "autodiann-ui"})
            with (opener or urllib.request.urlopen)(req, timeout=timeout) as r, open(tmp, "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            with open(tmp, encoding="utf-8") as f:
                if "format-version" not in f.readline():
                    raise ValueError("not an OBO file")
            os.replace(tmp, path)
            return
        except (OSError, ValueError) as e:
            err = e
    try:
        tmp.unlink()
    except OSError:
        pass
    raise RuntimeError(f"could not download the GO hierarchy ({getattr(err, 'reason', err)})")


def _load(path):
    with open(path, encoding="utf-8") as f:
        return Ontology(parse(f))


def _refresh(path):
    global _onto
    try:
        download(path)
        o = _load(path)
        with _lock:
            _onto = o
    except Exception:  # keep the copy there is
        pass
    finally:
        _refreshing.clear()


def ontology(path=None):
    """The cached ontology, downloading go-basic.obo on first use."""
    global _onto
    path = Path(path) if path else obo_path()
    with _lock:
        if _onto is None:
            if not path.exists():
                download(path)
            _onto = _load(path)
        o = _onto
    try:
        old = time.time() - path.stat().st_mtime > MAX_AGE
    except OSError:
        old = False
    if old and not _refreshing.is_set():
        _refreshing.set()
        threading.Thread(target=_refresh, args=(path,), daemon=True).start()
    return o


def tree(ids, context=True):
    try:
        o = ontology()
    except RuntimeError as e:
        return {"error": str(e)}
    return o.tree([i for i in ids if isinstance(i, str)][:500], context=context)
