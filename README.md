# autodiann

Automated DIA-NN pipeline for streaming mass spectrometry acquisitions. Submits itself to Slurm, polls a raw file directory as files arrive, and runs DIA-NN in the correct sequence without manual intervention.

## Requirements

- DIA-NN 2.2.0 (`dia-nn/2.2.0` Lmod module)
- Slurm
- Bash 4.2+
- Python 3 (standard library only; required for email notifications and the value checks in `--validate`)

## Files

| File | Purpose |
|---|---|
| `autodiann.conf` | All user-facing configuration |
| `autodiann.sh` | Orchestrator; self-submits to Slurm, runs the full pipeline |
| `opt_params.sh` | Parameter optimisation (`--unrelated-runs`) |
| `preprocess_run.sh` | Per-run first-pass search with in silico library |
| `gen_empirical.sh` | Empirical spectral library generation |
| `process_run.sh` | Per-run search with empirical (or in silico) library |
| `final_quant.sh` | Final MBR + quantitation matrices (and the interim reports, without MBR) |
| `interim_quant.sh` | Slurm job for one interim report, queued by `autodiann.sh` |
| `gen_insilico.sh` | In silico library generation from FASTA (optional) |
| `diann_cfg.sh` | Writes each step's DIA-NN option file (`MOD_FLAGS` + multiplexing flags), passed as `--cfg`; sourced by the DIA-NN step scripts |
| `crossrun.sh` | Manually triggers final quantitation from the command line |
| `conf_schema.py` | Describes `autodiann.conf` as JSON (types, defaults, help text) and checks a config's values; used by `--validate` and by tools that edit the config |
| `email_notify.py` | Sends pipeline checkpoint emails via SMTP |
| `qc_runs.py` | QC of blank and standard runs: per-run metrics, thresholds, carryover, acquisition times (see [QC runs](#qc-runs)) |
| `email_template.txt` | Plain-text email template (edit to customise message content) |
| `autooffload.sh` | Polls a directory and copies stable files and Bruker `.d` folders to a destination (Linux) |
| `autooffload.ps1` | Windows equivalent (PowerShell), for the instrument PC; can convert Sciex, Waters and Agilent data to `.mzML` with msconvert |
| `ui/` | `autodiann-ui`: local web UI to configure, submit, monitor and download runs over SSH (see [ui/README.md](ui/README.md)) |

## Install

The easiest way is the **Autodiann app** from the [releases](https://github.com/DeMarcoLab/autodiann/releases). It is a desktop installer for macOS, Windows and Linux with the web UI, and it installs this pipeline, proteomeio and their conda environments on your cluster account over SSH. To install on the cluster by hand, unpack `autodiann-server-<version>.tar.gz` from the same page and run its `install.sh`. See [packaging/README.md](packaging/README.md). A plain checkout of this repository also works, as below.

## Quick start

1. Copy `autodiann.conf` to your analysis directory and edit it (paths, file counts, Slurm resources).
2. From that directory, run:

```bash
bash /path/to/autodiann/autodiann.sh
```

The script reads the config, submits itself with `sbatch` using the configured resources, prints the job ID, and exits. The Slurm job runs the pipeline to completion.

The config file path can also be passed explicitly:

```bash
bash autodiann/autodiann.sh /path/to/autodiann.conf
```

To check a config before submitting, see [Validating a config](#validating-a-config).

## Pipeline stages

```
INIT
 └─ (optional) generate in silico library from FASTA
 └─ if SCAN_WINDOW + MZ_ERROR already set: skip parameter optimisation

WAITING_FOR_PARAMS
 └─ poll until PARAM_OPT_MIN_FILES stable raw files present
 └─ run opt_params.sh on only the largest PARAM_OPT_MIN_FILES stable files
    (--unrelated-runs, --individual-mass-acc, --individual-windows) — even
    if more files are already stable, the rest are not included
 └─ parse "Averaged recommended settings" → set SCAN_WINDOW, MZ_ERROR, MS1_ERROR

WAITING_FOR_EMP (only with USE_EMPIRICAL_FOR_RUNS=true; otherwise
                 straight to PROCESSING with the in silico library)
 └─ pre-process all stable files with in silico library (fixed params)
    writing .quant files to OUT_DIR/temp/
 └─ once EMP_LIB_MIN_FILES files pre-processed:
    run gen_empirical.sh on the largest EMP_LIB_MIN_FILES files
    (reuses .quant files via --use-quant)

PROCESSING
 └─ poll; process newly-stable files with LIB_FOR_RUNS in batches
    of PROCESS_BATCH_SIZE (oldest first), writing .quant files to
    OUT_DIR/runs/temp/
 └─ before each batch and at each poll, queue a separate Slurm job
    (half the CPUs; one at a time) that
    refreshes the interim cross-run report in OUT_DIR/interim/ from
    the .quant files (no MBR) and runs the on_interim/ follow-ups,
    while searching continues — see "Interim updates"
 └─ advance to FINAL when TOTAL_FILES_EXPECTED reached
    (or crossrun.sh trigger received)

FINAL
 └─ run final_quant.sh across all processed files
    (quantitation matrices, FASTA for protein inference; MBR
     --reanalyse --rt-profiling — on by default with the in silico library)
    reads .quant files from OUT_DIR/runs/temp/

DONE
 └─ results written to OUT_DIR/final/
```

A raw file is considered stable only when it is non-empty and nothing about it — data or metadata — has changed for at least `FILE_STABLE_SECS`: both its mtime and its ctime must be that old, and its size must match the previous poll if it was seen then. ctime cannot be set by copy tools, so a copy that keeps the original's old mtime (`cp -p`, `rsync -t`, robocopy, Globus) still waits until it has finished; files that were already in place when autodiann started are used at the first scan, with no extra poll. A Bruker `.d` folder is judged by the total size and newest change of the files inside it. The node clock is checked against the file server's at every scan, so a lagging server clock cannot make a file look older than it is. A transfer that dies and leaves a truncated file under its final name cannot be told apart from a complete one; remove such files before they go quiet.

## Output

| Path | Contents |
|---|---|
| `OUT_DIR/final/report.parquet` | Main cross-run report |
| `OUT_DIR/final/report.pr_matrix.tsv` | Precursor-level quantitation matrix |
| `OUT_DIR/final/report.pg_matrix.tsv` | Protein group quantitation matrix |
| `OUT_DIR/library-empirical.parquet` | Empirical spectral library |
| `OUT_DIR/interim/report.parquet` | Interim cross-run report of the runs processed so far, with `report.pg_matrix.tsv` etc. (no MBR); refreshed during acquisition, see [Interim updates](#interim-updates) |
| `OUT_DIR/runs/report.parquet` | Report of the last per-run processing batch only (no MBR; diagnostic) |
| `OUT_DIR/qc/runs.tsv` | One row per processed run: kind (sample, standard, blank), acquisition time, identifications, signals, carryover and QC result; see [QC runs](#qc-runs) |
| `OUT_DIR/qc/standards/report.parquet` | Last batch of QC standards searched with their own library (`QC_STD_FASTA` / `QC_STD_LIBRARY`) |
| `OUT_DIR/autodiann_<jobid>.log` | Full Slurm log |

## Configuration reference

### Paths

| Parameter | Description |
|---|---|
| `FASTA` | Proteome FASTA(s) of interest; space-separated. Give several for mixed-organism samples: all are passed to DIA-NN and searched together |
| `EXTRA_FASTAS` | Contaminant FASTAs; space-separated. Current default: `0602_Universal_Contaminants.fasta` (381 entries, accessions prefixed `Cont_`) |
| `CONT_QUANT_EXCLUDE` | Contaminant accession prefix excluded from quantitation, passed to `--cont-quant-exclude`. Must match the prefix in `EXTRA_FASTAS`: `Cont_` for `0602_Universal_Contaminants.fasta`, `cRAP-` for the older camprotR cRAP database |
| `RAW_DIR` | Directory watched for incoming raw files; may list several directories, space-separated (see [Multiple raw directories](#multiple-raw-directories)) |
| `OUT_DIR` | Output directory for this analysis |
| `INSILICO_LIB_DIR` | Directory containing (or to receive) the in silico library |

### Instrument

| Parameter | Default | Description |
|---|---|---|
| `INSTRUMENT` | `auto` | Which raw data the analysis takes: `bruker` (timsTOF `.d`), `thermo` or `mzml` (`.raw` and `.mzML`, which may be mixed), or `auto` to decide by the first raw file found. See [Supported instruments](#supported-instruments) |
| `SYNCHRO_PASEF` | `false` | Bruker Synchro-PASEF data: search with `--quant-tims-sum` |

### Pipeline mode flags

| Parameter | Default | Description |
|---|---|---|
| `GENERATE_INSILICO` | `false` | Generate in silico library from FASTA before anything else |
| `USE_EMPIRICAL_FOR_RUNS` | `false` | Use empirical library for per-run processing and final quantitation instead of the in silico library. Default (`false`) uses the in silico library and skips the pre-processing pass and empirical library generation entirely. Replaces `USE_INSILICO_FOR_RUNS` (its inverse), which is still read from older configs that do not set this |
| `USE_MBR` | *(blank)* | Whether the final quantitation step uses match-between-runs (MBR). Blank defaults to MBR **on** when the in silico library is used (`USE_EMPIRICAL_FOR_RUNS=false`, the default) and **off** when the empirical library is used; set explicitly to `true`/`false` to override. Resolved in `final_quant.sh`; MBR adds `--reanalyse --rt-profiling` to the final DIA-NN call |
| `SKIP_FINAL_QUANT` | `false` | Exit after per-run processing; skip final quantitation (+ MBR if enabled) |
| `RERUN_FINAL_ONLY` | `false` | Skip straight to final MBR + quantitation using all currently valid files |
| `RERUN_FROM_SCRATCH` | `false` | Wipe all intermediate outputs and restart from step 1 (in silico library preserved) |

Set `RERUN_FROM_SCRATCH` back to `false` immediately after submitting — otherwise a Slurm restart would wipe progress again.

### Raw file filtering

| Parameter | Default | Description |
|---|---|---|
| `WHITELIST` | _(empty)_ | Only process files whose names contain one of these substrings (space-separated). Empty = accept all. |
| `BLACKLIST` | `test blank wash` | Skip files whose names contain any of these substrings. Ignored for whitelisted files. A file already processed that is blacklisted, deleted or moved out of `RAW_DIR` later is left out of the interim and final reports (its quant file stays). |

### Multiple raw directories

`RAW_DIR` accepts one or more directories, space-separated:

```bash
RAW_DIR="~/spectra/exploris1/MS-DATA/day1 ~/spectra/exploris1/MS-DATA/day2 /mnt/shared/reruns"
```

Each entry is `~`-expanded, made absolute, and searched recursively on every
poll; entries that do not exist yet are skipped (and reported at startup) so a
directory can be created mid-run. Overlapping or repeated entries are fine —
each file is only counted once. Because entries are whitespace-separated,
directory paths must not contain spaces.

DIA-NN names runs in its reports and matrices by filename alone, so raw files
with the same basename in different directories would collide. autodiann detects
this and processes the colliding files under disambiguated names in
`OUT_DIR/.autodiann_state/staged/`, named `<parent-dir>__<filename>` (a short
path hash is inserted when the parent directory name is not itself unique).
`OUT_DIR/.autodiann_state/staged_map.tsv` maps each staged name back to its real
path, and the count of staged files is logged whenever it changes. Those staged
names are what appear as run names in the DIA-NN reports and matrices; files
with unique basenames are passed to DIA-NN by their real path and are unaffected,
so single-directory runs behave exactly as before. OUT_DIR may lie inside a RAW_DIR
entry: the scan for raw files skips every `.autodiann_state` directory, so staged
copies are never taken for raw data.

Raw files whose path contains spaces or shell characters (such as `run (1).raw`)
are staged the same way, under the filename with those characters replaced by
`_` (`run__1_.raw`), because the cluster's `diann-linux` wrapper re-parses its
command line through a shell. `OUT_DIR` and the config's directory cannot be
staged, so `--validate` reports an error if either contains such characters.

Staged files are temporary **copies** (DIA-NN's Thermo reader cannot open `.raw`
files through symlinks; a Bruker `.d` folder is copied whole): each is copied in just before a DIA-NN step that uses
it and deleted as soon as that step finishes. With `INTERIM_UPDATES=true` (the
default), copies made for per-run processing are instead kept through the
interim reports and removed by the final step, so each colliding file is copied
once rather than at every interim report. Any left behind are removed on
startup and exit. Budget scratch space in `OUT_DIR` for the largest batch of
colliding files, or, with interim updates, for all of them. If a copy fails (disk full, unreadable
source) the pipeline stops with an error rather than silently dropping the run.

Renaming the raw files so basenames are unique is still the cleaner option when
that is possible, since it keeps report run names identical to the acquisition
filenames.

### Thresholds

| Parameter | Default | Description |
|---|---|---|
| `PARAM_OPT_MIN_FILES` | `5` | Stable files required before parameter optimisation; the run then uses only the largest N stable files, never more, however many are stable at that point. Must be ≤ `EMP_LIB_MIN_FILES` when the empirical library is used |
| `EMP_LIB_MIN_FILES` | `6` | Stable files required before empirical library generation. Ignored unless `USE_EMPIRICAL_FOR_RUNS=true` |
| `EMP_LIB_SUBSET_ONLY` | `false` | Pre-process and build the empirical library from only the `EMP_LIB_MIN_FILES` largest files, even when more are already stable. Mirrors the parameter-optimisation behaviour and speeds up the empirical-library phase on large existing datasets |
| `TOTAL_FILES_EXPECTED` | `24` | Total files expected; pipeline triggers final step when reached. QC runs are not counted unless `QC_IN_FINAL=true` |
| `PROCESS_BATCH_SIZE` | `5` | Most raw files searched in one per-run DIA-NN call, oldest first; `0` searches every waiting file in one call |

Each per-run DIA-NN call loads the library once, so a batch saves that load time over searching its files one by one; the files themselves are searched one after another either way. With smaller batches, interim reports follow a backlog (such as a folder of runs that are already finished) instead of waiting until all of it is searched.

### Interim updates

| Parameter | Default | Description |
|---|---|---|
| `INTERIM_UPDATES` | `true` | Refresh an interim cross-run report in `OUT_DIR/interim/` as runs are processed |
| `INTERIM_MIN_FILES` | `3` | Processed runs required before the first interim report |
| `INTERIM_EVERY_N_FILES` | `1` | New processed runs required before the interim report is refreshed again |

During `PROCESSING`, after each per-run batch (and at each poll), the job queues an interim report of every run processed so far. The report is made by a Slurm job of its own, `interim_quant.sh` (job name `autodiann-interim`), with half of `CPUS` and DIA-NN threads, the same `MEM_PER_CPU`, a one-day time limit and the log `.autodiann_state/interim_logs/interim_<job>.log`. The main job carries on searching meanwhile. Only one interim job exists at a time: runs processed while it works go into the next one, queued once it has finished. It runs the final step's DIA-NN call (`final_quant.sh … interim`), which reuses the runs' `.quant` files (`--use-quant`, no raw-file search) and writes the quantitation matrices, but never uses MBR. Its option file is `diann-interim.cfg`.

DIA-NN writes to `OUT_DIR/interim/.new/`. When it succeeds, each output is moved into `OUT_DIR/interim/`, with `report.parquet` moved last, so a reader never sees a partial file.

An interim report costs one library load plus cross-run FDR and protein inference over the runs so far: minutes, not a search, and growing with the number of runs. It does not delay searching, but it does use a second allocation. To spend less cluster time on it, raise `INTERIM_EVERY_N_FILES`.

The interim job's progress is in `.autodiann_state/interim_status.json` (`state`: `queued`, `running`, `idle` after a success, `failed` or `cancelled`; `job_id`; `files`), which the main job copies into `status.json`. No interim report is queued once every expected run is processed (the final report is next) or after `crossrun.sh` has been triggered; one already running carries on during the final step. When the main job exits it cancels a queued or running interim job, which uses its staged copies; a restarted main job queues a new one at once if it has searched runs that are not in the last interim report. A failed interim report is logged as a `WARNING` and never stops per-run processing; the next processed run tries again.

After each interim report the interim job runs every `OUT_DIR/.autodiann_state/on_interim/*.sh`. Unlike `on_done` scripts, they stay in place and run again after every update. They should return quickly, normally by queuing a Slurm job or doing nothing if theirs is still queued. autodiann-ui uses them for a live proteomeio analysis and for live raw-data inspection.

### QC runs

| Parameter | Default | Description |
|---|---|---|
| `QC_STANDARDS` | — | Standard runs (e.g. `HeLa`): names or patterns, space-separated; a pattern matches anywhere in the raw file name, case-insensitively, or with `* ? [ ]` is a glob over the whole name |
| `QC_BLANKS` | — | Blank / cleaning runs (e.g. `Blank-`), as above. A run matching both lists is a blank |
| `QC_IN_FINAL` | `false` | Include QC runs in parameter optimisation, the empirical library and the interim and final reports |
| `QC_STD_FASTA` | — | FASTA(s) for standards from another organism; an in silico library is predicted from them once into `INSILICO_LIB_DIR/qc_standards/` |
| `QC_STD_LIBRARY` | — | Or an existing library for the standards (wins over `QC_STD_FASTA`) |
| `QC_INTENSITY` | `ms1_signal` | Intensity measure for the intensity thresholds: `ms1_signal`, `ms2_signal` or `total_quantity` (DIA-NN's per-run stats) |
| `QC_STD_MIN_PRECURSORS` / `_PROTEINS` / `_INTENSITY` | — | A standard fails below these |
| `QC_BLANK_MAX_PRECURSORS` / `_PROTEINS` / `_INTENSITY` | — | A blank fails above these |
| `QC_BLANK_MAX_CARRYOVER` | — | A blank fails when its carryover is above this fraction (e.g. `0.01`) |
| `QC_CARRYOVER_TOP_N` | `100` | Precursors used for carryover |
| `QC_NOTIFY` | `true` | Email each QC run that fails (sent even with `VERBOSE_NOTIFICATIONS=false`) |

QC runs are searched in the same `PROCESSING` batches as the samples, with the same parameters. Standards with a library of their own (`QC_STD_FASTA` or `QC_STD_LIBRARY`) are searched apart from the rest, label-free, into `OUT_DIR/qc/standards/`, so the samples' library never needs to hold both organisms. With `QC_IN_FINAL=false` (the default), QC runs are kept out of parameter optimisation, the empirical library, the interim and final reports and `TOTAL_FILES_EXPECTED`; they are listed in `.autodiann_state/qc_processed.txt` instead of `processed_files.txt`. Standards with their own library never join the final report. Blanks are always searched with the samples' library, since carryover is measured on sample precursors.

After each batch, `qc_runs.py ingest` adds one row per run to `OUT_DIR/qc/runs.tsv` (samples too, for comparison), from DIA-NN's `report.stats.tsv`: precursors and protein groups at the run's FDR, total quantity, MS1 and MS2 signal, peak width, mass and RT accuracy. Each row carries the run's acquisition start, read from the raw data: the Thermo `.raw` file header, Bruker `analysis.tdf` (`AcquisitionDateTime`) or the mzML `startTimeStamp`, falling back to the file's modification time (`time_source=file`). Rows and plots follow the acquisition order, whatever order the runs were searched in.

**Carryover** of a blank: of the precursors (with a protein group, at `QVALUE`) found in every sample acquired before the blank, take the `QC_CARRYOVER_TOP_N` with the highest mean quantity over those samples; carryover is their summed quantity in the blank (0 where absent) over their summed mean quantity. Per-run precursor quantities are kept in `OUT_DIR/qc/precursors/`. Carryover needs pandas and pyarrow: `autodiann.sh` runs `qc_runs.py` with the server install's `envs/omics` Python when there is one, else `python3` (counts and signals only).

A QC run that fails a check is logged as a `WARNING`, and with `QC_NOTIFY=true` it is emailed (event `qc_fail`, in the run's email thread). The email lists the failed checks, the run's values, the previous runs of its kind and the samples acquired before and after it. The details are in `OUT_DIR/qc/alerts/<run>.json`. `status.json` gets a `qc` block (`n_standards`, `n_blanks`, `n_failed`, `last_failed`).

For runs processed before QC was set up, `qc_runs.py backfill --env OUT_DIR/.autodiann_state/diann_env.sh --conf autodiann.conf` builds the rows from the final report, else the interim report. Counts come from the report at 1% FDR per run. Rows from a final report made with MBR are marked `final (MBR)`, so their blank counts are optimistic. autodiann-ui's run page shows the QC panel (metrics against acquisition time, with thresholds and failures) and queues the backfill as a short Slurm job.

### Search parameters

| Parameter | Default | Description |
|---|---|---|
| `QVALUE` | `0.01` | Q-value threshold |
| `MIN_PEP_LEN` / `MAX_PEP_LEN` | `7` / `52` | Peptide length range |
| `MIN_PR_MZ` / `MAX_PR_MZ` | `300` / `1800` | Precursor m/z range |
| `MIN_PR_CHARGE` / `MAX_PR_CHARGE` | `1` / `4` | Precursor charge range |
| `MIN_FR_MZ` / `MAX_FR_MZ` | `200` / `1800` | Fragment m/z range |
| `MISSED_CLEAVAGES` | `2` | Maximum missed cleavages (in silico library generation only) |
| `ENZYME` | _(empty)_ | Cleavage rules passed to `--cut`. Empty = DIA-NN default (trypsin). Use DIA-NN cut-site syntax, e.g. `K*,R*` for trypsin, `K*,R*;!*P` to additionally exclude cuts before proline, or `*` for non-specific digestion. Applied during in silico library generation. |
| `VAR_MODS` | `5` | Maximum variable modifications per peptide |
| `MOD_FLAGS` | _(see conf)_ | Fixed and variable modification flags, passed verbatim to DIA-NN in each step's `--cfg` option file (see [DIA-NN option files](#dia-nn-option-files)) |

### Multiplexing (SILAC / plexDIA)

See [Multiplexed / SILAC experiments](#multiplexed--silac-experiments) for how these are used.

| Parameter | Default | Description |
|---|---|---|
| `MULTIPLEX` | `false` | Search every run as a multi-channel labelled sample |
| `MULTIPLEX_LABEL` | `SILAC` | Label name used in `--fixed-mod`, `--lib-fixed-mod` and `--channels` |
| `MULTIPLEX_SITES` | `KR` | Labelled residues (`n` = peptide N-terminus). Mass shifts in `MULTIPLEX_CHANNELS` are given in this order |
| `MULTIPLEX_CHANNELS` | `L:0:0 M:4.025107:6.020129 H:8.014199:10.008269` | Channels, space-separated, each `NAME:<shift site 1>:<shift site 2>...` in Da. Default is 3-plex SILAC: light; Lys4/Arg6; Lys8/Arg10 |
| `MULTIPLEX_NORM` | `channel-run-norm` | Channel normalisation: `channel-run-norm` for pulsed SILAC / protein turnover, `channel-spec-norm` for independent samples multiplexed into one run |
| `MULTIPLEX_DECOY_CHANNEL` | _(empty)_ | Optional `--decoy-channel` override (one `--channels` entry). Empty = DIA-NN's automatic decoy channel |
| `MULTIPLEX_EXTRA_FLAGS` | _(empty)_ | Extra flags passed verbatim to every search step, e.g. `--matrix-ch-qvalue 0.01` |

The multiplexing config is validated when `autodiann.sh` is run, before the job is submitted: a channel with the wrong number of mass shifts, a non-numeric shift, a duplicate channel name, fewer than two channels or an unknown `MULTIPLEX_NORM` stops with an error.

### Scan window and mass accuracy

| Parameter | Description |
|---|---|
| `SCAN_WINDOW` | Scan window radius. Leave blank to infer from parameter optimisation log. |
| `MZ_ERROR` | MS2 mass accuracy (ppm). Leave blank to infer. |
| `MS1_ERROR` | MS1 mass accuracy (ppm). Leave blank to infer. |

If both `SCAN_WINDOW` and `MZ_ERROR` are set in the config, the parameter optimisation step is skipped entirely.

For `.mzML` files, if the optimisation cannot infer `MZ_ERROR`, the run stops and asks for `MZ_ERROR` and `MS1_ERROR` rather than searching on with blank values: converted files carry no instrument settings for DIA-NN to fall back on. DIA-NN's suggested values are 20/20 ppm (MS1/MS2) for ZenoTOF and TripleTOF, 15/15 for timsTOF, and about 10/10 for Orbitrap.

## Supported instruments

DIA-NN on Linux reads three kinds of raw data, and autodiann takes all three:

| Data | Instruments | Notes |
|---|---|---|
| `.raw` file | Thermo (Orbitrap, Astral) | |
| `.d` folder holding `analysis.tdf` | Bruker timsTOF (SCP, Ultra, Pro, HT), dia-PASEF and Synchro-PASEF | Searched directly, without conversion |
| `.mzML` file | Anything else, after conversion: Sciex (ZenoTOF, TripleTOF), Waters, Agilent | Must be centroided; see below |

Extensions are matched in any case (`.RAW`, `.mzml`). A `.d` folder without `analysis.tdf` (Agilent) is not timsTOF data. It is ignored, and `--validate` warns about it. A Waters `.raw` is a folder and is not picked up either: convert both to `.mzML`.

**One kind per analysis.** DIA-NN advises against mixing timsTOF data with other instruments' data, for example in one empirical library. So an analysis takes either Bruker `.d` or `.raw`/`.mzML`.
- With `INSTRUMENT=auto`, the oldest raw file found decides which, and the choice is recorded in `OUT_DIR/.autodiann_state/instrument`.
- Files of the other kind are ignored, and listed in `other_instrument_files.txt` next to it, with a warning in the log.
- `--validate` reports an error when `RAW_DIR` holds both kinds and `INSTRUMENT=auto`.
- The instrument shows in `status.json` as `instrument` (`bruker` or `raw-mzml`).

**timsTOF:**
- DIA-NN advises a minimum precursor charge of 2 for predicted libraries used on timsTOF data. With `GENERATE_INSILICO=true`, the in silico library is made with minimum charge 2 when `MIN_PR_CHARGE` is 1.
  - The instrument must be known when the library is made, so set `INSTRUMENT=bruker` if the run starts before any `.d` has arrived.
- `gen_insilico.sh` records the library's charge range in `INSILICO_LIB_DIR/library-predict.settings`. If an existing library was made with charge 1, or its charge isn't recorded, `--validate` and the job log warn about it.
- Set `SYNCHRO_PASEF=true` for Synchro-PASEF acquisitions.
- Other DIA-NN options, such as `--im-acc`, can go in `MOD_FLAGS`, which is passed to every step.
- Mass accuracy and scan window are inferred as for Thermo data.

**Converting to mzML.**
- DIA-NN asks for these msconvert settings: binary encoding precision 32-bit, write index on, all other options off, and peak picking (algorithm: vendor) as the first filter. On the command line:

  ```
  msconvert <file> --mzML --32 --filter "peakPicking vendor msLevel=1-"
  ```

- `autooffload.ps1 -Convert` runs this on the Windows instrument PC as acquisitions finish (see [Offloading files](#offloading-files)).
- Sciex ZT Scan DIA and Scanning SWATH data cannot be searched from `.mzML`.
- Set `MZ_ERROR` and `MS1_ERROR` if the optimisation cannot infer them (see [Scan window and mass accuracy](#scan-window-and-mass-accuracy)).

The Inspect tab of autodiann-ui reads only `.raw` and `.mzML` for now; Bruker `.d` runs are searched and analysed, but cannot be inspected.

### Slurm settings

| Parameter | Default | Description |
|---|---|---|
| `SLURM_PARTITION` | `research` | Partition to submit to |
| `CPUS` | `40` | CPUs per task |
| `MEM_PER_CPU` | `8g` | Memory per CPU |
| `TIME_LIMIT` | `7-00:00:00` | Wall time |
| `THREADS_OVERRIDE` | _(empty)_ | Fix DIA-NN thread count; default is `CPUS × 2` |

### Polling

| Parameter | Default | Description |
|---|---|---|
| `POLL_INTERVAL` | `600` | Seconds between scans of `RAW_DIR` |
| `FILE_STABLE_SECS` | `600` | Seconds a file's data and metadata (mtime and ctime) must have been unchanged for it to be considered complete. Independent of `POLL_INTERVAL`. |

### Email notifications

| Parameter | Default | Description |
|---|---|---|
| `NOTIFY_EMAIL` | _(empty)_ | Recipient address. Leave blank to disable all notifications. |
| `SMTP_HOST` | _(empty)_ | Outgoing SMTP server (e.g. `smtp.office365.com`) |
| `SMTP_PORT` | `587` | SMTP submission port (STARTTLS) |
| `SMTP_USER` | _(empty)_ | SMTP login username (usually your full email address) |
| `SMTP_FROM` | _(empty)_ | From address; defaults to `SMTP_USER` if blank |
| `SMTP_PASSWORD_FILE` | _(empty)_ | Path to a file containing only the SMTP password. Defaults to `smtp_password` in the scripts directory if that file exists. |
| `SMTP_PASSWORD` | _(empty)_ | Inline password fallback; ignored when a password file is present. |
| `VERBOSE_NOTIFICATIONS` | `true` | Send checkpoint emails at each major stage. Set to `false` to receive only the final completion email. |

Notifications are sent at four points (subject to `VERBOSE_NOTIFICATIONS`):

| Event | Condition | Subject |
|---|---|---|
| `params ready` | Parameter optimisation complete | `autodiann [params ready]: <run>` |
| `library ready` | Empirical library generation complete | `autodiann [library ready]: <run>` |
| `processing done` | All per-run files processed; starting final cross-run quantitation | `autodiann [processing done]: <run>` |
| `done` | Pipeline complete | `autodiann [done]: <run>` |

Checkpoint emails (all except `done`) are suppressed when `VERBOSE_NOTIFICATIONS=false`. All emails in a single pipeline run are threaded as one conversation in your mail client.

#### SMTP password file

The recommended approach for shared installations is to store the password in a file alongside the scripts rather than in the config:

```bash
echo 'your_app_password' > /path/to/autodiann/smtp_password
chmod 640 /path/to/autodiann/smtp_password
chgrp <labgroup> /path/to/autodiann/smtp_password
```

`smtp_password` is gitignored and takes precedence over `SMTP_PASSWORD` in the config. A path override can be set via `SMTP_PASSWORD_FILE`. For Microsoft 365 accounts with MFA, generate an app password at [myaccount.microsoft.com](https://myaccount.microsoft.com) → Security info → App password.

## Multiplexed / SILAC experiments

Set `MULTIPLEX=true` to analyse multi-channel labelled samples (SILAC, or other
plexDIA labels). Everything is configured in `autodiann.conf`; the pipeline
stages are unchanged. A 3-plex pulsed SILAC experiment (light / Lys4-Arg6 /
Lys8-Arg10) needs only:

```bash
MULTIPLEX=true
MULTIPLEX_LABEL="SILAC"
MULTIPLEX_SITES="KR"                  # mass shifts below are Lys, then Arg
MULTIPLEX_CHANNELS="L:0:0 M:4.025107:6.020129 H:8.014199:10.008269"
MULTIPLEX_NORM="channel-run-norm"     # channel-spec-norm for independent samples
```

For a 2-plex (light/heavy) experiment drop the `M` entry; for other label
masses edit the shifts. `MOD_FLAGS` (carbamidomethylation, Met oxidation,
etc.) applies as usual.

### What autodiann passes to DIA-NN

This follows the DIA-NN multiplexing guide ("isotopic labelling with a
label-free library"). The flags are added, after `MOD_FLAGS`, to each search
step's [DIA-NN option file](#dia-nn-option-files). For the config above they are:

```
--fixed-mod SILAC,0.0,KR,label
--channels SILAC,L,KR,0:0; SILAC,M,KR,4.025107:6.020129; SILAC,H,KR,8.014199:10.008269
--original-mods
--channel-run-norm
--lib-fixed-mod SILAC          (only when searching the in silico library)
```

| Step | Library | `--lib-fixed-mod` |
|---|---|---|
| `opt_params.sh`, `preprocess_run.sh`, `gen_empirical.sh` | in silico (label-free) | yes |
| `process_run.sh`, `final_quant.sh` | in silico (`USE_EMPIRICAL_FOR_RUNS=false`) | yes |
| `process_run.sh`, `final_quant.sh` | empirical (`USE_EMPIRICAL_FOR_RUNS=true`) | **no** |

- The **in silico library stays label-free**: the label is declared with zero
  mass and applied to the library in silico (`--lib-fixed-mod`) at search time,
  and `--channels` supplies the per-channel shifts. `gen_insilico.sh` is
  unchanged, so an existing library in `INSILICO_LIB_DIR` is reused as-is for
  SILAC analyses.
- An **empirical library** generated from the multiplexed data already carries
  the label, and DIA-NN requires `--lib-fixed-mod` to be omitted when searching
  it; autodiann does this automatically.
- **Normalisation:** DIA-NN requires a channel normalisation strategy when
  multiplexing. Use `channel-run-norm` for pulsed SILAC / protein turnover
  (the default) and `channel-spec-norm` when each channel is an independent
  sample.
- The resolved `--channels` value is printed at the start of the job log, and
  DIA-NN's log should show one `Registered SILAC channel` line per channel.

### Output

- `report.parquet` has a `Channel` column (L / M / H) and a channel-level
  `Channel.Q.Value`; `PG.Q.Value` and `GG.Q.Value` are channel-specific.
  Filter on `Channel.Q.Value` (or set `--matrix-ch-qvalue` via
  `MULTIPLEX_EXTRA_FLAGS` for the matrices) to control channel confidence.
- `PG.MaxLFQ`, `Genes.MaxLFQ` and `Genes.MaxLFQ.Unique` are only
  channel-specific when QuantUMS is used and the report comes from the second
  MBR pass or MBR is off — the `final/report.parquet` written by autodiann
  satisfies the MBR condition.
- DIA-NN does not write PTM site matrices when multiplexing; use the main
  report instead.

### Switching an existing analysis

`.quant` files from a label-free search are not channel-aware. If `MULTIPLEX`
(or the channel definitions) change for an analysis that has already started,
set `RERUN_FROM_SCRATCH=true` and resubmit.

## DIA-NN option files

`MOD_FLAGS` and, when `MULTIPLEX=true`, the multiplexing flags are not put on
the `diann-linux` command line. Each DIA-NN step writes them to an option file,
`OUT_DIR/.autodiann_state/diann-<step>.cfg`, and passes `--cfg <file>` in their
place. DIA-NN reads that file itself and applies its options in the same order
they had on the command line. The steps are `insilico_gen`, `opt_params`,
`preprocess`, `empirical`, `process` and `final`. Each file is rewritten every
time its step runs, so it always shows what the last run used.

This is needed because the cluster's `diann-linux` is a wrapper that re-parses
its arguments through a shell, and the `;` separating `--channels` entries
would end the DIA-NN command there. Keeping all modification and label options
in one file also means future options with shell-special characters are safe.

## Validating a config

```bash
bash autodiann/autodiann.sh --validate [/path/to/autodiann.conf]
bash autodiann/autodiann.sh --validate --json [/path/to/autodiann.conf]
```

Checks the config without submitting anything:

- values: types, ranges, choices, unknown keys (likely typos), and consistency such as `MIN_*` ≤ `MAX_*` and `PARAM_OPT_MIN_FILES` ≤ `EMP_LIB_MIN_FILES` (done by `conf_schema.py`; settings that do not apply, such as the empirical-library ones with the in silico library, are not checked)
- multiplexing settings, as at submission
- `FASTA` and `EXTRA_FASTAS` exist; the predicted library exists (or `GENERATE_INSILICO=true` and its directory is writable); `OUT_DIR` is writable
- `RAW_DIR` entries exist (a missing one is a warning, since it may be created later), and how many raw files they hold so far that pass `WHITELIST`/`BLACKLIST` (the UI's *Count files* button for `TOTAL_FILES_EXPECTED` uses this). With `INSTRUMENT` set, only that kind is counted. QC runs (`QC_STANDARDS`, `QC_BLANKS`) are counted apart and left out, unless `QC_IN_FINAL=true`, as they are for `TOTAL_FILES_EXPECTED`.
- how many files there are of each kind (`instruments`): an error if `RAW_DIR` mixes Bruker `.d` with `.raw`/`.mzML` under `INSTRUMENT=auto`; a warning for `.d` folders that are not timsTOF data, for a timsTOF analysis whose existing in silico library has minimum charge 1 (or none recorded), and for `.mzML`-only data with `MZ_ERROR`/`MS1_ERROR` blank (see [Supported instruments](#supported-instruments))
- whether `OUT_DIR` already holds an analysis that a new job would resume, and whether an autodiann job for it is still queued or running
- `sbatch` is available and `SLURM_PARTITION` exists
- with `NOTIFY_EMAIL` set, that an SMTP host and password are configured

Exit status is 0 if there are no errors (warnings allowed) and 1 otherwise. With `--json` the result is one object:

```json
{
  "ok": false,
  "conf": "/path/to/autodiann.conf",
  "errors":   [{"key": "FASTA", "message": "FASTA file not found: ..."}],
  "warnings": [{"key": "RAW_DIR", "message": "raw directory does not exist yet ..."}],
  "info": {"raw_files_found": "12", "out_dir": "...", "status_file": "..."}
}
```

Normal submission does not run these checks (only the multiplexing ones), so existing workflows are unchanged.

## Status file

The job keeps a machine-readable summary of its progress in `OUT_DIR/.autodiann_state/status.json`, for monitoring tools such as a UI. It is written on submission, at every phase change, before every DIA-NN step, at every poll, and when the job exits. Each write replaces the file atomically, so readers never see a partial file.

```json
{
  "schema_version": 1,
  "state": "running",
  "phase": "PROCESSING",
  "step": "Processing 3 file(s)",
  "job_id": "123456",
  "conf": "/path/to/autodiann.conf",
  "use_empirical": false,
  "out_dir": "/path/to/diann-result",
  "log": "/path/to/diann-result/autodiann_123456.log",
  "started_at": "2026-10-27T09:12:03-0400",
  "updated_at": "2026-10-27T11:40:51-0400",
  "files": {"stable": 14, "preprocessed": 6, "processed": 11,
            "param_opt_min": 5, "emp_lib_min": 6, "expected": 24},
  "params": {"scan_window": "8", "mz_error": "12.5", "ms1_error": "6.1"},
  "interim": {"enabled": true, "state": "idle", "job_id": "123470", "files": 9,
              "updated_at": "2026-10-27T11:31:02-0400",
              "report": "/path/to/diann-result/interim/report.parquet"},
  "last_warning": "",
  "error": "",
  "exit_code": null
}
```

| Field | Meaning |
|---|---|
| `state` | `queued` (submitted, not started), `running`, `done`, `failed` (non-zero exit), or `terminated` (killed by a signal: `scancel` or the Slurm time limit) |
| `use_empirical` | Whether the run builds and uses the empirical library (`USE_EMPIRICAL_FOR_RUNS`); when `false` the run skips the `WAITING_FOR_EMP` / `EMP_RUNNING` phases |
| `phase` | Pipeline phase, as in `.autodiann_state/phase` (see [Pipeline stages](#pipeline-stages)) |
| `step` | What the job is doing now, e.g. a DIA-NN step or `Waiting for raw files (next scan in 600s)` |
| `files.stable` | Stable raw files at the last scan (`null` before the first scan). Compare with `param_opt_min`, `emp_lib_min` or `expected`, depending on the phase |
| `files.preprocessed` / `files.processed` | Files done in the pre-processing (empirical library only) / per-run processing steps |
| `params` | Scan window and mass accuracies in use (blank until known) |
| `interim` | Interim report: `state` is `idle`, `queued`, `running` (an interim job is queued or making a report), `failed` (the last attempt failed, or its job was killed) or `cancelled`; `job_id` is the interim job's; `files` is the number of runs in the last successful report; `updated_at` is when the last successful update finished; `report` is the path once one exists |
| `last_warning` / `error` | Last `WARNING:` / `ERROR:` line logged; on `failed` or `terminated`, `error` says why the job stopped |
| `exit_code` | Set once the job has exited |

`updated_at` advances at least every `POLL_INTERVAL`, except during a DIA-NN step, which can take hours. The interim job's state changes in `interim_status.json` straight away, so read that file for it while a search runs. A job killed with `SIGKILL` (e.g. a node failure) cannot update the file, so a monitor should also check the job with `squeue -j <job_id>`. If the file says `queued` or `running` but the job is gone, the job died without recording it.

The job runs under Slurm, not in your login session, so it is unaffected if your SSH connection drops. Even a submission cut off mid-way completes: `autodiann.sh` ignores the hangup and writes the job ID to `status.json` before printing anything. To pick up monitoring after reconnecting, read `status.json`, check `squeue -j <job_id>`, and follow the `log` file.

## Follow-up scripts

When the pipeline reaches `DONE`, the job runs every `OUT_DIR/.autodiann_state/on_done/*.sh` once, with `bash`. A script that succeeds is moved to `on_done/done/`; one that fails stays where it is and runs again if the pipeline is resumed. The job's Slurm variables are removed first, so a script can `sbatch` a job of its own. autodiann-ui uses this to queue a proteomeio analysis or the raw-data inspection index for when a run finishes. Because the scripts belong to `OUT_DIR` and not to one Slurm job, they still run if the run is resubmitted.

Scripts in `on_interim/` run the same way after every interim report and are never moved (see [Interim updates](#interim-updates)).

autodiann-ui sets up both when you queue an analysis or inspection with a run (unless the config sets `INTERIM_UPDATES=false`):

- **Live analysis.** A proteomeio analysis named `<name>-live` reads `interim/report.parquet`, and its `on_interim` script queues it after each interim update unless its previous job is still queued or running. At `DONE`, the final analysis's `on_done` script copies the live analysis's `analysis.json`, pointing it at `final/report.parquet`, so changes made to the workflow during acquisition carry over to the final run.
- **Live inspection.** The `on_interim` script converts newly processed raw files and rebuilds the index against the interim report, unless inspection jobs are still queued. At `DONE` the index is rebuilt against the final report; if live jobs are still queued then, it waits for them.

## Config schema

`conf_schema.py` describes `autodiann.conf` for tools that edit it, generating the description from the template `autodiann.conf` next to the script. The template's comments supply the help text and its values the defaults:

```bash
python3 autodiann/conf_schema.py schema               # sections and fields as JSON
python3 autodiann/conf_schema.py values my.conf       # {KEY: value} from a config
python3 autodiann/conf_schema.py validate my.conf     # value checks (TSV; --json for JSON)
```

Each field has `key`, `type` (`bool`, `int`, `float`, `string`, `enum`, `path`, `paths`, `list`), `default` and `help`, and may also have `required`, `choices`, `min`/`max`, `pattern`, `path_kind` (`file`/`dir`), `when` (shown only when another key has a given value, e.g. `MULTIPLEX_*` when `MULTIPLEX=true`), `advanced`, `danger` (destructive, e.g. `RERUN_FROM_SCRATCH`) or `secret`. A blank value means "use the built-in default" unless the field is `required`.

When you add a setting, add it with a comment to `autodiann.conf`. It then appears in the schema automatically. Add an entry to `OVERRIDES` in `conf_schema.py` only if it needs a type or constraint that its default value doesn't imply.

## Manually triggering final quantitation

If you want to run the final step before `TOTAL_FILES_EXPECTED` is reached (e.g. the experiment ended early):

```bash
bash autodiann/crossrun.sh
```

Run from the directory containing `autodiann.conf`. The running Slurm job picks up the trigger on its next poll cycle. Setting `SKIP_FINAL_QUANT=true` does not prevent a `crossrun.sh` trigger.

## Crash recovery

The pipeline stores its state in `OUT_DIR/.autodiann_state/`. On restart (e.g. after a Slurm job timeout or node failure):

- The phase is read from `phase` and the pipeline resumes from where it left off
- Previously inferred scan window and mass accuracy are recovered from the parameter optimisation and empirical library logs
- Empty `.quant` files left by an interrupted DIA-NN batch are deleted automatically
- Files in `PROCESSED_LIST` whose `.quant` files are missing (deleted after a crash) are re-queued for `process_run.sh` before the final step runs
- A finished run that is restarted after more raw files were added to `RAW_DIR` processes only the new files, checking QC runs as usual, and then redoes the final step over all files, whatever `TOTAL_FILES_EXPECTED` is. The previous report stays in `final/` until then, when it is moved to `final.<date>/`. A finished run with no new files exits at once, as before

To restart cleanly from scratch, set `RERUN_FROM_SCRATCH=true` in the config and resubmit.

## Offloading files

`autooffload.sh` can mirror stable files from one directory to another — useful for copying raw files off an instrument PC or from a staging area before or alongside an autodiann run.

```bash
bash autodiann/autooffload.sh <dest>           # copy stable files from cwd to <dest>
bash autodiann/autooffload.sh <src> <dest>     # copy stable files from <src> to <dest>
```

It uses autodiann's earlier stability criterion (size unchanged between polls, mtime ≥ `FILE_STABLE_SECS` old) and copies with `rsync --partial` so interrupted transfers resume cleanly. A `*.d` folder (Bruker timsTOF) is one acquisition: it is judged by the total size and newest mtime of the files inside it, copied to a hidden `.<name>.partial` folder, and renamed when complete. Other folders are not copied. State is stored in `<dest>/.autooffload_state/`; restarting the script skips files already copied.

`POLL_INTERVAL` and `FILE_STABLE_SECS` are set at the top of each script. Both run until interrupted with Ctrl-C.

### Windows (`autooffload.ps1`)

Copy `autooffload.ps1` to the instrument PC and run it from PowerShell:

```powershell
.\autooffload.ps1 D:\dest
.\autooffload.ps1 C:\src D:\dest
```

If the execution policy blocks unsigned scripts, run with:

```powershell
powershell -ExecutionPolicy Bypass -File autooffload.ps1 D:\dest
```

What it copies:
- Files, and folder acquisitions (Bruker and Agilent `*.d`, Waters `*.raw`), each judged by the total size and newest mtime of their files.
- A Sciex `.wiff`/`.wiff2` is judged together with its `.wiff.scan` file, and copied with it.
- Everything goes to a `.tmp` name first.

**Converting to mzML.** With `-Convert`, it converts each finished Sciex `.wiff`/`.wiff2`, Agilent `.d` and Waters `.raw` acquisition to `.mzML`, with the settings DIA-NN asks for (see [Supported instruments](#supported-instruments)), and copies the `.mzML` instead.
- `msconvert.exe` comes from [ProteoWizard](https://proteowizard.sourceforge.io/), installed on the instrument PC. It is found on `PATH` or in the usual install folders, or give its path with `-MsConvert`.
- Thermo `.raw` and Bruker timsTOF `.d` are always copied as they are.
- A multi-sample `.wiff` gives one `.mzML` per sample.
- A failed conversion is retried at the next poll. After 3 failures it is listed in `<dest>\.autooffload_state\failed_conversions.txt` and left alone. Delete its line there to try again.
- `-DryRun` logs what would be copied or converted, including the msconvert command, without doing anything.

```powershell
.\autooffload.ps1 C:\src \\server\share\raw -Convert
.\autooffload.ps1 C:\src D:\dest -MsConvert "C:\Program Files\ProteoWizard\msconvert.exe" -DryRun
```
