"""Tests for the proteomeio Analysis tab (autodiann_ui.pio and its API).

The end-to-end test runs the server over the local shell with a fake conda
env and a fake proteomeio process.py, and executes the generated Slurm job
script directly with bash. Run from ui/:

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
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6300010000050001"
                    "0d0a2db40000000049454e44ae426082")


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


class BuildArgsTest(unittest.TestCase):
    def params(self, **values):
        return {"modules": {}, "values": values}

    def test_defaults(self):
        args = pio.build_args(pio.defaults(), False)
        self.assertIn("--contam-tag", args)
        self.assertEqual(args[args.index("--feature-cut") + 1], "true")
        self.assertNotIn("--channels", args)

    def test_toggles(self):
        p = {"modules": {"contaminants": False, "feature_cut": True, "go": False, "rna": True},
             "values": {"feature_cut_mode": "max-missing", "feature_cut_n": "12",
                        "dea_scheme": "reference", "reference_condition": "ctrl",
                        "missingness_covariate": False, "rna_path": "/x/rna.csv",
                        "contam_keywords": "Blank, Wash", "recompute": True}}
        args = pio.build_args(p, False)
        for flag in ["--no-remove-contaminants", "--no-go-analysis", "--no-missingness-covariate",
                     "--recompute"]:
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--feature-cut") + 1], "12")
        self.assertEqual(args[args.index("--reference-condition") + 1], "ctrl")
        self.assertEqual(args[args.index("--contam-keywords") + 1:][:2], ["Blank", "Wash"])
        self.assertEqual(args[args.index("--rna-path") + 1], "/x/rna.csv")

    def test_multiplex_and_turnover(self):
        p = {"modules": {"turnover": True},
             "values": {"channels": "L M H", "sum_channels": "M,H", "doubling_time": "estimate",
                        "turnover_use_imputed": True}}
        args = pio.build_args(p, True)
        self.assertEqual(args[args.index("--channels") + 1], "L,M,H")
        self.assertEqual(args[args.index("--sum-channels") + 1], "M,H")
        self.assertEqual(args[args.index("--doubling-time") + 1], "estimate")
        self.assertIn("--turnover-use-imputed", args)
        # Multiplex options are dropped for a label-free report.
        self.assertNotIn("--turnover-new", pio.build_args(p, False))

    def test_invalid(self):
        with self.assertRaises(ValueError):
            pio.build_args(self.params(dea_scheme="reference"), False)
        with self.assertRaises(ValueError):
            pio.build_args(self.params(pval_thresh="small"), False)
        with self.assertRaises(ValueError):
            pio.build_args({"modules": {"turnover": True}, "values": {"doubling_time": "soon"}}, True)

    def test_metadata_csv(self):
        samples = [{"run": "a,1", "batch": "B1", "condition": "ctrl", "time": "24"},
                   {"run": "b", "condition": "trt", "time": "12", "include": True},
                   {"run": "blank", "include": False}]
        self.assertEqual(pio.metadata_csv(samples, False),
                         'run,batch,condition\n"a,1",B1,ctrl\nb,all,trt\n')
        self.assertIn("time", pio.metadata_csv(samples, True).splitlines()[0])
        with self.assertRaises(ValueError):
            pio.metadata_csv([{"run": "a", "condition": "c"}], True)  # no time
        with self.assertRaises(ValueError):
            pio.metadata_csv([{"run": "a", "include": False}], False)

    def test_args_accepted_by_proteomeio(self):
        """Generated options parse with proteomeio's own argparse parser."""
        if not (PACKAGES / "proteomeio" / "process.py").exists():
            self.skipTest("proteomeio not next to autodiann")
        py = python_with("pandas", "numpy", "matplotlib")
        if not py:
            self.skipTest("no python with proteomeio's dependencies")
        cases = [
            pio.build_args(pio.defaults(), False),
            pio.build_args({"modules": {"go": False, "feature_cut": False, "contaminants": False},
                            "values": {"dea_scheme": "vs-mean"}}, False),
            pio.build_args({"modules": {"turnover": True},
                            "values": {"channels": "L M H", "sum_channels": "M H",
                                       "normalize_channel": "L", "doubling_time": "20"}}, True),
        ]
        code = ("import sys, json; sys.path.insert(0, sys.argv[1]); "
                "from proteomeio.process import _build_parser; "
                "a = _build_parser().parse_args(json.loads(sys.argv[2])); print('ok')")
        for args in cases:
            r = subprocess.run([py, "-c", code, str(PACKAGES),
                                json.dumps(["r.parquet", "out", "--metadata-csv", "m.csv", *args])],
                               capture_output=True, text=True)
            if "ModuleNotFoundError" in r.stderr:
                self.skipTest(f"proteomeio import needs more packages: {r.stderr.strip().splitlines()[-1]}")
            self.assertEqual(r.stdout.strip(), "ok", f"{args}\n{r.stderr}")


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


