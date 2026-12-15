"""Tests for autodiann-ui: unit tests plus an end-to-end run of the API.

The end-to-end tests run the real server and remote scripts, but against the
local shell instead of SSH (ssh.LocalShell), with the autodiann scripts from
this repository and stub Slurm commands. Run from ui/:

    python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from autodiann_ui import conffile, session
from autodiann_ui.server import App, make_server, summarize
from autodiann_ui.session import ShellSession
from autodiann_ui.ssh import LocalShell, NotConnected, RemoteError
from autodiann_ui.store import Store

REPO = Path(__file__).resolve().parents[2]


class ConfFileTest(unittest.TestCase):
    TEXT = (
        "# comment\n"
        'FASTA="~/a.fasta"\n'
        'MZ_ERROR=""     # MS2 mass accuracy (ppm)\n'
        "CPUS=40\n"
        'MOD_FLAGS="--unimod4 --var-mod UniMod:1,42.010565,*n"\n'
    )

    def test_parse(self):
        v = conffile.parse(self.TEXT)
        self.assertEqual(v["FASTA"], "~/a.fasta")
        self.assertEqual(v["MZ_ERROR"], "")
        self.assertEqual(v["MOD_FLAGS"], "--unimod4 --var-mod UniMod:1,42.010565,*n")

    def test_render_changes_only_what_changed(self):
        out = conffile.render(self.TEXT, {"FASTA": "~/a.fasta", "MZ_ERROR": "12.5",
                                          "CPUS": "40", "NEW_KEY": "a b"})
        self.assertIn('FASTA="~/a.fasta"\n', out)  # untouched, original quoting
        self.assertIn("MZ_ERROR=12.5     # MS2 mass accuracy (ppm)\n", out)
        self.assertIn('NEW_KEY="a b"\n', out)
        self.assertIn("# comment\n", out)

    def test_quoting_round_trips(self):
        for value in ["", "x", "a b", "~/p", "$HOME/x", "it's", 'say "hi"', "*n;x"]:
            out = conffile.render("K=old\n", {"K": value})
            self.assertEqual(conffile.parse(out)["K"], value, out)

    RENAMED = {"OLD": {"key": "NEW", "invert": True}}

    def test_migrate_renames_and_inverts(self):
        out = conffile.migrate("# c\nOLD=true  # note\nX=1\n", self.RENAMED)
        self.assertEqual(out, "# c\nNEW=false  # note\nX=1\n")

    def test_migrate_drops_old_key_when_new_is_set(self):
        out = conffile.migrate("OLD=true\nX=1\nNEW=true\n", self.RENAMED)
        self.assertEqual(conffile.parse(out), {"X": "1", "NEW": "true"})


def _load_conf_schema():
    import importlib.util
    spec = importlib.util.spec_from_file_location("conf_schema", REPO / "conf_schema.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ConfSchemaTest(unittest.TestCase):
    def issues(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write(text)
        try:
            return {(level, key) for level, key, _ in _load_conf_schema().validate(f.name)}
        finally:
            os.unlink(f.name)

    BASE = 'FASTA=/f\nRAW_DIR=/r\nOUT_DIR=/o\nINSILICO_LIB_DIR=/l\n'

    def test_empirical_settings_ignored_with_in_silico_library(self):
        text = self.BASE + "EMP_LIB_MIN_FILES=0\nPARAM_OPT_MIN_FILES=9\n"
        self.assertEqual(self.issues(text + "USE_EMPIRICAL_FOR_RUNS=false\n"), set())
        self.assertEqual(self.issues(text + "USE_EMPIRICAL_FOR_RUNS=true\n"),
                         {("ERROR", "EMP_LIB_MIN_FILES"), ("ERROR", "PARAM_OPT_MIN_FILES")})

    def test_renamed_key(self):
        # Consistent with the new key: no message. Alone: read and reported.
        self.assertEqual(self.issues(self.BASE + "USE_INSILICO_FOR_RUNS=true\n"
                                     "USE_EMPIRICAL_FOR_RUNS=false\n"), set())
        self.assertEqual(self.issues(self.BASE + "USE_INSILICO_FOR_RUNS=false\n"
                                     "EMP_LIB_MIN_FILES=0\n"),
                         {("WARNING", "USE_INSILICO_FOR_RUNS"), ("ERROR", "EMP_LIB_MIN_FILES"),
                          ("ERROR", "PARAM_OPT_MIN_FILES")})


class OrganismTest(unittest.TestCase):
    def test_guess(self):
        from autodiann_ui.pio import guess_organism as g, with_organism
        heads = (">sp|P02768|ALBU_HUMAN Albumin OS=Homo sapiens OX=9606\n"
                 ">sp|P07724|ALBU_MOUSE Albumin OS=Mus musculus OX=10090\n"
                 ">sp|P02769|ALBU_BOVIN x\n>tr|Q8|Q8_HUMAN y\n")
        self.assertEqual(g("/f/db.fasta", heads), "hsapiens")  # headers beat the name
        self.assertEqual(g("/f/mouse.fasta", heads), "hsapiens")
        self.assertEqual(g("~/fasta/SwissProt_Human_2024_01.fasta"), "hsapiens")
        self.assertEqual(g("/f/UP000000589_10090.fasta"), "mmusculus")
        self.assertEqual(g("/f/Danio_rerio.fa"), "drerio")
        self.assertEqual(g("/f/yeast.fasta", ">sp|P1|X_YEAST z OX=559292"), "")
        cfg = {"nodes": {"a": {"step": "enrich", "params": {"go_organism": "hsapiens"}},
                         "b": {"step": "read", "params": {}}}}
        with_organism(cfg, "")
        self.assertEqual(cfg["nodes"]["a"]["params"]["go_organism"], "hsapiens")
        with_organism(cfg, "celegans")
        self.assertEqual(cfg["nodes"]["a"]["params"]["go_organism"], "celegans")
        self.assertNotIn("go_organism", cfg["nodes"]["b"]["params"])


class StoreAdoptTest(unittest.TestCase):
    def test_forgotten_run_added_again_keeps_its_analyses(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "state.json")
            r = s.add_run("p", "/x/autodiann.conf", "/x/out")
            live = s.put_analysis("p", "/x/out/proteomeio/a-live", run_id=r["id"], kind="live",
                                  report="/x/out/interim/report.parquet", params={"run_id": r["id"]})
            other = s.put_analysis("p", "/y/proteomeio/b", run_id="gone", report="/y/r.parquet")
            s.update_run(r["id"], live_analysis=live["id"])
            s.delete_run(r["id"])
            r2 = s.add_run("p", "/x/autodiann.conf", "/x/out")
            self.assertNotEqual(r2["id"], r["id"])
            self.assertEqual(s.analysis(live["id"])["run_id"], r2["id"])
            self.assertEqual(s.analysis(live["id"])["params"]["run_id"], r2["id"])
            self.assertEqual(r2["live_analysis"], live["id"])
            self.assertEqual(s.analysis(other["id"])["run_id"], "gone")
            # And on load, for state saved before this repair existed.
            s.analysis(live["id"])["run_id"] = "old"
            s.save()
            self.assertEqual(Store(Path(d) / "state.json").analysis(live["id"])["run_id"], r2["id"])


class SummarizeTest(unittest.TestCase):
    def raw(self, state=None, job="5", phase="", sacct=""):
        st = {"state": state, "phase": phase or "PROCESSING", "step": "x"} if state else None
        return {"status": st, "phase": phase, "job_id": job, "sacct": sacct,
                "final_files": []}

    def test_queue_overrides_lagging_status(self):
        s = summarize(self.raw("queued"), True, {"5": {"state": "RUNNING"}})
        self.assertEqual(s["state"], "running")

    def test_lost_when_gone_from_queue(self):
        s = summarize(self.raw("running", sacct="NODE_FAIL|0:0|01:00:00"), True, {})
        self.assertEqual(s["state"], "lost")
        self.assertIn("NODE_FAIL", s["note"])

    def test_not_lost_if_queue_unreadable(self):
        s = summarize(self.raw("running"), False, {})
        self.assertEqual(s["state"], "running")

    def test_use_empirical_passed_through(self):
        raw = self.raw("running")
        self.assertIsNone(summarize(raw, True, {})["use_empirical"])
        raw["status"]["use_empirical"] = False
        self.assertIs(summarize(raw, True, {})["use_empirical"], False)

    def test_interim_job_state(self):
        # The interim job's own file is newer than status.json's block.
        raw = self.raw("running")
        raw["status"]["interim"] = {"state": "idle", "files": 4}
        raw["interim_job"] = {"state": "running", "job_id": "9", "files": 7}
        i = summarize(raw, True, {"5": {"state": "RUNNING"}, "9": {"state": "RUNNING"}})["interim"]
        self.assertEqual((i["state"], i["files"], i["pending_files"]), ("running", 4, 7))
        # Recorded as running, but gone from the queue: killed.
        self.assertEqual(summarize(raw, True, {"5": {"state": "RUNNING"}})["interim"]["state"], "failed")
        self.assertEqual(summarize(raw, False, {})["interim"]["state"], "running")
        raw["interim_job"] = {"state": "idle", "job_id": "9", "files": 7}
        self.assertEqual(summarize(raw, True, {})["interim"]["state"], "idle")

    def test_finished_states(self):
        self.assertEqual(summarize(self.raw("done"), True, {})["state"], "done")
        self.assertEqual(summarize(self.raw(None, phase="DONE"), True, {})["state"], "done")
        self.assertEqual(summarize(self.raw(None, job=""), True, {})["state"], "not submitted")


STUBS = {
    "sbatch": '#!/bin/bash\necho "$@" >> "$STUB_DIR/sbatch.log"\necho "777;cluster"\n',
    "squeue": '#!/bin/bash\ncase "$*" in *%Z*) cat "$STUB_DIR/discover.txt" 2>/dev/null ;;'
              ' *) cat "$STUB_DIR/queue.txt" 2>/dev/null ;; esac\nexit 0\n',
    "sacct": '#!/bin/bash\ncat "$STUB_DIR/sacct.txt" 2>/dev/null\n',
    "scancel": '#!/bin/bash\necho "$@" >> "$STUB_DIR/scancel.log"\n',
}


class EndToEndTest(unittest.TestCase):
    """Runs over LocalShell (stands in for the ControlMaster transport)."""

    @staticmethod
    def factory(target):
        return LocalShell(target)

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-test-"))
        stubs = cls.tmp / "stubs"
        stubs.mkdir()
        for name, body in STUBS.items():
            p = stubs / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        cls.old_env = dict(os.environ)
        os.environ["PATH"] = f"{stubs}:{os.environ['PATH']}"
        os.environ["STUB_DIR"] = str(stubs)
        cls.stubs = stubs

        for d in ("raw", "lib", "fasta", "analysis", "downloads"):
            (cls.tmp / d).mkdir()
        (cls.tmp / "fasta" / "p.fasta").write_text(">x\nPEPTIDE\n")
        (cls.tmp / "lib" / "library-predict.predicted.speclib").write_text("lib")
        (cls.tmp / "raw" / "a.raw").write_text("raw")

        cls.store = Store(cls.tmp / "state.json")
        cls.store.data["download_dir"] = str(cls.tmp / "downloads")
        cls.store.put_profile({"name": "test", "target": "localhost",
                               "autodiann_dir": str(REPO)})
        cls.app = App(cls.store, connection_factory=cls.factory)
        cls.server = make_server(cls.app, 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.app.close()
        os.environ.clear()
        os.environ.update(cls.old_env)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def api(self, method, path, body=None, token=None, host=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Token": token or self.store.data["token"],
                     "Content-Type": "application/json",
                     "Host": host or f"127.0.0.1:{self.port}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def good_values(self):
        t = self.tmp
        return {"FASTA": f"{t}/fasta/p.fasta", "EXTRA_FASTAS": "",
                "RAW_DIR": f"{t}/raw", "OUT_DIR": f"{t}/analysis/out",
                "INSILICO_LIB_DIR": f"{t}/lib", "NOTIFY_EMAIL": "",
                "TOTAL_FILES_EXPECTED": "3"}

    def test_01_security(self):
        self.assertEqual(self.api("GET", "/api/state", token="wrong")[0], 401)
        self.assertEqual(self.api("GET", "/api/state", host="evil.example:80")[0], 403)
        self.assertEqual(self.api("GET", "/api/state")[0], 200)

    def test_02_schema_and_listing(self):
        code, schema = self.api("GET", "/api/schema")
        self.assertEqual(code, 200)
        keys = {f["key"] for s in schema["sections"] for f in s["fields"]}
        self.assertIn("RAW_DIR", keys)
        code, ls = self.api("GET", f"/api/ls?path={self.tmp}/fasta")
        self.assertEqual([e["name"] for e in ls["entries"]], ["p.fasta"])
        code, ls = self.api("GET", f"/api/ls?path={self.tmp}/nope")
        self.assertIn("error", ls)

    def test_03_validate_reports_field_errors(self):
        a = f"{self.tmp}/analysis"
        code, res = self.api("POST", "/api/conf/load", {"dir": a})
        self.assertFalse(res["exists"])
        # Several FASTAs: each one is checked.
        good = f"{self.tmp}/fasta/p.fasta"
        values = dict(self.good_values(), FASTA=f"{good} {good}")
        code, v = self.api("POST", "/api/validate", {"dir": a, "values": values})
        self.assertNotIn("FASTA", {e["key"] for e in v["errors"]}, v)
        values = dict(self.good_values(), FASTA=f"{good} {self.tmp}/missing.fasta", CPUS="many")
        code, v = self.api("POST", "/api/validate", {"dir": a, "values": values})
        self.assertEqual(code, 200, v)
        self.assertFalse(v["ok"])
        self.assertEqual({e["key"] for e in v["errors"]}, {"FASTA", "CPUS"})
        # Submitting is refused, and nothing is written.
        code, res = self.api("POST", "/api/submit", {"dir": a, "values": values, "submit": True})
        self.assertFalse(res["saved"])
        self.assertEqual(res["job_id"], "")
        self.assertFalse((self.tmp / "analysis" / "autodiann.conf").exists())

    def test_03b_count_and_migrate(self):
        a = self.tmp / "analysis-old"
        a.mkdir()
        (a / "autodiann.conf").write_text("USE_INSILICO_FOR_RUNS=true\nCPUS=4\n")
        code, res = self.api("POST", "/api/conf/load", {"dir": str(a)})
        self.assertEqual(res["values"], {"USE_EMPIRICAL_FOR_RUNS": "false", "CPUS": "4"})

        # raw_files_found applies BLACKLIST, as the pipeline does.
        extra = self.tmp / "raw" / "wash_01.raw"
        extra.write_text("raw")
        try:
            values = dict(self.good_values(), BLACKLIST="wash")
            code, v = self.api("POST", "/api/validate", {"dir": str(a), "values": values})
            self.assertEqual(v["info"]["raw_files_found"], "1", v)
            code, v = self.api("POST", "/api/validate",
                               {"dir": str(a), "values": dict(values, BLACKLIST="")})
            self.assertEqual(v["info"]["raw_files_found"], "2", v)
            self.assertNotIn("USE_INSILICO_FOR_RUNS", {w["key"] for w in v["warnings"]})
            # QC runs are not counted toward TOTAL_FILES_EXPECTED, as in the pipeline.
            code, v = self.api("POST", "/api/validate",
                               {"dir": str(a), "values": dict(values, BLACKLIST="", QC_BLANKS="wash")})
            self.assertEqual(v["info"]["raw_files_found"], "1", v)
            self.assertIn("blanks: 1", v["info"]["qc_runs_found"], v)
            code, v = self.api("POST", "/api/validate",
                               {"dir": str(a), "values": dict(values, BLACKLIST="", QC_BLANKS="wash",
                                                              QC_IN_FINAL="true")})
            self.assertEqual(v["info"]["raw_files_found"], "2", v)
        finally:
            extra.unlink()

    def test_04_submit_monitor_control(self):
        a = f"{self.tmp}/analysis"
        out = f"{a}/out"
        code, res = self.api("POST", "/api/submit",
                             {"dir": a, "values": self.good_values(), "submit": True})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["validation"]["ok"], res["validation"])
        self.assertEqual(res["job_id"], "777")
        self.assertEqual(res["out_dir"], out)
        run = res["run"]
        conf_text = (self.tmp / "analysis" / "autodiann.conf").read_text()
        self.assertIn("# FASTA(s) of the proteome(s) of interest", conf_text)  # template comments kept
        self.assertIn(f"FASTA={self.tmp}/fasta/p.fasta", conf_text)
        self.assertEqual(run["summary"]["state"], "lost")  # not in the stub queue

        # Pending in the queue -> queued; running per queue -> running.
        (self.stubs / "queue.txt").write_text("777|PENDING|0:00|1-00:00:00||Priority\n")
        code, r = self.api("GET", f"/api/runs/{run['id']}")
        self.assertEqual(r["summary"]["state"], "queued")
        state_dir = Path(out) / ".autodiann_state"
        status = json.loads((state_dir / "status.json").read_text())
        status.update(state="running", phase="PROCESSING", step="Processing 2 file(s)")
        (state_dir / "status.json").write_text(json.dumps(status))
        (self.stubs / "queue.txt").write_text("777|RUNNING|5:00|1-00:00:00|node1|None\n")
        code, r = self.api("GET", f"/api/runs/{run['id']}")
        self.assertEqual(r["summary"]["state"], "running")
        self.assertEqual(r["summary"]["step"], "Processing 2 file(s)")
        self.assertEqual(r["summary"]["slurm"]["nodes"], "node1")

        # Log: tail, then incremental reads from the returned offset.
        log = Path(out) / "autodiann_777.log"
        log.write_text("line 1\nline 2\n")
        code, lg = self.api("GET", f"/api/runs/{run['id']}/log?offset=-1")
        self.assertEqual((lg["start"], lg["text"]), (0, "line 1\nline 2\n"))
        with log.open("a") as f:
            f.write("line 3\n")
        code, lg2 = self.api("GET", f"/api/runs/{run['id']}/log?offset={lg['end']}")
        self.assertEqual(lg2["text"], "line 3\n")

        # Finalize and cancel.
        code, res = self.api("POST", f"/api/runs/{run['id']}/finalize")
        self.assertEqual(code, 200, res)
        self.assertTrue((state_dir / "trigger_final").exists())
        (self.stubs / "queue.txt").write_text("")
        code, r = self.api("POST", f"/api/runs/{run['id']}/cancel")
        self.assertEqual(code, 200, r)
        self.assertEqual((self.stubs / "scancel.log").read_text().strip(), "777")

        # Job gone without recording an end -> lost; recorded end -> done.
        self.assertEqual(r["summary"]["state"], "lost")
        status.update(state="done", phase="DONE", step="")
        (state_dir / "status.json").write_text(json.dumps(status))
        code, runs = self.api("POST", "/api/runs/refresh")
        self.assertEqual([x["summary"]["state"] for x in runs], ["done"])

        # Download a result file.
        (Path(out) / "final").mkdir()
        (Path(out) / "final" / "report.parquet").write_text("results")
        code, d = self.api("POST", "/api/download",
                           {"run_id": run["id"], "path": f"{out}/final"})
        self.assertEqual(code, 200, d)
        for _ in range(50):
            code, dl = self.api("GET", "/api/downloads")
            if dl[0]["state"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(dl[0]["state"], "done", dl)
        self.assertEqual(Path(dl[0]["dest"], "report.parquet").read_text(), "results")

    def test_04b_qc(self):
        run = next(r for r in self.store.data["runs"] if r["out_dir"].endswith("/analysis/out"))
        out = Path(run["out_dir"])
        conf = Path(run["conf"])
        text = conf.read_text()
        conf.write_text(text + '\nQC_STANDARDS="HeLa"\nQC_BLANKS=Blank-\nQC_STD_MIN_PRECURSORS=5000\n'
                        'SLURM_PARTITION="short"\n')
        try:
            # Nothing recorded yet: the patterns, no rows.
            code, qc = self.api("GET", f"/api/runs/{run['id']}/qc")
            self.assertEqual(code, 200, qc)
            self.assertEqual((qc["standards"], qc["blanks"], qc["rows"]), (["HeLa"], ["Blank-"], []))
            self.assertEqual(qc["backfill"]["job_id"], "")
            # Rows are re-checked against the config's thresholds as they are now.
            (out / "qc").mkdir(exist_ok=True)
            (out / "qc" / "runs.tsv").write_text(
                "run\tkind\tacquired_at\tprecursors\tstatus\n"
                "HeLa_1\tstandard\t2026-12-01T09:00:00+00:00\t4000\tpass\n"
                "S1\tsample\t2026-12-01T08:00:00+00:00\t9000\t\n")
            code, qc = self.api("GET", f"/api/runs/{run['id']}/qc")
            self.assertEqual([(r["run"], r["status"]) for r in qc["rows"]],
                             [("S1", ""), ("HeLa_1", "fail")])
            self.assertEqual(qc["thresholds"]["QC_STD_MIN_PRECURSORS"], 5000)
            # Backfill: a Slurm job on the run's partition.
            code, res = self.api("POST", f"/api/runs/{run['id']}/qc/backfill", {})
            self.assertEqual((code, res), (200, {"job_id": "777"}))
            self.assertEqual((out / "qc" / "backfill_job").read_text().strip(), "777")
            last = (self.stubs / "sbatch.log").read_text().splitlines()[-1]
            self.assertIn("--partition=short", last)
            self.assertIn("qc_runs.py backfill", last)
            # The run summary carries the job's QC block.
            state_dir = out / ".autodiann_state"
            status = json.loads((state_dir / "status.json").read_text())
            status["qc"] = {"n_standards": 1, "n_blanks": 0, "n_failed": 1,
                            "last_failed": {"run": "HeLa_1", "kind": "standard", "failures": "x"}}
            (state_dir / "status.json").write_text(json.dumps(status))
            code, r = self.api("GET", f"/api/runs/{run['id']}")
            self.assertEqual(r["summary"]["qc"]["n_failed"], 1)
        finally:
            conf.write_text(text)
            shutil.rmtree(out / "qc", ignore_errors=True)

    def test_05_edit_keeps_user_text_and_import(self):
        conf = self.tmp / "analysis" / "autodiann.conf"
        conf.write_text(conf.read_text() + "# my note\n")
        a = f"{self.tmp}/analysis"
        code, res = self.api("POST", "/api/conf/load", {"dir": a})
        self.assertTrue(res["exists"])
        values = dict(res["values"], TOTAL_FILES_EXPECTED="10")
        code, res = self.api("POST", "/api/submit", {"dir": a, "values": values, "submit": False})
        self.assertTrue(res["saved"])
        text = conf.read_text()
        self.assertIn("# my note", text)
        self.assertIn("TOTAL_FILES_EXPECTED=10", text)
        self.assertTrue((self.tmp / "analysis" / "autodiann.conf.bak").exists())

        code, r = self.api("POST", "/api/runs/import", {"conf": str(conf)})
        self.assertEqual(code, 200, r)
        code, runs = self.api("GET", "/api/runs")
        self.assertEqual(len(runs), 1)  # same config -> same run

    def test_05b_mkdir_and_copy_conf(self):
        new = self.tmp / "new-analysis" / "sub"
        code, res = self.api("POST", "/api/mkdir", {"path": str(new)})
        self.assertEqual(code, 200, res)
        self.assertTrue(new.is_dir())
        code, res = self.api("POST", "/api/mkdir", {"path": str(new)})
        self.assertEqual(code, 400)  # already exists

        src = self.tmp / "analysis" / "autodiann.conf"
        code, res = self.api("POST", "/api/conf/load",
                             {"dir": str(new), "source": str(src)})
        self.assertEqual(code, 200, res)
        self.assertFalse(res["exists"])
        self.assertEqual(res["source"], str(src))
        self.assertEqual(res["values"]["TOTAL_FILES_EXPECTED"], "10")
        values = dict(res["values"], OUT_DIR=f"{new}/out")
        code, res = self.api("POST", "/api/submit", {"dir": str(new), "values": values,
                                                     "base": str(src), "submit": False})
        self.assertTrue(res["saved"], res)
        text = (new / "autodiann.conf").read_text()
        self.assertIn("# my note", text)  # comments of the copied config kept
        self.assertIn(f"OUT_DIR={new}/out", text)
        self.assertNotIn(f"OUT_DIR={self.tmp}/analysis/out", text)
        self.assertIn(f"OUT_DIR={self.tmp}/analysis/out", src.read_text())  # source untouched
        code, res = self.api("POST", "/api/conf/load",
                             {"dir": str(new), "source": f"{self.tmp}/nope.conf"})
        self.assertEqual(code, 400)

    def test_06_discover(self):
        (self.stubs / "discover.txt").write_text(f"888|RUNNING|{self.tmp}/analysis\n")
        code, found = self.api("POST", "/api/runs/discover")
        self.assertEqual(code, 200, found)
        self.assertEqual(found[0]["job_id"], "888")
        self.assertEqual(found[0]["out_dir"], f"{self.tmp}/analysis/out")
        self.assertTrue(found[0]["known"])


def local_session(target="localhost", command=("bash",)):
    s = ShellSession(target, command=list(command))
    assert s.connect(interactive=False) == "connected", s.message
    return s


class SessionEndToEndTest(EndToEndTest):
    """The same end-to-end tests over the Windows transport (ShellSession)."""

    @staticmethod
    def factory(target):
        return local_session(target)


class ShellSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-sess-"))
        self.s = local_session()

    def tearDown(self):
        self.s.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_framing(self):
        rc, out, err = self.s.run(
            "printf '__ADUI_BEGIN__\\n'; printf 'a\\000b\\377'; echo oops >&2; exit 3")
        self.assertEqual((rc, out, err.strip()), (3, b"a\x00b\xff", "oops"))
        # Many requests over the one session.
        for i in range(20):
            self.assertEqual(self.s.run(f"printf '__ADUI_BEGIN__\\n{i}'")[1], str(i).encode())

    def test_noisy_login_shell(self):
        s = local_session(command=("bash", "-c", "echo welcome; echo __ADUI_FRAME__ x; exec bash"))
        self.assertEqual(s.run("printf '__ADUI_BEGIN__\\nok'")[1], b"ok")
        s.close()

    def test_download_chunked_resume_and_skip(self):
        src = self.tmp / "remote" / "final"
        (src / "sub").mkdir(parents=True)
        blob = os.urandom(1000) + b"\n__ADUI_FRAME__ 0 0 0\n" + os.urandom(50)
        (src / "report.parquet").write_bytes(blob)
        (src / "sub" / "x.tsv").write_text("a\tb\n")
        (src / "empty").write_bytes(b"")
        dest = self.tmp / "local"
        old = session.CHUNK
        session.CHUNK = 64
        try:
            # A partial copy from an interrupted download is resumed.
            (dest / "final").mkdir(parents=True)
            (dest / "final" / "report.parquet.part").write_bytes(blob[:100])
            ok, err = self.s.download(str(src), dest).wait()
            self.assertTrue(ok, err)
            self.assertEqual((dest / "final" / "report.parquet").read_bytes(), blob)
            self.assertEqual((dest / "final" / "sub" / "x.tsv").read_text(), "a\tb\n")
            self.assertEqual((dest / "final" / "empty").read_bytes(), b"")
            self.assertFalse((dest / "final" / "report.parquet.part").exists())
            # Unchanged files are skipped: mtime was copied from the source.
            self.assertEqual(int((dest / "final" / "report.parquet").stat().st_mtime),
                             int((src / "report.parquet").stat().st_mtime))
            ok, err = self.s.download(str(src / "report.parquet"), self.tmp / "one").wait()
            self.assertTrue(ok, err)
            self.assertEqual((self.tmp / "one" / "report.parquet").read_bytes(), blob)
        finally:
            session.CHUNK = old
        ok, err = self.s.download(str(self.tmp / "missing"), dest).wait()
        self.assertFalse(ok)
        self.assertIn("No such file", err)

    def test_timeout_and_lost_connection(self):
        with self.assertRaises(RemoteError):
            self.s.run("sleep 5", timeout=1)
        self.assertEqual(self.s.status(), "disconnected")
        with self.assertRaises(NotConnected):
            self.s.run("true")
        s = local_session()
        s._proc.kill()
        s._proc.wait()
        with self.assertRaises(NotConnected):
            s.run("true")
        s.close()


if __name__ == "__main__":
    unittest.main()
