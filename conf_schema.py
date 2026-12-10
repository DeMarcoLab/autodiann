#!/usr/bin/env python3
"""Describe and check autodiann.conf for tools that edit it (e.g. a UI).

The schema is generated from the template autodiann.conf next to this script,
so the comments there stay the single source of help text and defaults. Types
and constraints that cannot be read from the template live in OVERRIDES below.

Usage:
  conf_schema.py schema                  # JSON schema for the config form
  conf_schema.py values CONF             # JSON {KEY: value} read from CONF
  conf_schema.py validate CONF [--json]  # type/range checks on CONF

validate prints one "LEVEL<TAB>KEY<TAB>message" line per problem (LEVEL is
ERROR or WARNING), or a JSON object with --json. It checks values only;
autodiann.sh --validate adds the filesystem and Slurm checks.
Exit status: 0 when checks ran (whatever they found), 2 on usage error.
"""

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

SCHEMA_VERSION = 1
TEMPLATE = Path(__file__).resolve().parent / "autodiann.conf"

# Words kept as written when an all-caps section heading is put in sentence case.
ACRONYMS = {"DIA-NN", "MBR", "QC", "SILAC", "SMTP", "plexDIA"}

_MULTIPLEX = {"when": {"MULTIPLEX": "true"}}
_EMPIRICAL = {"when": {"USE_EMPIRICAL_FOR_RUNS": "true"}}

# Settings replaced by another key: old key -> (new key, value inverted).
# autodiann.sh still reads the old key when the new one is not set.
RENAMED = {
    "USE_INSILICO_FOR_RUNS": ("USE_EMPIRICAL_FOR_RUNS", True),
}

# Per-key details the template cannot express. Types inferred from the
# template's default (bool / int / float / string) are overridden here.
# Blank values are always accepted for keys not marked required: they mean
# "use the built-in default" (or, for SCAN_WINDOW etc., "infer it").
OVERRIDES = {
    "FASTA": {"type": "paths", "path_kind": "file", "required": True},
    "EXTRA_FASTAS": {"type": "paths", "path_kind": "file"},
    "RAW_DIR": {"type": "paths", "path_kind": "dir", "required": True},
    "OUT_DIR": {"type": "path", "path_kind": "dir", "required": True},
    "INSILICO_LIB_DIR": {"type": "path", "path_kind": "dir", "required": True},
    "USE_MBR": {"type": "enum", "choices": ["", "true", "false"]},
    "INSTRUMENT": {"type": "enum", "choices": ["auto", "bruker", "thermo", "mzml"]},
    "RERUN_FINAL_ONLY": {"danger": True},
    "RERUN_FROM_SCRATCH": {"danger": True},
    "WHITELIST": {"type": "list"},
    "BLACKLIST": {"type": "list"},
    "PARAM_OPT_MIN_FILES": {"min": 1},
    "EMP_LIB_MIN_FILES": dict(_EMPIRICAL, min=1),
    "EMP_LIB_SUBSET_ONLY": _EMPIRICAL,
    "TOTAL_FILES_EXPECTED": {"min": 1},
    "PROCESS_BATCH_SIZE": {"min": 0},
    "INTERIM_MIN_FILES": {"when": {"INTERIM_UPDATES": "true"}, "min": 1},
    "INTERIM_EVERY_N_FILES": {"when": {"INTERIM_UPDATES": "true"}, "min": 1},
    "QVALUE": {"min": 0, "max": 1},
    "MIN_PEP_LEN": {"min": 1},
    "MAX_PEP_LEN": {"min": 1},
    "MIN_PR_MZ": {"min": 0},
    "MAX_PR_MZ": {"min": 0},
    "MIN_PR_CHARGE": {"min": 1},
    "MAX_PR_CHARGE": {"min": 1},
    "MIN_FR_MZ": {"min": 0},
    "MAX_FR_MZ": {"min": 0},
    "MISSED_CLEAVAGES": {"min": 0},
    "VAR_MODS": {"min": 0},
    "MULTIPLEX_LABEL": dict(_MULTIPLEX, pattern=r"^[A-Za-z0-9_-]+$"),
    "MULTIPLEX_SITES": dict(_MULTIPLEX, pattern=r"^[A-Za-z]+$"),
    "MULTIPLEX_CHANNELS": dict(_MULTIPLEX, type="list"),
    "MULTIPLEX_NORM": dict(_MULTIPLEX, type="enum",
                           choices=["channel-run-norm", "channel-spec-norm"]),
    "MULTIPLEX_DECOY_CHANNEL": dict(_MULTIPLEX, advanced=True),
    "MULTIPLEX_EXTRA_FLAGS": dict(_MULTIPLEX, advanced=True),
    "SCAN_WINDOW": {"type": "int", "min": 1},
    "MZ_ERROR": {"type": "float", "min": 0},
    "MS1_ERROR": {"type": "float", "min": 0},
    "CPUS": {"min": 1},
    "MEM_PER_CPU": {"pattern": r"^[0-9]+[KMGTkmgt]?$"},
    "TIME_LIMIT": {"pattern": r"^([0-9]+-)?[0-9]+(:[0-9]+){0,2}$"},
    "THREADS_OVERRIDE": {"type": "int", "min": 1, "advanced": True},
    "NOTIFY_EMAIL": {"pattern": r"^[^@\s]+@[^@\s]+$"},
    "SMTP_PORT": {"min": 1, "max": 65535},
    "SMTP_PASSWORD_FILE": {"type": "path", "path_kind": "file"},
    "SMTP_PASSWORD": {"secret": True},
    "QC_STANDARDS": {"type": "list"},
    "QC_BLANKS": {"type": "list"},
    "QC_STD_FASTA": {"type": "paths", "path_kind": "file"},
    "QC_STD_LIBRARY": {"type": "path", "path_kind": "file"},
    "QC_INTENSITY": {"type": "enum", "choices": ["ms1_signal", "ms2_signal", "total_quantity"]},
    "QC_STD_MIN_PRECURSORS": {"type": "int", "min": 0},
    "QC_STD_MIN_PROTEINS": {"type": "int", "min": 0},
    "QC_STD_MIN_INTENSITY": {"type": "float", "min": 0},
    "QC_BLANK_MAX_PRECURSORS": {"type": "int", "min": 0},
    "QC_BLANK_MAX_PROTEINS": {"type": "int", "min": 0},
    "QC_BLANK_MAX_INTENSITY": {"type": "float", "min": 0},
    "QC_BLANK_MAX_CARRYOVER": {"type": "float", "min": 0, "max": 1},
    "QC_CARRYOVER_TOP_N": {"min": 1},
    "POLL_INTERVAL": {"min": 1},
    "FILE_STABLE_SECS": {"min": 0},
}

