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


def nodes_of(cfg, step):
    return [k for k, n in cfg["nodes"].items() if n["step"] == step]


@unittest.skipUnless(OPTIONS.exists(), "proteomeio (with options.py) not next to autodiann")
class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.opt = load_options()
        self.spec = json.loads(json.dumps(self.opt.describe()))

    def test_run_args(self):
        self.assertEqual(pio.run_args({}), [])
        self.assertEqual(pio.run_args({"nodes": ["n5", "p2"]}), ["--nodes", "n5,p2"])
        self.assertEqual(pio.run_args({"through": "n7", "force": True}),
                         ["--through", "n7", "--force"])
        self.assertEqual(pio.run_args({"stages": ["run_cut"], "adapt": True}),
                         ["--stages", "run_cut", "--adapt"])
        with self.assertRaises(ValueError):
            pio.run_args({"nodes": ["n1; rm -rf /"]})

    def test_default_config_resolves(self):
        cfg = pio.default_config(self.spec, "/r/report.parquet",
                                 [{"run": "a", "include": True, "batch": "all",
                                   "condition": "ctrl", "time": None}])
        tree = self.opt.resolve(cfg)
        smp = tree["nodes"][nodes_of(cfg, "samples")[0]]
        self.assertEqual(smp["params"]["samples"][0]["condition"], "ctrl")
        self.assertEqual(pio.report_of(cfg), "/r/report.parquet")
        with self.assertRaises(ValueError):
            self.opt.resolve(pio.default_config(self.spec, ""))  # no report
        mx = pio.default_config(self.spec, "/r/report.parquet", multiplexed=True)
        self.assertTrue(nodes_of(mx, "channel_split"))

    def test_legacy_config(self):
        old = {"report": "/r/report.parquet",
               "modules": {"contaminants": False, "feature_cut": False, "go": False, "rna": False},
               "values": {"contam_keywords": "", "min_proteins_per_run": "500",
                          "dea_scheme": "reference", "reference_condition": "ctrl",
                          "channel_contrasts": "within between", "pval_thresh": "0.05",
                          "run_cut": "gmm", "recompute": True},
               "samples": [{"run": "a", "include": True, "batch": "all", "condition": "ctrl"},
                           {"run": "b", "include": True, "batch": "all", "condition": "trt"}]}
        v1 = pio.config_from_legacy(old)
        self.assertTrue(pio.is_v1(v1))
        cfg = self.opt.migrate_v1(v1, multiplexed=False)
        tree = self.opt.resolve(cfg)["nodes"]
        n = lambda step: tree[nodes_of(cfg, step)[0]]  # noqa: E731
        self.assertEqual(n("read")["params"]["contam_keywords"], self.opt.DEFAULT_CONTAM_KEYWORDS)
        self.assertTrue(n("contaminants")["skip"])
        self.assertTrue(n("feature_cut")["skip"])
        self.assertEqual(n("run_filter")["params"]["min_proteins_per_run"], 500)
        self.assertEqual(n("run_cut")["params"]["run_cut"], "gmm")
        self.assertFalse(n("run_cut")["skip"])
        self.assertEqual(n("de_fit")["params"]["reference_condition"], "ctrl")
        self.assertEqual(n("de_fit")["params"]["channel_contrasts"], ["within", "between"])
        self.assertEqual(n("enrich")["params"]["pval_thresh"], 0.05)
        self.assertTrue(n("enrich")["skip"])
        self.assertEqual([s["run"] for s in n("samples")["params"]["samples"]], ["a", "b"])

    def test_keys_and_staleness(self):
        opt = self.opt
        cfg = pio.default_config(self.spec, "/r/report.parquet")
        k1 = opt.keys(opt.resolve(cfg))
        rc = nodes_of(cfg, "run_cut")[0]
        cfg["nodes"][rc].update(skip=False, params={"run_cut": "gmm"})
        k2 = opt.keys(opt.resolve(cfg))
        changed = {x for x in k1 if k1[x] != k2[x]}
        self.assertTrue(changed <= set(opt.subtree(cfg, rc)))
        self.assertIn(nodes_of(cfg, "quant")[0], changed)
        self.assertNotIn(nodes_of(cfg, "samples")[0], changed)


