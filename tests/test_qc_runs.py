"""Tests for qc_runs.py and the qc_fail email. Run from the repo root:
    python3 -m unittest discover -s tests -p 'test_*.py'
Carryover and backfill tests need pandas and pyarrow (skipped without)."""

import datetime as dt
import io
import json
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import email_notify  # noqa: E402
import qc_runs  # noqa: E402

try:
    import pandas as pd
    import pyarrow  # noqa: F401
    HAVE_PD = True
except ImportError:
    HAVE_PD = False

STATS_HEAD = ("File.Name\tPrecursors.Identified\tProteins.Identified\tTotal.Quantity\tMS1.Signal\t"
              "MS2.Signal\tFWHM.Scans\tFWHM.RT\tMedian.Mass.Acc.MS1\tMedian.Mass.Acc.MS1.Corrected\t"
              "Median.Mass.Acc.MS2\tMedian.Mass.Acc.MS2.Corrected\tNormalisation.Instability\t"
              "Median.RT.Prediction.Acc\tAverage.Peptide.Length\tAverage.Peptide.Charge\t"
              "Average.Missed.Tryptic.Cleavages\n")


def thermo_header(when):
    ticks = int((when - qc_runs._FILETIME_EPOCH).total_seconds() * 1e7)
    return (struct.pack("<H", 0xA101) + "Finnigan".encode("utf-16-le") + b"\0\0"
            + b"\0" * 16 + struct.pack("<I", 66) + struct.pack("<Q", ticks) + b"\0" * 200)


class KindTest(unittest.TestCase):
    def test_patterns(self):
        k = lambda n: qc_runs.kind_of(n, ["HeLa", "std_*_x.raw"], ["Blank-"])  # noqa: E731
        self.assertEqual(k("/d/20261201_HeLa_200ng_01.raw"), "standard")
        self.assertEqual(k("/d/20261201_hela_01.raw"), "standard")
        self.assertEqual(k("/d/Blank-03.raw"), "blank")
        self.assertEqual(k("/d/HeLa_Blank-01.raw"), "blank")  # both: blank
        self.assertEqual(k("/d/std_a_x.raw"), "standard")
        self.assertEqual(k("/d/xstd_a_x.raw"), "sample")  # glob is over the whole name
        self.assertEqual(k("/d/S1.d/"), "sample")

    def test_run_name(self):
        self.assertEqual(qc_runs.run_name("/a/b/S1.raw"), "S1")
        self.assertEqual(qc_runs.run_name("/a/b/S1.d/"), "S1")
        self.assertEqual(qc_runs.run_name("/a/b/S1.mzML"), "S1")


class AcquiredTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_thermo(self):
        when = dt.datetime(2026, 12, 1, 9, 30, 15, tzinfo=dt.timezone.utc)
        p = self.d / "a.raw"
        p.write_bytes(thermo_header(when))
        self.assertEqual(qc_runs.acquired_at(p), ("2026-12-01T09:30:15+00:00", "thermo"))

    def test_thermo_bad_header_falls_back(self):
        p = self.d / "b.raw"
        p.write_bytes(b"x" * 100)
        t, src = qc_runs.acquired_at(p)
        self.assertEqual(src, "file")
        self.assertTrue(t)

    def test_bruker(self):
        d = self.d / "r.d"
        d.mkdir()
        con = sqlite3.connect(d / "analysis.tdf")
        con.execute("CREATE TABLE GlobalMetadata (Key TEXT, Value TEXT)")
        con.execute("INSERT INTO GlobalMetadata VALUES ('AcquisitionDateTime', '2026-11-02T14:05:06.123+01:00')")
        con.commit()
        con.close()
        self.assertEqual(qc_runs.acquired_at(d), ("2026-11-02T14:05:06+01:00", "bruker"))

    def test_mzml(self):
        p = self.d / "m.mzML"
        p.write_text('<mzML><run id="x" defaultInstrumentConfigurationRef="c" '
                     'startTimeStamp="2026-10-01T08:00:00Z"><spectrumList/></run></mzML>')
        self.assertEqual(qc_runs.acquired_at(p), ("2026-10-01T08:00:00+00:00", "mzml"))


