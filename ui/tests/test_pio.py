"""Tests for the proteomeio Analysis tab (autodiann_ui.pio and its API).

The end-to-end test runs the server over the local shell with a fake conda
env and a fake proteomeio: proteomeio's real options.py (the stage spec, key
and status logic, standard library only) next to a fake process.py whose
"run" writes stage records the way proteomeio's runner does. The generated
Slurm job script is executed directly with bash. Run from ui/:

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

from autodiann_ui import pio
from autodiann_ui.server import App, make_server
from autodiann_ui.ssh import LocalShell
from autodiann_ui.store import Store

PACKAGES = Path(__file__).resolve().parents[3]  # .../packages (holds proteomeio)
OPTIONS = PACKAGES / "proteomeio" / "options.py"


def python_with(*modules):
    """A python interpreter that can import all of modules, or None."""
    candidates = [sys.executable, shutil.which("python3"),
                  str(Path.home() / "anaconda3/envs/nysbc/bin/python")]
    for py in filter(None, candidates):
        if Path(py).exists() and subprocess.run(
                [py, "-c", "import " + ",".join(modules)],
                capture_output=True).returncode == 0:
            return py
    return None


def load_options():
    """proteomeio's options module (standard library only)."""
    import importlib.util
    s = importlib.util.spec_from_file_location("pio_options", OPTIONS)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@unittest.skipUnless(OPTIONS.exists(), "proteomeio (with options.py) not next to autodiann")
class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.opt = load_options()
        self.spec = json.loads(json.dumps(self.opt.describe()))

    def test_run_args(self):
        self.assertEqual(pio.run_args({}), [])
        self.assertEqual(pio.run_args({"stages": ["qc", "dea"]}), ["--stages", "qc,dea"])
        self.assertEqual(pio.run_args({"through": "features", "force": True}),
                         ["--through", "features", "--force"])
        with self.assertRaises(ValueError):
            pio.run_args({"stages": ["qc; rm -rf /"]})

    def test_default_config_resolves(self):
        cfg = pio.default_config(self.spec, "/r/report.parquet",
                                 [{"run": "a", "include": True, "batch": "all",
                                   "condition": "ctrl", "time": None}])
        res = self.opt.resolve(cfg)
        self.assertEqual(res["stages"]["qc"]["samples"][0]["condition"], "ctrl")
        with self.assertRaises(ValueError):
            self.opt.resolve(pio.default_config(self.spec, ""))  # no report

    def test_legacy_config(self):
        old = {"report": "/r/report.parquet",
               "modules": {"contaminants": False, "feature_cut": False, "go": False, "rna": False},
               "values": {"contam_keywords": "", "min_proteins_per_run": "500",
                          "dea_scheme": "reference", "reference_condition": "ctrl",
                          "channel_contrasts": "within between", "pval_thresh": "0.05",
                          "run_cut": "gmm", "recompute": True},
               "samples": [{"run": "a", "include": True, "batch": "all", "condition": "ctrl"},
                           {"run": "b", "include": True, "batch": "all", "condition": "trt"}]}
        cfg = pio.config_from_legacy(old, self.spec)
        res = self.opt.resolve(cfg)["stages"]
        self.assertEqual(res["load"]["contam_keywords"], self.opt.DEFAULT_CONTAM_KEYWORDS)
        self.assertFalse(res["load"]["remove_contaminants"])
        self.assertEqual(res["features"]["feature_cut_mode"], "none")
        self.assertEqual(res["qc"]["min_proteins_per_run"], 500)
        self.assertEqual(res["qc"]["run_cut"], "gmm")
        self.assertEqual(res["dea"]["reference_condition"], "ctrl")
        self.assertEqual(res["dea"]["channel_contrasts"], ["within", "between"])
        self.assertEqual((res["go"]["pval_thresh"], res["turnover"]["pval_thresh"]), (0.05, 0.05))
        self.assertFalse(cfg["enabled"]["go"])
        self.assertEqual([s["run"] for s in res["qc"]["samples"]], ["a", "b"])

    def test_keys_and_staleness(self):
        opt = self.opt
        cfg = pio.default_config(self.spec, "/r/report.parquet")
        k1 = opt.keys(opt.resolve(cfg))
        cfg["stages"]["qc"]["run_cut"] = "smooth-min"
        k2 = opt.keys(opt.resolve(cfg))
        same = [s for s in opt.STAGE_IDS if k1[s] == k2[s]]
        # load and the stages that do not read qc keep their keys.
        self.assertEqual(same, ["load"])
        cfg["stages"]["explore"]["mds_top"] = 200
        k3 = opt.keys(opt.resolve(cfg))
        self.assertEqual([s for s in opt.STAGE_IDS if k2[s] != k3[s]], ["explore"])
        self.assertEqual(opt.upstream_closure(["go"]), ["load", "qc", "features", "quant", "dea", "go"])


