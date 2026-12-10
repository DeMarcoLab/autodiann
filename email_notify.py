#!/usr/bin/env python3
"""Send pipeline checkpoint notification emails for autodiann."""

import argparse
import datetime
import email.utils
import json
import re
import shlex
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path


def load_env_file(path):
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        try:
            env[key.strip()] = shlex.split(raw_val)[0] if raw_val.strip() else ""
        except ValueError:
            env[key.strip()] = raw_val.strip().strip("'\"")
    return env


def load_password(env):
    password_file = env.get("SMTP_PASSWORD_FILE", "").strip()
    default_file = Path(__file__).parent / "smtp_password"
    if password_file and Path(password_file).exists():
        return Path(password_file).read_text().strip()
    if default_file.exists():
        return default_file.read_text().strip()
    return env.get("SMTP_PASSWORD", "").strip()


def collapse_blank_lines(text):
    """Replace runs of 3+ blank lines with a single blank line."""
    return re.sub(r"\n{3,}", "\n\n", text)


def qc_vars(details):
    """Template variables for a failed QC run (qc_runs.py's alert JSON)."""
    d = json.loads(Path(details).read_text())
    metrics = d.get("metrics") or []
    names = {"precursors": "Precursors", "proteins": "Proteins", "ms1_signal": "MS1 signal",
             "ms2_signal": "MS2 signal", "total_quantity": "Total quantity",
             "carryover": "Carryover"}

    def table(rows):
        if not rows:
            return "  (none)\n"
        head = ["Run", "Acquired"] + [names.get(m, m) for m in metrics]
        body = [[r.get("run", ""), (r.get("acquired_at") or "")[:16].replace("T", " ")]
                + [_short(r.get(m, "")) for m in metrics] for r in rows]
        w = [max(len(str(x)) for x in col) for col in zip(head, *body)]
        line = lambda r: "  " + "  ".join(str(x).ljust(n) for x, n in zip(r, w)).rstrip()
        return "\n".join([line(head)] + [line(r) for r in body]) + "\n"

    kind = d.get("kind", "QC")
    when = (d.get("acquired_at") or "?").replace("T", " ")
    if d.get("time_source") == "file":
        when += " (file time)"
    extra = "Failed checks:\n" + "".join("  - %s\n" % f for f in d.get("failures") or [] if f)
    extra += "\nThis run:\n" + table([d.get("values") or {}])
    extra += "\nPrevious %ss:\n" % kind + table(d.get("previous") or [])
    extra += "\nSamples before / after:\n" + table(d.get("samples_around") or [])
    if d.get("note"):
        extra += "\nNote: %s\n" % d["note"]
    extra += "\nRaw file: %s\nAcquired: %s\n" % (d.get("path", ""), when)
    return {
        "event_label": "QC fail: %s" % kind,
        "event_description": "%s run %s failed its QC checks." % (kind.capitalize(), d.get("run", "")),
        "extra_details": extra,
        "n_files": "—",
        "duration": "—",
    }, d.get("run", "")


def _short(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v or "")
    if x == int(x) and abs(x) < 1e7:
        return "{:,}".format(int(x))
    return "%.3g" % x


def event_vars(event, env, n_files, duration):
    """Return template variable overrides for the given event."""
    if event == "opt_done":
        sw = env.get("SCAN_WINDOW", "?")
        mz = env.get("MZ_ERROR", "?")
        ms1 = env.get("MS1_ERROR", "").strip()
        extra = f"Scan window:    {sw}\nMass accuracy:  {mz} ppm"
        if ms1:
            extra += f"\nMS1 accuracy:   {ms1} ppm"
        extra += "\n"
        return {
            "event_label": "params ready",
            "event_description": "Parameter optimisation complete.",
            "extra_details": extra,
            "n_files": "—",
            "duration": "—",
        }
    if event == "emp_done":
        return {
            "event_label": "library ready",
            "event_description": "Empirical spectral library generation complete.",
            "extra_details": "",
            "n_files": "—",
            "duration": "—",
        }
    if event == "processing_done":
        return {
            "event_label": "processing done",
            "event_description": "Per-run processing complete. Starting final cross-run quantitation.",
            "extra_details": "",
            "n_files": f"{n_files} raw files processed" if n_files else "—",
            "duration": "—",
        }
    if event == "pipeline_done":
        return {
            "event_label": "done",
            "event_description": "Pipeline complete. Results are ready.",
            "extra_details": "",
            "n_files": f"{n_files} raw files" if n_files else "—",
            "duration": duration or "n/a",
        }
    raise ValueError(f"Unknown event: {event}")