_RULE = re.compile(r"^#\s*-{10,}\s*$")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_INT = re.compile(r"^-?[0-9]+$")
_FLOAT = re.compile(r"^-?[0-9]*\.?[0-9]+$")


def split_inline_comment(rhs):
    """Split a shell assignment's right-hand side into (value, comment)."""
    quote = None
    for i, c in enumerate(rhs):
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or rhs[i - 1].isspace()):
            return rhs[:i].rstrip(), rhs[i + 1:].strip()
    return rhs.strip(), ""


def shell_value(raw):
    """Value of a simple shell word ('a b', "a b", a, or empty)."""
    try:
        return " ".join(shlex.split(raw))
    except ValueError:
        return raw.strip("'\"")


def section_title(text):
    words = []
    for i, w in enumerate(text.split()):
        core = w.strip("()/,")
        if core in ACRONYMS or not core.isupper():
            words.append(w)
        else:
            words.append(w.capitalize() if i == 0 else w.lower())
    return " ".join(words)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def infer_type(default):
    if default in ("true", "false"):
        return "bool"
    if _INT.match(default):
        return "int"
    if _FLOAT.match(default):
        return "float"
    return "string"


def parse_assignments(path):
    """{KEY: value} for the plain KEY=VALUE lines of a config file."""
    values = {}
    for line in Path(path).read_text().splitlines():
        m = _ASSIGN.match(line.strip())
        if m:
            values[m.group(1)] = shell_value(split_inline_comment(m.group(2))[0])
    return values


