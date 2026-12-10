import io
import unittest
import urllib.error
from unittest import mock

from autodiann_ui import uniprot

ENTRY = {
    "primaryAccession": "P60709", "uniProtkbId": "ACTB_HUMAN",
    "entryType": "UniProtKB reviewed (Swiss-Prot)",
    "proteinDescription": {"recommendedName": {"fullName": {"value": "Actin, cytoplasmic 1"}}},
    "organism": {"scientificName": "Homo sapiens"},
    "genes": [{"geneName": {"value": "ACTB"}, "synonyms": [{"value": "BAC"}]}],
    "sequence": {"length": 375},
    "comments": [
        {"commentType": "FUNCTION", "texts": [{"value": "Actin is a highly conserved protein."}]},
        {"commentType": "SUBCELLULAR LOCATION", "subcellularLocations": [
            {"location": {"value": "Cytoplasm"}}, {"location": {"value": "Cytoplasm"}},
            {"location": {"value": "Nucleus"}}]}],
    "uniProtKBCrossReferences": [
        {"database": "GO", "id": "GO:0005737", "properties": [
            {"key": "GoTerm", "value": "C:cytoplasm"}, {"key": "GoEvidenceType", "value": "IDA:UniProtKB"}]},
        {"database": "PDB", "id": "1ABC"}],
    "keywords": [{"name": "ATP-binding"}],
}


class UniProtTest(unittest.TestCase):
    def setUp(self):
        uniprot._cache.clear()

    def test_accession(self):
        self.assertEqual(uniprot.accession("sp|P60709|ACTB_HUMAN"), "P60709")
        self.assertEqual(uniprot.accession("A0A024R161-2"), "A0A024R161-2")
        self.assertEqual(uniprot.accession("ACTB_HUMAN"), "ACTB_HUMAN")
        self.assertEqual(uniprot.accession("rm -rf /"), "")
        self.assertEqual(uniprot.accession("../P60709"), "")

    def test_simplify(self):
        e = uniprot.simplify(ENTRY)
        self.assertEqual((e["name"], e["organism"], e["gene"], e["length"], e["reviewed"]),
                         ("Actin, cytoplasmic 1", "Homo sapiens", "ACTB", 375, True))
        self.assertEqual(e["synonyms"], ["BAC"])
        self.assertEqual(e["location"], ["Cytoplasm", "Nucleus"])
        self.assertEqual(e["go"], [{"id": "GO:0005737", "aspect": "cellular component",
                                    "term": "cytoplasm", "evidence": "IDA"}])
        self.assertEqual(e["url"], "https://www.uniprot.org/uniprotkb/P60709/entry")
        self.assertFalse(uniprot.simplify({"entryType": "UniProtKB unreviewed (TrEMBL)"})["reviewed"])

    def test_entry_cached_and_errors(self):
        calls = []
        fetch = lambda acc: calls.append(acc) or ENTRY  # noqa: E731
        self.assertEqual(uniprot.entry("P60709", fetch=fetch)["gene"], "ACTB")
        self.assertEqual(uniprot.entry("P60709", fetch=fetch)["gene"], "ACTB")
        self.assertEqual(calls, ["P60709"])
        self.assertIn("error", uniprot.entry("not an id"))

        def gone(acc):
            raise urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO())
        self.assertEqual(uniprot.entry("Q99999", fetch=gone), {"error": "not in UniProt"})

        def offline(acc):
            raise urllib.error.URLError("no network")
        res = uniprot.entry("Q11111", fetch=offline)
        self.assertIn("could not reach UniProt", res["error"])
        self.assertNotIn("Q11111", uniprot._cache)  # tried again next time

    def test_route(self):
        from autodiann_ui import server
        with mock.patch.object(uniprot, "entry", return_value={"gene": "ACTB"}) as m:
            fn = next(f for meth, rx, f in server.ROUTES if meth == "GET" and rx.match("/api/uniprot"))
            self.assertEqual(fn(None, {}, {"acc": ["P60709"]}), {"gene": "ACTB"})
            m.assert_called_once_with("P60709")


if __name__ == "__main__":
    unittest.main()
