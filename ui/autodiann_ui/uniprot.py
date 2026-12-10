"""One UniProt entry, simplified for the protein panel of the analysis tab:
name, organism, gene, function, location, GO terms and keywords. Read from
rest.uniprot.org by the app (not the cluster, which may have no internet),
kept in memory for the session."""

import json
import re
import threading
import urllib.error
import urllib.request

URL = "https://rest.uniprot.org/uniprotkb/{acc}.json"
ENTRY = "https://www.uniprot.org/uniprotkb/{acc}/entry"
# UniProt accessions (with an isoform suffix) and entry names (ACTB_HUMAN).
ACC = re.compile(r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-\d+)?$")
NAME = re.compile(r"^[A-Z0-9]{1,10}_[A-Z0-9]{1,5}$")
ASPECT = {"C": "cellular component", "F": "molecular function", "P": "biological process"}

_cache = {}
_lock = threading.Lock()


def accession(text):
    """The UniProt accession or entry name in text ("sp|P60709|ACTB_HUMAN",
    "P60709-2", "ACTB_HUMAN"), or ""."""
    for tok in re.split(r"[|\s]+", (text or "").strip()):
        if ACC.match(tok) or NAME.match(tok):
            return tok
    return ""


def simplify(d):
    """The fields the panel shows, from a UniProt JSON entry."""
    desc = d.get("proteinDescription") or {}
    rec = (desc.get("recommendedName") or {}).get("fullName") or {}
    if not rec:
        sub = desc.get("submissionNames") or [{}]
        rec = sub[0].get("fullName") or {}
    genes = d.get("genes") or []
    comments = d.get("comments") or []
    func = [t.get("value", "") for c in comments if c.get("commentType") == "FUNCTION"
            for t in c.get("texts") or []]
    loc = []
    for c in comments:
        if c.get("commentType") == "SUBCELLULAR LOCATION":
            for s in c.get("subcellularLocations") or []:
                v = (s.get("location") or {}).get("value")
                if v and v not in loc:
                    loc.append(v)
    go = []
    for x in d.get("uniProtKBCrossReferences") or []:
        if x.get("database") != "GO":
            continue
        props = {p.get("key"): p.get("value", "") for p in x.get("properties") or []}
        term = props.get("GoTerm", "")
        aspect, _, name = term.partition(":")
        go.append({"id": x.get("id", ""), "aspect": ASPECT.get(aspect, aspect), "term": name or term,
                   "evidence": props.get("GoEvidenceType", "").split(":")[0]})
    acc = d.get("primaryAccession", "")
    return {
        "accession": acc,
        "entry": d.get("uniProtkbId", ""),
        "reviewed": "reviewed" in (d.get("entryType") or "").lower() and "unreviewed" not in (d.get("entryType") or "").lower(),
        "name": rec.get("value", ""),
        "organism": (d.get("organism") or {}).get("scientificName", ""),
        "gene": ((genes[0].get("geneName") or {}).get("value", "") if genes else ""),
        "synonyms": [s.get("value", "") for g in genes[:1] for s in g.get("synonyms") or []],
        "length": (d.get("sequence") or {}).get("length"),
        "function": func,
        "location": loc,
        "go": go,
        "keywords": [k.get("name", "") for k in d.get("keywords") or []],
        "url": ENTRY.format(acc=acc),
    }


def entry(text, timeout=12, fetch=None):
    """The simplified entry for an accession (cached), or {"error": ...}."""
    acc = accession(text)
    if not acc:
        return {"error": f"{text!r} is not a UniProt accession"}
    with _lock:
        if acc in _cache:
            return _cache[acc]
    try:
        if fetch:
            data = fetch(acc)
        else:
            req = urllib.request.Request(URL.format(acc=acc), headers={
                "User-Agent": "autodiann-ui", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        res = simplify(data)
    except urllib.error.HTTPError as e:
        res = {"error": "not in UniProt" if e.code in (400, 404) else f"UniProt answered {e.code}"}
        if e.code >= 500:
            return res
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"error": f"could not reach UniProt ({getattr(e, 'reason', e)})"}
    with _lock:
        _cache[acc] = res
    return res
