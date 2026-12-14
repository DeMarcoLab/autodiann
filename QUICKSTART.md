# autodiann

Automated DIA-NN pipeline for streaming mass spectrometry acquisitions. Submits itself to Slurm, polls a raw file directory as files arrive, and runs DIA-NN in the correct sequence without manual intervention.

## Quick start

1. login: 
```
ssh <user>@semc-head 
cd /path/to/analysis/directory
```

2. Copy `autodiann.conf` to your analysis directory and edit it (paths, file counts, Slurm resources).
```
`vim autodiann.conf`
`i` to enter edit mode
`ESC :wq` to save and quit vim
```

3. Frequently modified parameters: 
```
FASTA, RAW_DIR, OUT_DIR, INSILICO_LIB_DIR, GENERATE_INSILICO, WHITELIST/BLACKLIST, PARAM_OPT_MIN_FILES, TOTAL_FILES_EXPECTED, NOTIFY_EMAIL
```
Raw data can be Thermo `.raw`, Bruker timsTOF `.d`, or `.mzML` converted from other instruments (Sciex, Waters, Agilent), one kind per analysis; see "Supported instruments" in README.md. For timsTOF, set `INSTRUMENT=bruker` (and `SYNCHRO_PASEF=true` for Synchro-PASEF data).
For SILAC / multi-channel labelled samples, also set `MULTIPLEX=true` and check `MULTIPLEX_CHANNELS` and `MULTIPLEX_NORM` (see "Multiplexing" below and "Multiplexed / SILAC experiments" in README.md).

4. From autodiann.conf directory, run:

```
/path/to/autodiann/autodiann.sh
```

The script reads the config, submits itself with `sbatch` using the configured resources, prints the job ID, and exits. The Slurm job runs the pipeline to completion.

The config file path can also be passed explicitly:

```
/path/to/autodiann/autodiann.sh /path/to/autodiann.conf
```

5. To monitor progress, checkpoint emails should be sent.
```
`squeue` shows running jobs, including process ID
`scancel <ID>` cancels process
`cat /path/to/autodiann-<ID>.log` shows log for autodiann process
```

6. When finished, result is in `/path/to/<OUT_DIR>/final/report.parquet`

## Pipeline stages