# A stand-in for proteomeio's process.py: "run" follows the real runner's
# plan (options.upstream_closure, stage keys) and writes stage records and a
# plot per stage.
FAKE_PROCESS = r'''
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import options as opt
args = sys.argv[1:]
assert args[0] == "run", args
out = args[1]
stages = args[args.index("--stages") + 1].split(",") if "--stages" in args else None
through = args[args.index("--through") + 1] if "--through" in args else None
json.dump(args, open(os.path.join(out, "argv.json"), "w"))
if os.environ.get("FAKE_FAIL"):
    print("Traceback: something broke", file=sys.stderr)
    sys.exit(1)
res = opt.resolve(opt.read_json(os.path.join(out, "analysis.json")))
keys = opt.keys(res)
targets = stages or (opt.STAGE_IDS[:opt.STAGE_IDS.index(through) + 1] if through else opt.STAGE_IDS)
for sid in opt.upstream_closure(targets):
    if not opt.applicable(sid, res["enabled"], False)[0]:
        continue
    rec = opt.record(out, sid)
    if rec and rec["key"] == keys[sid] and sid not in (stages or []):
        print(f"[stage {sid}] current")
        continue
    d = opt.stage_dir(out, sid)
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, sid + ".png"), "wb").write(b"PNGDATA")
    open(os.path.join(d, "runs.csv"), "w").write("Run,kept\nctrl_1,True\n")
    opt.write_json(os.path.join(d, "stage.json"), {
        "stage": sid, "key": keys[sid], "params": res["stages"][sid],
        "deps": {x: keys[x] for x in opt.stage(sid)["deps"]},
        "finished": "2026-01-01T00:00:00+0000", "seconds": 1,
        "summary": {"multiplexed": False, "branches": ["main"]} if sid == "load" else {},
        "manifest": {"plots": [{"file": sid + ".png", "title": sid, "caption": "", "branch": ""}],
                     "tables": [{"file": "runs.csv", "title": "runs", "caption": "",
                                 "branch": "", "rows": 1}]}})
    print(f"[stage {sid}] done in 1 s")
print("Done.")
'''


def make_fake_env(root, python):
    """A conda-env-shaped folder: bin/python, bin/Rscript, pyarrow, R packages."""
    env = root / "env"
    (env / "bin").mkdir(parents=True)
    os.symlink(python, env / "bin" / "python")
    rs = env / "bin" / "Rscript"
    rs.write_text("#!/bin/sh\necho fake Rscript\n")
    rs.chmod(0o755)
    (env / "lib" / "python3.11" / "site-packages" / "pyarrow").mkdir(parents=True)
    for p in ["limpa", "arrow", "clusterProfiler", "org.Hs.eg.db"]:
        (env / "lib" / "R" / "library" / p).mkdir(parents=True)
    return env


def make_fake_proteomeio(root):
    d = root / "proteomeio"
    d.mkdir()
    (d / "process.py").write_text(FAKE_PROCESS)
    shutil.copy(OPTIONS, d / "options.py")
    return d


