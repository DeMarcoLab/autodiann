"""Tests for raw-data inspection (autodiann_ui.inspect, cluster/inspect_tool.py).

alpharaw itself is not run: the test writes HDF files in alpharaw's layout
with a synthetic peptide eluting at a known time, runs the generated index job
script with bash, and drives the lookups through the server over the local
shell (fake sbatch/squeue/srun/scancel). Needs a python with numpy, h5py,
pandas and pyarrow (e.g. the alphaviz env). Run from ui/:

    python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from autodiann_ui import inspect
from autodiann_ui.server import App, make_server
from autodiann_ui.ssh import LocalShell
from autodiann_ui.store import Store

TOOL = Path(inspect.__file__).resolve().parent / "cluster" / "inspect_tool.py"


def python_with(*modules):
    candidates = [sys.executable, str(Path.home() / "anaconda3/envs/alphaviz/bin/python"),
                  str(Path.home() / "anaconda3/envs/nysbc/bin/python"), shutil.which("python3")]
    for py in filter(None, candidates):
        if Path(py).exists() and subprocess.run(
                [py, "-c", "import " + ",".join(modules)], capture_output=True).returncode == 0:
            return py
    return None


PY = python_with("numpy", "h5py", "pandas", "pyarrow")

# Writes alpharaw-layout HDF files and a DIA-NN-like report.parquet.
# argv: tool_dir cache_raw_dir report_path
BUILD = r'''
import sys, json
sys.path.insert(0, sys.argv[1])
import numpy as np, h5py, pandas as pd
import inspect_tool as t

rng = np.random.default_rng(1)
PEP, Z = "PEPTIDEC(UniMod:4)K", 2
mz = t.precursor_mz(PEP, Z)
ions, _ = t.fragments(PEP, Z)

def write(path, apex):
    rts, lvl, lo, hi, starts, stops, pm, pk = [], [], [], [], [], [], [], []
    peaks_mz, peaks_i = [], []
    n = 0
    for c in range(600):
        rt = c * 0.02
        g = np.exp(-0.5 * ((rt - apex) / 0.05) ** 2)
        for kind, w in (("ms1", None), ("ms2", (400.0, 500.0)), ("ms2", (500.0, 600.0))):
            noise = list(rng.uniform(150, 1500, 30))
            ni = list(rng.uniform(100, 1000, 30))
            if kind == "ms1":
                sig = [mz + k * t.C13 / Z for k in range(3)]
                si = [1e6 * g * a for a in (1.0, 0.5, 0.15)]
                rts.append(rt); lvl.append(1); lo.append(-1.0); hi.append(-1.0)
            else:
                inside = w[0] <= mz <= w[1]
                sig = [m for _, _, m in ions] if inside else []
                si = [2e5 * g * (1 + (j % 4)) for j in range(len(sig))]
                rts.append(rt); lvl.append(2); lo.append(w[0]); hi.append(w[1])
            ms = np.array(noise + sig); ins = np.array(ni + si)
            o = np.argsort(ms)
            starts.append(n); n += len(ms); stops.append(n)
            peaks_mz.append(ms[o]); peaks_i.append(ins[o])
    with h5py.File(path, "w") as f:
        s = f.create_group("ms_data/spectrum_df")
        s["rt"] = np.array(rts); s["ms_level"] = np.array(lvl, dtype=np.int8)
        s["isolation_lower_mz"] = np.array(lo); s["isolation_upper_mz"] = np.array(hi)
        s["peak_start_idx"] = np.array(starts); s["peak_stop_idx"] = np.array(stops)
        p = f.create_group("ms_data/peak_df")
        p["mz"] = np.concatenate(peaks_mz).astype(np.float32)
        p["intensity"] = np.concatenate(peaks_i).astype(np.float32)
        g = f.create_group("adui")
        ms1 = np.array(lvl) == 1
        g["ms1_rt"] = np.array(rts)[ms1]
        g["tic"] = np.array([pi.sum() for pi, l in zip(peaks_i, lvl) if l == 1])
        g["bpc"] = np.array([pi.max() for pi, l in zip(peaks_i, lvl) if l == 1])
        g.attrs["raw"] = path

raw_dir, report = sys.argv[2], sys.argv[3]
write(raw_dir + "/runA.hdf", 5.0)
write(raw_dir + "/dirX__runB.hdf", 5.3)
rows = []
for run, apex in (("runA", 5.0), ("dirX__runB", 5.3), ("runC", 5.1)):
    rows.append({"Run": run, "Precursor.Id": PEP + str(Z), "Modified.Sequence": PEP,
                 "Stripped.Sequence": "PEPTIDECK", "Precursor.Charge": Z, "Precursor.Mz": mz,
                 "Protein.Group": "P12345", "Protein.Ids": "P12345", "Protein.Names": "PROT1_HUMAN",
                 "Genes": "GENE1", "RT": apex,
                 "RT.Start": apex - 0.1, "RT.Stop": apex + 0.1, "Q.Value": 0.001, "Global.Q.Value": 0.0005,
                 "Precursor.Quantity": 1e6, "Precursor.Normalised": 1.1e6, "Predicted.RT": apex + 0.05,
                 "PG.MaxLFQ": {"runA": 2e6, "dirX__runB": 3e6, "runC": 4e6}[run], "PG.Q.Value": 0.002,
                 "Global.PG.Q.Value": 0.001})
    rows.append({"Run": run, "Precursor.Id": "AAAAK1", "Modified.Sequence": "AAAAK",
                 "Stripped.Sequence": "AAAAK", "Precursor.Charge": 1, "Precursor.Mz": t.precursor_mz("AAAAK", 1),
                 "Protein.Group": "Q99999", "Protein.Ids": "Q99999", "Protein.Names": "OTHER_HUMAN",
                 "Genes": "OTHER", "RT": 2.0,
                 "RT.Start": 1.9, "RT.Stop": 2.1, "Q.Value": 0.005, "Global.Q.Value": 0.004,
                 "Precursor.Quantity": 5e4, "Precursor.Normalised": 5e4, "Predicted.RT": 2.0,
                 "PG.MaxLFQ": 5e4, "PG.Q.Value": 0.006, "Global.PG.Q.Value": 0.005})
pd.DataFrame(rows).to_parquet(report, index=False)
print(json.dumps({"mz": mz, "ions": [i[0] for i in ions]}))
'''


class FragmentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not python_with("numpy"):
            raise unittest.SkipTest("no python with numpy")

    def run_py(self, code):
        py = python_with("numpy")
        r = subprocess.run([py, "-c", f"import sys; sys.path.insert(0, {str(TOOL.parent)!r}); "
                                      "import inspect_tool as t, json; " + code],
                           capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def test_masses(self):
        # Reference values from pyteomics (carbamidomethyl C, oxidised M).
        r = self.run_py("ions, _ = t.fragments('AAC(UniMod:4)LM(UniMod:35)PK', 2); "
                        "print(json.dumps({'ions': {l: m for l, _, m in ions}, "
                        "'prec': t.precursor_mz('AAC(UniMod:4)LM(UniMod:35)PK', 2)}))")
        for label, mz in {"b3": 303.11215, "b5": 563.23162, "y2": 244.16557, "y4": 504.28503}.items():
            self.assertAlmostEqual(r["ions"][label], mz, places=4)
        self.assertAlmostEqual(r["prec"], 403.69859, places=4)

    def test_unknown_mod_from_precursor_mz(self):
        r = self.run_py("pm = t.precursor_mz('AAC(UniMod:4)LMPK', 2); "
                        "ions, shift = t.fragments('AAC(SILAC-X)LMPK', 2, prec_mz=pm); "
                        "known, _ = t.fragments('AAC(UniMod:4)LMPK', 2); "
                        "print(json.dumps({'shift': shift, 'same': [round(a[2], 4) for a in ions] == [round(a[2], 4) for a in known]}))")
        self.assertAlmostEqual(r["shift"], 57.021464, places=3)
        self.assertTrue(r["same"])

    def test_charge_3_adds_doubly_charged_fragments(self):
        r = self.run_py("ions, _ = t.fragments('PEPTIDEK', 3); print(json.dumps([l for l, _, _ in ions]))")
        self.assertTrue(any(l.endswith("++") for l in r))


@unittest.skipUnless(PY, "no python with numpy, h5py, pandas and pyarrow")
class InspectEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-inspect-"))
        env = cls.tmp / "env"
        (env / "bin").mkdir(parents=True)
        os.symlink(PY, env / "bin" / "python")
        cls.out = cls.tmp / "diann"
        state = cls.out / ".autodiann_state"
        state.mkdir(parents=True)
        raws = cls.tmp / "raw"
        (raws / "dirX").mkdir(parents=True)
        (raws / "runA.raw").write_text("x")
        (raws / "dirX" / "runB.raw").write_text("x")
        (raws / "runC.d").mkdir()
        staged = f"{state}/staged/dirX__runB.raw"
        (state / "processed_files.txt").write_text(f"{raws}/runA.raw\n{staged}\n{raws}/runC.d\n")
        (state / "staged_map.tsv").write_text(f"{staged}\t{raws}/dirX/runB.raw\n")
        cls.report = cls.out / "final" / "report.parquet"
        cls.report.parent.mkdir()
        cls.report.write_text("placeholder")

        stubs = cls.tmp / "stubs"
        stubs.mkdir()
        for name, body in {
            "sbatch": '#!/bin/bash\necho "$PWD $@" >> "$STUB_DIR/sbatch.log"\n'
                      'n=$(( $(cat "$STUB_DIR/n" 2>/dev/null || echo 554) + 1 ))\n'
                      'echo $n > "$STUB_DIR/n"; echo "$n;c"\n',
            "squeue": '#!/bin/bash\ncat "$STUB_DIR/queue.txt" 2>/dev/null\nexit 0\n',
            "scancel": '#!/bin/bash\necho "$@" >> "$STUB_DIR/scancel.log"\n',
            "srun": '#!/bin/bash\necho "$@" >> "$STUB_DIR/srun.log"\n'
                    'while [[ "$1" == --* ]]; do shift; done\nexec "$@"\n',
        }.items():
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        cls.stubs = stubs
        cls.old_env = dict(os.environ)
        os.environ["PATH"] = f"{stubs}:{os.environ['PATH']}"
        os.environ["STUB_DIR"] = str(stubs)

        cls.store = Store(cls.tmp / "state.json")
        cls.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                               "inspect_env": str(env)})
        cls.rec = cls.store.add_run("t", str(cls.tmp / "autodiann.conf"), str(cls.out))
        cls.app = App(cls.store, connection_factory=LocalShell)
        cls.server = make_server(cls.app, 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.environ.clear()
        os.environ.update(cls.old_env)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def api(self, method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{self.port}",
                     "X-Token": self.store.data["token"]})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def query(self, **body):
        return self.api("POST", f"/api/inspect/{self.rec['id']}/query", body)

    def test_flow(self):
        rid = self.rec["id"]
        cache = self.out / "inspect"

        # Before anything is converted: sources resolved through the staged map.
        code, st = self.api("GET", f"/api/inspect/{rid}")
        self.assertEqual(code, 200, st)
        by_run = {s["run"]: s for s in st["sources"]}
        self.assertEqual(by_run["dirX__runB"]["raw"], str(self.tmp / "raw" / "dirX" / "runB.raw"))
        self.assertEqual({k: s["state"] for k, s in by_run.items()},
                         {"runA": "missing", "dirX__runB": "missing", "runC": "unsupported"})
        self.assertFalse(st["index"] or st["active"])

        # Prepare: scripts written, two files to convert, array + dependent index job.
        code, res = self.api("POST", f"/api/inspect/{rid}/prepare",
                             {"resources": {"partition": "preempt", "parallel": "4"}})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["converting"], 2)
        calls = (self.stubs / "sbatch.log").read_text()
        self.assertIn("--array=1-2%4 convert.sh", calls)
        self.assertIn("--dependency=afterany:555 index.sh", calls)
        todo = (cache / "todo.tsv").read_text().splitlines()
        self.assertEqual(sorted(ln.split("\t")[0] for ln in todo), ["dirX__runB", "runA"])
        self.assertIn("#SBATCH --partition=preempt", (cache / "convert.sh").read_text())
        self.assertIn("--tol 20.0", (cache / "index.sh").read_text())
        self.assertEqual((cache / "inspect_tool.py").read_text(), TOOL.read_text())
        self.assertEqual(self.store.run(rid)["inspect_resources"]["partition"], "preempt")

        # While jobs are queued a second prepare is refused; cancel uses their ids.
        self.assertEqual(res["jobs"], {"convert": "555", "index": "556"})
        (self.stubs / "queue.txt").write_text("555 PENDING\n555 RUNNING\n556 PENDING\n")
        code, st = self.api("GET", f"/api/inspect/{rid}")
        self.assertTrue(st["active"])
        self.assertEqual(st["jobs"], [{"kind": "convert", "id": "555", "running": 1, "pending": 1},
                                      {"kind": "index", "id": "556", "running": 0, "pending": 1}])
        code, res = self.api("POST", f"/api/inspect/{rid}/prepare", {})
        self.assertEqual(code, 502)
        self.assertIn("still running", res["error"])
        self.api("POST", f"/api/inspect/{rid}/cancel")
        self.assertEqual((self.stubs / "scancel.log").read_text().split(), ["555", "556"])
        (self.stubs / "queue.txt").unlink()

        # "Run" the jobs: synthetic HDFs stand in for alpharaw, the index job script runs for real.
        built = subprocess.run([PY, "-c", BUILD, str(TOOL.parent), str(cache / "raw"), str(self.report)],
                               capture_output=True, text=True)
        self.assertEqual(built.returncode, 0, built.stderr)
        r = subprocess.run(["bash", str(cache / "index.sh")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        code, st = self.api("GET", f"/api/inspect/{rid}")
        self.assertEqual(st["counts"], {"ok": 2, "unsupported": 1})
        self.assertTrue(st["index"] and st["qc"] and not st["index_stale"])

        code, qc = self.api("GET", f"/api/inspect/{rid}/qc")
        runs = {r["run"]: r for r in qc["runs"]}
        self.assertEqual(runs["runA"]["precursors"], 2)
        self.assertEqual((runs["runA"]["windows"], runs["runA"]["window_mz"]), (2, [400.0, 600.0]))
        self.assertEqual(runs["runA"]["median_abs_drt_min"], 0.025)  # median of 0.05 and 0
        self.assertIn("trace", runs["runA"])
        self.assertEqual(qc["protein_groups"], 2)
        self.assertIsNone(runs["runC"]["median_frag_cov"])  # not converted
        self.assertNotIn("trace", runs["runC"])  # in the report, not converted

        # Lookups.
        code, s = self.query(op="search", term="peptidec")
        self.assertEqual(code, 200, s)
        self.assertEqual([r["modseq"] for r in s["rows"]], ["PEPTIDEC(UniMod:4)K"])
        prec = s["rows"][0]["id"]
        self.assertEqual(s["rows"][0]["frag_cov"], 1.0)  # every bond explained in runA and runB
        self.assertEqual(s["rows"][0]["global_q"], 0.0005)
        code, s = self.query(op="search", term="")
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["rows"][0]["id"], prec)  # most intense first
        other = s["rows"][1]
        self.assertLess(other["frag_cov"], 0.5)  # its fragments are not in the spectra

        # Protein groups: search, per-run values, and precursors restricted to one.
        code, pr = self.query(op="proteins", term="prot1")
        self.assertEqual(code, 200, pr)
        self.assertEqual([r["id"] for r in pr["rows"]], ["P12345"])
        row = pr["rows"][0]
        self.assertEqual((row["genes"], row["n_prec"], row["n_runs"], row["best_q"], row["med_quant"]),
                         ("GENE1", 1, 3, 0.002, 3e6))
        self.assertEqual(row["frag_cov"], 1.0)
        code, one = self.query(op="protein", protein="P12345")
        by = {r["run"]: r for r in one["runs"]}
        self.assertEqual((by["runA"]["quant"], by["runA"]["precursors"], by["runA"]["frag_cov"]), (2e6, 1, 1.0))
        self.assertIsNone(by["runC"]["frag_cov"])
        code, s = self.query(op="search", term="", protein="Q99999")
        self.assertEqual([r["id"] for r in s["rows"]], ["AAAAK1"])
        code, err = self.query(op="search", term="", protein="NOPE")
        self.assertEqual(code, 400)

        code, pc = self.query(op="precursor", precursor=prec)
        self.assertEqual(code, 200, pc)
        by = {r["run"]: r for r in pc["runs"]}
        self.assertEqual(by["runA"]["frag_cov"], 1.0)
        self.assertGreaterEqual(by["runA"]["frag_n"], 8)
        self.assertEqual(by["runA"]["norm"], 1.1e6)
        self.assertTrue(by["runC"]["detected"])
        self.assertIsNone(by["runC"]["frag_cov"])
        self.assertEqual(pc["precursor"]["residues"], ["P", "E", "P", "T", "I", "D", "E", "C(UniMod:4)", "K"])

        code, x = self.query(op="xic", precursor=prec, run="runA", tol=10)
        self.assertEqual(code, 200, x)
        self.assertTrue(x["detected"])
        lo, hi = x["window"]
        self.assertTrue(lo <= x["precursor"]["mz"] <= hi and hi - lo == 100, x["window"])
        top = [f for f in x["fragments"]["series"] if f["top"]]
        self.assertEqual(len(top), 6)
        self.assertGreater(len(x["fragments"]["series"]), 6)  # every ion, for the fragment table
        self.assertTrue(all(f["corr"] > 0.9 and f["area"] > 0 for f in x["fragments"]["series"]))
        for series in top + x["ms1"]["series"][:1]:
            apex = x["fragments"]["rt"][series["y"].index(max(series["y"]))] if series in top \
                else x["ms1"]["rt"][series["y"].index(max(series["y"]))]
            self.assertAlmostEqual(apex, 5.0, delta=0.03)
        spec = x["spectrum"]
        self.assertAlmostEqual(spec["rt"], 5.0, delta=0.02)
        self.assertGreaterEqual(len(spec["annotations"]), 8)
        self.assertTrue(all(abs(a["ppm"]) <= 10 for a in spec["annotations"]))

        code, sp = self.query(op="spectrum", precursor=prec, run="dirX__runB", rt=5.3)
        self.assertEqual(code, 200, sp)
        self.assertAlmostEqual(sp["rt"], 5.3, delta=0.02)

        code, err = self.query(op="xic", precursor=prec, run="runC")
        self.assertEqual(code, 400)
        self.assertIn("not been converted", err["error"])

        code, cmp_ = self.query(op="compare", precursor=prec)
        self.assertEqual(code, 200, cmp_)
        self.assertIn("--partition=preempt", (self.stubs / "srun.log").read_text())
        by = {r["run"]: r for r in cmp_["runs"]}
        self.assertTrue(by["runC"]["missing"])
        b = by["dirX__runB"]
        self.assertAlmostEqual(b["x"][b["y"].index(max(b["y"]))], 5.3, delta=0.03)
        self.assertEqual(len(cmp_["fragments"]), 6)

        # A newer report marks the index stale.
        os.utime(self.report, None)
        future = (cache / "index.h5").stat().st_mtime + 10
        os.utime(self.report, (future, future))
        code, st = self.api("GET", f"/api/inspect/{rid}")
        self.assertTrue(st["index_stale"])


    def test_scheduled_after_run(self):
        # Scheduled from the run form: scripts written now; autodiann runs the
        # on_done follow-up, which submits as Prepare does.
        from autodiann_ui.server import _schedule_follow_ups
        rec = self.store.run(self.rec["id"])
        res = _schedule_follow_ups(self.app, rec, {"inspect": True}, {})
        self.assertEqual(res, {"inspect": ""})
        self.assertTrue(self.store.run(rec["id"])["auto_inspect"])
        hook = self.out / ".autodiann_state" / "on_done" / "inspect.sh"
        log = self.stubs / "sbatch.log"
        log.write_text("")
        r = subprocess.run(["bash", str(hook)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("index.sh", log.read_text())

    def test_live_follow_up(self):
        # After each interim report: new files converted and the interim
        # report indexed; skipped while earlier inspection jobs are queued.
        # At the end, a run with jobs still queued resubmits after them.
        from autodiann_ui.server import _schedule_follow_ups
        rid = self.rec["id"]
        rec = self.store.run(rid)
        self.assertEqual(_schedule_follow_ups(self.app, rec, {"inspect": True}, {}), {"inspect": ""})
        state = self.out / ".autodiann_state"
        live, done = state / "on_interim" / "inspect.sh", state / "on_done" / "inspect.sh"
        self.assertTrue(live.exists())
        interim = self.out / "interim" / "report.parquet"
        interim.parent.mkdir(exist_ok=True)
        interim.write_text("placeholder")
        log, queue = self.stubs / "sbatch.log", self.stubs / "queue.txt"
        try:
            # The Inspect page falls back to the interim report until the final one exists.
            hidden = self.report.with_name("hidden.parquet")
            self.report.rename(hidden)
            try:
                code, st = self.api("GET", f"/api/inspect/{rid}")
            finally:
                hidden.rename(self.report)
            self.assertEqual((st["report"], st["interim"], st["report_exists"]),
                             (str(interim), True, True))

            log.write_text("")
            r = subprocess.run(["bash", str(live)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(f"index.sh {interim}", log.read_text())

            jobs = (self.out / "inspect" / "jobs.txt").read_text().split()[1::2]
            queue.write_text("".join(f"{j} PENDING\n" for j in jobs))
            log.write_text("")
            r = subprocess.run(["bash", str(live)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("skipped", r.stdout)
            self.assertEqual(log.read_text(), "")

            r = subprocess.run(["bash", str(done)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            calls = log.read_text()
            self.assertIn(f"--dependency=afterany:{':'.join(sorted(set(jobs)))}", calls)
            self.assertIn("--wrap", calls)
            self.assertNotIn("index.sh", calls)
        finally:
            queue.unlink(missing_ok=True)
            shutil.rmtree(interim.parent, ignore_errors=True)
            shutil.rmtree(state / "on_interim", ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
