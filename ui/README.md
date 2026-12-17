# autodiann-ui

A local web UI for autodiann. You configure a run, submit it to Slurm, watch its progress and log, and download the results from your own Mac, Linux or Windows machine. The pipeline itself still runs on the cluster.

- **Nothing to install on the cluster** beyond autodiann itself. All cluster access goes through your normal `ssh` (your `~/.ssh/config`, keys and agent).
- **Runs survive disconnects.** Jobs run under Slurm, so closing the UI, putting the laptop to sleep or losing the network has no effect on them. When you reconnect, the UI picks up from the job's status file.
- **No dependencies.** Needs only Python 3.8+ (macOS's built-in `python3` is enough) and the OpenSSH client (built into macOS, Linux and Windows 10/11).

## Install and start

**As an app (recommended):** download the installer for your computer from the [releases](https://github.com/DeMarcoLab/autodiann/releases) (macOS `.dmg`, Windows `setup.exe`, Linux `.tar.gz`) and click the **Autodiann** icon. It brings its own Python and opens in your browser. The first time, it asks for your cluster (**Settings → Add a cluster**). If autodiann is not on the cluster yet, it offers to install it there in your account over SSH (see [packaging/README.md](../packaging/README.md)). Password and two-factor prompts appear as a dialog in the page. **Quit** (top right) stops it; your jobs keep running.

**From a checkout:**

```bash
# run without installing, from this directory
python3 -m autodiann_ui

# or install the `autodiann-ui` command
pipx install ./ui        # or: uv tool install ./ui
autodiann-ui
```

It prints a link and opens it in your browser. **Keep that terminal open.** If the cluster asks for a password or two-factor code, the prompt appears there, and you log in once per session. With key-based login there is no prompt, and the UI reconnects by itself after a dropped connection.

On Windows, run the same commands in PowerShell or Command Prompt, using `py` in place of `python3` if that is how Python is installed (`py -m autodiann_ui`). If `ssh` is not found, install the OpenSSH client under Settings > System > Optional features. Start it from a console window rather than by double-clicking `pythonw`, because the login prompt needs a console.

Options: `--port N` (default 8765; another port is picked if it is busy), `--no-browser`, `--state FILE`, `--gui` (as the app icon does: login prompts in the page, output to `autodiann-ui.log` in the settings folder). Starting it again while it runs (same settings file) just reopens the page.

A checkout has no server bundle, so it can't install autodiann on a cluster. To get one, run `python3 packaging/server/build_server.py --into ui/autodiann_ui/server_bundle`.

## First use

1. **Settings → Add cluster.** Give the profile a name and the SSH host (as you would type after `ssh`, e.g. `semc-head` or `you@semc-head`), then click **Save & test connection**. autodiann, proteomeio and their conda envs come with the app, so nothing else needs filling in. The test checks that autodiann, `sbatch` and `python3` are found. If autodiann is missing, it offers **Install autodiann on this cluster**: the app's server bundle (autodiann, proteomeio, and the `omics` and `alphaviz` envs built with micromamba) goes into `~/autodiann-server` and the profile uses it. The same is available later under **Install server…** in the cluster list. Under **Analyses on this computer**, **Install it on this computer…** builds proteomeio's env here (macOS/Linux) for analyses run locally; every profile then uses it. The envs are built on each machine rather than shipped prebuilt because they are platform-specific and several GB. **Advanced** holds the directory and env fields, for pointing a profile at your own checkouts and envs instead; leave them empty to use the installed copies.
2. **Runs → New run.** Pick the analysis directory on the cluster, fill in the form, and click **Validate** or **Save & submit**. The form is built from the cluster's `autodiann.conf` template, so it always matches the installed autodiann version.
3. On the run page you can follow the phase, progress, Slurm state and live log. From there you can **Finalize now** (`crossrun.sh`), **Cancel job**, **Resubmit**, and download files from `OUT_DIR` (by default into `~/Downloads/autodiann/<run>/`).

**Review while the run is going.** autodiann refreshes an interim report (`OUT_DIR/interim/report.parquet`, no match-between-runs) as runs are processed, unless the config sets `INTERIM_UPDATES=false`. The run page shows how many runs it holds and when it was last updated.

If you queue an analysis with the run, the UI also sets up a **live analysis** (`<name>-live`, marked "live" on the Analysis tab). It reruns by itself after each interim update. Workflow changes you save there carry over to the final analysis, which runs on the final report when the run finishes. Queued inspection likewise converts new raw files and reindexes the interim report as the run goes, and the Inspect page shows the interim report until the final one exists. Before the final report exists, **Analyze with proteomeio…** opens the live analysis, or starts a new analysis of the interim report.

An analysis of a run's interim report has a **Raw files** panel on the left of the workspace. It lists every raw file autodiann has seen and colours each one by how far it has got: still being acquired or copied, waiting for DIA-NN, searched, in the interim report, or analysed. Files that DIA-NN is searching or adding to the interim report now, and files the analysis job is working on now, are highlighted and pulse. Until the first interim report exists, the workspace says it is waiting and lists the run names from autodiann's processed files, so the steps and samples can be set up early. It picks up the report by itself when it appears. The per-file states need a current autodiann on the cluster, because it records which files are stable and which are in the interim report. With an older one, files not yet processed show as waiting for DIA-NN.

Runs started from the command line can be added with **Find running jobs**, which lists your queued and running `autodiann` jobs. You can also use **Open existing config…** to add a run by its config file.

## Analysis tab (proteomeio)

Runs [proteomeio](../../proteomeio) on a DIA-NN `report.parquet` as a **tree of steps**, run as Slurm jobs on demand. The default workflow, top to bottom: read the report, precursor filter, (peptide filter), remove contaminants, samples, run filters, (run cut), QC matrix, (outlier samples), feature cut, (normalisation), quantification (limpa), differential abundance, covariate correction, enrichment (GO / KEGG / Reactome, over-representation or GSEA) and (profile clusters); for multiplexed reports a channel split with a per-channel branch (and the pulsed-SILAC turnover steps) and, optionally, a total-protein branch. Steps in brackets start skipped. Every step reads only its own parameters and the outputs of the steps above it, so you can change a setting, rerun just what it affects, and compare alternatives side by side. proteomeio itself is not modified by the UI.

- **Setup:** installing the server (above) sets this up. For your own checkout, set the cluster's **proteomeio directory** under Settings → Advanced (the folder containing `process.py` and `options.py`) and the **conda env** (default `omics`). The env needs python with pandas and **pyarrow**, and **R** with **limpa**, **clusterProfiler** and the `org.*.eg.db` package for each organism (plus **vsn** for VSN normalisation and **ReactomePA** for Reactome). The page checks for the essentials on open, by file presence only, and refuses to run until they are there.
- **The steps come from the cluster.** Steps, plots, parameters, defaults and help text are read from the cluster's proteomeio (`options.py describe`, standard library only, run on the login node), so the page always matches the code that runs.
- **Layout:** the workflow as a flowchart (left), the selected step's **parameters** (middle) and its **output** (right): the log while it runs, the error if it fails, and its summary, plots and tables when done. Plots are the round icons inside a step's box (dotted ones are drawn by the step itself); they never branch the workflow. Scrolling well past the top or bottom of the parameters or output panel (or `[` / `]`) moves to the step above or below, following the branch you came from. On narrow windows the panels stack, with Parameters / Output tabs.
- **Editing the workflow:** untick a step's box to skip it before it has run (skipped steps stay in the chart, dashed). Right-click a step (or Shift+F10) to run it or everything up to it, insert or add a step or plot below it, **fork** it (a copy of it and everything below as a new branch, to try other settings; *Fork this step only* copies just the step), skip it, name the branch, compare it with a sibling, hide the branch (outputs kept on the cluster) or delete it (with the outputs only it uses). Where the workflow branches, each step shows the settings in which it differs from its siblings. Editing a step with results offers to **fork instead**, keeping the old results beside the new settings.
- **Start:** **Analyze with proteomeio** on a finished run's page, or **New analysis** for any report. The **Samples** step holds the samples table: tick runs, set condition, batch and subject (type them, or **Runs containing … → Set …**), add numeric covariate columns, and a pulse time for turnover. Once it has run, the table shows each run's identified peptides and protein groups and duplicate runs. The **Override** column keeps or drops a run whatever later filters say. A multiplexed report switches the workflow to the per-channel one.
- **States:** *Current* (outputs match the saved settings), *Stale* (with the reason: which settings changed, or which input was rerun), *Not run*, *Running*, *Failed* (error and traceback), *Blocked* (reads a step that failed), *Problem* (a step it needs is missing above it), *Skipped*, *New* / *Edited* (not saved) and *Will rerun* (reads an edited step).
- **Running:** **Run this step** reruns it (with its plots) and anything it reads that is not current; **Run up to here** runs what is not current up to that step; **Run all** everything not current except hidden branches. **Save** writes the settings without running. Settings are validated on the cluster (`options.py check`) before anything is written; one job runs at a time per analysis (it may cover several branches). A failed step keeps its previous outputs, and steps that do not read it still run.
- **Selecting runs and protein groups:** in plots that draw one mark per run or protein group, the pointer names the mark under it. You can select marks in three ways:
  - Click one, or Shift-click to add and remove.
  - Drag a rectangle to select everything inside it.
  - In heatmaps, click or drag the row labels for rows, or the column labels for columns (Alt-click a cell for its column).

  These plots are scatters (PCA, MDS, volcano, MA, …), heatmaps (sample correlation, shared identifications, missingness, top DE) and bar or box charts per run. Double-click or **⤢** enlarges a plot, and you can select in the enlarged view too. Tables of runs or proteins (**View**) have a checkbox column, and **Select the first N** for sorted tables. Clicking a PCA or MDS axis opens its loadings table, sorted by that axis.

  One selection is shared by every plot and table, and it shows in all of them. The bar at the bottom of the output panel offers **Exclude** or **Analyse alone**, applied **in this branch** (the step is edited in place) or **in a new branch** (a fork labelled e.g. "Without 3 runs"):
  - **Runs** take effect in the Samples step's table, as its ticks. With multiplexed reports, the whole MS run is affected.
  - **Protein groups** go **after quantification / DE fit** or **before** it (a choice in the bar):
    - **After** suits proteins that are real but not of interest. They go into the Feature cut step's **Always drop** or **Only these** lists, which you can edit there. They stay in the quantification and the DE fit, and are left out of what later steps show and test. If the cut was skipped, it is turned on with no automatic cut. If the branch has no Feature cut, one is added.
    - **Before** suits contaminants and proteins that should not be there. They go into **Manual protein removal**, right after Remove contaminants, which takes them out of the data, so every later step runs without them. The step is turned on, or added if the analysis predates it.

  The changed step is selected, and you run it as usual. Plots drawn by an older proteomeio show as stale until they are redrawn, and selecting needs the redrawn version.

  Each selection applied is recorded on the step it changed: what was excluded or kept, the ids, the plots or tables it was picked in (and their steps and branches), when, and whether it forked a new branch. A fork copies these records, so a step's Parameters panel lists, under **Selections in this branch**, every selection applied to it and to the steps above it, in order. The record is part of the analysis config and has no effect on results.
- **Protein details:** in any table that lists protein groups (protein sets, removed proteins, the feature cut, protein annotation, DE results, …), each UniProt accession links to its UniProt page, and clicking a row opens the protein's panel. The panel shows:
  - the UniProt entry: name, organism, function, location, keywords and GO terms, with each GO term linking to QuickGO. **Show how they nest** draws the protein's GO terms as a GO tree (see below). The app reads the entry from rest.uniprot.org; the cluster does not need internet access;
  - the row's values in the table;
  - its compartments and protein complexes, when a Localization & complexes step has run;
  - the enriched terms of this analysis that contain the protein, from any enrichment step that has run. They can be arranged by **Shared proteins** (with three or more terms: a dendrogram, average linkage on Jaccard distance) or by **GO hierarchy** (a GO tree). GO terms that are enriched get a ★ in the UniProt list;
  - on request, the protein's values across samples.
- **Term networks:** enrichment tables also have a **Network** view: the most significant terms (8 by default) as squares sized by adjusted p, linked to their proteins, which are drawn as circles coloured by log2 fold change. The fold changes come from the step's `genemap_<comparison>.tsv`, which enrichment steps run with the current proteomeio write; older results colour proteins by list instead. Hovering a node shows only its links, nodes can be dragged, a term opens its row and a protein opens its panel.
- **Localization & complexes** (in the default workflow, after Enrichment) draws two plots per comparison: how over- or under-represented each main compartment is among the up / down proteins, and the most changed protein complexes with a dot per subunit coloured by fold change. Hollow dots are subunits that were not measured. The protein panel shows the protein's compartments and every complex it is in, each as a strip of its subunits with this protein ringed, linking to Complex Portal.
- **STRING network** is not in the default workflow; add it with **Add step below** (under Enrichment, for example). It sends the accessions of the up / down proteins to string-db.org and needs internet on the node it runs on. It writes a nodes and an edges table per comparison and a static plot. The nodes and edges tables have a **Network** view, drawn like the term network, in which clicking a protein opens its panel. Adding any step now also adds its default plots, and steps with an organism take the run's organism, or the organism of the nearest step above that has one.
- **GO trees:** enrichment tables of GO terms have a **Table / GO tree** switch. The tree shows how the most significant terms (60 by default, up to 300) nest in GO. Each term hangs under the nearest term from the same list that it is a kind of (is_a) or part of (part_of), with the adjusted p next to it; hover a term to see which GO terms were skipped in between. GO is not a strict tree, so a term with a second parent from the list is also drawn under that parent, marked ↳, without its branch. **Show joining GO terms** adds terms from outside the list, drawn hollow, at the points where two or more branches meet and no listed term covers both. Clicking a term goes to its row in the table. Obsolete terms are mapped to their replacement; terms from other sources (KEGG, Reactome) are left out of the tree. The hierarchy comes from `go-basic.obo`. The app downloads it from geneontology.org the first time a tree is drawn (about 30 MB) and stores it in its settings folder under `go/`. When the copy is more than 30 days old, a new one is downloaded in the background. The cluster does not need internet access.
- **Quantification output** has a protein look-up: one protein's values per condition with standard errors, quantified and (below a covariate correction) corrected.
- **Files:** the output folder holds `analysis.json` (the tree, also usable with `process.py run` directly), `proteomeio_ui.json` (name, Slurm resources), `proteomeio_job.sh`, the job logs and `nodes/<step>/<key>/` (each step's outputs and `stage.json`; two branches with identical steps share them). **More → Delete outputs no step uses** removes folders left by deleted branches. **Open analysis folder…** reopens one, including folders written by the earlier stage-based or module-based versions of this tab: their settings are converted to the workflow; their old outputs (`stages/`) are not reused and can be deleted from the page.
- **On this computer instead:** click **Install it on this computer…** in Settings (or, for your own checkout, set **proteomeio directory on this computer** and **Local conda env for proteomeio** under Advanced, with the same packages as on the cluster and proteomeio at the same version). Then choose **Run: On this computer** when you create an analysis, or **Run it on this computer** for an analysis queued with a run. Each run copies `report.parquet` from the cluster into the analysis folder's `input/` (only when the cluster's copy has changed; its mtime is kept, so steps go stale exactly as they do on the cluster), then runs the same job script as a background process. Its PID stands in for the Slurm job ID; **Cancel** stops it and its R/python children, and on a Mac `caffeinate` keeps the computer awake while it runs. Outputs go to **Local analyses folder** (default `~/autodiann-analyses`) and are shown from there. Queued with a run, the live analysis restarts after each interim update and the final analysis starts when the run finishes, but autodiann-ui drives these (it checks every minute), so they run only while it is open and connected. A Slurm-queued analysis does not have that limit. Not available on Windows.
- **After a run finishes:** when queued from the run form, the analysis runs the default workflow with no samples table (all runs, one batch, no conditions), switching to the multiplexed workflow if the report is multiplexed; open it, assign conditions, and rerun from Samples.

The login node only writes settings, validates them with `options.py`, submits jobs, and reads status (`options.py status`), logs and output files. All computation happens in the jobs. Submissions use `command sbatch`, which bypasses any `sbatch` shell function in your login profile.

## Inspect tab (raw data)

Shows the raw spectra and chromatograms behind a run's identifications, using [alpharaw](https://github.com/MannLabs/alpharaw) to read Thermo `.raw` (and `.mzML`) files. Bruker timsTOF `.d` runs are listed as not supported: they are searched and analysed, but cannot be inspected yet.

- **Setup:** in Settings, set the **conda env for raw-data inspection** (default `alphaviz`). It needs alpharaw, h5py and pyarrow; for Thermo `.raw` it also needs the .NET runtime in `<env>/lib/dotnet` (the jobs set `DOTNET_ROOT` and use alpharaw's `coreclr` runtime when that folder exists).
- **Prepare:** **Inspect raw data** on a run's page (or the Inspect tab) lists the raw files autodiann processed. Files autodiann processed under a staged, disambiguated name are mapped back to the real file through `staged_map.tsv`. **Convert … and index** submits a Slurm array job that converts each missing, changed or failed file to an HDF file (one task per file, about 20 s and under 1 GB of memory for a 0.5 GB file), followed by a job, dependent on the array, that indexes the run's `final/report.parquet` (or, until that exists, its interim report). Everything goes to `OUT_DIR/inspect/` (raw/`<run>`.hdf is about 20% of the raw file's size, plus `index.h5`, `qc.json`, the job scripts and logs). Partition, resources and how many files convert at once are under **Slurm settings**.
- **Run QC:** per run, precursors and protein groups at 1% FDR, median peak width, median |RT − predicted RT|, the DIA window scheme and cycle time, and the MS1 TIC/BPC.
- **Fragment coverage:** the index job also matches every identification's b/y ions in the MS2 spectrum nearest its apex (at the run's MS2 mass accuracy, or `MZ_ERROR`, else 20 ppm). Coverage is the share of peptide bonds explained by at least one matched ion; precursors and protein groups show the mean over their identifications. Indexes built before this need **Rebuild** for coverage and protein groups.
- **Protein groups:** search by protein ID, name or gene. Columns: precursors, peptides, runs, best and global PG q-value, median `PG.MaxLFQ` and fragment coverage. Click a group to see its q-value, quantity, precursor count and coverage per run, and to restrict the precursor list to that group (clear it with the × on the filter or **Show all precursors**).
- **Precursors:** search by sequence, gene or protein, with best and global q-value, median quantity and fragment coverage. Opening one shows its RT, peak, q-value, quantity and coverage in every run (click a run to open it). For the chosen run, the top six b/y fragment traces (MS2, from the precursor's isolation window) and the M, M+1, M+2 isotope traces (MS1), with DIA-NN's peak boundaries shaded, and the MS2 spectrum nearest the apex with matched b/y ions labelled. Below it, a fragment ladder (bonds explained by matched b and y ions) and a sortable table of every b/y ion: m/z, XIC area over the integrated peak, peak-shape correlation with the top fragments, and the matched intensity and ppm error in the spectrum shown; click an ion to add or remove its trace. Click a time to see its spectrum, drag to zoom and double-click to reset. Fragment masses are computed from `Modified.Sequence`; a modification the built-in UniMod table doesn't know is sized from the reported precursor m/z. Matching tolerance defaults to the run's MS2 mass accuracy.
- **Compare across runs:** the summed fragment trace in every run, as small multiples, with the fragments chosen in the run where the precursor is most intense.

Lookups for one run read only the spectra in the precursor's retention-time range from the HDF files (one contiguous slice) and run directly on the login node: well under a second, tens of MB. **Compare across runs** reads every run, so it runs as a short `srun` job (2 CPUs, 4 GB, 10 min) on the same partition, and waits for a node. The cluster-side code is `cluster/inspect_tool.py`, sent with each lookup so it always matches the UI version.

## Updates

**Settings → Updates** shows the commit of the cluster's autodiann and proteomeio checkouts (the directories in the cluster profile) and of the checkout this UI runs from. **Check for updates** fetches from GitHub and lists what's new. You can then **Update** each one, **Update autodiann + proteomeio** together, or **Update all**.

- Updates are `git pull --ff-only`. Local commits or uncommitted edits that conflict with the update are never overwritten; the update is refused with git's message.
- The cluster pulls with its own git credentials, which are not needed once the repositories are public.
- Updating autodiann while runs are active asks first: a running job keeps its `autodiann.sh` but uses the new versions of scripts it starts later.
- After the UI's own checkout is updated, **Restart to use it** restarts autodiann-ui on the same port and reloads the page. The SSH login is kept. On Windows, restart it from its terminal instead.
- A cluster that uses the installed server bundle (`…/current/autodiann`) isn't a git checkout. Updates instead compares its version with the one the app ships and offers **Upgrade server**, which re-runs the install. In the installed app, Updates also compares the app's version with the newest GitHub release and offers a **Download** of this platform's installer. Install it over the old app; profiles and settings are kept. While the repository is private, this check goes through the `gh` CLI if it is installed and logged in. Without it, the panel links to the releases page.
- Only a checkout can be updated. A copy installed with `pipx install ./ui` (not editable) is not a checkout; reinstall it after pulling, or install with `pip install -e ./ui`.
- The page warns when the cluster's autodiann and the UI are on different commits, and when an update changes requirements files, since the environment may then need updating.

## How it works

| Piece | What it does |
|---|---|
| `ssh.py` | macOS/Linux transport. Opens one SSH master connection (`ControlMaster`, socket `~/.ssh/autodiann-ui-%C`) and runs every command over it with `BatchMode`. Scripts are sent on stdin to `bash -l -s`, so values are never parsed by your login shell |
| `session.py` | Windows transport. Windows' OpenSSH has no `ControlMaster`, so this keeps a single `ssh <host> bash -l` session open and sends each script over it. Replies are length-prefixed frames, which keeps the channel binary-safe, so downloads also travel over this session in 4 MB chunks: one login, and an interrupted download resumes where it stopped. Requests run one at a time; status polls slot in between download chunks. Set `AUTODIANN_UI_TRANSPORT=session` to use it on macOS/Linux too |
| `uniprot.py` | UniProt entries for the protein panel, read from rest.uniprot.org and kept for the session |
| `goterms.py` | The GO hierarchy for GO trees: downloads and caches `go-basic.obo` and builds the tree of a set of terms (nearest listed ancestors, joining terms, terms with several parents) |
| `pio.py` | The Analysis tab: the analysis config (the default workflow from the cluster's step catalog, conversion of older settings via `options.py migrate`), the Slurm job script (`process.py run` with a node selection), and the cluster-side operations (environment check, step catalog, run listing, save/validate, submit, node status, deleting unused outputs, one node's log, one protein's values) |
| `inspect.py`, `cluster/inspect_tool.py` | The Inspect tab: the conversion and index job scripts, cache status, and lookups. `inspect_tool.py` runs on the cluster (Python 3.8+, numpy and h5py for lookups) |
| `remote.py` | The cluster-side operations, each one short bash script: read and write the config, `autodiann.sh --validate --json`, submit, read `status.json` together with one `squeue` call and `sacct`, read the log from a byte offset, `crossrun.sh`, `scancel`, list directories |
| `conffile.py` | Writes form values into `autodiann.conf`. It rewrites only lines whose values changed and keeps your comments and any keys the form doesn't show. The previous version is kept as `autodiann.conf.bak` |
| `askpass.py` | Login prompts in the page. Run as ssh's `SSH_ASKPASS` when there is no terminal (or with `--gui`): it posts each prompt to the local server, the page shows it, and the answer goes back to ssh |
| `provision.py` | Installs the server bundle on the cluster: a chunked, resumable, checksummed upload over the connection, then `install.sh` started detached, with progress read from `install_status.json` |
| `server.py` | Local JSON API on `127.0.0.1`. Requests need the access key from the printed link and a localhost `Host` header |
| `static/` | The browser UI (plain HTML/CSS/JS, no build step): `app.js` (runs, editor, Inspect, settings, shared helpers) and `analysis.js` (the Analysis tab: workflow flowchart, parameter and output panels) |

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