# A stand-in for proteomeio's process.py: "run" follows the real runner's
# plan (options.upstream_closure on the resolved tree, node keys) and writes
# node records and a plot per node.
FAKE_PROCESS = r'''
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import options as opt
args = sys.argv[1:]
assert args[0] == "run", args
out = args[1]
arg = lambda name: args[args.index(name) + 1].split(",") if name in args else None
nodes, through = arg("--nodes"), (arg("--through") or [None])[0]
json.dump(args, open(os.path.join(out, "argv.json"), "w"))
if os.environ.get("FAKE_FAIL"):
    print("Traceback: something broke", file=sys.stderr)
    sys.exit(1)
cfg = opt.read_json(os.path.join(out, "analysis.json"))
tree, keys, _ = opt.resolved_tree(out, cfg)
tn = tree["nodes"]
plots = lambda nid: [c for c in tn[nid]["children"] if tn[c]["kind"] == "plot"]
if nodes:
    targets = [x for n in nodes for x in [n] + plots(n)]
elif through:
    targets = [through] + plots(through)
else:
    targets = list(tree["order"])
idx_path = os.path.join(out, "nodes", "index.json")
os.makedirs(os.path.dirname(idx_path), exist_ok=True)
index = opt.read_json(idx_path) or {}
for nid in opt.upstream_closure(tree, targets):
    n = tn[nid]
    if not n["active"] or not keys[nid]:
        continue
    d = opt.node_dir(out, n["step"], keys[nid])
    if os.path.exists(os.path.join(d, "stage.json")) and nid not in (nodes or []):
        print(f"[node {nid} {n['step']}] current")
        index[nid] = {"step": n["step"], "key": keys[nid]}
        continue
    print(f"[node {nid} {n['step']}] running")
    print(f"  working on {nid}")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "plot.png"), "wb").write(b"PNGDATA")
    open(os.path.join(d, "runs.csv"), "w").write("Run,kept\nctrl_1,True\n")
    opt.write_json(os.path.join(d, "stage.json"), {
        "node": nid, "step": n["step"], "key": keys[nid], "params": n["params"],
        "reads": {a: (keys[p] if p else None) for a, p in n["providers"].items()},
        "finished": "2026-01-01T00:00:00+0000", "seconds": 1,
        "summary": {"multiplexed": False} if n["step"] == "read" else {},
        "manifest": {"plots": [{"file": "plot.png", "title": n["step"], "caption": ""}],
                     "tables": [{"file": "runs.csv", "title": "runs", "caption": "", "rows": 1}]}})
    index[nid] = {"step": n["step"], "key": keys[nid]}
    opt.write_json(idx_path, index)
    print(f"[node {nid} {n['step']}] done in 1 s")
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
        self.cfg = pio.default_config(spec, str(report))
        (self.out / "analysis.json").write_text(json.dumps(self.cfg))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, extra_env=None, run=None, inputs=""):
        qc = nodes_of(self.cfg, "qc_matrix")[0]
        spec = {"name": "My analysis!", "out_dir": str(self.out),
                "proteomeio_dir": str(self.pio_dir), "env_path": str(self.env),
                "args": pio.run_args(run or {"through": qc}), "resources": {"cpus": "4"},
                "inputs": inputs}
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
        qc = nodes_of(self.cfg, "qc_matrix")[0]
        self.assertEqual(argv[:4], ["run", str(self.out), "--through", qc])
        self.assertEqual(argv[argv.index("--rscript") + 1], str(self.env / "bin" / "Rscript"))
        self.assertIn(f"[node {qc} qc_matrix] done", r.stdout)
        self.assertTrue(list((self.out / "nodes" / "qc_matrix").glob("*/stage.json")))
        self.assertFalse((self.out / "nodes" / "feature_cut").exists())

    def test_failure_and_missing_r(self):
        r, status = self.run_job({"FAKE_FAIL": "1"})
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 1))
        (self.env / "bin" / "Rscript").unlink()
        r, status = self.run_job()
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 2))
        self.assertIn("Rscript not found", r.stderr)

    def test_inputs_snapshot(self):
        lst = self.tmp / "interim_report_files.txt"
        lst.write_text("/raw/a.raw\n/raw/b.raw\n")
        r, status = self.run_job(inputs=str(lst))
        self.assertEqual(status["state"], "done", r.stderr)
        self.assertEqual((self.out / pio.INPUTS_DONE).read_text(), lst.read_text())
        self.assertFalse((self.out / pio.INPUTS_RUNNING).exists())
        lst.write_text("/raw/a.raw\n/raw/b.raw\n/raw/c.raw\n")
        r, status = self.run_job({"FAKE_FAIL": "1"}, inputs=str(lst))
        self.assertEqual(status["state"], "failed")
        self.assertEqual((self.out / pio.INPUTS_DONE).read_text(), "/raw/a.raw\n/raw/b.raw\n")
        self.assertFalse((self.out / pio.INPUTS_RUNNING).exists())
        self.assertEqual(pio.inputs_list("/d/out/interim/report.parquet"),
                         "/d/out/.autodiann_state/interim_report_files.txt")
        self.assertEqual(pio.inputs_list("/d/out/final/report.parquet"), "")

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
        return {s["id"]: s["state"] for s in a["status"]["nodes"]}

    def node(self, a, nid):
        return next(s for s in a["status"]["nodes"] if s["id"] == nid)

    def test_flow(self):
        code, specs = self.api("GET", "/api/pio/spec")
        self.assertEqual(code, 200, specs)
        spec = specs["spec"]
        self.assertEqual([s["id"] for s in spec["steps"]][:2], ["read", "channel_norm"])
        self.assertIn("labelfree", spec["templates"])

        code, env = self.api("POST", "/api/pio/check")
        self.assertEqual((code, env["problems"]), (200, []), env)
        self.assertEqual(env["orgdbs"], ["hsapiens"])

        code, runs = self.api("POST", "/api/pio/runs", {"report": str(self.report)})
        self.assertEqual(code, 200, runs)
        self.assertEqual(runs["runs"], ["Buffer_1", "ctrl_1", "ctrl_2", "trt_1", "trt_2"])
        # No interim report yet: not an error.
        code, none = self.api("POST", "/api/pio/runs", {"report": str(self.tmp / "diann" / "interim" / "report.parquet")})
        self.assertEqual(code, 200, none)
        self.assertEqual((none["missing"], none["runs"]), (True, []))

        out = self.tmp / "diann" / "proteomeio" / "a1"
        samples = [{"run": r, "include": not r.startswith("Buffer"), "batch": "all",
                    "condition": r.split("_")[0], "time": None} for r in runs["runs"]]
        config = pio.default_config(spec, str(self.report), samples)
        enr = nodes_of(config, "enrich")[0]
        config["nodes"][enr]["skip"] = True
        body = {"name": "a1", "out_dir": str(out), "config": config, "resources": {"cpus": "2"}}
        smp = nodes_of(config, "samples")[0]
        rf = nodes_of(config, "run_filter")[0]
        qc = nodes_of(config, "qc_matrix")[0]
        quant = nodes_of(config, "quant")[0]

        # An invalid config is refused before anything is written.
        bad = json.loads(json.dumps(body))
        bad["config"]["nodes"][rf]["params"] = {"min_proteins_per_run": "lots"}
        code, err = self.api("POST", "/api/pio/save", bad)
        self.assertEqual(code, 400)
        self.assertIn("min_proteins_per_run", err["error"])
        self.assertFalse((out / "analysis.json").exists())

        # Saving writes the settings; every node is "missing" (enrich skipped).
        code, a = self.api("POST", "/api/pio/save", body)
        self.assertEqual(code, 200, a)
        saved = json.loads((out / "analysis.json").read_text())
        self.assertEqual(saved["nodes"][smp]["params"]["samples"], samples)
        self.assertEqual(json.loads((out / pio.UI_FILE).read_text())["name"], "a1")
        st = self.states(a)
        self.assertEqual((st["n1"], st[quant], st[enr]), ("missing", "missing", "skipped"))

        # Run the QC matrix only: what it reads runs first, the rest stays missing.
        code, a = self.api("POST", "/api/pio/submit", dict(body, run={"nodes": [qc]}))
        self.assertEqual(code, 200, a)
        self.assertEqual(a["job_id"], "555")
        self.assertIn(f"--nodes {qc}", (out / "proteomeio_job.sh").read_text().replace("'", ""))
        self.assertIn(str(out), (self.stubs / "sbatch.log").read_text())

        # A second run while the job is queued is refused.
        (self.stubs / "queue.txt").write_text("555|PENDING|0:00|12:00:00||Priority\n")
        job = (out / "proteomeio_job.sh").read_text()
        code, err = self.api("POST", "/api/pio/submit", dict(body, run={}))
        self.assertEqual(code, 502)
        self.assertIn("still running", err["error"])
        self.assertEqual((out / "proteomeio_job.sh").read_text(), job)  # left as submitted
        # ... and so is deleting outputs.
        code, err = self.api("POST", f"/api/pio/{a['id']}/gc", {})
        self.assertEqual(code, 502)
        self.assertIn("running", err["error"])

        self.run_job(out)
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        self.assertEqual(a["status"]["state"], "done", a["status"])
        st = self.states(a)
        self.assertEqual((st["n1"], st[qc], st[quant]), ("current", "current", "missing"))
        rec = self.node(a, qc)["record"]
        self.assertEqual(rec["manifest"]["plots"][0]["file"], "plot.png")
        self.assertNotIn("params", rec)  # not kept in the UI's state file
        self.assertTrue(self.node(a, qc)["dir"].startswith("nodes/qc_matrix/"))
        self.assertIn(f"[node {qc} qc_matrix] done", (out / "proteomeio_555.log").read_text())
        self.assertIn("Done.", "\n".join(a["status"]["progress"]))

        # The log of one node.
        code, lg = self.api("GET", f"/api/pio/{a['id']}/nodelog?node={rf}")
        self.assertEqual(code, 200, lg)
        self.assertIn(f"working on {rf}", lg["text"])
        self.assertNotIn(f"working on {qc}", lg["text"])

        # Changing the run filter makes it stale (and says why); upstream stays current.
        body["config"]["nodes"][rf]["params"] = {"min_proteins_per_run": 900}
        code, a = self.api("POST", "/api/pio/save", body)
        self.assertEqual((self.node(a, rf)["state"], self.node(a, rf)["changed"]),
                         ("stale", ["min_proteins_per_run"]))
        self.assertEqual(self.states(a)[smp], "current")

        # A fork: a second run filter beside the first, with its own chain.
        cfg = body["config"]
        opt = load_options()
        new = opt.fork(cfg, rf, params={"min_proteins_per_run": 50})
        code, a = self.api("POST", "/api/pio/submit", dict(body, run={}))
        self.assertEqual(code, 200, a)
        self.run_job(out)
        log = (out / "proteomeio_555.log").read_text()
        self.assertIn(f"[node {smp} samples] current", log)
        self.assertIn(f"[node {new} run_filter] done", log)
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        st = self.states(a)
        self.assertTrue(all(v in ("current", "skipped", "n/a") for v in st.values()), st)
        branch_dir = self.node(a, new)["dir"]

        # Delete the branch: saved without it, then gc removes its outputs only.
        opt.remove(cfg, new)
        code, a = self.api("POST", "/api/pio/save", body)
        code, a = self.api("POST", f"/api/pio/{a['id']}/gc", {})
        self.assertEqual(code, 200, a)
        self.assertIn(branch_dir, a["removed"])
        self.assertFalse((out / branch_dir).exists())
        self.assertTrue((out / self.node(a, rf)["dir"]).exists())

        # Node plots are served with the token in the URL (img tags send no headers).
        path = f"/api/file?path={out}/{self.node(a, qc)['dir']}/plot.png"
        self.assertEqual(self.api("GET", path, raw=True, token=False)[0], 401)
        code, data = self.api("GET", f"{path}&token={self.store.data['token']}", raw=True, token=False)
        self.assertEqual((code, data), (200, b"PNGDATA"))
        self.assertEqual(self.api("GET", "/api/file?path=/etc/passwd")[0], 400)

        code, lg = self.api("GET", f"/api/pio/{a['id']}/log?offset=-1")
        self.assertIn("[node ", lg["text"])

        # Opening the folder gives back the same analysis and settings.
        code, b = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual((code, b["id"], b["params"]["name"]), (200, a["id"], "a1"))
        self.assertEqual(b["params"]["config"]["nodes"][rf]["params"]["min_proteins_per_run"], 900)

    def test_runs_of_several_reports(self):
        other = self.tmp / "human" / "final" / "report.parquet"
        other.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([self.py, "-c",
                        "import pyarrow as pa, pyarrow.parquet as pq, sys; "
                        "pq.write_table(pa.table({'Run': ['ctrl_1', 'new_1'], 'Precursor.Id': ['a', 'b']}), sys.argv[1])",
                        str(other)], check=True)
        body = {"report": str(self.report), "more_reports": [str(other)]}
        code, res = self.api("POST", "/api/pio/runs", dict(body, combine="merge", report_label="dros"))
        self.assertEqual(code, 200, res)
        self.assertIn("new_1", res["runs"])
        self.assertEqual(res["sources"]["ctrl_1"], "dros,human")
        self.assertEqual(res["sources"]["trt_1"], "dros")
        code, res = self.api("POST", "/api/pio/runs", dict(body, combine="distinct", report_label="a"))
        self.assertEqual(code, 200, res)
        self.assertIn("a/ctrl_1", res["runs"])
        self.assertIn("human/ctrl_1", res["runs"])
        self.assertEqual(res["sources"]["human/new_1"], "human")

    def test_open_version1_folder(self):
        out = self.tmp / "v1"
        (out / "stages" / "load").mkdir(parents=True)
        (out / "stages" / "load" / "stage.json").write_text(json.dumps(
            {"summary": {"multiplexed": False}}))
        (out / "analysis.json").write_text(json.dumps({
            "version": 1, "stages": {"load": {"report": str(self.report)},
                                     "qc": {"run_cut": "gmm"}},
            "enabled": {"go": False}}))
        (out / pio.UI_FILE).write_text(json.dumps({"name": "v1"}))
        code, a = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual(code, 200, a)
        cfg = a["params"]["config"]
        rc = nodes_of(cfg, "run_cut")[0]
        self.assertEqual(cfg["nodes"][rc]["params"]["run_cut"], "gmm")
        # The folder still holds the version-1 config until saved; its old
        # stage outputs are listed.
        self.assertEqual(a["status"]["version"], 1)
        code, a = self.api("POST", "/api/pio/save", {"name": "v1", "out_dir": str(out),
                                                     "config": cfg})
        self.assertEqual(code, 200, a)
        self.assertEqual(a["status"]["legacy"], ["load"])
        code, a = self.api("POST", f"/api/pio/{a['id']}/gc", {"legacy": True})
        self.assertEqual(code, 200, a)
        self.assertFalse((out / "stages").exists())

    def test_open_legacy_folder(self):
        out = self.tmp / "legacy"
        out.mkdir()
        (out / pio.UI_FILE).write_text(json.dumps({
            "name": "old", "report": str(self.report), "modules": {"go": False},
            "values": {"min_proteins_per_run": "100"}, "samples": []}))
        code, a = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual(code, 200, a)
        cfg = a["params"]["config"]
        rf = nodes_of(cfg, "run_filter")[0]
        self.assertEqual(cfg["nodes"][rf]["params"]["min_proteins_per_run"], "100")
        self.assertTrue(cfg["nodes"][nodes_of(cfg, "enrich")[0]]["skip"])
        # Nothing is written until it is saved, so there is no node status yet.
        self.assertEqual(self.states(a), {})
        self.assertIn("no analysis.json", a["status"]["stage_error"])
        self.assertFalse((out / "analysis.json").exists())

    def test_scheduled_after_run(self):
        # Queued from the run form: written now, submitted by autodiann's
        # on_done follow-up once the run has finished.
        from autodiann_ui.server import _schedule_follow_ups
        run_out = self.tmp / "diann"
        run = self.store.add_run("t", str(self.tmp / "autodiann.conf"), str(run_out))
        res = _schedule_follow_ups(self.app, run, {"analysis": True},
                                   {"MULTIPLEX": "false", "INTERIM_UPDATES": "false"})
        self.assertEqual(res, {"analysis": ""})
        aid = self.store.run(run["id"])["auto_analysis"]
        out = Path(self.store.analysis(aid)["out_dir"])
        self.assertEqual(out.parent, run_out / "proteomeio")
        code, got = self.api("GET", f"/api/pio/{aid}")
        self.assertEqual(got["status"]["state"], "waiting")
        cfg = json.loads((out / "analysis.json").read_text())
        self.assertEqual(pio.report_of(cfg), str(run_out / "final" / "report.parquet"))
        self.assertNotIn("samples", cfg["nodes"][nodes_of(cfg, "samples")[0]]["params"])
        self.assertIn("--adapt", (out / "proteomeio_job.sh").read_text())
        hooks = list((run_out / ".autodiann_state" / "on_done").glob("proteomeio-*.sh"))
        self.assertEqual(len(hooks), 1)

        log = self.stubs / "sbatch.log"
        log.write_text("")
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{out} --parsable proteomeio_job.sh", log.read_text())
        self.assertEqual(json.loads((out / ".pio_status.json").read_text())["job_id"], "555")
        self.assertIn("process.py run", (out / "proteomeio_job.sh").read_text().replace("'", ""))

    def test_live_analysis_during_run(self):
        # With interim updates (the default) one analysis is queued after
        # every interim report, and once the run finishes the same analysis
        # switches to the final report, keeping the reviewer's changes.
        from autodiann_ui.server import _follow_run, _schedule_follow_ups
        run_out = self.tmp / "diann-live"
        run = self.store.add_run("t", str(self.tmp / "autodiann.conf"), str(run_out))
        res = _schedule_follow_ups(self.app, run, {"analysis": True}, {})
        self.assertEqual(res, {"analysis": ""})
        rec = self.store.run(run["id"])
        self.assertEqual(rec["live_analysis"], rec["auto_analysis"])
        a = self.store.analysis(rec["auto_analysis"])
        self.assertEqual(a["kind"], "live")
        self.assertFalse(a["name"].endswith("-live"))
        self.assertEqual(len([x for x in self.store.analyses("t") if x.get("run_id") == run["id"]]), 1)
        out = Path(a["out_dir"])
        interim = run_out / "interim" / "report.parquet"
        self.assertEqual(pio.report_of(json.loads((out / "analysis.json").read_text())), str(interim))
        hooks = list((run_out / ".autodiann_state" / "on_interim").glob("proteomeio-*.sh"))
        self.assertEqual(len(hooks), 1)

        log = self.stubs / "sbatch.log"
        log.write_text("")
        # No interim report yet: nothing queued.
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(log.read_text(), "")
        interim.parent.mkdir(parents=True)
        shutil.copy(self.report, interim)
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{out} --parsable proteomeio_job.sh", log.read_text())
        # While that job is queued, the next interim report queues nothing.
        log.write_text("")
        (self.stubs / "queue.txt").write_text("555|PENDING|0:00|12:00:00||Priority\n")
        try:
            r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        finally:
            (self.stubs / "queue.txt").write_text("")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("skipped", r.stdout)
        self.assertEqual(log.read_text(), "")

        # The reviewer changes the tree; the run finishes: the same analysis
        # reads the final report, with the change and GO simplification on.
        cfg = json.loads((out / "analysis.json").read_text())
        rf = nodes_of(cfg, "run_filter")[0]
        cfg["nodes"][rf]["params"]["min_proteins_per_run"] = "123"
        (out / "analysis.json").write_text(json.dumps(cfg))
        final = run_out / "final" / "report.parquet"
        final.parent.mkdir()
        shutil.copy(self.report, final)
        done = list((run_out / ".autodiann_state" / "on_done").glob("proteomeio-*.sh"))
        self.assertEqual(len(done), 1)
        r = subprocess.run(["bash", str(done[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        got = json.loads((out / "analysis.json").read_text())
        self.assertEqual(pio.report_of(got), str(final))
        self.assertEqual(got["nodes"][rf]["params"]["min_proteins_per_run"], "123")
        self.assertEqual({got["nodes"][x]["params"]["simplify"] for x in nodes_of(got, "enrich")}, {True})
        self.assertIn(f"{out} --parsable proteomeio_job.sh", log.read_text())
        # Later interim updates no longer touch it.
        log.write_text("")
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(log.read_text(), "")

        # The UI's copy follows once the run's summary says it is done.
        self.assertEqual(_follow_run(self.app, self.store.analysis(a["id"]))["kind"], "live")
        self.store.update_run(run["id"], summary={"state": "done", "final_files": ["report.parquet"]})
        b = _follow_run(self.app, self.store.analysis(a["id"]))
        self.assertEqual((b["kind"], b["report"]), ("final", str(final)))
        self.assertEqual(pio.report_of(b["params"]["config"]), str(final))
        # A page opened before the switch cannot point it back at the interim report.
        code, saved = self.api("POST", "/api/pio/save", {"name": b["name"], "out_dir": b["out_dir"],
                                                          "run_id": run["id"], "config": cfg})
        self.assertEqual(code, 200, saved)
        self.assertEqual(pio.report_of(saved["params"]["config"]), str(final))
        self.assertEqual(pio.report_of(json.loads((out / "analysis.json").read_text())), str(final))

    def test_no_live_analysis_without_interim_updates(self):
        from autodiann_ui.server import _schedule_follow_ups
        run_out = self.tmp / "diann-nolive"
        run = self.store.add_run("t", str(self.tmp / "autodiann.conf"), str(run_out))
        _schedule_follow_ups(self.app, run, {"analysis": True}, {"INTERIM_UPDATES": "false"})
        self.assertFalse(self.store.run(run["id"]).get("live_analysis"))
        self.assertFalse((run_out / ".autodiann_state" / "on_interim").exists())

    def test_env_problems_block_submit(self):
        self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/x",
                                "proteomeio_dir": str(self.pio_dir), "omics_env": "no-such-env"}, "t")
        try:
            code, env = self.api("POST", "/api/pio/check")
            self.assertIn("conda env 'no-such-env' not found", env["problems"])
            code, err = self.api("POST", "/api/pio/submit", {
                "name": "x", "out_dir": str(self.tmp / "x"),
                "config": pio.default_config(load_options().describe(), str(self.report))})
            self.assertEqual(code, 400)
            self.assertIn("not ready", err["error"])
        finally:
            self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                                    "proteomeio_dir": str(self.pio_dir), "omics_env": str(self.env)}, "t")


@unittest.skipUnless(OPTIONS.exists(), "proteomeio (with options.py) not next to autodiann")
class LocalAnalysisTest(unittest.TestCase):
    """Analyses run on this computer: the report is copied from the "cluster"
    (the local shell here, so the copy is cp -p) into input/, and the job
    runs as a real background process."""

    @classmethod
    def setUpClass(cls):
        cls.py = python_with("pyarrow")
        if not cls.py:
            raise unittest.SkipTest("no python with pyarrow to fake the conda env")
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-pio-local-"))
        cls.env = make_fake_env(cls.tmp, cls.py)
        cls.pio_dir = make_fake_proteomeio(cls.tmp)
        cls.run_out = cls.tmp / "cluster" / "diann"
        cls.report = cls.run_out / "final" / "report.parquet"
        cls.report.parent.mkdir(parents=True)
        subprocess.run([cls.py, "-c",
                        "import pyarrow as pa, pyarrow.parquet as pq, sys; "
                        "pq.write_table(pa.table({'Run': ['ctrl_1','ctrl_2','trt_1','trt_2'], "
                        "'Channel': ['']*4}), sys.argv[1])", str(cls.report)], check=True)
        os.utime(cls.report, (1700000000, 1700000000))
        cls.local_root = cls.tmp / "local"
        cls.store = Store(cls.tmp / "state.json")
        cls.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                               "proteomeio_dir": "", "omics_env": "omics",
                               "local_proteomeio_dir": str(cls.pio_dir), "local_env": str(cls.env),
                               "local_analysis_dir": str(cls.local_root)})
        cls.app = App(cls.store, connection_factory=LocalShell)
        cls.server = make_server(cls.app, 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    api = PioEndToEndTest.api

    def wait_done(self, aid, timeout=60):
        import time
        end = time.time() + timeout
        while time.time() < end:
            code, a = self.api("GET", f"/api/pio/{aid}")
            self.assertEqual(code, 200, a)
            if a["status"]["state"] not in ("fetching", "queued", "running", "waiting"):
                return a
            time.sleep(0.3)
        self.fail(f"analysis {aid} still {a['status']['state']}")

    def test_local_flow(self):
        code, specs = self.api("GET", "/api/pio/spec")  # from the local proteomeio
        self.assertEqual(code, 200, specs)
        self.assertEqual(specs["where"], {"cluster": False, "local": True})
        self.assertEqual(specs["local_dir"], str(self.local_root))
        code, env = self.api("POST", "/api/pio/check", {"where": "local"})
        self.assertEqual(env["problems"], [])

        out = self.local_root / "a1"
        config = pio.default_config(specs["spec"], str(self.report))
        body = {"name": "a1", "out_dir": str(out), "config": config, "where": "local"}
        code, a = self.api("POST", "/api/pio/submit", body)
        self.assertEqual(code, 200, a)
        self.assertEqual(a["where"], "local")
        a = self.wait_done(a["id"])
        self.assertEqual(a["status"]["state"], "done", a["status"])
        self.assertTrue(a["job_id"].isdigit())
        self.assertTrue((out / f"proteomeio_{a['job_id']}.log").is_file())
        # The copy keeps the cluster file's mtime (nodes are keyed on it).
        copy = out / "input" / "report.parquet"
        self.assertEqual(int(copy.stat().st_mtime), 1700000000)
        self.assertEqual(pio.report_of(json.loads((out / "analysis.json").read_text())), str(copy))
        ui = json.loads((out / pio.UI_FILE).read_text())
        self.assertEqual((ui["where"], ui["source_report"]), ("local", str(self.report)))
        self.assertEqual(pio.report_of(a["params"]["config"]), str(self.report))
        states = {s["state"] for s in a["status"]["nodes"] if s["state"] not in ("skipped", "n/a")}
        self.assertEqual(states, {"current"})

        # Outputs are served from this computer.
        node = next(s for s in a["status"]["nodes"] if s.get("dir"))
        code, data = self.api("GET", f"/api/file?path={out}/{node['dir']}/runs.csv", raw=True)
        self.assertEqual((code, data[:3]), (200, b"Run"))

        # Rerun with the report unchanged: not copied again.
        ino = copy.stat().st_ino
        code, a2 = self.api("POST", "/api/pio/submit", dict(body, run={"force": True}))
        self.assertEqual(code, 200, a2)
        self.assertEqual(self.wait_done(a["id"])["status"]["state"], "done")
        self.assertEqual(copy.stat().st_ino, ino)

        # A missing report fails with a note, and nothing runs.
        missing = dict(body, name="a2", out_dir=str(self.local_root / "a2"),
                       config=pio.with_report(config, str(self.tmp / "nope.parquet")))
        code, a3 = self.api("POST", "/api/pio/submit", missing)
        self.assertEqual(code, 200, a3)
        a3 = self.wait_done(a3["id"])
        self.assertEqual(a3["status"]["state"], "failed")
        self.assertIn("no report", a3["status"]["note"])

    def test_replace_running_job(self):
        """A manual run of a live analysis stops the update still running
        (body.replace); without it, the run is refused."""
        import time
        code, specs = self.api("GET", "/api/pio/spec")
        out = self.local_root / "busy"
        out.mkdir(parents=True)
        (out / "proteomeio_job_old.sh").write_text("sleep 60\n")
        old = subprocess.Popen(["bash", "proteomeio_job_old.sh"], cwd=out, start_new_session=True)
        self.addCleanup(lambda: old.poll() is None and old.kill())
        (out / ".pio_status.json").write_text(json.dumps({"state": "running", "job_id": str(old.pid)}))
        body = {"name": "busy", "out_dir": str(out), "where": "local",
                "config": pio.default_config(specs["spec"], str(self.report))}
        code, a = self.api("POST", "/api/pio/submit", body)
        self.assertEqual(code, 502, a)
        self.assertIn("still running", a["error"])
        self.assertIsNone(old.poll())

        code, a = self.api("POST", "/api/pio/submit", dict(body, replace=True))
        self.assertEqual(code, 200, a)
        a = self.wait_done(a["id"])
        self.assertEqual(a["status"]["state"], "done", a["status"])
        self.assertNotEqual(a["job_id"], str(old.pid))
        end = time.time() + 5
        while old.poll() is None and time.time() < end:
            time.sleep(0.1)
        self.assertIsNotNone(old.poll())

    def test_local_follow_ups(self):
        from autodiann_ui.server import _drive_local, _schedule_follow_ups
        run = self.store.add_run("t", str(self.tmp / "cluster" / "autodiann.conf"), str(self.run_out))
        res = _schedule_follow_ups(self.app, run, {"analysis": True, "analysis_where": "local"}, {})
        self.assertEqual(res, {"analysis": ""})
        rec = self.store.run(run["id"])
        self.assertTrue(rec["local_follow"])
        self.assertEqual(rec["live_analysis"], rec["auto_analysis"])
        live = self.store.analysis(rec["live_analysis"])
        self.assertEqual((live["where"], live["kind"]), ("local", "live"))
        self.assertTrue(live["out_dir"].startswith(str(self.local_root / "cluster")))
        simplify = lambda a: [a["params"]["config"]["nodes"][x]["params"].get("simplify")  # noqa: E731
                              for x in nodes_of(a["params"]["config"], "enrich")]
        self.assertEqual(set(simplify(live)), {False})  # live: fast enrichment
        code, got = self.api("GET", f"/api/pio/{live['id']}")
        self.assertEqual(got["status"]["state"], "waiting")
        self.assertIn("this computer", got["status"]["note"])

        # A new interim report starts the analysis, once.
        interim = self.run_out / "interim" / "report.parquet"
        interim.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.report, interim)
        summary = {"state": "running", "active": True, "final_files": [],
                   "interim": {"updated_at": "2026-01-01T10:00:00", "files": 4, "state": "done"}}
        self.store.update_run(run["id"], summary=summary)
        _drive_local(self.app, self.store.run(run["id"]))
        self.assertEqual(self.wait_done(live["id"])["status"]["state"], "done")
        fed = self.store.analysis(live["id"])["fed"]
        _drive_local(self.app, self.store.run(run["id"]))  # same report: nothing new
        self.assertNotIn(live["id"], self.app._fetching)
        self.assertEqual(self.store.analysis(live["id"])["fed"], fed)

        # The reviewer edits the tree; when the run finishes the same
        # analysis reruns on the final report with it.
        lp = self.store.analysis(live["id"])["params"]
        rf = nodes_of(lp["config"], "run_filter")[0]
        lp["config"]["nodes"][rf]["params"]["min_proteins_per_run"] = "123"
        self.store.update_analysis(live["id"], params=lp)
        self.store.update_run(run["id"], summary=dict(summary, state="done", active=False,
                                                       final_files=["report.parquet"]))
        _drive_local(self.app, self.store.run(run["id"]))
        f = self.wait_done(live["id"])
        self.assertEqual(f["status"]["state"], "done", f["status"])
        self.assertEqual(f["kind"], "final")
        cfg = json.loads((Path(live["out_dir"]) / "analysis.json").read_text())
        self.assertEqual(cfg["nodes"][rf]["params"]["min_proteins_per_run"], "123")
        self.assertEqual({cfg["nodes"][x]["params"]["simplify"] for x in nodes_of(cfg, "enrich")},
                         {True})  # the final report: GO terms simplified again
        self.assertEqual(pio.report_of(f["params"]["config"]), str(self.report))
        self.assertFalse(self.store.run(run["id"])["local_follow"])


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
            self.assertEqual({s["state"] for s in json.loads(r.stdout)["nodes"]},
                             {"missing", "skipped"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StatusParseTest(unittest.TestCase):
    """PioRemote.status turns the cluster's answer into node states."""

    def status(self, queue, nodes):
        from autodiann_ui.remote import SEP

        class Fake:
            def _run(self, script, timeout=None):
                parts = ['{"state": "running", "job_id": "42"}', "42", queue, "",
                         "/o/proteomeio_42.log", json.dumps({"nodes": nodes, "error": ""})]
                return 0, (SEP + "\n").join(p + "\n" for p in parts).encode(), b""
        return pio.PioRemote(Fake(), "/pio", "env").status("/o", "42")

    def test_running_with_earlier_settings(self):
        # The job runs enrich with the settings it started with; they were
        # edited since, so options.py calls the node stale.
        nodes = [{"id": "n1", "state": "current", "attempt": {"state": "done"}},
                 {"id": "n15", "state": "stale", "attempt": {"state": "running", "key": "old"}}]
        s = self.status("42|RUNNING|3:00|12:00:00|gpu20|None\n#rc=0", nodes)
        self.assertTrue(s["active"])
        by = {n["id"]: n for n in s["nodes"]}
        self.assertEqual(by["n15"]["state"], "running")
        self.assertTrue(by["n15"]["running_old"])
        self.assertEqual(by["n1"]["state"], "current")
        self.assertNotIn("running_old", by["n1"])

    def test_ended_job_interrupts_running_node(self):
        nodes = [{"id": "n15", "state": "running", "attempt": {"state": "running"}}]
        s = self.status("#rc=0", nodes)
        self.assertFalse(s["active"])
        self.assertEqual(s["nodes"][0]["state"], "interrupted")


class FollowUpFinaliseTest(unittest.TestCase):
    """The run's analysis, once the run finishes, reads the final report with
    the final parameters (GO simplification back on), in place."""

    def test_finalise_sets_final_params(self):
        tmp = Path(tempfile.mkdtemp(prefix="adui-final-"))
        try:
            out = tmp / "a"
            out.mkdir()
            (out / "analysis.json").write_text(json.dumps({"nodes": {
                "n1": {"step": "read", "params": {"report": "/x/interim/report.parquet"}},
                "n2": {"step": "enrich", "params": {"simplify": False, "go_organism": "mmusculus"}}}}))
            report = tmp / "report.parquet"
            report.write_text("x")
            script = pio.follow_up_script(str(out), str(report), finalise=True)
            script = script.split("cd \"$OUT\"")[0]  # up to the sbatch
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            cfg = json.loads((out / "analysis.json").read_text())
            self.assertEqual(cfg["nodes"]["n1"]["params"]["report"], str(report))
            self.assertEqual(cfg["nodes"]["n2"]["params"],
                             {"simplify": True, "go_organism": "mmusculus"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ReportSourcesTest(unittest.TestCase):
    def test_labels_match_proteomeio(self):
        params = {"report": "/a/dros/final/report.parquet", "report_label": "",
                  "more_reports": ["/b/human/diann-result/final/report.parquet",
                                   "mine = /c/x.parquet", "/d/human/final/report.parquet"]}
        got = pio.report_sources(params)
        self.assertEqual([lab for lab, _ in got], ["dros", "human", "mine", "human-2"])
        if OPTIONS.exists():
            self.assertEqual(got, load_options().report_sources(params))
        with self.assertRaises(ValueError):
            pio.report_sources(dict(params, more_reports=["x = /b", "x = /c"]))

    def test_local_copies_keep_labels(self):
        cfg = {"nodes": {"n1": {"step": "read", "params": {
            "report": "/c/dros/final/report.parquet",
            "more_reports": ["/c/human/final/report.parquet"]}}}}
        out = pio.with_report(cfg, "/l/input/report.parquet", "/l")
        p = out["nodes"]["n1"]["params"]
        self.assertEqual(p["report"], "/l/input/report.parquet")
        self.assertEqual(p["report_label"], "dros")
        self.assertEqual(p["more_reports"], ["human = /l/input/more/human.parquet"])
        self.assertEqual([lab for lab, _ in pio.report_sources(p)], ["dros", "human"])
        # Without out_dir (a cluster analysis) the further reports stay.
        self.assertEqual(pio.with_report(cfg, "/x.parquet")["nodes"]["n1"]["params"]["more_reports"],
                         ["/c/human/final/report.parquet"])


class RunFoldersTest(unittest.TestCase):
    """The folder each run's raw file came from, for batches by folder."""

    def test_folders_and_labels(self):
        paths = ["/data/2026-01-05/a.raw", "/data/2026-01-05/b.raw",
                 "/data/2026-02-10/c.raw", "/out/.stage/2026-02-10__a.raw",
                 "/other/2026-01-05/d.d"]
        stagemap = ["/out/.stage/2026-02-10__a.raw\t/data/2026-02-10/a.raw"]
        folders, labels = pio.run_folders(paths, stagemap)
        self.assertEqual(folders["a"], "/data/2026-01-05")
        self.assertEqual(folders["2026-02-10__a"], "/data/2026-02-10")  # staged: its source
        self.assertEqual(folders["d"], "/other/2026-01-05")
        # Two folders named 2026-01-05: told apart by their parents.
        self.assertEqual(labels["a"], "data/2026-01-05")
        self.assertEqual(labels["d"], "other/2026-01-05")
        self.assertEqual(labels["c"], "data/2026-02-10")

    def test_unique_names_are_plain(self):
        _, labels = pio.run_folders(["/x/day1/a.raw", "/x/day2/b.mzML"])
        self.assertEqual(labels, {"a": "day1", "b": "day2"})