```
INIT
 └─ (optional) generate in silico library from FASTA
 └─ if SCAN_WINDOW + MZ_ERROR already set: skip parameter optimisation

WAITING_FOR_PARAMS
 └─ poll until PARAM_OPT_MIN_FILES stable raw files present
 └─ run opt_params.sh (--unrelated-runs, --individual-mass-acc, --individual-windows)
 └─ parse "Averaged recommended settings" → set SCAN_WINDOW, MZ_ERROR, MS1_ERROR

WAITING_FOR_EMP (only with USE_EMPIRICAL_FOR_RUNS=true; otherwise
                 straight to PROCESSING with the in silico library)
 └─ pre-process all stable files with in silico library (fixed params)
    writing .quant files to OUT_DIR/temp/
 └─ once EMP_LIB_MIN_FILES files pre-processed:
    run gen_empirical.sh on the largest EMP_LIB_MIN_FILES files
    (reuses .quant files via --use-quant)

PROCESSING
 └─ poll; process all newly-stable files with LIB_FOR_RUNS
    writing .quant files to OUT_DIR/runs/temp/
 └─ advance to FINAL when TOTAL_FILES_EXPECTED reached
    (or crossrun.sh trigger received)

FINAL
 └─ run final_quant.sh across all processed files
    (cross-run processing & normalization)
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
| `OUT_DIR/runs/report.parquet` | Per-run report (no MBR; diagnostic) |
| `OUT_DIR/autodiann_<jobid>.log` | Full Slurm log |

## Configuration reference

### Paths

| Parameter | Description |
|---|---|
| `FASTA` | Proteome FASTA(s) of interest; space-separated. Give several for mixed-organism samples: all are passed to DIA-NN and searched together |
| `EXTRA_FASTAS` | Contaminant FASTAs; space-separated. Current default: `0602_Universal_Contaminants.fasta` (381 entries, accessions prefixed `Cont_`) |
| `CONT_QUANT_EXCLUDE` | Contaminant accession prefix excluded from quantitation, passed to `--cont-quant-exclude`. Must match the prefix in `EXTRA_FASTAS`: `Cont_` for `0602_Universal_Contaminants.fasta`, `cRAP-` for the older camprotR cRAP database |
| `RAW_DIR` | Directory watched for incoming raw files (Thermo `.raw`, Bruker timsTOF `.d`, or `.mzML`). One or more, space-separated; each is searched recursively. Files sharing a basename across directories are processed under disambiguated names (see "Multiple raw directories" in README.md) |
| `OUT_DIR` | Output directory for this analysis |
| `INSILICO_LIB_DIR` | Directory containing (or to receive) the in silico library |

### Instrument

| Parameter | Default | Description |
|---|---|---|
| `INSTRUMENT` | `auto` | `bruker` (timsTOF `.d`), `thermo` or `mzml` (`.raw`/`.mzML`), or `auto` to decide by the first raw file found. One kind per analysis; for `bruker` the in silico library uses minimum precursor charge 2 |
| `SYNCHRO_PASEF` | `false` | Bruker Synchro-PASEF data: search with `--quant-tims-sum` |

### Pipeline mode flags

| Parameter | Default | Description |
|---|---|---|
| `GENERATE_INSILICO` | `false` | Generate in silico library from FASTA before anything else |
| `USE_EMPIRICAL_FOR_RUNS` | `false` | Use empirical library for per-run processing and final quantitation instead of the in silico library. Default (`false`) uses the in silico library and skips the pre-processing pass and empirical library generation entirely. Replaces `USE_INSILICO_FOR_RUNS` (its inverse), which is still read from older configs that do not set this |
| `USE_MBR` | *(blank)* | Whether the final quantitation step uses match-between-runs (MBR). Blank defaults to MBR **on** when the in silico library is used (`USE_EMPIRICAL_FOR_RUNS=false`, the default) and **off** when the empirical library is used; set explicitly to `true`/`false` to override |
| `SKIP_FINAL_QUANT` | `false` | Exit after per-run processing; skip final quantitation (+ MBR if enabled) |
| `RERUN_FINAL_ONLY` | `false` | Skip straight to final MBR + quantitation using all currently valid files |
| `RERUN_FROM_SCRATCH` | `false` | Wipe all intermediate outputs and restart from step 1 (in silico library preserved) |

Set `RERUN_FROM_SCRATCH` back to `false` immediately after submitting — otherwise a Slurm restart would wipe progress again.

### Raw file filtering

| Parameter | Default | Description |
|---|---|---|
| `WHITELIST` | _(empty)_ | Only process files whose names contain one of these substrings (space-separated). Empty = accept all. |
| `BLACKLIST` | `test blank wash` | Skip files whose names contain any of these substrings. Ignored for whitelisted files. |

### Thresholds

| Parameter | Default | Description |
|---|---|---|
| `PARAM_OPT_MIN_FILES` | `5` | Stable files required before parameter optimisation; uses only the largest N stable files. Must be ≤ `EMP_LIB_MIN_FILES` when the empirical library is used |
| `EMP_LIB_MIN_FILES` | `6` | Stable files required before empirical library generation. Ignored unless `USE_EMPIRICAL_FOR_RUNS=true` |
| `EMP_LIB_SUBSET_ONLY` | `false` | Build the empirical library from only the `EMP_LIB_MIN_FILES` largest files, even when more are stable |
| `TOTAL_FILES_EXPECTED` | `24` | Total files expected; pipeline triggers final step when reached |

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
| `MOD_FLAGS` | _(see conf)_ | Fixed and variable modification flags, passed verbatim to DIA-NN via each step's `--cfg` option file (`OUT_DIR/.autodiann_state/diann-<step>.cfg`) |

### Multiplexing (SILAC / plexDIA)

| Parameter | Default | Description |
|---|---|---|
| `MULTIPLEX` | `false` | Search every run as a multi-channel labelled sample |
| `MULTIPLEX_LABEL` | `SILAC` | Label name used in the DIA-NN channel flags |
| `MULTIPLEX_SITES` | `KR` | Labelled residues; mass shifts are given in this order (Lys, then Arg) |
| `MULTIPLEX_CHANNELS` | `L:0:0 M:4.025107:6.020129 H:8.014199:10.008269` | `NAME:<Lys shift>:<Arg shift>` per channel (Da), space-separated. Default: light; Lys4/Arg6; Lys8/Arg10 |
| `MULTIPLEX_NORM` | `channel-run-norm` | `channel-run-norm` for pulsed SILAC / turnover; `channel-spec-norm` for independent samples |
| `MULTIPLEX_DECOY_CHANNEL` | _(empty)_ | Optional `--decoy-channel` override |
| `MULTIPLEX_EXTRA_FLAGS` | _(empty)_ | Extra multiplexing flags, e.g. `--matrix-ch-qvalue 0.01` |

The in silico library stays label-free, so existing libraries are reused. Changing `MULTIPLEX` for an analysis already in progress requires `RERUN_FROM_SCRATCH=true`.

### Scan window and mass accuracy

| Parameter | Description |
|---|---|
| `SCAN_WINDOW` | Scan window radius. Leave blank to infer from parameter optimisation log. |
| `MZ_ERROR` | MS2 mass accuracy (ppm). Leave blank to infer. |
| `MS1_ERROR` | MS1 mass accuracy (ppm). Leave blank to infer. |

If both `SCAN_WINDOW` and `MZ_ERROR` are set in the config, the parameter optimisation step is skipped entirely.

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
| `FILE_STABLE_SECS` | `600` | Seconds a file's data and metadata (mtime and ctime) must have been unchanged for it to be considered complete. |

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