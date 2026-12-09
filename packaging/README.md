# Packaging

autodiann ships as two packages, both built from this repository:

| Package | What it is | Built by |
|---|---|---|
| **Server bundle** `autodiann-server-<v>.tar.gz` | The pipeline scripts, proteomeio (at `PROTEOMEIO_REF`), the conda env specs and `install.sh`. Installed per user on the cluster, with no admin rights | `server/build_server.py` |
| **Client app** (macOS `.dmg`, Windows `setup.exe`, Linux `.tar.gz`) | autodiann-ui with its own Python, an app icon, and the server bundle inside it. It installs or upgrades the server on a cluster over its SSH connection | `client/build_mac.py`, `client/build_windows.py`, `client/build_linux.py` |

`VERSION` is the version of both. It must match `ui/autodiann_ui/__init__.py`, and the builds check this. A tag `v<VERSION>` triggers `.github/workflows/release.yml`, which builds everything and attaches it to a GitHub release.

## What users do

1. Install the app: open the `.dmg` and drag Autodiann onto the Applications folder shown beside it, then eject the disk image. The build is not signed with a Developer ID, so macOS blocks the first launch ("Apple could not verify…"): open it once, then click **Open Anyway** in System Settings → Privacy & Security (on macOS 15 and later right-click → Open no longer offers this), or run `xattr -dr com.apple.quarantine /Applications/Autodiann.app`. Opening Autodiann straight from the disk image instead asks to move it to Applications (or `~/Applications` without admin rights), ejects the image and reopens from there; run the Windows `setup.exe` (no admin rights needed); or on Linux unpack the tarball and run `./install.sh`.
2. Click the **Autodiann** icon. The browser opens on autodiann. The first time, there is no cluster yet, so it shows **Settings → Add a cluster**. Enter a name and the SSH host, leave the autodiann directory empty, and click **Save & test connection**.
3. Password and two-factor prompts appear as a dialog in the page. Once connected, the page offers **Install autodiann on this cluster** (default folder `~/autodiann-server`). It uploads the bundle, builds the envs (10–30 minutes, needs internet on the login node) and then fills in the profile. If the cluster stops long processes on the login node, tick **Run the install as a Slurm job** (partition, CPUs, memory and time; default 4 CPUs, 16 GB, 4 hours): `install.sh` is then submitted with `sbatch`, the page tracks the job with `squeue`, and the compute node needs internet access instead. Slurm's own output goes to `PREFIX/install_slurm.out`.
4. Later clicks on the icon open the login prompt (or connect silently with SSH keys). Clicking it again while autodiann runs just reopens the page. **Quit** (top right) stops it; jobs on the cluster keep running.

On macOS, **Settings → Updates → Install and restart** downloads a newer release, checks its `.sha256`, installs it over the app and restarts it (`autodiann_ui.macupdate`). Downloaded by the app rather than a browser, the update is not quarantined, so it opens without asking again; an update downloaded with a browser needs **Open Anyway** once more. When the app is updated, **Settings → Updates** shows that the cluster's server is older than the bundled one and offers **Upgrade server**.

## Server bundle

```
autodiann-server-<v>/
  install.sh  manifest.json
  autodiann/    pipeline scripts (this repo without ui/, packaging/)
  proteomeio/
  envs/         omics.yml, alphaviz.yml (+ *.conda-lock.yml when pinned)
```

`install.sh [--envs "omics alphaviz"] [--local] [PREFIX]` installs into PREFIX (default `~/autodiann-server`):

```
PREFIX/current -> releases/autodiann-server-<v>/     autodiann/, proteomeio/
PREFIX/envs/omics, envs/alphaviz -> .<name>-<spec hash>/
PREFIX/bin/micromamba   PREFIX/install_status.json   PREFIX/install.log
```