def build_schema(template=TEMPLATE):
    lines = Path(template).read_text().splitlines()
    sections = []
    by_id = {}
    current = None
    help_lines = []
    i = 0

    while i < len(lines):
        line = lines[i].strip()

        # Section heading: a rule, a title line, optional description, a rule.
        if _RULE.match(line):
            j = i + 1
            block = []
            while j < len(lines) and lines[j].strip().startswith("#") \
                    and not _RULE.match(lines[j].strip()):
                block.append(lines[j].strip().lstrip("#").strip())
                j += 1
            if j < len(lines) and _RULE.match(lines[j].strip()) and block:
                title = section_title(block[0])
                sid = slug(title)
                if sid not in by_id:
                    by_id[sid] = {"id": sid, "title": title,
                                  "description": "\n".join(block[1:]).strip(),
                                  "fields": []}
                    sections.append(by_id[sid])
                current = by_id[sid]
                help_lines = []
                i = j + 1
                continue

        if not line:
            help_lines = []
        elif line.startswith("#"):
            help_lines.append(line.lstrip("#")[1:] if line.startswith("# ")
                              else line.lstrip("#"))
        else:
            m = _ASSIGN.match(line)
            if m and current is not None:
                raw, inline = split_inline_comment(m.group(2))
                default = shell_value(raw)
                key = m.group(1)
                field = {"key": key, "type": infer_type(default),
                         "default": default}
                text = "\n".join(help_lines).strip()
                if inline:
                    text = f"{text}\n{inline}".strip() if text else inline
                field["help"] = text
                field.update(OVERRIDES.get(key, {}))
                current["fields"].append(field)
            # Help above an assignment also covers the assignments right
            # after it (e.g. MIN_PEP_LEN / MAX_PEP_LEN), until a blank line.
        i += 1

    sections = [s for s in sections if s["fields"]]
    known = {f["key"] for s in sections for f in s["fields"]}
    for key in OVERRIDES:
        if key not in known:
            print(f"conf_schema.py: OVERRIDES key {key} not in {template}",
                  file=sys.stderr)
    renamed = {old: {"key": new, "invert": inv}
               for old, (new, inv) in RENAMED.items()}
    return {"schema_version": SCHEMA_VERSION, "template": str(template),
            "sections": sections, "renamed": renamed}


def _renamed_value(value, invert):
    if invert and value in ("true", "false"):
        return "false" if value == "true" else "true"
    return value


def _num(field, value):
    try:
        return int(value) if field["type"] == "int" else float(value)
    except ValueError:
        return None


