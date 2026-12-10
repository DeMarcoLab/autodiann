"""Tests for the per-raw-file status of a live run (runfiles, GET /api/runs/<id>/files).

Fakes autodiann's state directory and a live analysis folder, read through the
local shell in place of SSH. Run from ui/:  python3 -m unittest tests.test_runfiles -v
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from autodiann_ui import runfiles, server
from autodiann_ui.ssh import LocalShell
from autodiann_ui.store import Store

RAW = [f"/raw/r{i}.raw" for i in range(1, 9)]


class RunFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-runfiles-"))
        self.out = self.tmp / "out"
        self.state = self.out / ".autodiann_state"
        self.state.mkdir(parents=True)
        self.ana = self.out / "proteomeio" / "live"
        self.ana.mkdir(parents=True)
        self.sh = LocalShell()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, lines):
        (self.state / name).write_text("".join(f"{x}\n" for x in lines))

    def lists(self):
        return runfiles.read(self.sh, str(self.out), str(self.ana))

    def fill(self):
        """r1-r2 analysed, r3 in report, r4 processed, r5-r6 in the running
        batch, r7 stable, r8 still being copied."""
        self.write("file_sizes.txt", [f"{f}\t100" for f in RAW])
        self.write("stable_files.txt", RAW[:7])
        self.write("processed_files.txt", RAW[:4])
        self.write("process_batch.txt", RAW[4:6])
        self.write("interim_files.txt", RAW[:3])
        self.write("interim_report_files.txt", RAW[:3])
        self.write("interim_n", ["3"])
        (self.out / "interim").mkdir()
        (self.out / "interim" / "report.parquet").write_text("x")
        (self.ana / ".inputs_done.txt").write_text("".join(f"{x}\n" for x in RAW[:2]))

    def states(self, res):
        return {f["name"]: f["state"] for f in res["files"]}

    def test_qc_runs_kept_out_of_the_reports(self):
        self.write("file_sizes.txt", [f"{f}\t10" for f in RAW[:3]])
        self.write("stable_files.txt", RAW[:3])
        self.write("processed_files.txt", RAW[:1])
        self.write("qc_processed.txt", [RAW[1]])
        res = runfiles.classify(self.lists())
        self.assertEqual([(f["name"], f["state"]) for f in res["files"]],
                         [("r1.raw", "processed"), ("r2.raw", "qc"), ("r3.raw", "stable")])
        self.assertEqual(res["counts"]["qc"], 1)

    def test_states(self):
        self.fill()
        sm = {"active": True, "step": "Processing 2 file(s)", "interim": {"state": "idle"}}
        res = runfiles.classify(self.lists(), sm)
        self.assertEqual(self.states(res), {
            "r1.raw": "analysed", "r2.raw": "analysed", "r3.raw": "in_report", "r4.raw": "processed",
            "r5.raw": "searching", "r6.raw": "searching", "r7.raw": "stable", "r8.raw": "collecting"})
        self.assertEqual(res["counts"]["searching"], 2)
        self.assertTrue(res["stable_known"])
        # Between batches nothing is being searched.
        res = runfiles.classify(self.lists(), {"active": True, "step": "Waiting for raw files"})
        self.assertEqual(self.states(res)["r5.raw"], "stable")

    def test_interim_and_analysis_running(self):
        self.fill()
        self.write("interim_files.txt", RAW[:4])
        (self.ana / ".inputs_running.txt").write_text("".join(f"{x}\n" for x in RAW[:3]))
        sm = {"active": True, "step": "Interim quantitation (4 files)", "interim": {"state": "running"}}
        res = runfiles.classify(self.lists(), sm, analysis_running=True)
        st = self.states(res)
        self.assertEqual((st["r1.raw"], st["r3.raw"], st["r4.raw"]), ("analysed", "analysing", "reporting"))
        # A list left behind by a killed job is not "analysing".
        st = self.states(runfiles.classify(self.lists(), sm, analysis_running=False))
        self.assertEqual(st["r3.raw"], "in_report")

    def test_early_and_old_runs(self):
        # Nothing yet at all.
        res = runfiles.classify(self.lists(), {})
        self.assertEqual(res["files"], [])
        # An autodiann without stable_files.txt / interim_report_files.txt.
        self.write("file_sizes.txt", [f"{f}\t100" for f in RAW[:4]])
        self.write("processed_files.txt", RAW[:3])
        self.write("interim_n", ["2"])
        (self.out / "interim").mkdir()
        (self.out / "interim" / "report.parquet").write_text("x")
        res = runfiles.classify(self.lists(), {})
        self.assertFalse(res["stable_known"])
        self.assertEqual(self.states(res), {"r1.raw": "in_report", "r2.raw": "in_report",
                                            "r3.raw": "processed", "r4.raw": "stable"})

    def test_staged_names(self):
        staged = f"{self.state}/staged/A__x.raw"
        self.write("file_sizes.txt", [f"{staged}\t1"])
        self.write("stable_files.txt", [staged])
        self.write("staged_map.tsv", [f"{staged}\t/raw/A/x.raw"])
        f = runfiles.classify(self.lists(), {})["files"][0]
        self.assertEqual((f["name"], f["path"], f["state"]), ("x.raw", "/raw/A/x.raw", "stable"))

    def test_route(self):
        self.fill()
        store = Store(self.tmp / "state.json")
        store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent"})
        run = store.add_run("t", f"{self.out}/autodiann.conf", str(self.out))
        a = store.put_analysis("t", str(self.ana), name="live", kind="live", run_id=run["id"])
        store.update_run(run["id"], live_analysis=a["id"])
        (self.ana / ".pio_status.json").write_text(json.dumps({"state": "done", "job_id": ""}))
        app = server.App(store, connection_factory=LocalShell)
        try:
            res = server.run_files(app, {}, {}, run["id"])
            self.assertEqual(res["analysis"]["id"], a["id"])
            self.assertEqual(res["analysis"]["state"], "done")
            self.assertTrue(res["interim_report"])
            self.assertFalse(res["final_report"])
            self.assertEqual(res["counts"]["analysed"], 2)
            self.assertEqual(len(res["files"]), 8)
        finally:
            app.close()


class RunStatusTest(unittest.TestCase):
    """status_many reads the run's own job id, not the interim block's."""

    def test_job_id_with_interim_block(self):
        from autodiann_ui.remote import Remote
        tmp = Path(tempfile.mkdtemp(prefix="adui-status-"))
        try:
            st = tmp / ".autodiann_state"
            st.mkdir()
            (st / "status.json").write_text(json.dumps(
                {"state": "running", "job_id": "111",
                 "interim": {"files": 3, "state": "idle", "job_id": "222"}}, indent=2))
            _, _, res = Remote(LocalShell(), "/nonexistent").status_many([(str(tmp), "")])
            self.assertEqual(res[0]["job_id"], "111")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


REPO = Path(__file__).resolve().parents[2]


class InterimJobTest(unittest.TestCase):
    """interim_quant.sh, the interim report's own Slurm job, with a stand-in
    final_quant.sh (no DIA-NN)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-interimjob-"))
        self.out = self.tmp / "out"
        self.state = self.out / ".autodiann_state"
        (self.state / "on_interim").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        shutil.copy(REPO / "interim_quant.sh", self.bin / "interim_quant.sh")
        env = self.state / "diann_env.sh"
        env.write_text(f"OUT_DIR='{self.out}'\nTHREADS='8'\n")
        (self.state / "interim_files.txt").write_text("".join(f"{x}\n" for x in RAW[:3]))
        (self.state / "on_interim" / "hook.sh").write_text(
            f'echo "slurm=${{SLURM_JOB_ID:-}}" > {self.tmp}/hook.ran\n')
        self.env = {"PATH": "/usr/bin:/bin", "AUTODIANN_ENV_FILE": str(env),
                    "AUTODIANN_SCRIPT_DIR": str(self.bin), "AUTODIANN_THREADS": "4",
                    "SLURM_JOB_ID": "42"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, rc):
        # The stand-in records the threads it was given and the mode.
        (self.bin / "final_quant.sh").write_text(
            f'echo "$AUTODIANN_THREADS $3" > {self.tmp}/fq.args\nexit {rc}\n')
        import subprocess
        p = subprocess.run(["bash", str(self.bin / "interim_quant.sh"), str(self.state)],
                           env=self.env, capture_output=True, text=True)
        return p.returncode, json.loads((self.state / "interim_status.json").read_text())

    def test_success(self):
        rc, st = self.run_job(0)
        self.assertEqual(rc, 0)
        self.assertEqual((st["state"], st["job_id"], st["files"]), ("idle", "42", 3))
        self.assertEqual((self.tmp / "fq.args").read_text().split(), ["4", "interim"])
        self.assertEqual((self.state / "interim_n").read_text().strip(), "3")
        self.assertEqual((self.state / "interim_report_files.txt").read_text().split(), RAW[:3])
        # Follow-ups ran, without this job's Slurm variables.
        self.assertEqual((self.tmp / "hook.ran").read_text().strip(), "slurm=")

    def test_failure(self):
        (self.out / "interim" / ".new").mkdir(parents=True)
        rc, st = self.run_job(1)
        self.assertEqual((rc, st["state"]), (1, "failed"))
        self.assertFalse((self.state / "interim_n").exists())
        self.assertFalse((self.out / "interim" / ".new").exists())
        self.assertFalse((self.tmp / "hook.ran").exists())


if __name__ == "__main__":
    unittest.main()