@unittest.skipUnless(OPTIONS.exists(), "proteomeio (with options.py) not next to autodiann")
class JobScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-pio-job-"))
        self.env = make_fake_env(self.tmp, sys.executable)
        self.pio_dir = make_fake_proteomeio(self.tmp)
        self.out = self.tmp / "out with space"
        self.out.mkdir()
        report = self.tmp / "report.parquet"
        report.write_text("x")
        spec = json.loads(json.dumps(load_options().describe()))
        (self.out / "analysis.json").write_text(json.dumps(pio.default_config(spec, str(report))))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, extra_env=None, run=None):
        spec = {"name": "My analysis!", "out_dir": str(self.out),
                "proteomeio_dir": str(self.pio_dir), "env_path": str(self.env),
                "args": pio.run_args(run or {"through": "qc"}), "resources": {"cpus": "4"}}
        script = pio.job_script(spec)
        self.assertIn("#SBATCH --job-name=pio-My_analysis", script)
        self.assertIn("#SBATCH --cpus-per-task=4", script)
        job = self.out / "proteomeio_job.sh"
        job.write_text(script)
        self.assertEqual(subprocess.run(["bash", "-n", str(job)]).returncode, 0)
        # No conda on PATH: the job must work from $ENV/bin alone.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "SLURM_JOB_ID": "4321",
               **(extra_env or {})}
        r = subprocess.run(["bash", str(job)], env=env, capture_output=True, text=True)
        return r, json.loads((self.out / ".pio_status.json").read_text())

    def test_success(self):
        r, status = self.run_job()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((status["state"], status["job_id"], status["exit_code"]), ("done", "4321", 0))
        argv = json.loads((self.out / "argv.json").read_text())
        self.assertEqual(argv[:4], ["run", str(self.out), "--through", "qc"])
        self.assertEqual(argv[argv.index("--rscript") + 1], str(self.env / "bin" / "Rscript"))
        self.assertIn("[stage qc] done", r.stdout)
        self.assertTrue((self.out / "stages" / "qc" / "stage.json").exists())
        self.assertFalse((self.out / "stages" / "features").exists())

    def test_failure_and_missing_r(self):
        r, status = self.run_job({"FAKE_FAIL": "1"})
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 1))
        (self.env / "bin" / "Rscript").unlink()
        r, status = self.run_job()
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 2))
        self.assertIn("Rscript not found", r.stderr)

    def test_bad_resources(self):
        with self.assertRaises(ValueError):
            pio.job_script({"name": "x", "out_dir": "/o", "proteomeio_dir": "/p",
                            "env_path": "/e", "args": [], "resources": {"mem": "64G; rm -rf /"}})