def validate(conf, template=TEMPLATE):
    """List of (level, key, message) for the values in conf."""
    schema = build_schema(template)
    fields = {f["key"]: f for s in schema["sections"] for f in s["fields"]}
    values = parse_assignments(conf)
    issues = []

    def err(key, msg):
        issues.append(("ERROR", key, msg))

    def warn(key, msg):
        issues.append(("WARNING", key, msg))

    for old, (new, invert) in RENAMED.items():
        if old not in values:
            continue
        implied = _renamed_value(values[old], invert)
        if new not in values:
            values[new] = implied
            warn(old, f"{old} is replaced by {new}; read as {new}={implied}")
        elif values[new] != implied:
            warn(old, f"{old} is replaced by {new} and is ignored "
                      f"({new}={values[new]} applies)")

    def applies(field):
        """False for a field whose 'when' condition does not hold."""
        return all(values.get(k, fields[k]["default"] if k in fields else "") == v
                   for k, v in field.get("when", {}).items())

    for key, value in values.items():
        if key in RENAMED:
            continue
        field = fields.get(key)
        if field is None:
            warn(key, f"unknown setting {key} (not in the template; typo?)")
            continue
        if not applies(field):
            continue
        t = field["type"]
        if value == "":
            if field.get("required"):
                err(key, f"{key} must be set")
            continue
        if t == "bool" and value not in ("true", "false"):
            err(key, f"{key} must be true or false (got '{value}')")
        elif t in ("int", "float"):
            n = _num(field, value)
            if n is None:
                kind = "a whole number" if t == "int" else "a number"
                err(key, f"{key} must be {kind} (got '{value}')")
            elif "min" in field and n < field["min"]:
                err(key, f"{key} must be at least {field['min']} (got {value})")
            elif "max" in field and n > field["max"]:
                err(key, f"{key} must be at most {field['max']} (got {value})")
        elif t == "enum" and value not in field["choices"]:
            choices = ", ".join(c or '""' for c in field["choices"])
            err(key, f"{key} must be one of {choices} (got '{value}')")
        elif t == "path" and re.search(r"\s", value):
            err(key, f"{key} must not contain spaces (got '{value}')")
        if "pattern" in field and not re.match(field["pattern"], value):
            err(key, f"{key} has an invalid value '{value}'")

    for key, field in fields.items():
        if field.get("required") and key not in values and applies(field):
            err(key, f"{key} must be set")

    def num(key):
        field = fields.get(key)
        value = values.get(key, field["default"] if field else "")
        return _num(field, value) if field and value != "" else None

    for lo, hi in (("MIN_PEP_LEN", "MAX_PEP_LEN"), ("MIN_PR_MZ", "MAX_PR_MZ"),
                   ("MIN_PR_CHARGE", "MAX_PR_CHARGE"), ("MIN_FR_MZ", "MAX_FR_MZ")):
        a, b = num(lo), num(hi)
        if a is not None and b is not None and a > b:
            err(lo, f"{lo} ({a:g}) is greater than {hi} ({b:g})")

    a, b = num("PARAM_OPT_MIN_FILES"), num("EMP_LIB_MIN_FILES")
    if a is not None and b is not None and a > b and applies(fields["EMP_LIB_MIN_FILES"]):
        err("PARAM_OPT_MIN_FILES",
            f"PARAM_OPT_MIN_FILES ({a}) must be <= EMP_LIB_MIN_FILES ({b})")
    b = num("TOTAL_FILES_EXPECTED")
    if a is not None and b is not None and a > b:
        warn("PARAM_OPT_MIN_FILES",
             f"PARAM_OPT_MIN_FILES ({a}) is more than TOTAL_FILES_EXPECTED ({b})")

    std = values.get("QC_STANDARDS", "")
    if (values.get("QC_STD_FASTA") or values.get("QC_STD_LIBRARY")) and not std:
        warn("QC_STD_FASTA", "a library for the standards is set but QC_STANDARDS is blank")
    if std and values.get("QC_IN_FINAL") == "true" and (values.get("QC_STD_FASTA") or values.get("QC_STD_LIBRARY")):
        warn("QC_IN_FINAL", "standards searched with their own library stay out of the "
                            "final report; QC_IN_FINAL applies to the blanks only")
    for key in ("QC_STD_MIN_PRECURSORS", "QC_STD_MIN_PROTEINS", "QC_STD_MIN_INTENSITY"):
        if values.get(key) and not std:
            warn(key, f"{key} is set but QC_STANDARDS is blank")
    for key in ("QC_BLANK_MAX_PRECURSORS", "QC_BLANK_MAX_PROTEINS", "QC_BLANK_MAX_INTENSITY",
                "QC_BLANK_MAX_CARRYOVER"):
        if values.get(key) and not values.get("QC_BLANKS"):
            warn(key, f"{key} is set but QC_BLANKS is blank")

    sw, me = values.get("SCAN_WINDOW", ""), values.get("MZ_ERROR", "")
    if bool(sw) != bool(me):
        warn("SCAN_WINDOW" if not sw else "MZ_ERROR",
             "set both SCAN_WINDOW and MZ_ERROR to skip parameter optimisation; "
             "with only one set, optimisation still runs")

    return issues


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Describe and check autodiann.conf.")
    ap.add_argument("--template", default=str(TEMPLATE),
                    help="template autodiann.conf (default: next to this script)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("schema", help="print the config schema as JSON")
    p = sub.add_parser("values", help="print the values set in CONF as JSON")
    p.add_argument("conf")
    p = sub.add_parser("validate", help="check the values in CONF")
    p.add_argument("conf")
    p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd is None:
        ap.print_usage(sys.stderr)
        return 2
    if args.cmd == "schema":
        json.dump(build_schema(args.template), sys.stdout, indent=2)
        print()
        return 0
    if not Path(args.conf).is_file():
        print(f"conf_schema.py: config file not found: {args.conf}", file=sys.stderr)
        return 2
    if args.cmd == "values":
        json.dump(parse_assignments(args.conf), sys.stdout, indent=2)
        print()
        return 0

    issues = validate(args.conf, args.template)
    if args.json:
        out = {"errors": [], "warnings": []}
        for level, key, msg in issues:
            out["errors" if level == "ERROR" else "warnings"].append(
                {"key": key, "message": msg})
        json.dump(out, sys.stdout, indent=2)
        print()
    else:
        for level, key, msg in issues:
            print(f"{level}\t{key}\t{msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
