import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autodiann_ui import goterms

OBO = """format-version: 1.2
data-version: releases/2026-11-01
ontology: go

[Term]
id: GO:0008150
name: biological_process
namespace: biological_process

[Term]
id: GO:0000001
name: cellular process
namespace: biological_process
is_a: GO:0008150 ! biological_process

[Term]
id: GO:0000002
name: metabolic process
namespace: biological_process
alt_id: GO:0000099
is_a: GO:0000001 ! cellular process

[Term]
id: GO:0000003
name: protein metabolic process
namespace: biological_process
is_a: GO:0000002 ! metabolic process

[Term]
id: GO:0000004
name: lipid metabolic process
namespace: biological_process
is_a: GO:0000002 ! metabolic process

[Term]
id: GO:0000005
name: lipoprotein metabolic process
namespace: biological_process
is_a: GO:0000003 ! protein metabolic process
relationship: part_of GO:0000004 ! lipid metabolic process

[Term]
id: GO:0000006
name: regulation of metabolic process
namespace: biological_process
relationship: regulates GO:0000002 ! metabolic process
is_a: GO:0008150

[Term]
id: GO:0000007
name: old term
namespace: biological_process
is_obsolete: true

[Term]
id: GO:0000008
name: obsolete lipid process
namespace: biological_process
is_obsolete: true
replaced_by: GO:0000004

[Term]
id: GO:0005575
name: cellular_component
namespace: cellular_component

[Term]
id: GO:0005737
name: cytoplasm
namespace: cellular_component
is_a: GO:0005575

[Typedef]
id: part_of
name: part of
"""


def onto():
    return goterms.Ontology(goterms.parse(io.StringIO(OBO)))


def find(nodes, tid):
    for n in nodes:
        if n["id"] == tid and not n["ref"]:
            return n
        got = find(n["children"], tid)
        if got:
            return got
    return None


class ParseTest(unittest.TestCase):
    def test_parse(self):
        p = goterms.parse(io.StringIO(OBO))
        self.assertEqual(p["release"], "2026-11-01")
        self.assertNotIn("part_of", p["terms"])  # a Typedef, not a term
        self.assertEqual(p["terms"]["GO:0000005"]["parents"], ["GO:0000003", "GO:0000004"])
        self.assertEqual(p["terms"]["GO:0000006"]["parents"], ["GO:0008150"])  # regulates is not nesting
        self.assertEqual(p["alt"], {"GO:0000099": "GO:0000002"})

    def test_ancestors_depth(self):
        o = onto()
        self.assertEqual(o.ancestors("GO:0000005"), {"GO:0000003", "GO:0000004", "GO:0000002", "GO:0000001", "GO:0008150"})
        self.assertEqual(o.depth("GO:0008150"), 0)
        self.assertEqual(o.depth("GO:0000005"), 4)
        self.assertEqual(o.resolve("GO:0000099"), "GO:0000002")
        self.assertIsNone(o.resolve("GO:0000007"))
        self.assertEqual(o.resolve("GO:0000008"), "GO:0000004")
        self.assertIsNone(o.resolve("KEGG:hsa00010"))


class TreeTest(unittest.TestCase):
    def tearDown(self):
        # Every joining (context) term below a root joins two or more branches.
        def check(n, top):
            if not top and not n["shown"]:
                self.assertGreaterEqual(sum(not c["ref"] for c in n["children"]), 2, n["name"])
            for c in n["children"]:
                check(c, False)
        for t in getattr(self, "trees", []):
            for r in t["roots"]:
                check(r, True)

    def tree(self, *a, **k):
        t = onto().tree(*a, **k)
        self.trees = getattr(self, "trees", []) + [t]
        return t

    def test_context_term_left_without_branches_goes(self):
        o = onto()
        # metabolic process joins both, but lipoprotein hangs under protein
        # metabolic process and lipid metabolic process: shown, so kept.
        t = o.tree(["GO:0000005", "GO:0000001"])
        self.assertEqual([c["id"] for c in find(t["roots"], "GO:0000001")["children"]], ["GO:0000005"])
        self.assertEqual(find(t["roots"], "GO:0000005")["via"][-1], "metabolic process")
    def test_siblings_join_at_context_term(self):
        t = self.tree(["GO:0000003", "GO:0000004"])
        self.assertEqual([r["id"] for r in t["roots"]], ["GO:0008150"])
        root = t["roots"][0]
        self.assertEqual([c["id"] for c in root["children"]], ["GO:0000002"])
        mp = root["children"][0]
        self.assertFalse(mp["shown"])
        self.assertEqual(mp["via"], ["cellular process"])
        self.assertEqual(sorted(c["id"] for c in mp["children"]), ["GO:0000003", "GO:0000004"])
        self.assertEqual(mp["n"], 2)

    def test_no_context(self):
        t = self.tree(["GO:0000003", "GO:0000004"], context=False)
        self.assertEqual(sorted(c["id"] for c in t["roots"][0]["children"]), ["GO:0000003", "GO:0000004"])
        self.assertEqual(find(t["roots"], "GO:0000003")["via"], ["metabolic process", "cellular process"])

    def test_shown_parent_and_two_parents(self):
        t = self.tree(["GO:0000005", "GO:0000003", "GO:0000004", "GO:0000099"])
        mp = find(t["roots"], "GO:0000002")
        self.assertTrue(mp["shown"])
        self.assertEqual(mp["given"], "GO:0000099")
        # No context term: metabolic process (shown) already covers both branches.
        self.assertEqual([c["id"] for c in t["roots"][0]["children"]], ["GO:0000002"])
        lipo = find(t["roots"], "GO:0000005")
        self.assertEqual(lipo["via"], [])
        self.assertEqual(len(lipo["also"]), 1)
        refs = [c for n in mp["children"] for c in n["children"] if c["ref"]]
        self.assertEqual([r["id"] for r in refs], ["GO:0000005"])

    def test_unknown_and_namespaces(self):
        t = self.tree(["GO:0005737", "GO:0000007", "KEGG:1", "GO:0000003", "GO:0000003"])
        self.assertEqual([r["id"] for r in t["roots"]], ["GO:0008150", "GO:0005575"])
        self.assertEqual(t["unknown"], ["GO:0000007", "KEGG:1"])
        self.assertEqual(t["roots"][1]["children"][0]["name"], "cytoplasm")


class CacheTest(unittest.TestCase):
    def setUp(self):
        goterms._onto = None

    def tearDown(self):
        goterms._onto = None

    def test_download_once(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "go" / "go-basic.obo"
            calls = []

            def opener(req, timeout):
                calls.append(req.full_url)
                return io.BytesIO(OBO.encode())
            with mock.patch.object(goterms.urllib.request, "urlopen", opener):
                o = goterms.ontology(path)
                self.assertEqual(o.release, "2026-11-01")
                goterms.ontology(path)
            self.assertEqual(len(calls), 1)
            self.assertTrue(path.exists())

    def test_download_failure(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "go-basic.obo"

            def opener(req, timeout):
                return io.BytesIO(b"<html>nope</html>")
            with self.assertRaises(RuntimeError):
                goterms.download(path, opener=opener)
            self.assertFalse(path.exists())
            self.assertFalse(path.with_name("go-basic.obo.part").exists())


if __name__ == "__main__":
    unittest.main()