def render(template_path, variables):
    text = Path(template_path).read_text()
    for key, value in variables.items():
        text = text.replace("{" + key + "}", str(value))
    return collapse_blank_lines(text)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", required=True)
    parser.add_argument("--event", required=True,
                        choices=["opt_done", "emp_done", "processing_done", "pipeline_done",
                                 "qc_fail"])
    parser.add_argument("--details", default="", help="qc_fail: the alert JSON from qc_runs.py")
    parser.add_argument("--n-files", default="")
    parser.add_argument("--start", default="")
    parser.add_argument("--thread-file", default="")
    args = parser.parse_args()

    env = load_env_file(args.env)

    notify_email = env.get("NOTIFY_EMAIL", "").strip()
    smtp_host = env.get("SMTP_HOST", "").strip()
    smtp_port = int(env.get("SMTP_PORT", "587"))
    smtp_user = env.get("SMTP_USER", "").strip()
    smtp_from = env.get("SMTP_FROM", smtp_user).strip() or smtp_user
    out_dir = env.get("OUT_DIR", "").strip()
    raw_dir = env.get("RAW_DIR", "").strip()

    if not notify_email:
        print("NOTIFY_EMAIL not set, skipping.", file=sys.stderr)
        sys.exit(0)
    if not smtp_host:
        print("SMTP_HOST not set, skipping.", file=sys.stderr)
        sys.exit(0)

    now = datetime.datetime.now()
    timestamp = now.strftime("%Y-%m-%d %H:%M:%S")

    duration = ""
    if args.start:
        try:
            start = datetime.datetime.fromisoformat(args.start)
            delta = now - start
            h, rem = divmod(int(delta.total_seconds()), 3600)
            m, s = divmod(rem, 60)
            duration = f"{h}h {m}m {s}s"
        except ValueError:
            pass

    # RAW_DIR may hold several space-separated directories; name the run after
    # the first and list them all in the body.
    raw_dirs = raw_dir.split()
    if raw_dirs:
        run_name = Path(raw_dirs[0]).name
    else:
        run_name = Path(out_dir).name if out_dir else "unknown"
    raw_dir = ", ".join(raw_dirs)

    qc_run = ""
    if args.event == "qc_fail":
        evars, qc_run = qc_vars(args.details)
    else:
        evars = event_vars(args.event, env, args.n_files, duration)

    template_path = Path(__file__).parent / "email_template.txt"
    rendered = render(template_path, {
        "run_name": run_name,
        "raw_dir": raw_dir,
        "out_dir": out_dir,
        "timestamp": timestamp,
        **evars,
    })

    lines = rendered.splitlines()
    subject_line = next((l for l in lines if l.startswith("Subject:")), None)
    if subject_line:
        subject = subject_line[len("Subject:"):].strip()
        if qc_run:
            subject = f"autodiann [{evars['event_label']}]: {qc_run} ({run_name})"
        body = "\n".join(l for l in lines if not l.startswith("Subject:")).lstrip("\n")
    else:
        subject = f"autodiann [{evars['event_label']}]: {run_name}"
        body = rendered

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_from
    msg["To"] = notify_email
    msg["Message-ID"] = email.utils.make_msgid(domain="autodiann")

    # Thread: reply to every prior email sent for this pipeline run. The
    # thread file accumulates one Message-ID per line; References carries
    # the full chain and In-Reply-To points at the most recent message, so
    # clients that thread strictly by header (not just Subject) still group
    # these correctly.
    thread_file = Path(args.thread_file) if args.thread_file else None
    if thread_file:
        if thread_file.exists():
            prior_ids = [l.strip() for l in thread_file.read_text().splitlines() if l.strip()]
        else:
            prior_ids = []
        if prior_ids:
            msg["In-Reply-To"] = prior_ids[-1]
            msg["References"] = " ".join(prior_ids)
        with thread_file.open("a") as f:
            f.write(msg["Message-ID"] + "\n")

    msg.set_content(body)

    smtp_password = load_password(env)
    if smtp_user and not smtp_password:
        # Logging in with an empty password only gets an opaque 535 back.
        looked = [p for p in (env.get("SMTP_PASSWORD_FILE", "").strip(),
                              str(Path(__file__).parent / "smtp_password")) if p]
        print("WARNING: failed to send notification: no SMTP password found "
              f"(looked for {' and '.join(looked)}, then SMTP_PASSWORD)", file=sys.stderr)
        sys.exit(2)
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(smtp_host, smtp_port) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            if smtp_user:
                smtp.login(smtp_user, smtp_password)
            smtp.send_message(msg)
        print(f"[{args.event}] notification sent to {notify_email}")
    except Exception as exc:
        print(f"WARNING: failed to send notification: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
