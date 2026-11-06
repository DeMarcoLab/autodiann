# autodiann-ui

A local web UI for autodiann. You configure a run, submit it to Slurm, watch its progress and log, and download the results from your own Mac, Linux or Windows machine. The pipeline itself still runs on the cluster.

- **Nothing to install on the cluster** beyond autodiann itself. All cluster access goes through your normal `ssh` (your `~/.ssh/config`, keys and agent).
- **Runs survive disconnects.** Jobs run under Slurm, so closing the UI, putting the laptop to sleep or losing the network has no effect on them. When you reconnect, the UI picks up from the job's status file.
- **No dependencies.** Needs only Python 3.8+ (macOS's built-in `python3` is enough) and the OpenSSH client (built into macOS, Linux and Windows 10/11).

## Install and start

```bash
# run without installing, from this directory
python3 -m autodiann_ui

# or install the `autodiann-ui` command
pipx install ./ui        # or: uv tool install ./ui
autodiann-ui
```

It prints a link and opens it in your browser. **Keep that terminal open.** If the cluster asks for a password or two-factor code, the prompt appears there, and you log in once per session. With key-based login there is no prompt, and the UI reconnects by itself after a dropped connection.

On Windows, run the same commands in PowerShell or Command Prompt, using `py` in place of `python3` if that is how Python is installed (`py -m autodiann_ui`). If `ssh` is not found, install the OpenSSH client under Settings > System > Optional features. Start it from a console window rather than by double-clicking `pythonw`, because the login prompt needs a console.

Options: `--port N` (default 8765; another port is picked if it is busy), `--no-browser`, `--state FILE`.

## First use

1. **Settings → Add cluster.** Give the profile a name, the SSH host (as you would type after `ssh`, e.g. `semc-head` or `you@semc-head`), and the directory on the cluster that holds `autodiann.sh` and `conf_schema.py`. Then click **Save & test connection**. The test checks that autodiann, `sbatch` and `python3` are found.
2. **Runs → New run.** Pick the analysis directory on the cluster, fill in the form, and click **Validate** or **Save & submit**. The form is built from the cluster's `autodiann.conf` template, so it always matches the installed autodiann version.
3. On the run page you can follow the phase, progress, Slurm state and live log. From there you can **Finalize now** (`crossrun.sh`), **Cancel job**, **Resubmit**, and download files from `OUT_DIR` (by default into `~/Downloads/autodiann/<run>/`).

Runs started from the command line can be added with **Find running jobs**, which lists your queued and running `autodiann` jobs. You can also use **Open existing config…** to add a run by its config file.

## Analysis tab (proteomeio)

Runs [proteomeio](../../proteomeio) on a DIA-NN `report.parquet` as a sequence of independent **stages**, each run as a Slurm job on demand: load and clean, run QC, feature cut, limpa quantification, differential abundance, plots (PCA, SE-weighted MDS, per-condition ID depth box/violin, volcano), and optionally GO enrichment, RNA correlation and pulsed-SILAC turnover. Every stage reads only its own parameters and the outputs of the stages it depends on, so you can change a setting, rerun just the stages it affects, look at the result and tune again. proteomeio itself is not modified by the UI.

- **Setup:** in Settings, set the cluster's **proteomeio directory** (the folder containing `process.py` and `options.py`) and the **conda env** (default `omics`). The env needs python with pandas and **pyarrow**, and **R** with **limpa**, **clusterProfiler** and the `org.*.eg.db` package for each organism. The page checks for these on open, by file presence only, and refuses to run until they are there.
- **The form comes from the cluster.** The stages, their parameters, defaults and help text are read from the cluster's proteomeio (`options.py describe`, standard library only, run on the login node), so the form always matches the code that runs. Parameters a stage rarely needs are under **Advanced**.
- **Start:** **Analyze with proteomeio** on a finished run's page, or **New analysis** for any report. The **Run QC** stage holds the samples table: tick runs, set condition and batch (type them, or **Runs containing … → Set condition / Set batch**), and a pulse time for turnover. Once Load has run, the table shows each run's identified peptides and protein groups and duplicate runs; once Run QC has run, the decision for each run (kept, or why not). The **Override** column keeps or drops a run whatever the filters say.
- **Stage states:** *Current* (outputs match the saved settings), *Stale* (with the reason: which settings changed, or which upstream stage was rerun), *Not run*, *Running*, *Failed* (with the error and traceback), *Edited, not saved*. Each stage shows its summary, plots and tables (**View** opens a table in the page).
- **Running:** **Run** on a stage reruns that stage and any stale stage it reads; stages after it become stale. **Run stale stages through here** runs everything stale up to that stage, and **Run all stale stages** everything. **Save** writes the settings without running. Settings are validated on the cluster (`options.py check`) before anything is written; a run is refused while the analysis's previous job is still queued or running. A failed or cancelled stage keeps its previous outputs.
- **Files:** the output folder holds `analysis.json` (the settings, also usable with `process.py run` directly), `proteomeio_ui.json` (name, Slurm resources), `proteomeio_job.sh`, the job logs and `stages/<id>/` (outputs and `stage.json`). **Open analysis folder…** reopens one, including folders written by the earlier module-based version of this tab (their settings are converted; their old outputs are not reused).
- **After a run finishes:** when queued from the run form, the analysis runs every stage with default settings and no samples table (all runs, one batch, no conditions); open it, assign conditions, and rerun from Run QC.

The login node only writes settings, validates them with `options.py`, submits jobs, and reads status (`options.py status`), logs and output files. All computation happens in the jobs. Submissions use `command sbatch`, which bypasses any `sbatch` shell function in your login profile.

## Inspect tab (raw data)

Shows the raw spectra and chromatograms behind a run's identifications, using [alpharaw](https://github.com/MannLabs/alpharaw) to read Thermo `.raw` (and `.mzML`) files.

- **Setup:** in Settings, set the **conda env for raw-data inspection** (default `alphaviz`). It needs alpharaw, h5py and pyarrow; for Thermo `.raw` it also needs the .NET runtime in `<env>/lib/dotnet` (the jobs set `DOTNET_ROOT` and use alpharaw's `coreclr` runtime when that folder exists).
- **Prepare:** **Inspect raw data** on a run's page (or the Inspect tab) lists the raw files autodiann processed. Files autodiann processed under a staged, disambiguated name are mapped back to the real file through `staged_map.tsv`. **Convert … and index** submits a Slurm array job that converts each missing, changed or failed file to an HDF file (one task per file, about 20 s and under 1 GB of memory for a 0.5 GB file), followed by a job, dependent on the array, that indexes the run's `final/report.parquet`. Everything goes to `OUT_DIR/inspect/` (raw/`<run>`.hdf is about 20% of the raw file's size, plus `index.h5`, `qc.json`, the job scripts and logs). Partition, resources and how many files convert at once are under **Slurm settings**.
- **Run QC:** per run, precursors and protein groups at 1% FDR, median peak width, median |RT − predicted RT|, the DIA window scheme and cycle time, and the MS1 TIC/BPC.
- **Fragment coverage:** the index job also matches every identification's b/y ions in the MS2 spectrum nearest its apex (at the run's MS2 mass accuracy, or `MZ_ERROR`, else 20 ppm). Coverage is the share of peptide bonds explained by at least one matched ion; precursors and protein groups show the mean over their identifications. Indexes built before this need **Rebuild** for coverage and protein groups.
- **Protein groups:** search by protein ID, name or gene. Columns: precursors, peptides, runs, best and global PG q-value, median `PG.MaxLFQ` and fragment coverage. Click a group to see its q-value, quantity, precursor count and coverage per run, and to restrict the precursor list to that group (clear it with the × on the filter or **Show all precursors**).
- **Precursors:** search by sequence, gene or protein, with best and global q-value, median quantity and fragment coverage. Opening one shows its RT, peak, q-value, quantity and coverage in every run (click a run to open it). For the chosen run, the top six b/y fragment traces (MS2, from the precursor's isolation window) and the M, M+1, M+2 isotope traces (MS1), with DIA-NN's peak boundaries shaded, and the MS2 spectrum nearest the apex with matched b/y ions labelled. Below it, a fragment ladder (bonds explained by matched b and y ions) and a sortable table of every b/y ion: m/z, XIC area over the integrated peak, peak-shape correlation with the top fragments, and the matched intensity and ppm error in the spectrum shown; click an ion to add or remove its trace. Click a time to see its spectrum, drag to zoom and double-click to reset. Fragment masses are computed from `Modified.Sequence`; a modification the built-in UniMod table doesn't know is sized from the reported precursor m/z. Matching tolerance defaults to the run's MS2 mass accuracy.
- **Compare across runs:** the summed fragment trace in every run, as small multiples, with the fragments chosen in the run where the precursor is most intense.

Lookups for one run read only the spectra in the precursor's retention-time range from the HDF files (one contiguous slice) and run directly on the login node: well under a second, tens of MB. **Compare across runs** reads every run, so it runs as a short `srun` job (2 CPUs, 4 GB, 10 min) on the same partition, and waits for a node. The cluster-side code is `cluster/inspect_tool.py`, sent with each lookup so it always matches the UI version.

## How it works

| Piece | What it does |
|---|---|
| `ssh.py` | macOS/Linux transport. Opens one SSH master connection (`ControlMaster`, socket `~/.ssh/autodiann-ui-%C`) and runs every command over it with `BatchMode`. Scripts are sent on stdin to `bash -l -s`, so values are never parsed by your login shell |
| `session.py` | Windows transport. Windows' OpenSSH has no `ControlMaster`, so this keeps a single `ssh <host> bash -l` session open and sends each script over it. Replies are length-prefixed frames, which keeps the channel binary-safe, so downloads also travel over this session in 4 MB chunks: one login, and an interrupted download resumes where it stopped. Requests run one at a time; status polls slot in between download chunks. Set `AUTODIANN_UI_TRANSPORT=session` to use it on macOS/Linux too |
| `pio.py` | The Analysis tab: the analysis config (defaults from the cluster's stage spec, conversion of module-based settings), the Slurm job script (`process.py run` with a stage selection), and the cluster-side operations (environment check, stage spec, run listing, save/validate, submit, stage status) |
| `inspect.py`, `cluster/inspect_tool.py` | The Inspect tab: the conversion and index job scripts, cache status, and lookups. `inspect_tool.py` runs on the cluster (Python 3.8+, numpy and h5py for lookups) |
| `remote.py` | The cluster-side operations, each one short bash script: read and write the config, `autodiann.sh --validate --json`, submit, read `status.json` together with one `squeue` call and `sacct`, read the log from a byte offset, `crossrun.sh`, `scancel`, list directories |
| `conffile.py` | Writes form values into `autodiann.conf`. It rewrites only lines whose values changed and keeps your comments and any keys the form doesn't show. The previous version is kept as `autodiann.conf.bak` |
| `server.py` | Local JSON API on `127.0.0.1`. Requests need the access key from the printed link and a localhost `Host` header |
| `static/` | The browser UI (plain HTML/CSS/JS, no build step) |

**Submitting:** the config is written to a temporary file in the analysis directory and validated. If validation finds errors, nothing is saved and nothing is submitted. Otherwise the file is moved into place and `autodiann.sh` is run from that directory, exactly as you would from the command line. Validation also refuses a second job for an `OUT_DIR` that already has one queued or running.

**Monitoring:** run state comes from `OUT_DIR/.autodiann_state/status.json` (see "Status file" in the main README), checked against `squeue`. A job that has left the queue while its status file still says running is shown as **Lost**, with the reason `sacct` gives (e.g. `NODE_FAIL`, `OUT_OF_MEMORY`). The UI polls every 4–10 s while a job is active and every minute otherwise.

**Downloads:** on macOS/Linux, `scp` runs over the shared connection. On Windows, files are read in chunks over the session. Each file is written to `<name>.part` and renamed when complete, and gets the cluster file's modification time. Downloading again resumes partial files and skips files whose size and modification time already match, so re-downloading `final/` after a rerun only fetches what changed.

**Local state:** the access key, cluster profiles and list of runs are kept in `~/Library/Application Support/autodiann-ui/state.json` on macOS, `~/.config/autodiann-ui/state.json` on Linux, and `%APPDATA%\autodiann-ui\state.json` on Windows. Forgetting a run only removes it from this list; nothing on the cluster is deleted.

## Requirements on the cluster

- autodiann with `conf_schema.py`, `--validate` and the status file (this repository)
- `python3` on the login node `PATH`
- `sbatch`, `squeue` (and optionally `sacct`) on the login node `PATH` in a login shell

## Tests

```bash
cd ui && python3 -m unittest discover -s tests -v
```

The end-to-end tests run the real server and remote scripts against the local shell, using the autodiann scripts in this repository and stub Slurm commands. They run twice: once directly, and once through the Windows session transport, with a local `bash` standing in for `ssh`. Further tests cover the session's framing, binary data, noisy login shells, chunked and resumed downloads, timeouts and dropped connections. None of them exercise a real SSH login.

## Notes

- Editing a config while its job is running only takes effect when the job is resubmitted, because autodiann reads the config at start