@unittest.skipUnless(OPTIONS.exists(), "proteomeio (with options.py) not next to autodiann")
class PioEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = python_with("pyarrow")
        if not cls.py:
            raise unittest.SkipTest("no python with pyarrow to fake the conda env")
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-pio-e2e-"))
        cls.env = make_fake_env(cls.tmp, cls.py)
        cls.pio_dir = make_fake_proteomeio(cls.tmp)
        cls.report = cls.tmp / "diann" / "final" / "report.parquet"
        cls.report.parent.mkdir(parents=True)
        subprocess.run([cls.py, "-c",
                        "import pyarrow as pa, pyarrow.parquet as pq, sys; "
                        "pq.write_table(pa.table({'Run': ['ctrl_1','ctrl_2','trt_1','trt_2','Buffer_1']*2, "
                        "'Channel': ['']*10, 'Precursor.Id': list('abcdefghij')}), sys.argv[1])",
                        str(cls.report)], check=True)
        stubs = cls.tmp / "stubs"
        stubs.mkdir()
        for name, body in {
            "sbatch": '#!/bin/bash\necho "$PWD $@" >> "$STUB_DIR/sbatch.log"\necho "555;c"\n',
            "squeue": '#!/bin/bash\ncat "$STUB_DIR/queue.txt" 2>/dev/null\nexit 0\n',
            "scancel": '#!/bin/bash\necho "$@" >> "$STUB_DIR/scancel.log"\n',
        }.items():
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        cls.stubs = stubs
        cls.old_env = dict(os.environ)
        os.environ["PATH"] = f"{stubs}:{os.environ['PATH']}"
        os.environ["STUB_DIR"] = str(stubs)

        cls.store = Store(cls.tmp / "state.json")
        cls.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                               "proteomeio_dir": str(cls.pio_dir), "omics_env": str(cls.env)})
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

    def api(self, method, path, body=None, raw=False, token=True):
        headers = {"Content-Type": "application/json", "Host": f"127.0.0.1:{self.port}"}
        if token:
            headers["X-Token"] = self.store.data["token"]
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
                return r.status, (data if raw else json.loads(data))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def run_job(self, out):
        (self.stubs / "queue.txt").write_text("555|RUNNING|0:10|12:00:00|cn01|None\n")
        r = subprocess.run(["bash", str(out / "proteomeio_job.sh")],
                           env={**os.environ, "SLURM_JOB_ID": "555"}, capture_output=True, text=True)
        (out / "proteomeio_555.log").write_text(r.stdout + r.stderr)
        (self.stubs / "queue.txt").write_text("")
        self.assertEqual(r.returncode, 0, r.stderr)

    def states(self, a):
        return {s["id"]: s["state"] for s in a["status"]["stages"]}

    def test_flow(self):
        code, specs = self.api("GET", "/api/pio/spec")
        self.assertEqual(code, 200, specs)
        spec = specs["spec"]
        self.assertEqual([s["id"] for s in spec["stages"]][:3], ["load", "qc", "features"])

        code, env = self.api("POST", "/api/pio/check")
        self.assertEqual((code, env["problems"]), (200, []), env)
        self.assertEqual(env["orgdbs"], ["hsapiens"])

        code, runs = self.api("POST", "/api/pio/runs", {"report": str(self.report)})
        self.assertEqual(code, 200, runs)
        self.assertEqual(runs["runs"], ["Buffer_1", "ctrl_1", "ctrl_2", "trt_1", "trt_2"])

        out = self.tmp / "diann" / "proteomeio" / "a1"
        samples = [{"run": r, "include": not r.startswith("Buffer"), "batch": "all",
                    "condition": r.split("_")[0], "time": None} for r in runs["runs"]]
        config = pio.default_config(spec, str(self.report), samples)
        config["enabled"]["go"] = False
        body = {"name": "a1", "out_dir": str(out), "config": config, "resources": {"cpus": "2"}}

        # An invalid config is refused before anything is written.
        bad = json.loads(json.dumps(body))
        bad["config"]["stages"]["qc"]["min_proteins_per_run"] = "lots"
        code, err = self.api("POST", "/api/pio/save", bad)
        self.assertEqual(code, 400)
        self.assertIn("min_proteins_per_run", err["error"])
        self.assertFalse((out / "analysis.json").exists())

        # Saving writes the settings; every stage is "missing" (go is off).
        code, a = self.api("POST", "/api/pio/save", body)
        self.assertEqual(code, 200, a)
        self.assertEqual(json.loads((out / "analysis.json").read_text())["stages"]["qc"]["samples"],
                         samples)
        self.assertEqual(json.loads((out / pio.UI_FILE).read_text())["name"], "a1")
        st = self.states(a)
        self.assertEqual((st["load"], st["dea"], st["go"]), ("missing", "missing", "off"))

        # Run QC only: load runs first (it is stale), the rest stays missing.
        code, a = self.api("POST", "/api/pio/submit", dict(body, run={"stages": ["qc"]}))
        self.assertEqual(code, 200, a)
        self.assertEqual(a["job_id"], "555")
        self.assertIn("--stages qc", (out / "proteomeio_job.sh").read_text().replace("'", ""))
        self.assertIn(str(out), (self.stubs / "sbatch.log").read_text())

        # A second run while the job is queued is refused.
        (self.stubs / "queue.txt").write_text("555|PENDING|0:00|12:00:00||Priority\n")
        job = (out / "proteomeio_job.sh").read_text()
        code, err = self.api("POST", "/api/pio/submit", dict(body, run={}))
        self.assertEqual(code, 502)
        self.assertIn("still running", err["error"])
        self.assertEqual((out / "proteomeio_job.sh").read_text(), job)  # left as submitted

        self.run_job(out)
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        self.assertEqual(a["status"]["state"], "done", a["status"])
        st = self.states(a)
        self.assertEqual((st["load"], st["qc"], st["features"]), ("current", "current", "missing"))
        qc = next(s for s in a["status"]["stages"] if s["id"] == "qc")
        self.assertEqual(qc["record"]["manifest"]["plots"][0]["file"], "qc.png")
        self.assertNotIn("params", qc["record"])  # not kept in the UI's state file
        self.assertIn("[stage qc] done", "\n".join(a["status"]["progress"]))

        # Changing a run-QC setting makes qc stale (and says why); load stays current.
        body["config"]["stages"]["qc"]["run_cut"] = "gmm"
        code, a = self.api("POST", "/api/pio/save", body)
        qc = next(s for s in a["status"]["stages"] if s["id"] == "qc")
        self.assertEqual((qc["state"], qc["changed"]), ("stale", ["run_cut"]))
        self.assertEqual(self.states(a)["load"], "current")

        # Everything stale runs; qc is redone, load is not.
        code, a = self.api("POST", "/api/pio/submit", dict(body, run={}))
        self.run_job(out)
        log = (out / "proteomeio_555.log").read_text()
        self.assertIn("[stage load] current", log)
        self.assertIn("[stage qc] done", log)
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        st = self.states(a)
        self.assertTrue(all(v in ("current", "off", "n/a") for v in st.values()), st)

        # Stage plots are served with the token in the URL (img tags send no headers).
        path = f"/api/file?path={out}/stages/qc/qc.png"
        self.assertEqual(self.api("GET", path, raw=True, token=False)[0], 401)
        code, data = self.api("GET", f"{path}&token={self.store.data['token']}", raw=True, token=False)
        self.assertEqual((code, data), (200, b"PNGDATA"))
        self.assertEqual(self.api("GET", "/api/file?path=/etc/passwd")[0], 400)

        code, lg = self.api("GET", f"/api/pio/{a['id']}/log?offset=-1")
        self.assertIn("[stage qc]", lg["text"])

        # Opening the folder gives back the same analysis and settings.
        code, b = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual((code, b["id"], b["params"]["name"]), (200, a["id"], "a1"))
        self.assertEqual(b["params"]["config"]["stages"]["qc"]["run_cut"], "gmm")

    def test_open_legacy_folder(self):
        out = self.tmp / "legacy"
        out.mkdir()
        (out / pio.UI_FILE).write_text(json.dumps({
            "name": "old", "report": str(self.report), "modules": {"go": False},
            "values": {"min_proteins_per_run": "100"}, "samples": []}))
        code, a = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual(code, 200, a)
        cfg = a["params"]["config"]
        self.assertEqual(cfg["stages"]["qc"]["min_proteins_per_run"], "100")
        self.assertFalse(cfg["enabled"]["go"])
        # Nothing is written until it is saved, so there is no stage status yet.
        self.assertEqual(self.states(a), {})
        self.assertIn("no analysis.json", a["status"]["stage_error"])
        self.assertFalse((out / "analysis.json").exists())

    def test_scheduled_after_run(self):
        # Queued from the run form: written now, submitted by autodiann's
        # on_done follow-up once the run has finished.
        from autodiann_ui.server import _schedule_follow_ups
        run_out = self.tmp / "diann"
        run = self.store.add_run("t", str(self.tmp / "autodiann.conf"), str(run_out))
        res = _schedule_follow_ups(self.app, run, {"analysis": True}, {"MULTIPLEX": "false"})
        self.assertEqual(res, {"analysis": ""})
        aid = self.store.run(run["id"])["auto_analysis"]
        out = Path(self.store.analysis(aid)["out_dir"])
        self.assertEqual(out.parent, run_out / "proteomeio")
        code, got = self.api("GET", f"/api/pio/{aid}")
        self.assertEqual(got["status"]["state"], "waiting")
        cfg = json.loads((out / "analysis.json").read_text())
        self.assertEqual(cfg["stages"]["load"]["report"], str(run_out / "final" / "report.parquet"))
        self.assertIsNone(cfg["stages"]["qc"]["samples"])
        hooks = list((run_out / ".autodiann_state" / "on_done").glob("proteomeio-*.sh"))
        self.assertEqual(len(hooks), 1)

        log = self.stubs / "sbatch.log"
        log.write_text("")
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{out} --parsable proteomeio_job.sh", log.read_text())
        self.assertEqual(json.loads((out / ".pio_status.json").read_text())["job_id"], "555")
        self.assertIn("process.py run", (out / "proteomeio_job.sh").read_text().replace("'", ""))

    def test_env_problems_block_submit(self):
        self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/x",
                                "proteomeio_dir": str(self.pio_dir), "omics_env": "no-such-env"}, "t")
        try:
            code, env = self.api("POST", "/api/pio/check")
            self.assertIn("conda env 'no-such-env' not found", env["problems"])
            code, err = self.api("POST", "/api/pio/submit", {
                "name": "x", "out_dir": str(self.tmp / "x"),
                "config": {"stages": {"load": {"report": str(self.report)}}}})
            self.assertEqual(code, 400)
            self.assertIn("not ready", err["error"])
        finally:
            self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                                    "proteomeio_dir": str(self.pio_dir), "omics_env": str(self.env)}, "t")