- Safe to re-run. An env is rebuilt only when its spec changes, and it is built beside the old one, so running jobs keep their env. The previous release and env are kept; older ones are removed. `autodiann/smtp_password` carries over.
- micromamba is downloaded on the cluster (or taken from `bin/micromamba` in the bundle, built with `--micromamba`). The user's `.condarc` is ignored.
- It warns, but does not fail, when Slurm, `python3` or DIA-NN is missing. DIA-NN is not bundled.
- Manual install without the app: `tar xzf autodiann-server-<v>.tar.gz && bash autodiann-server-<v>/install.sh ~/autodiann-server`. Then set the profile's directories to `~/autodiann-server/current/{autodiann,proteomeio}` and its envs to `~/autodiann-server/envs/{omics,alphaviz}`.

**Pinning the envs:** `server/make_locks.sh` (needs `conda-lock`) writes `envs/*.conda-lock.yml`. Commit them, and builds then install exactly those packages. Re-run it after editing a `.yml`. If bioconda has no `limpa` for a platform, `install.sh` installs it with BiocManager.

## Building

```bash
python3 packaging/server/build_server.py                       # dist/autodiann-server-<v>.tar.gz
python3 packaging/server/build_server.py --proteomeio ../proteomeio --into ui/autodiann_ui/server_bundle
                                                               # dev: use a local checkout; let a checkout-run UI install it
python3 packaging/client/build_mac.py [--arch arm64|x86_64]    # macOS only: dist/Autodiann-<v>-macos-<arch>.dmg
python3 packaging/client/build_linux.py                        # dist/autodiann-<v>-linux-x86_64.tar.gz
python  packaging/client/build_windows.py [--stage-only]       # Windows + Inno Setup 6: dist/Autodiann-<v>-windows-x64-setup.exe
```

Client builds take `--server-bundle` (otherwise they build one; `--proteomeio PATH` uses a local checkout instead of cloning `PROTEOMEIO_REF`).

**proteomeio version:** `PROTEOMEIO_REF` holds `main`, so each build bundles proteomeio's current `main` without anyone editing the file. The bundle's `manifest.json` records the exact commit (`proteomeio.commit`, with `ref`), the build prints it, and a release lists it in its notes. To freeze a release on a particular proteomeio, put a commit SHA or tag in `PROTEOMEIO_REF`. They download Python once into `build/cache/`: python-build-standalone `3.12.7` on macOS and Linux, the embeddable distribution on Windows (`common.py` has the versions). The app uses the standard library only.

The icon is drawn by `client/make_icons.py` (standard library; ICNS needs macOS `iconutil`).

**macOS disk image:** the `.dmg` opens as a window with the app and an Applications folder side by side, over a background with an arrow and a caption. `build_mac.py` draws the background with AppKit (through `osascript -l JavaScript`) and has Finder lay out the mounted image. The first build asks to let your terminal control Finder (System Settings → Privacy & Security → Automation). If Finder can't be scripted, for example with no GUI session, the build warns and makes a plain image; `--plain-dmg` skips the layout step.

**macOS signing:** set `MAC_SIGN_ID` (a Developer ID Application identity) to sign, and `MAC_NOTARY_PROFILE` (a `notarytool` keychain profile) to notarize. In CI, these are repository secrets, and the runner's keychain must hold the certificate.

## How the app runs

- The app icon runs `python -m autodiann_ui --gui`. It logs to `autodiann-ui.log` in the settings folder and writes `instance.json` there, so a second launch only reopens the page of the running one.
- **Login prompts in the page:** with `--gui` (or with no terminal), ssh runs `askpass.py` as `SSH_ASKPASS` (`SSH_ASKPASS_REQUIRE=force`, OpenSSH 8.4+). The helper posts each prompt to the local server, the page shows it as a dialog, and the helper prints the answer back to ssh. On Windows with an older OpenSSH, the app opens a console window for the prompt instead.
- macOS: opened from inside a disk image, the app's executable first runs `autodiann_ui.macmove`. It offers to copy the app to Applications (or `~/Applications`), removes the quarantine flag from the copy, opens the copy and ejects the image once this process exits. `AUTODIANN_UI_MOVE=yes|no` answers without a dialog.
- macOS: the app's executable starts Python detached and exits, and the app has no Dock icon (`LSUIElement`), so clicking it again works like the second launch above.