class PipelineCase(unittest.TestCase):
    """A fake OUT_DIR with raw files acquired an hour apart."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.raw = self.d / "raw"
        self.raw.mkdir()
        self.out = self.d / "out"
        (self.out / "runs").mkdir(parents=True)
        (self.out / ".autodiann_state").mkdir()
        self.t0 = dt.datetime(2026, 12, 1, 8, tzinfo=dt.timezone.utc)
        self.n = 0
        self.env = {"OUT_DIR": str(self.out), "QVALUE": "0.01", "QC_STANDARDS": "HeLa",
                    "QC_BLANKS": "Blank-", "QC_INTENSITY": "ms1_signal",
                    "QC_STD_MIN_PRECURSORS": "5000", "QC_BLANK_MAX_PRECURSORS": "100",
                    "QC_BLANK_MAX_CARRYOVER": "0.05", "QC_CARRYOVER_TOP_N": "2"}

    def tearDown(self):
        self.tmp.cleanup()

    def rawfile(self, name):
        p = self.raw / name
        p.write_bytes(thermo_header(self.t0 + dt.timedelta(hours=self.n)))
        self.n += 1
        return p

    def batch(self, files, stats, precursors=None, report_dir=None):
        """Write a batch's report.stats.tsv (stats: name -> (prec, prot, ms1))
        and, with pandas, its report.parquet (precursors: name -> {id: qty})."""
        rd = Path(report_dir or self.out / "runs")
        rd.mkdir(parents=True, exist_ok=True)
        lines = [STATS_HEAD]
        for f in files:
            pr, pg, ms1 = stats[f.stem]
            lines.append("%s\t%d\t%d\t1e8\t%g\t2e9\t2\t0.05\t4\t0.3\t2\t0.9\t0.2\t0.02\t10\t2\t0.01\n"
                         % (f, pr, pg, ms1))
        (rd / "report.stats.tsv").write_text("".join(lines))
        if HAVE_PD and precursors is not None:
            recs = [{"Run": f.stem, "Precursor.Id": pid, "Precursor.Quantity": q, "Q.Value": 0.001,
                     "Protein.Group": "" if pid.startswith("nopg") else "P1", "PG.Q.Value": 0.001}
                    for f in files for pid, q in precursors.get(f.stem, {}).items()]
            pd.DataFrame(recs, columns=["Run", "Precursor.Id", "Precursor.Quantity", "Q.Value",
                                        "Protein.Group", "PG.Q.Value"]).to_parquet(rd / "report.parquet")
        lst = self.d / "batch.txt"
        lst.write_text("".join("%s\n" % f for f in files))
        buf = io.StringIO()
        with redirect_stdout(buf):
            qc_runs.cmd_ingest(self.env, lst, rd)
        return [l.split("\t") for l in buf.getvalue().splitlines()]

    def rows(self):
        return qc_runs.read_rows(qc_runs.Paths(self.out))


class IngestTest(PipelineCase):
    def test_counts_and_thresholds(self):
        s1, hela, blank = self.rawfile("S1.raw"), self.rawfile("HeLa_01.raw"), self.rawfile("Blank-01.raw")
        out = self.batch([s1, hela, blank], {"S1": (9000, 1500, 3e9), "HeLa_01": (4000, 900, 2e9),
                                              "Blank-01": (50, 10, 1e7)})
        rows = self.rows()
        self.assertEqual(rows["S1"]["kind"], "sample")
        self.assertEqual(rows["S1"]["status"], "")
        self.assertEqual(rows["HeLa_01"]["status"], "fail")
        self.assertEqual(rows["HeLa_01"]["failures"], "precursors 4,000 < 5,000")
        self.assertEqual(rows["HeLa_01"]["acquired_at"], "2026-12-01T09:00:00+00:00")
        self.assertEqual(rows["Blank-01"]["precursors"], "50")
        self.assertEqual(rows["S1"]["ms1_signal"], "3000000000")
        # Only QC runs are reported; the failure has an alert file.
        self.assertEqual([o[:3] for o in out if o[0] == "fail"], [["fail", "HeLa_01", "standard"]])
        alert = json.loads(Path(out[0][4] if out[0][0] == "fail" else out[1][4]).read_text())
        self.assertEqual(alert["run"], "HeLa_01")
        self.assertEqual(alert["samples_around"][0]["run"], "S1")
        st = json.loads((self.out / "qc" / "status.json").read_text())
        self.assertEqual((st["n_standards"], st["n_blanks"], st["n_failed"]), (1, 1, 1))

    def test_upsert_and_order(self):
        s1 = self.rawfile("S1.raw")
        s2 = self.rawfile("S2.raw")
        self.batch([s2], {"S2": (9000, 1500, 3e9)})
        self.batch([s1], {"S1": (8000, 1400, 3e9)})
        self.batch([s1], {"S1": (8100, 1400, 3e9)})  # re-processed: replaced
        lines = (self.out / "qc" / "runs.tsv").read_text().splitlines()
        self.assertEqual([l.split("\t")[0] for l in lines[1:]], ["S1", "S2"])  # acquisition order
        self.assertEqual(self.rows()["S1"]["precursors"], "8100")

    def test_staged_copy_maps_to_source(self):
        src = self.rawfile("HeLa_01.raw")
        staged = self.out / ".autodiann_state" / "staged" / "a_HeLa_01.raw"
        (self.out / ".autodiann_state" / "staged_map.tsv").write_text("%s\t%s\n" % (staged, src))
        self.batch([staged], {"a_HeLa_01": (6000, 1000, 1e9)})
        r = self.rows()["a_HeLa_01"]
        self.assertEqual((r["path"], r["time_source"], r["status"]), (str(src), "thermo", "pass"))

    @unittest.skipUnless(HAVE_PD, "needs pandas and pyarrow")
    def test_carryover(self):
        s1, s2 = self.rawfile("S1.raw"), self.rawfile("S2.raw")
        b1 = self.rawfile("Blank-01.raw")
        s3 = self.rawfile("S3.raw")
        # In every earlier sample: a, b, c (d only in S1; nopg has no protein group).
        # Means: a 1000, b 100, c 10; top 2 = a, b (sum 1100).
        self.batch([s1, s2], {"S1": (9000, 1, 1), "S2": (9000, 1, 1)},
                   {"S1": {"a": 1500, "b": 100, "c": 10, "d": 1e6, "nopg1": 1e7},
                    "S2": {"a": 500, "b": 100, "c": 10, "nopg1": 1e7}})
        out = self.batch([b1, s3], {"Blank-01": (20, 1, 1), "S3": (9000, 1, 1)},
                         {"Blank-01": {"a": 66, "c": 5, "d": 1e5}, "S3": {"a": 1e9, "b": 1e9}})
        r = self.rows()["Blank-01"]
        self.assertAlmostEqual(float(r["carryover"]), 66 / 1100, places=4)
        self.assertEqual(r["carryover_refs"], "2")  # S3 was acquired after the blank
        self.assertEqual(r["status"], "fail")
        self.assertIn("carryover", r["failures"])
        self.assertEqual(out[0][:2], ["fail", "Blank-01"])

    @unittest.skipUnless(HAVE_PD, "needs pandas and pyarrow")
    def test_carryover_without_earlier_samples(self):
        b1 = self.rawfile("Blank-01.raw")
        self.batch([b1], {"Blank-01": (20, 1, 1)}, {"Blank-01": {"a": 5}})
        r = self.rows()["Blank-01"]
        self.assertEqual((r["carryover"], r["status"]), ("", "pass"))
        self.assertIn("no sample", r["note"])

    def test_no_pandas_note(self):
        b1 = self.rawfile("Blank-01.raw")
        with mock.patch.object(qc_runs, "_deps", return_value=False):
            self.batch([b1], {"Blank-01": (20, 1, 1)})
        self.assertIn("pandas", self.rows()["Blank-01"]["note"])

    def test_standards_own_report_dir(self):
        hela = self.rawfile("HeLa_01.raw")
        self.batch([hela], {"HeLa_01": (7000, 1200, 1e9)}, report_dir=self.out / "qc" / "standards")
        self.assertEqual(self.rows()["HeLa_01"]["status"], "pass")


class SettingsTest(PipelineCase):
    def test_conf_wins_for_qc(self):
        env = self.d / "env.sh"
        env.write_text("OUT_DIR='%s'\nQVALUE='0.01'\nQC_STANDARDS='old'\n" % self.out)
        conf = self.d / "a.conf"
        conf.write_text('OUT_DIR=/elsewhere\nQC_STANDARDS="HeLa QC2"  # comment\nQC_STD_MIN_PRECURSORS=10\n')
        s = qc_runs.load_settings(str(env), str(conf))
        self.assertEqual((s["OUT_DIR"], s["QC_STANDARDS"], s["QC_STD_MIN_PRECURSORS"]),
                         (str(self.out), "HeLa QC2", "10"))
        self.assertEqual(qc_runs.load_settings("", str(conf))["OUT_DIR"], "/elsewhere")

    def test_summary_rechecks(self):
        hela = self.rawfile("HeLa_01.raw")
        self.batch([hela], {"HeLa_01": (4000, 900, 2e9)})
        self.env["QC_STD_MIN_PRECURSORS"] = "3000"
        buf = io.StringIO()
        with redirect_stdout(buf):
            qc_runs.cmd_summary(self.env)
        d = json.loads(buf.getvalue())
        self.assertEqual(d["rows"][0]["status"], "pass")
        self.assertEqual(d["thresholds"]["QC_STD_MIN_PRECURSORS"], 3000)
        self.assertEqual(d["standards"], ["HeLa"])


@unittest.skipUnless(HAVE_PD, "needs pandas and pyarrow")
class BackfillTest(PipelineCase):
    def test_backfill_final(self):
        files = [self.rawfile(n) for n in ("S1.raw", "Blank-01.raw", "HeLa_01.raw")]
        fin = self.out / "final"
        fin.mkdir()
        recs = []
        for f, ids in zip(files, (["a", "b", "c"], ["a"], ["a", "b"])):
            for i in ids:
                recs.append({"Run": f.stem, "Precursor.Id": i, "Precursor.Quantity": 100.0,
                             "Q.Value": 0.001 if i != "c" else 0.5, "Protein.Group": "P" + i,
                             "PG.Q.Value": 0.001})
        pd.DataFrame(recs).to_parquet(fin / "report.parquet")
        (fin / "report.stats.tsv").write_text(STATS_HEAD + "".join(
            "%s\t999\t999\t1\t5e8\t1\t1\t1\t1\t1\t1\t1\t1\t1\t1\t1\t1\n" % f for f in files))
        (fin / "report.log.txt").write_text("diann-linux --reanalyse --f x\n")
        with redirect_stdout(io.StringIO()):
            qc_runs.cmd_backfill(self.env)
        rows = self.rows()
        self.assertEqual(rows["S1"]["precursors"], "2")  # c is above 1% FDR; not the stats' 999
        self.assertEqual(rows["S1"]["ms1_signal"], "500000000")
        self.assertEqual(rows["S1"]["source"], "final (MBR)")
        self.assertEqual(rows["HeLa_01"]["status"], "fail")  # 2 < 5000
        self.assertEqual(rows["Blank-01"]["carryover_refs"], "1")


class EmailTest(unittest.TestCase):
    def test_qc_fail_body(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.json"
            p.write_text(json.dumps({
                "run": "Blank-01", "kind": "blank", "path": "/raw/Blank-01.raw",
                "acquired_at": "2026-12-01T10:00:00+00:00", "time_source": "thermo",
                "failures": ["carryover 0.05 > 0.01"], "metrics": ["precursors", "carryover"],
                "values": {"run": "Blank-01", "precursors": "20", "carryover": "0.05"},
                "previous": [], "samples_around": [{"run": "S1", "precursors": "9000", "carryover": ""}],
                "note": ""}))
            v, run = email_notify.qc_vars(p)
        self.assertEqual(run, "Blank-01")
        self.assertEqual(v["event_label"], "QC fail: blank")
        self.assertIn("carryover 0.05 > 0.01", v["extra_details"])
        self.assertIn("9,000", v["extra_details"])

    def test_sends_qc_fail(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / "env.sh"
            env.write_text("NOTIFY_EMAIL='a@b.c'\nSMTP_HOST='smtp.x'\nSMTP_USER=''\nOUT_DIR='/o/run1'\nRAW_DIR='/raw/run1'\n")
            det = Path(d) / "a.json"
            det.write_text(json.dumps({"run": "HeLa_01", "kind": "standard",
                                       "failures": ["precursors 1 < 2"], "metrics": []}))
            sent = []
            smtp = mock.MagicMock()
            smtp.return_value.__enter__.return_value.send_message = sent.append
            with mock.patch.object(email_notify.smtplib, "SMTP", smtp), \
                    mock.patch.object(sys, "argv", ["x", "--env", str(env), "--event", "qc_fail",
                                                    "--details", str(det)]), \
                    redirect_stdout(io.StringIO()):
                email_notify.main()
        self.assertEqual(sent[0]["Subject"], "autodiann [QC fail: standard]: HeLa_01 (run1)")
        self.assertIn("precursors 1 < 2", sent[0].get_content())


if __name__ == "__main__":
    unittest.main()