@unittest.skipUnless(OPTIONS.exists(), "proteomeio not next to autodiann")
class ProteomeioCliTest(unittest.TestCase):
    """The real proteomeio command line accepts what the UI writes."""

    def test_describe_check_status(self):
        py = python_with("pandas", "numpy", "matplotlib")
        if not py:
            self.skipTest("no python with proteomeio's dependencies")
        tmp = Path(tempfile.mkdtemp(prefix="adui-pio-cli-"))
        try:
            proc = PACKAGES / "proteomeio" / "process.py"
            r = subprocess.run([py, str(proc), "describe"], capture_output=True, text=True)
            if "ModuleNotFoundError" in r.stderr:
                self.skipTest(f"proteomeio import needs more packages: {r.stderr.strip().splitlines()[-1]}")
            spec = json.loads(r.stdout)
            (tmp / "report.parquet").write_text("x")
            (tmp / "analysis.json").write_text(json.dumps(pio.default_config(spec, str(tmp / "report.parquet"))))
            r = subprocess.run([py, str(proc), "check", str(tmp)], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "ok", r.stderr)
            r = subprocess.run([py, str(proc), "status", str(tmp)], capture_output=True, text=True)
            self.assertEqual({s["state"] for s in json.loads(r.stdout)["stages"]},
                             {"missing", "off"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