FAKE_PROCESS = r'''
import json, os, sys
report, out = sys.argv[1], sys.argv[2]
print("[1/11] Loading report...")
print("[5/9] Building DEA contrast groups...")
os.makedirs(os.path.join(out, "plots"), exist_ok=True)
os.makedirs(os.path.join(out, "tables", "limpa"), exist_ok=True)
open(os.path.join(out, "plots", "volcano_trt_vs_ctrl.png"), "wb").write(bytes.fromhex(sys.argv[-3]) if False else b"PNGDATA")
open(os.path.join(out, "tables", "limpa", "protein_quant.csv"), "w").write("Run,P1\na,1\n")
json.dump(sys.argv[1:], open(os.path.join(out, "argv.json"), "w"))
if os.environ.get("FAKE_FAIL"):
    print("Traceback: something broke", file=sys.stderr)
    sys.exit(1)
print("Done. Outputs in: " + out)
'''


class JobScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-pio-job-"))
        self.env = make_fake_env(self.tmp, sys.executable)
        self.pio_dir = self.tmp / "proteomeio"
        self.pio_dir.mkdir()
        (self.pio_dir / "process.py").write_text(FAKE_PROCESS)
        self.out = self.tmp / "out with space"
        self.out.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, extra_env=None):
        spec = {"name": "My analysis!", "out_dir": str(self.out), "report": "/r/report.parquet",
                "proteomeio_dir": str(self.pio_dir), "env_path": str(self.env),
                "args": pio.build_args(pio.defaults(), False), "resources": {"cpus": "4"}}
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
        self.assertEqual(argv[:2], ["/r/report.parquet", str(self.out)])
        self.assertEqual(argv[argv.index("--metadata-csv") + 1], f"{self.out}/metadata.csv")
        self.assertEqual(argv[argv.index("--rscript") + 1], str(self.env / "bin" / "Rscript"))
        self.assertIn("[5/9]", r.stdout)

    def test_failure_and_missing_r(self):
        r, status = self.run_job({"FAKE_FAIL": "1"})
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 1))
        (self.env / "bin" / "Rscript").unlink()
        r, status = self.run_job()
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 2))
        self.assertIn("Rscript not found", r.stderr)

    def test_bad_resources(self):
        with self.assertRaises(ValueError):
            pio.job_script({"name": "x", "out_dir": "/o", "report": "/r", "proteomeio_dir": "/p",
                            "env_path": "/e", "args": [], "resources": {"mem": "64G; rm -rf /"}})


class PioEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = python_with("pyarrow")
        if not cls.py:
            raise unittest.SkipTest("no python with pyarrow to fake the conda env")
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-pio-e2e-"))
        cls.env = make_fake_env(cls.tmp, cls.py)
        cls.pio_dir = cls.tmp / "proteomeio"
        cls.pio_dir.mkdir()
        (cls.pio_dir / "process.py").write_text(FAKE_PROCESS)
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

    def test_flow(self):
        code, spec = self.api("GET", "/api/pio/modules")
        self.assertEqual(code, 200)
        self.assertIn("turnover", [m["id"] for m in spec["modules"]])

        code, env = self.api("POST", "/api/pio/check")
        self.assertEqual((code, env["problems"]), (200, []), env)
        self.assertEqual(env["env_path"], str(self.env))
        self.assertEqual(env["orgdbs"], ["hsapiens"])

        code, runs = self.api("POST", "/api/pio/runs", {"report": str(self.report)})
        self.assertEqual(code, 200, runs)
        self.assertEqual(runs["runs"], ["Buffer_1", "ctrl_1", "ctrl_2", "trt_1", "trt_2"])
        self.assertEqual((runs["channels"], runs["source"]), ([], "report"))

        out = self.tmp / "diann" / "proteomeio" / "a1"
        samples = [{"run": r, "include": not r.startswith("Buffer"), "batch": "all",
                    "condition": r.split("_")[0]} for r in runs["runs"]]
        body = {"name": "a1", "report": str(self.report), "out_dir": str(out),
                "modules": {"go": False}, "values": {"dea_scheme": "pairwise"},
                "samples": samples, "resources": {"cpus": "2"}, "multiplexed": False}
        code, a = self.api("POST", "/api/pio/submit", body)
        self.assertEqual(code, 200, a)
        self.assertEqual(a["job_id"], "555")
        self.assertEqual(a["status"]["state"], "lost")  # submitted, but not in the (stub) queue
        self.assertEqual((out / "metadata.csv").read_text().splitlines()[1:],
                         ["ctrl_1,all,ctrl", "ctrl_2,all,ctrl", "trt_1,all,trt", "trt_2,all,trt"])
        self.assertEqual(json.loads((out / "proteomeio_ui.json").read_text())["samples"], samples)
        self.assertIn("--no-go-analysis", (out / "proteomeio_job.sh").read_text())
        self.assertIn(str(out), (self.stubs / "sbatch.log").read_text())

        # A second submit to the same folder while the job is queued is refused.
        (self.stubs / "queue.txt").write_text("555|PENDING|0:00|12:00:00||Priority\n")
        code, err = self.api("POST", "/api/pio/submit", body)
        self.assertEqual(code, 502)
        self.assertIn("still running", err["error"])
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        self.assertEqual(a["status"]["state"], "queued")

        # Run the job script itself (as Slurm would) and check the results view.
        (self.stubs / "queue.txt").write_text("555|RUNNING|0:10|12:00:00|cn01|None\n")
        r = subprocess.run(["bash", str(out / "proteomeio_job.sh")],
                           env={**os.environ, "SLURM_JOB_ID": "555"}, capture_output=True, text=True)
        (out / "proteomeio_555.log").write_text(r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr)
        (self.stubs / "queue.txt").write_text("")
        code, a = self.api("GET", f"/api/pio/{a['id']}")
        s = a["status"]
        self.assertEqual(s["state"], "done", s)
        self.assertEqual(s["plots"], ["plots/volcano_trt_vs_ctrl.png"])
        self.assertIn("tables/limpa/protein_quant.csv", s["tables"])
        self.assertEqual(s["progress"][-1], f"Done. Outputs in: {out}")
        self.assertTrue(s["log"].endswith("proteomeio_555.log"))

        code, lg = self.api("GET", f"/api/pio/{a['id']}/log?offset=-1")
        self.assertIn("[1/11] Loading report", lg["text"])

        # Images are served with the token in the URL (img tags send no headers).
        path = f"/api/file?path={out}/plots/volcano_trt_vs_ctrl.png"
        self.assertEqual(self.api("GET", path, raw=True, token=False)[0], 401)
        code, data = self.api("GET", f"{path}&token={self.store.data['token']}", raw=True, token=False)
        self.assertEqual((code, data), (200, b"PNGDATA"))
        self.assertEqual(self.api("GET", "/api/file?path=/etc/passwd")[0], 400)

        # Reopening the folder gives back the saved settings.
        code, saved = self.api("POST", "/api/pio/load", {"out_dir": str(out)})
        self.assertEqual(saved["name"], "a1")
        code, lst = self.api("GET", "/api/pio")
        self.assertEqual([x["name"] for x in lst], ["a1"])

    def test_scheduled_after_run(self):
        # Queued from the run form: written now, submitted by autodiann's
        # on_done follow-up once the run has finished.
        from autodiann_ui.server import _schedule_follow_ups
        run_out = self.tmp / "diann"
        run = self.store.add_run("t", str(self.tmp / "autodiann.conf"), str(run_out))
        res = _schedule_follow_ups(self.app, run, {"analysis": True}, {"MULTIPLEX": "false"})
        self.assertEqual(res, {"analysis": ""})
        aid = self.store.run(run["id"])["auto_analysis"]
        a = self.store.analysis(aid)
        out = Path(a["out_dir"])
        self.assertEqual(out.parent, run_out / "proteomeio")
        code, got = self.api("GET", f"/api/pio/{aid}")
        self.assertEqual(got["status"]["state"], "waiting")
        hooks = list((run_out / ".autodiann_state" / "on_done").glob("proteomeio-*.sh"))
        self.assertEqual(len(hooks), 1)

        state = run_out / ".autodiann_state"
        (state / "final_files.txt").write_text("/raw/ctrl_1.raw\n/raw/trt_1.raw\n")
        log = self.stubs / "sbatch.log"
        log.write_text("")
        r = subprocess.run(["bash", str(hooks[0])], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{out} --parsable proteomeio_job.sh", log.read_text())
        self.assertEqual((out / "metadata.csv").read_text(),
                         "run,batch,condition\nctrl_1,all,unknown\ntrt_1,all,unknown\n")
        self.assertEqual(json.loads((out / ".pio_status.json").read_text())["job_id"], "555")
        # The job's own command line was built from the default settings.
        self.assertIn("--contam-tag",
                      (out / "proteomeio_job.sh").read_text())

    def test_env_problems_block_submit(self):
        self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/x",
                                "proteomeio_dir": str(self.pio_dir), "omics_env": "no-such-env"}, "t")
        try:
            code, env = self.api("POST", "/api/pio/check")
            self.assertIn("conda env 'no-such-env' not found", env["problems"])
            code, err = self.api("POST", "/api/pio/submit", {
                "name": "x", "report": str(self.report), "out_dir": str(self.tmp / "x"),
                "samples": [{"run": "a", "condition": "c"}]})
            self.assertEqual(code, 400)
            self.assertIn("not ready", err["error"])
        finally:
            self.store.put_profile({"name": "t", "target": "localhost", "autodiann_dir": "/nonexistent",
                                    "proteomeio_dir": str(self.pio_dir), "omics_env": str(self.env)}, "t")


if __name__ == "__main__":
    unittest.main()
