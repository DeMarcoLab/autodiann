"""Code updates from GitHub: status and fast-forward pull of a git checkout.

The same bash script runs on the cluster (the profile's autodiann and
proteomeio directories, over SSH) and locally (the checkout this UI runs
from, via ssh.LocalShell). git uses whatever credentials the account already
has; it never prompts, so a missing key fails with git's message instead of
hanging.
"""

from pathlib import Path
from shlex import quote

from .remote import script

# The autodiann checkout holding ui/autodiann_ui, when this UI runs from one
# (directly or as an editable install). None for an installed copy, so that a
# git repository that merely contains the install is never pulled.
_here = Path(__file__).resolve()
LOCAL_DIR = (_here.parents[2] if _here.parents[1].name == "ui"
             and (_here.parents[2] / "autodiann.sh").is_file() else None)

# Files whose change means the environment may need updating after a pull.
DEPS = ("requirements", "environment", "pyproject.toml", "setup.py", "setup.cfg",
        "DESCRIPTION", "renv.lock")
MAX_INCOMING = 50

_STATUS = r'''
br=$(git rev-parse --abbrev-ref HEAD 2>/dev/null); echo "branch	$br"
up=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null); echo "upstream	$up"
echo "head	$(git log -1 --format='%h%x09%cI%x09%s' 2>/dev/null)"
git status --porcelain --untracked-files=no 2>/dev/null | sed 's/^/dirty	/'
if [ -n "$up" ]; then
    echo "counts	$(git rev-list --left-right --count 'HEAD...@{u}' 2>/dev/null)"
    git log --format='in%x09%h%x09%cI%x09%an%x09%s' 'HEAD..@{u}' 2>/dev/null | head -n MAX
    git diff --name-only 'HEAD...@{u}' 2>/dev/null | sed 's/^/changed	/'
fi
'''.replace("MAX", str(MAX_INCOMING))


def _body(directory, action):
    """action: 'status' (no network), 'fetch' (fetch, then status) or 'pull'."""
    if action == "pull":
        act = ('out=$(git pull --ff-only 2>&1); echo "pull_rc	$?"\n'
               'printf "%s\\n" "$out" | sed "s/^/pull_out	/"')
    elif action == "fetch":
        act = ('out=$(git fetch --quiet 2>&1) || '
               'printf "%s\\n" "$out" | sed "s/^/fetch_err	/"')
    else:
        act = ":"
    return f'''
d={quote(str(directory))}; case "$d" in "~"*) d="$HOME${{d#\\~}}";; esac
export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="${{GIT_SSH_COMMAND:-ssh}} -o BatchMode=yes -o ConnectTimeout=20"
if ! command -v git >/dev/null 2>&1; then echo "error	git is not installed"; exit 0; fi
if ! cd "$d" 2>/dev/null; then echo "error	no such directory: $d"; exit 0; fi
top=$(git rev-parse --show-toplevel 2>/dev/null) || {{ echo "error	not a git checkout: $d"; exit 0; }}
echo "top	$top"
{act}
{_STATUS}
'''


def parse(text):
    r = {"error": "", "top": "", "branch": "", "upstream": "", "head": None,
         "ahead": 0, "behind": 0, "dirty": [], "incoming": [], "changed": [],
         "fetch_error": "", "pull": None}
    pull_out = []
    for line in text.splitlines():
        key, _, val = line.partition("\t")
        if key in ("error", "top", "branch", "upstream"):
            r[key] = val
        elif key == "head" and val:
            sha, date, subject = (val.split("\t", 2) + ["", ""])[:3]
            r["head"] = {"sha": sha, "date": date, "subject": subject}
        elif key == "dirty":
            r["dirty"].append(val[3:] if len(val) > 3 else val)
        elif key == "counts":
            parts = val.split()
            if len(parts) == 2:
                r["ahead"], r["behind"] = int(parts[0]), int(parts[1])
        elif key == "in":
            sha, date, author, subject = (val.split("\t", 3) + ["", "", ""])[:4]
            r["incoming"].append({"sha": sha, "date": date, "author": author,
                                  "subject": subject})
        elif key == "changed":
            r["changed"].append(val)
        elif key == "fetch_err":
            r["fetch_error"] = (r["fetch_error"] + "\n" + val).strip()
        elif key == "pull_rc":
            r["pull"] = {"ok": val == "0", "output": ""}
        elif key == "pull_out":
            pull_out.append(val)
    if r["pull"] is not None:
        r["pull"]["output"] = "\n".join(pull_out).strip()
    if r["branch"] == "HEAD":
        r["error"] = r["error"] or "detached HEAD (no branch checked out); update it by hand"
    elif r["top"] and not r["error"] and not r["upstream"]:
        r["error"] = f"branch {r['branch']} has no upstream to pull from"
    r["deps_changed"] = [f for f in r["changed"]
                         if Path(f).name.startswith(DEPS)]
    return r


def check(conn, directory, action="status", timeout=90):
    """Status of the checkout at directory over conn (fetching or pulling
    first per action); the dict from parse, plus 'dir'."""
    _, out, _ = conn.run(script(_body(directory, action)), timeout=timeout)
    r = parse(out.decode(errors="replace"))
    r["dir"] = str(directory)
    return r


# -- installed copies: the newest GitHub release ------------------------------

REPO = "DeMarcoLab/autodiann"
RELEASES_URL = f"https://github.com/{REPO}/releases"


def asset_suffix(system=None, machine=None):
    """The end of this platform's installer name in a release, e.g.
    '-macos-arm64.dmg'; '' when no installer is built for it."""
    import platform
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    arch = {"aarch64": "arm64", "amd64": "x86_64", "x64": "x86_64"}.get(machine, machine)
    if system == "Darwin":
        return f"-macos-{arch}.dmg"
    if system == "Windows":
        return "-windows-x64-setup.exe"
    if system == "Linux" and arch == "x86_64":
        return "-linux-x86_64.tar.gz"
    return ""


def _release_json(timeout):
    """The latest release from the GitHub API: anonymously (a public
    repository), else through the gh CLI if it is logged in (a private one)."""
    import json
    import shutil
    import subprocess
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json",
                                          "User-Agent": "autodiann-ui"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise RuntimeError(f"GitHub answered {e.code} {e.reason}")
        first = "no release found (or the repository is private)"
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"could not reach GitHub: {getattr(e, 'reason', e)}")
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError(first + "; sign in at the releases page to check by hand")
    r = subprocess.run([gh, "api", f"repos/{REPO}/releases/latest"],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"{first}; gh: {r.stderr.strip() or r.stdout.strip()}")
    return json.loads(r.stdout)


def latest_release(timeout=20, fetch=_release_json):
    """{version, tag, date, url, notes, asset: {name, url} or None, error}."""
    out = {"version": "", "tag": "", "date": "", "url": RELEASES_URL, "notes": "",
           "asset": None, "error": ""}
    try:
        rel = fetch(timeout)
    except Exception as e:  # noqa: BLE001 - shown in the panel
        out["error"] = str(e)
        return out
    tag = rel.get("tag_name") or ""
    out.update(tag=tag, version=tag[1:] if tag.startswith("v") else tag,
               date=rel.get("published_at") or "", url=rel.get("html_url") or RELEASES_URL,
               notes=(rel.get("body") or "")[:4000])
    suffix = asset_suffix()
    assets = {a.get("name", ""): a.get("browser_download_url", "")
              for a in rel.get("assets") or []}
    for name, url in assets.items():
        if suffix and name.endswith(suffix):
            out["asset"] = {"name": name, "url": url,
                            "sha256_url": assets.get(f"{name}.sha256", "")}
    return out
