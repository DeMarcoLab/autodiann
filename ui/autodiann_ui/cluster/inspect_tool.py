"""autodiann-ui raw-data inspection. Runs on the cluster, in the inspection env.

Cache layout (CACHE = OUT_DIR/inspect):
    raw/<run>.hdf      alpharaw HDF of one raw file, plus an "adui" group (TIC/BPC)
    raw/<run>.failed   why that file's conversion failed
    index.h5           precursors and protein groups from the DIA-NN report, where
                       each was seen, and the fragment coverage of each identification
    qc.json            per-run QC summary and downsampled TIC/BPC

Subcommands (results print as one JSON line):
    convert RAW HDF [--cpus N]   Slurm job: convert one raw file
    index REPORT CACHE [--tol P] Slurm job: build index.h5 and qc.json
    search CACHE TERM [--protein PG] [--at JSON]  light: matching precursors
    proteins CACHE TERM [--at JSON]   light: matching protein groups
        --at {"run","mz0","mz1","rt0","rt1","iso"[,"fmz0","fmz1"]}: only
        precursors (and their protein groups) whose m/z, or that of one of
        their first iso 13C isotopes, is in [mz0, mz1], that eluted in run
        within [rt0, rt1] and (with fmz0/fmz1) have a b/y ion in [fmz0, fmz1]
    protein CACHE PG             light: one protein group, per run
    precursor CACHE PREC         light: one precursor, per run
    xic CACHE PREC RUN           light: fragment and MS1 traces in one run
    spectrum CACHE PREC RUN RT   light: the MS2 spectrum nearest RT, annotated
    compare CACHE PREC           Slurm (srun): summed fragment trace in every run
    rtsum CACHE RUN RT0 RT1 [--mz M] [--levels 12]
                                 light: MS1 and MS2 spectra summed over an RT range
                                 (MS2: the isolation window containing m/z M, else
                                 the one containing the summed MS1 base peak)

The light subcommands read only small slices of the HDF files (numpy and h5py
only); convert needs alpharaw and index needs pyarrow (or pandas for .tsv).
Python 3.8 compatible.
"""

import json
import os
import re
import sys
import time

import numpy as np

PROTON = 1.007276467
H2O = 18.010564684
C13 = 1.0033548378

AA = {
    "G": 57.021463721, "A": 71.037113785, "S": 87.032028405, "P": 97.052763850,
    "V": 99.068413914, "T": 101.047678469, "C": 103.009184505, "L": 113.084064042,
    "I": 113.084064042, "N": 114.042927470, "D": 115.026943065, "Q": 128.058577534,
    "K": 128.094963050, "E": 129.042593135, "M": 131.040484645, "H": 137.058911875,
    "F": 147.068413945, "R": 156.101111050, "Y": 163.063328575, "W": 186.079312980,
    "U": 150.953633405, "O": 237.147726925,
}

# Monoisotopic mass deltas of common UniMod modifications. Others are inferred
# from the reported precursor m/z (see fragments()).
UNIMOD = {
    1: 42.010565, 4: 57.021464, 5: 43.005814, 7: 0.984016, 21: 79.966331,
    23: -18.010565, 26: 39.994915, 27: -18.010565, 28: -17.026549, 34: 14.015650,
    35: 15.994915, 36: 28.031300, 37: 42.046950, 121: 114.042927, 188: 6.020129,
    259: 8.014199, 267: 10.008269, 268: 6.013809, 269: 10.027228, 312: 119.004099,
    385: -17.026549, 425: 31.989829, 481: 4.025107, 737: 229.162932, 2016: 304.207146,
}

SPEC = "ms_data/spectrum_df"
PEAK = "ms_data/peak_df"


def out(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class Fail(Exception):
    """A user-facing error from a lookup (printed as {"error": ...})."""


def fail(msg):
    raise Fail(msg)


def r4(a):
    return [round(float(v), 4) for v in a]


def sig(a):
    # Intensities to 4 significant figures (keeps the JSON small).
    return [float("%.4g" % v) for v in a]


def num(v, fmt="%.4g"):
    """One number for JSON: NaN (not valid JSON) becomes None."""
    v = float(v)
    return None if v != v else float(fmt % v)


# ---------------------------------------------------------------------------
# Peptide fragments
# ---------------------------------------------------------------------------

def parse_modseq(modseq):
    """Residue masses (mods added), N-terminal delta, unknown-mod positions."""
    masses, nterm, unknown = [], 0.0, []
    i, n = 0, len(modseq)
    while i < n:
        c = modseq[i]
        if c in "([":
            close = ")" if c == "(" else "]"
            j = modseq.find(close, i)
            if j < 0:
                raise ValueError("unbalanced modification in %s" % modseq)
            name = modseq[i + 1:j]
            m = re.match(r"(?i)unimod:(\d+)$", name)
            delta = UNIMOD.get(int(m.group(1))) if m else None
            if delta is None:
                try:
                    delta = float(name)  # mass given directly, e.g. (+57.021)
                except ValueError:
                    delta = None
            if delta is None:
                unknown.append(len(masses) - 1)  # -1: N-terminus
                delta = 0.0
            if masses:
                masses[-1] += delta
            else:
                nterm += delta
            i = j + 1
        elif c in AA:
            masses.append(AA[c])
            i += 1
        else:
            i += 1  # "_" flanks and the like
    return masses, nterm, unknown


def fragments(modseq, charge, prec_mz=None, mz_range=(150.0, 2000.0)):
    """b/y fragment ions: list of (label, ion_type, m/z), sorted by m/z."""
    masses, nterm, unknown = parse_modseq(modseq)
    if not masses:
        return [], 0.0
    neutral = sum(masses) + nterm + H2O
    shift = 0.0
    if prec_mz and unknown:
        # Put the mass the table does not know at the first unknown mod.
        shift = prec_mz * charge - charge * PROTON - neutral
        pos = unknown[0]
        if pos < 0:
            nterm += shift
        else:
            masses[pos] += shift
    n = len(masses)
    cum = np.cumsum(masses)
    total = cum[-1]
    zmax = 1 if charge <= 2 else 2
    ions = []
    for k in range(2, n):
        b = cum[k - 1] + nterm
        y = total - cum[n - k - 1] + H2O
        for z in range(1, zmax + 1):
            suffix = "" if z == 1 else "+" * z
            for t, m in (("b", b), ("y", y)):
                mz = (m + z * PROTON) / z
                if mz_range[0] <= mz <= mz_range[1]:
                    ions.append(("%s%d%s" % (t, k, suffix), t, float(mz)))
    ions.sort(key=lambda x: x[2])
    return ions, shift


def precursor_mz(modseq, charge):
    masses, nterm, _ = parse_modseq(modseq)
    return (sum(masses) + nterm + H2O + charge * PROTON) / charge


def residues(modseq):
    """Residues with their modifications, e.g. ["P", "C(UniMod:4)", "K"]; an
    N-terminal modification goes with the first residue."""
    res, lead = [], ""
    for tok in re.findall(r"[A-Z]|\([^)]*\)|\[[^\]]*\]", modseq):
        if tok[0] in "([":
            if res:
                res[-1] += tok
            else:
                lead += tok
        else:
            res.append(lead + tok)
            lead = ""
    return res


def bond(label, ion_type, n_res):
    """Peptide bond (1 .. n_res-1, counted from the N-terminus) a b or y ion breaks."""
    k = int(re.match(r"[by](\d+)", label).group(1))
    return k if ion_type == "b" else n_res - k


def coverage(ann, n_res):
    """Matched ions in an annotated spectrum, and the fraction of peptide bonds
    explained by at least one matched b or y ion."""
    labels = set(a["label"] for a in ann)
    bonds = set(bond(a["label"], a["type"], n_res) for a in ann)
    return len(labels), (len(bonds) / float(n_res - 1) if n_res > 1 else float("nan"))


# ---------------------------------------------------------------------------
# convert (Slurm job)
# ---------------------------------------------------------------------------

def cmd_convert(raw, hdf, cpus):
    failed = hdf[:-4] + ".failed"
    tmp = hdf[:-4] + ".part.hdf"
    try:
        t0 = time.time()
        low = raw.lower()
        if low.endswith(".raw"):
            from alpharaw.thermo import ThermoRawData
            data = ThermoRawData(process_count=cpus)
        elif low.endswith((".mzml",)):
            from alpharaw.mzml import MzMLReader
            data = MzMLReader()
        else:
            raise ValueError("unsupported raw format: %s" % raw)
        data.import_raw(raw)
        sdf, pdf = data.spectrum_df, data.peak_df
        if os.path.exists(tmp):
            os.remove(tmp)
        data.save_hdf(tmp)

        ms1 = sdf[sdf.ms_level == 1]
        inten = pdf.intensity.values.astype(np.float64)
        starts = ms1.peak_start_idx.values
        stops = ms1.peak_stop_idx.values
        cs = np.concatenate([[0.0], np.cumsum(inten)])
        tic = cs[stops] - cs[starts]
        bpc = np.array([inten[s:e].max() if e > s else 0.0 for s, e in zip(starts, stops)])

        import h5py
        with h5py.File(tmp, "a") as f:
            g = f.require_group("adui")
            for k, v in (("ms1_rt", ms1.rt.values.astype(np.float64)), ("tic", tic), ("bpc", bpc)):
                if k in g:
                    del g[k]
                g.create_dataset(k, data=v)
            st = os.stat(raw)
            g.attrs["raw"] = raw
            g.attrs["raw_size"] = st.st_size
            g.attrs["raw_mtime"] = st.st_mtime
            g.attrs["converted_at"] = time.time()
        os.replace(tmp, hdf)
        if os.path.exists(failed):
            os.remove(failed)
        out({"raw": raw, "spectra": int(len(sdf)), "peaks": int(len(pdf)),
             "seconds": round(time.time() - t0, 1),
             "hdf_mb": round(os.path.getsize(hdf) / 1e6, 1)})
    except BaseException as e:  # record why, for the UI
        msg = "%s: %s" % (type(e).__name__, e)
        with open(failed, "w") as f:
            f.write(msg[:2000] + "\n")
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


# ---------------------------------------------------------------------------
# index (Slurm job)
# ---------------------------------------------------------------------------

REQUIRED = ["Run", "Precursor.Id", "Modified.Sequence", "Stripped.Sequence",
            "Precursor.Charge", "RT", "Q.Value"]
OPTIONAL = ["Precursor.Mz", "Protein.Group", "Genes", "RT.Start", "RT.Stop",
            "Precursor.Quantity", "Predicted.RT", "Precursor.Normalised", "Global.Q.Value",
            "Protein.Ids", "Protein.Names", "PG.MaxLFQ", "PG.Quantity", "PG.Q.Value",
            "Global.PG.Q.Value"]
TEXT = ("Protein.Group", "Genes", "Protein.Ids", "Protein.Names")


def read_report(report):
    import pandas as pd
    if report.endswith(".parquet"):
        import pyarrow.parquet as pq
        names = pq.ParquetFile(report).schema_arrow.names
        cols = [c for c in REQUIRED + OPTIONAL if c in names]
        df = pq.read_table(report, columns=cols).to_pandas()
    else:
        head = pd.read_csv(report, sep="\t", nrows=0).columns
        df = pd.read_csv(report, sep="\t", usecols=[c for c in REQUIRED + OPTIONAL if c in head])
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError("report lacks columns: " + ", ".join(missing))
    return df


def _bytes(series):
    return np.array([str(x).encode() for x in series.fillna("")], dtype=bytes)


def _downsample(x, y, n=400, how="mean"):
    if len(x) <= n:
        return x, y
    edges = np.linspace(0, len(x), n + 1).astype(int)
    xs = np.array([x[a:b].mean() for a, b in zip(edges[:-1], edges[1:])])
    f = np.max if how == "max" else np.mean
    ys = np.array([f(y[a:b]) for a, b in zip(edges[:-1], edges[1:])])
    return xs, ys


def raw_summary(path):
    import h5py
    with h5py.File(path, "r") as f:
        lvl = f[SPEC + "/ms_level"][:]
        rt = f[SPEC + "/rt"][:]
        lo = f[SPEC + "/isolation_lower_mz"][:]
        hi = f[SPEC + "/isolation_upper_mz"][:]
        g = f["adui"] if "adui" in f else None
        ms2 = lvl == 2
        wins = np.unique(np.round(np.stack([lo[ms2], hi[ms2]], 1), 1), axis=0) if ms2.any() else []
        ms1rt = rt[lvl == 1]
        s = {"ms1": int((lvl == 1).sum()), "ms2": int(ms2.sum()), "windows": len(wins),
             "window_mz": [float(wins[:, 0].min()), float(wins[:, 1].max())] if len(wins) else None,
             "cycle_s": round(float(np.median(np.diff(ms1rt)) * 60), 2) if len(ms1rt) > 1 else None,
             "rt_range": [round(float(rt.min()), 2), round(float(rt.max()), 2)] if len(rt) else None}
        if g is not None:
            x, tic = _downsample(g["ms1_rt"][:], g["tic"][:])
            _, bpc = _downsample(g["ms1_rt"][:], g["bpc"][:], how="max")
            s["trace"] = {"rt": r4(x), "tic": sig(tic), "bpc": sig(bpc)}
            s["raw"] = str(g.attrs.get("raw", ""))
    return s


def run_coverage(raw, mz, frags, prec_i, rt, tol_ppm, chunk=4000000):
    """Fragment coverage of each identification in one run (precursor index,
    apex RT), from the MS2 spectrum nearest the apex in the isolation window
    that contains the precursor. frags(i) gives (ions, n_res) of precursor i.
    Returns matched-ion counts (-1: no spectrum) and bond coverage (NaN)."""
    n = len(prec_i)
    matched = np.full(n, -1, np.int16)
    cov = np.full(n, np.nan, np.float32)
    ms2 = np.flatnonzero(raw.level == 2)
    if not len(ms2) or not n:
        return matched, cov
    wins, inv = np.unique(np.round(np.stack([raw.lo[ms2], raw.hi[ms2]], 1), 2), axis=0, return_inverse=True)
    inv = np.asarray(inv).ravel()
    members = [ms2[inv == w] for w in range(len(wins))]
    centre = wins.mean(1)
    spec = np.full(n, -1, np.int64)
    for j in range(n):
        m = mz[prec_i[j]]
        inside = np.flatnonzero((wins[:, 0] <= m) & (wins[:, 1] >= m))
        if not len(inside) or rt[j] != rt[j]:
            continue
        cand = members[inside[np.argmin(np.abs(centre[inside] - m))]]
        spec[j] = cand[np.argmin(np.abs(raw.rt[cand] - rt[j]))]
    todo = np.flatnonzero(spec >= 0)
    todo = todo[np.argsort(spec[todo], kind="stable")]
    k = 0
    while k < len(todo):
        # Spectra in index order, read as contiguous slices of ~chunk peaks.
        a = int(raw.start[spec[todo[k]]])
        e = k
        while e < len(todo) and raw.stop[spec[todo[e]]] - a <= chunk:
            e += 1
        e = max(e, k + 1)
        b = int(raw.stop[spec[todo[e - 1]]])
        pmz = raw.f[PEAK + "/mz"][a:b]
        pin = raw.f[PEAK + "/intensity"][a:b]
        for j in todo[k:e]:
            s = spec[j]
            lo, hi = int(raw.start[s]) - a, int(raw.stop[s]) - a
            ions, n_res = frags(prec_i[j])
            matched[j], cov[j] = coverage(annotate(pmz[lo:hi], pin[lo:hi], ions, tol_ppm), n_res)
        k = e
    return matched, cov


def cmd_index(report, cache, tol_ppm=20.0):
    import h5py
    t0 = time.time()
    df = read_report(report)
    df = df[df["Run"].notna() & df["Precursor.Id"].notna()]
    if "Precursor.Mz" not in df.columns:
        mz = {p: precursor_mz(m, int(z)) for p, m, z in
              df[["Precursor.Id", "Modified.Sequence", "Precursor.Charge"]]
              .drop_duplicates("Precursor.Id").itertuples(index=False)}
        df["Precursor.Mz"] = df["Precursor.Id"].map(mz)
    for c in OPTIONAL:
        if c not in df.columns:
            df[c] = np.nan if c not in TEXT else ""
    if df["PG.MaxLFQ"].isna().all():
        df["PG.MaxLFQ"] = df["PG.Quantity"]  # DIA-NN 1.8 without --matrices

    runs = sorted(df["Run"].astype(str).unique())
    run_idx = {r: i for i, r in enumerate(runs)}
    df = df.sort_values(["Precursor.Id", "Run"]).reset_index(drop=True)
    df["run_i"] = df["Run"].astype(str).map(run_idx)

    grp = df.groupby("Precursor.Id", sort=True)
    first = grp.first()
    prec_ids = first.index.values
    counts = grp.size().values
    stops = np.cumsum(counts)
    starts = stops - counts
    df["prec_i"] = np.repeat(np.arange(len(prec_ids)), counts)

    # Fragment coverage of every identification in the converted runs.
    df["frag_n"] = np.int16(-1)
    df["frag_cov"] = np.float32(np.nan)
    cov_errors = {}
    frag_cache = {}
    modseqs, charges = first["Modified.Sequence"].values, first["Precursor.Charge"].values
    mzs = first["Precursor.Mz"].values.astype(np.float64)

    def frags(i):
        if i not in frag_cache:
            ions, _ = fragments(modseqs[i], int(charges[i]), mzs[i])
            frag_cache[i] = (ions, len(parse_modseq(modseqs[i])[0]))
        return frag_cache[i]

    for ri, r in enumerate(runs):
        if not os.path.exists(os.path.join(cache, "raw", r + ".hdf")):
            continue
        rows = np.flatnonzero(df["run_i"].values == ri)
        try:
            raw = RawFile(cache, r)
            try:
                m, c = run_coverage(raw, mzs, frags, df["prec_i"].values[rows],
                                    df["RT"].values[rows].astype(np.float64), tol_ppm)
            finally:
                raw.close()
            df.loc[rows, "frag_n"] = m
            df.loc[rows, "frag_cov"] = c
        except Exception as e:  # a bad file should not sink the index
            cov_errors[r] = "%s: %s" % (type(e).__name__, e)

    # Protein groups: one row each, plus a protein x run matrix of each value.
    pg = df["Protein.Group"].fillna("").astype(str)
    prots = np.array(sorted(pg.unique()), dtype=object)
    df["prot_i"] = pg.map({p: i for i, p in enumerate(prots)}).values
    pgrp = df.groupby("prot_i", sort=True)
    pfirst = pgrp.first()
    by_pr = df.groupby(["prot_i", "run_i"], sort=True)
    keys = by_pr.size()
    pi_ = keys.index.get_level_values(0).values
    ri_ = keys.index.get_level_values(1).values
    mats = {}
    for name, vals in (("n", keys.values), ("q", by_pr["PG.Q.Value"].min().values),
                       ("quant", by_pr["PG.MaxLFQ"].first().values),
                       ("cov", by_pr["frag_cov"].mean().values)):
        mat = np.full((len(prots), len(runs)), np.nan, np.float32)
        mat[pi_, ri_] = vals
        mats[name] = mat

    tmp = os.path.join(cache, "index.part.h5")
    with h5py.File(tmp, "w") as f:
        p = f.create_group("prec")
        kw = {"compression": "gzip", "compression_opts": 4}
        p.create_dataset("id", data=np.array([str(x).encode() for x in prec_ids]), **kw)
        p.create_dataset("modseq", data=_bytes(first["Modified.Sequence"]), **kw)
        p.create_dataset("stripped", data=_bytes(first["Stripped.Sequence"]), **kw)
        p.create_dataset("protein", data=_bytes(first["Protein.Group"]), **kw)
        p.create_dataset("genes", data=_bytes(first["Genes"]), **kw)
        p.create_dataset("charge", data=first["Precursor.Charge"].values.astype(np.int8))
        p.create_dataset("mz", data=first["Precursor.Mz"].values.astype(np.float64))
        p.create_dataset("best_q", data=grp["Q.Value"].min().values.astype(np.float32))
        p.create_dataset("n_runs", data=grp["Run"].nunique().values.astype(np.int16))
        p.create_dataset("max_quant", data=grp["Precursor.Quantity"].max().fillna(0).values.astype(np.float32))
        p.create_dataset("med_quant", data=grp["Precursor.Quantity"].median().values.astype(np.float32))
        p.create_dataset("global_q", data=grp["Global.Q.Value"].min().values.astype(np.float32))
        p.create_dataset("frag_cov", data=df.groupby("prec_i", sort=True)["frag_cov"].mean().values.astype(np.float32))
        p.create_dataset("prot", data=df["prot_i"].values[starts].astype(np.int32))
        p.create_dataset("obs_start", data=starts.astype(np.int64))
        p.create_dataset("obs_stop", data=stops.astype(np.int64))
        o = f.create_group("obs")
        o.create_dataset("run", data=df["run_i"].values.astype(np.int16), **kw)
        for name, col in (("rt", "RT"), ("rt_start", "RT.Start"), ("rt_stop", "RT.Stop"),
                          ("q", "Q.Value"), ("quant", "Precursor.Quantity"),
                          ("norm", "Precursor.Normalised"), ("frag_cov", "frag_cov")):
            o.create_dataset(name, data=df[col].values.astype(np.float32), **kw)
        o.create_dataset("frag_n", data=df["frag_n"].values.astype(np.int16), **kw)
        g = f.create_group("prot")
        g.create_dataset("id", data=np.array([str(x).encode() for x in prots]), **kw)
        for name, col in (("ids", "Protein.Ids"), ("names", "Protein.Names"), ("genes", "Genes")):
            g.create_dataset(name, data=_bytes(pfirst[col]), **kw)
        g.create_dataset("n_prec", data=pgrp["Precursor.Id"].nunique().values.astype(np.int32))
        g.create_dataset("n_pep", data=pgrp["Stripped.Sequence"].nunique().values.astype(np.int32))
        g.create_dataset("n_runs", data=pgrp["Run"].nunique().values.astype(np.int16))
        g.create_dataset("best_q", data=pgrp["PG.Q.Value"].min().values.astype(np.float32))
        g.create_dataset("global_q", data=pgrp["Global.PG.Q.Value"].min().values.astype(np.float32))
        with np.errstate(all="ignore"):
            g.create_dataset("med_quant", data=np.nanmedian(mats["quant"], 1).astype(np.float32))
        g.create_dataset("frag_cov", data=pgrp["frag_cov"].mean().values.astype(np.float32))
        chunks = (max(1, min(len(prots), 256)), max(len(runs), 1))
        for name, mat in mats.items():
            g.create_dataset("run_" + name, data=mat, chunks=chunks, **kw)
        f.attrs["tol_ppm"] = tol_ppm
        f.attrs["runs"] = json.dumps(runs)
        f.attrs["report"] = report
        f.attrs["report_mtime"] = os.path.getmtime(report)
    os.replace(tmp, os.path.join(cache, "index.h5"))

    # Per-run QC: identifications from the report, acquisition from the HDF.
    qc = []
    ok = df[df["Q.Value"] <= 0.01]
    for r in runs:
        d = ok[ok["Run"].astype(str) == r]
        width = (d["RT.Stop"] - d["RT.Start"]).dropna() * 60
        drt = (d["RT"] - d["Predicted.RT"]).abs().dropna()
        row = {"run": r, "precursors": int(d["Precursor.Id"].nunique()),
               "protein_groups": int(d["Protein.Group"].replace("", np.nan).dropna().nunique()),
               "median_width_s": round(float(width.median()), 1) if len(width) else None,
               "median_abs_drt_min": round(float(drt.median()), 3) if len(drt) else None,
               "median_log10_quant": round(float(np.log10(d["Precursor.Quantity"][d["Precursor.Quantity"] > 0]).median()), 2)
               if (d["Precursor.Quantity"] > 0).any() else None,
               "median_frag_cov": num(d["frag_cov"].median(), "%.3f") if d["frag_cov"].notna().any() else None}
        if r in cov_errors:
            row["coverage_error"] = cov_errors[r]
        hdf = os.path.join(cache, "raw", r + ".hdf")
        if os.path.exists(hdf):
            try:
                row.update(raw_summary(hdf))
            except Exception as e:  # a bad file should not sink the index
                row["raw_error"] = "%s: %s" % (type(e).__name__, e)
        qc.append(row)
    res = {"built_at": time.time(), "report": report, "precursors": int(len(prec_ids)),
           "protein_groups": int(len(prots)), "tol_ppm": tol_ppm,
           "rows": int(len(df)), "runs": qc, "seconds": round(time.time() - t0, 1)}
    with open(os.path.join(cache, "qc.part.json"), "w") as fh:
        json.dump(res, fh, separators=(",", ":"))
    os.replace(os.path.join(cache, "qc.part.json"), os.path.join(cache, "qc.json"))
    out({k: v for k, v in res.items() if k != "runs"})


# ---------------------------------------------------------------------------
# light lookups
# ---------------------------------------------------------------------------

def _index(cache):
    import h5py
    path = os.path.join(cache, "index.h5")
    if not os.path.exists(path):
        fail("The precursor index has not been built yet.")
    return h5py.File(path, "r")


def _s(b):
    return b.decode(errors="replace") if isinstance(b, bytes) else str(b)


def _find(ids, key, what):
    allids = ids[:]
    i = int(np.searchsorted(allids, key.encode()))
    if i >= len(allids) or allids[i] != key.encode():
        fail("%s is not in the report." % what)
    return i


def _col(g, k, idx):
    """Values of dataset k at idx, or NaN for an index built before k existed."""
    return g[k][:][idx] if k in g else np.full(len(idx), np.nan)


def _prec(f, prec_id):
    i = _find(f["prec/id"], prec_id, "Precursor %s" % prec_id)
    p = f["prec"]
    a, b = int(p["obs_start"][i]), int(p["obs_stop"][i])
    runs = json.loads(f.attrs["runs"])
    o = f["obs"]
    sl = np.arange(a, b)
    cols = {k: _col(o, k, sl) for k in ("rt", "rt_start", "rt_stop", "q", "quant", "norm", "frag_cov", "frag_n")}
    obs = {}
    for j, ri in enumerate(o["run"][a:b]):
        ob = {k: num(v[j], "%.6g") for k, v in cols.items()}
        if ob["frag_n"] is not None and ob["frag_n"] < 0:
            ob["frag_n"] = None
        obs[runs[int(ri)]] = ob
    return {"id": prec_id, "modseq": _s(p["modseq"][i]), "stripped": _s(p["stripped"][i]),
            "charge": int(p["charge"][i]), "mz": float(p["mz"][i]),
            "protein": _s(p["protein"][i]), "genes": _s(p["genes"][i]),
            "best_q": num(p["best_q"][i], "%.3g"), "global_q": num(_col(p, "global_q", [i])[0], "%.3g"),
            "residues": residues(_s(p["modseq"][i]))}, obs, runs


def _need_proteins(f):
    if "prot" not in f:
        fail("This index was built before protein summaries; rebuild it on the cache panel.")


def _match(g, keys, term):
    n = len(g["id"])
    t = term.strip().upper().encode()
    if not t:
        return np.ones(n, bool)
    mask = np.zeros(n, bool)
    for k in keys:
        mask |= np.char.find(np.char.upper(g[k][:]), t) >= 0
    return mask


ISO = 1.0033548  # 13C - 12C


def _at(f, at):
    """Precursors that could explain a signal in one run.

    at = {run, mz0, mz1, rt0, rt1, iso[, fmz0, fmz1]}: the precursor (or, up
    to iso, one of its 13C isotopes) has m/z in [mz0, mz1] and was identified
    in run with an elution (RT.Start..RT.Stop, else its apex) overlapping
    [rt0, rt1]. With fmz0/fmz1 (an MS2 peak or range), one of its b/y ions
    must also fall in [fmz0, fmz1].
    Returns (mask over precursors, {precursor index: {rt, iso[, frags]}}).
    """
    runs = json.loads(f.attrs["runs"])
    if at["run"] not in runs:
        fail("Run %s is not in the report." % at["run"])
    ri = runs.index(at["run"])
    p, o = f["prec"], f["obs"]
    mz, z = p["mz"][:], p["charge"][:].astype(np.float64)
    iso_of = np.full(len(mz), -1, np.int8)
    for k in range(int(at.get("iso") or 0), -1, -1):  # prefer the lowest isotope
        m = mz + k * ISO / np.maximum(z, 1)
        iso_of[(m >= at["mz0"]) & (m <= at["mz1"])] = k
    cand = np.flatnonzero(iso_of >= 0)
    mask = np.zeros(len(mz), bool)
    info = {}
    if not len(cand):
        return mask, info
    starts, stops = p["obs_start"][:][cand], p["obs_stop"][:][cand]
    lo, hi = int(starts.min()), int(stops.max())
    orun = o["run"][lo:hi]
    ort, ors, ore = o["rt"][lo:hi], o["rt_start"][lo:hi], o["rt_stop"][lo:hi]
    for i, a, b in zip(cand, starts - lo, stops - lo):
        j = np.flatnonzero(orun[a:b] == ri)
        if not len(j):
            continue
        j = a + j[0]
        s0, s1, apex = ors[j], ore[j], ort[j]
        if not (s0 == s0 and s1 == s1):
            s0 = s1 = apex
        if s1 >= at["rt0"] and s0 <= at["rt1"]:
            mask[i] = True
            info[int(i)] = {"rt": round(float(apex), 3), "iso": int(iso_of[i])}
    if at.get("fmz0") is not None:
        lo, hi = at["fmz0"], at["fmz1"]
        for i in np.flatnonzero(mask):
            ions, _ = fragments(_s(p["modseq"][i]), int(p["charge"][i]), float(mz[i]))
            hit = [(lab, round(m, 4)) for lab, _, m in ions if lo <= m <= hi]
            if hit:
                info[int(i)]["frags"] = hit
            else:
                mask[i] = False
                del info[int(i)]
    return mask, info


def cmd_search(cache, term, protein=None, limit=200, at=None):
    """Precursors matching term, optionally only those of one protein group
    and/or those that could explain a signal in one run (see _at)."""
    with _index(cache) as f:
        p = f["prec"]
        mask = _match(p, ("id", "stripped", "genes", "protein"), term)
        info = {}
        if at is not None:
            m, info = _at(f, at)
            mask &= m
            limit = 2000
        if protein is not None:
            _need_proteins(f)
            mask &= p["prot"][:] == _find(f["prot/id"], protein, "Protein group %s" % protein)
            limit = 2000
        idx = np.flatnonzero(mask)
        total = int(len(idx))
        nr = p["n_runs"][:][idx]
        mq = p["max_quant"][:][idx]
        order = np.lexsort((-mq, -nr))[:limit]
        idx = idx[order]
        cols = {k: p[k][:][idx] for k in ("id", "modseq", "genes", "protein")}
        nums = {k: p[k][:][idx] for k in ("charge", "mz", "best_q", "n_runs", "max_quant")}
        nums.update({k: _col(p, k, idx) for k in ("global_q", "med_quant", "frag_cov")})
        rows = [{"id": _s(cols["id"][j]), "modseq": _s(cols["modseq"][j]),
                 "genes": _s(cols["genes"][j]), "protein": _s(cols["protein"][j]),
                 "charge": int(nums["charge"][j]), "mz": round(float(nums["mz"][j]), 4),
                 "best_q": num(nums["best_q"][j], "%.3g"), "global_q": num(nums["global_q"][j], "%.3g"),
                 "n_runs": int(nums["n_runs"][j]), "max_quant": num(nums["max_quant"][j]),
                 "med_quant": num(nums["med_quant"][j]), "frag_cov": num(nums["frag_cov"][j], "%.3f")}
                for j in range(len(idx))]
        for j, r in enumerate(rows):
            r.update(info.get(int(idx[j]), {}))
        out({"total": total, "rows": rows, "protein": protein, "at": at,
             "runs": json.loads(f.attrs["runs"])})


def _prot_row(g, i, n_runs):
    return {"id": _s(g["id"][i]), "ids": _s(g["ids"][i]), "names": _s(g["names"][i]),
            "genes": _s(g["genes"][i]), "n_prec": int(g["n_prec"][i]), "n_pep": int(g["n_pep"][i]),
            "n_runs": int(g["n_runs"][i]), "best_q": num(g["best_q"][i], "%.3g"),
            "global_q": num(g["global_q"][i], "%.3g"), "med_quant": num(g["med_quant"][i]),
            "frag_cov": num(g["frag_cov"][i], "%.3f")}


def cmd_proteins(cache, term, limit=200, at=None):
    """Protein groups matching term (protein ids, names or genes), optionally
    only those with a precursor that could explain a signal (see _at)."""
    with _index(cache) as f:
        _need_proteins(f)
        g = f["prot"]
        mask = _match(g, ("id", "ids", "names", "genes"), term)
        if at is not None:
            m, _ = _at(f, at)
            keep = np.zeros(len(mask), bool)
            keep[f["prec/prot"][:][m]] = True
            mask &= keep
        idx = np.flatnonzero(mask)
        total = int(len(idx))
        mq = np.nan_to_num(g["med_quant"][:][idx], nan=0.0)
        order = np.lexsort((-mq, -g["n_runs"][:][idx]))[:limit]
        runs = json.loads(f.attrs["runs"])
        out({"total": total, "rows": [_prot_row(g, int(i), len(runs)) for i in idx[order]], "runs": runs})


def cmd_protein(cache, protein):
    """One protein group and its values in every run."""
    with _index(cache) as f:
        _need_proteins(f)
        g = f["prot"]
        i = _find(g["id"], protein, "Protein group %s" % protein)
        runs = json.loads(f.attrs["runs"])
        mats = {k: g["run_" + k][i, :] for k in ("n", "q", "quant", "cov")}
        per = [{"run": r, "precursors": int(mats["n"][j]) if mats["n"][j] == mats["n"][j] else 0,
                "q": num(mats["q"][j], "%.3g"), "quant": num(mats["quant"][j]),
                "frag_cov": num(mats["cov"][j], "%.3f")} for j, r in enumerate(runs)]
        out({"protein": _prot_row(g, i, len(runs)), "runs": per})


def cmd_precursor(cache, prec_id):
    """One precursor and its identification in every run."""
    with _index(cache) as f:
        prec, obs, runs = _prec(f, prec_id)
    out({"precursor": prec, "runs": [dict(obs.get(r) or {}, run=r, detected=r in obs) for r in runs]})


class RawFile(object):
    """Lazy reader for one converted run: spectrum table in memory, peaks on demand."""

    def __init__(self, cache, run):
        import h5py
        path = os.path.join(cache, "raw", run + ".hdf")
        if not os.path.exists(path):
            fail("%s has not been converted yet." % run)
        self.f = h5py.File(path, "r")
        s = self.f[SPEC]
        self.rt = s["rt"][:]
        self.level = s["ms_level"][:]
        self.lo = s["isolation_lower_mz"][:]
        self.hi = s["isolation_upper_mz"][:]
        self.start = s["peak_start_idx"][:]
        self.stop = s["peak_stop_idx"][:]

    def close(self):
        self.f.close()

    def window(self, mz):
        """(lo, hi) of the MS2 isolation window whose centre is nearest mz."""
        ms2 = self.level == 2
        inside = ms2 & (self.lo <= mz) & (self.hi >= mz)
        if not inside.any():
            return None
        lo, hi = self.lo[inside], self.hi[inside]
        k = int(np.argmin(np.abs((lo + hi) / 2 - mz)))
        return float(lo[k]), float(hi[k])

    def in_window(self, win):
        return (self.level == 2) & np.isclose(self.lo, win[0]) & np.isclose(self.hi, win[1])

    def block(self, idx):
        """Peaks of spectra idx (sorted) read as one contiguous slice.

        Returns mz, intensity and, per peak, the position in idx it belongs to
        (-1 for peaks of other spectra in between)."""
        if not len(idx):
            return np.zeros(0), np.zeros(0), np.zeros(0, int)
        a, b = int(self.start[idx[0]]), int(self.stop[idx[-1]])
        mz = self.f[PEAK + "/mz"][a:b]
        inten = self.f[PEAK + "/intensity"][a:b]
        owner = np.full(b - a, -1, dtype=np.int64)
        for j, s in enumerate(idx):
            owner[self.start[s] - a:self.stop[s] - a] = j
        return mz, inten, owner

    def peaks(self, i):
        a, b = int(self.start[i]), int(self.stop[i])
        return self.f[PEAK + "/mz"][a:b], self.f[PEAK + "/intensity"][a:b]


def traces(mz, inten, owner, n, targets, tol_ppm):
    """Summed intensity within tol of each target m/z, per spectrum."""
    keep = owner >= 0
    mz, inten, owner = mz[keep], inten[keep], owner[keep]
    res = np.zeros((len(targets), n))
    for t, m in enumerate(targets):
        hit = np.abs(mz - m) <= m * tol_ppm * 1e-6
        if hit.any():
            res[t] = np.bincount(owner[hit], weights=inten[hit], minlength=n)
    return res


def _rt_range(ob, all_obs, pad_min):
    """RT range to extract: the run's peak boundaries plus padding, or around
    the median apex of the other runs when the run has no identification."""
    if ob is not None:
        rt, a, b = ob["rt"], ob["rt_start"], ob["rt_stop"]
    else:
        rts = [o["rt"] for o in all_obs.values() if o["rt"] is not None]
        rt = float(np.median(rts)) if rts else None
        a = b = None
    if rt is None or rt != rt:
        return None
    if a is None or a != a or b is None or b != b:
        a, b = rt - 0.15, rt + 0.15
    pad = max(pad_min, 1.5 * (b - a))
    return rt, a, b, a - pad, b + pad


def extract(raw, prec, ob, all_obs, tol_ppm, n_frag, pad_min=0.5, ions=None):
    rng = _rt_range(ob, all_obs, pad_min)
    if rng is None:
        fail("No retention time known for this precursor.")
    rt, a, b, lo_rt, hi_rt = rng
    win = raw.window(prec["mz"])
    if win is None:
        fail("m/z %.4f is outside every MS2 isolation window in this run." % prec["mz"])
    sel = np.flatnonzero((raw.rt >= lo_rt) & (raw.rt <= hi_rt))
    ms2 = sel[raw.in_window(win)[sel]]
    ms1 = sel[raw.level[sel] == 1]
    if ions is None:
        ions, _ = fragments(prec["modseq"], prec["charge"], prec["mz"])
    mz, inten, owner = raw.block(sel)
    pos = {int(s): j for j, s in enumerate(sel)}
    o2 = np.array([pos[int(s)] for s in ms2], dtype=np.int64)
    o1 = np.array([pos[int(s)] for s in ms1], dtype=np.int64)
    remap2 = np.full(len(sel), -1, dtype=np.int64)
    remap2[o2] = np.arange(len(o2))
    remap1 = np.full(len(sel), -1, dtype=np.int64)
    remap1[o1] = np.arange(len(o1))
    own2 = np.where(owner >= 0, remap2[np.maximum(owner, 0)], -1)
    own1 = np.where(owner >= 0, remap1[np.maximum(owner, 0)], -1)

    frag = traces(mz, inten, own2, len(ms2), [i[2] for i in ions], tol_ppm)
    x2 = raw.rt[ms2]
    inside = (x2 >= a) & (x2 <= b)
    score = frag[:, inside].sum(1) if inside.any() else frag.sum(1)
    top = [int(i) for i in np.argsort(-score)[:n_frag] if score[i] > 0]
    iso = [prec["mz"] + k * C13 / prec["charge"] for k in range(3)]
    ms1tr = traces(mz, inten, own1, len(ms1), iso, tol_ppm)
    return {"rt": rt, "rt_start": a, "rt_stop": b, "window": win, "ms2_idx": ms2,
            "x2": x2, "frag": frag, "top": top, "ions": ions,
            "x1": raw.rt[ms1], "ms1": ms1tr, "iso": iso}


def annotate(mz, inten, ions, tol_ppm):
    ann = []
    if not len(mz):
        return ann
    order = np.argsort(mz)
    smz = mz[order]
    for label, t, m in ions:
        i = int(np.searchsorted(smz, m))
        best = None
        for k in (i - 1, i):
            if 0 <= k < len(smz):
                ppm = (smz[k] - m) / m * 1e6
                if abs(ppm) <= tol_ppm and (best is None or inten[order[k]] > inten[order[best]]):
                    best = k
        if best is not None:
            ann.append({"peak": int(order[best]), "label": label, "type": t,
                        "ppm": round(float((smz[best] - m) / m * 1e6), 1)})
    return ann


def spectrum_json(raw, i, ions, tol_ppm):
    mz, inten = raw.peaks(i)
    return {"index": int(i), "rt": round(float(raw.rt[i]), 4),
            "window": [float(raw.lo[i]), float(raw.hi[i])],
            "mz": r4(mz), "intensity": sig(inten), "annotations": annotate(mz, inten, ions, tol_ppm)}


def cmd_xic(cache, prec_id, run, tol_ppm=20.0, n_frag=6):
    with _index(cache) as f:
        prec, obs, _ = _prec(f, prec_id)
    raw = RawFile(cache, run)
    try:
        e = extract(raw, prec, obs.get(run), obs, tol_ppm, n_frag)
        ions, frag, x2 = e["ions"], e["frag"], e["x2"]
        apex = int(e["ms2_idx"][np.argmin(np.abs(x2 - e["rt"]))]) if len(e["ms2_idx"]) else None
        inside = (x2 >= e["rt_start"]) & (x2 <= e["rt_stop"])
        area = frag[:, inside].sum(1) if inside.any() else np.zeros(len(ions))
        # Peak-shape correlation with the sum of the top fragments, inside the
        # integrated peak (the whole range when it has too few points).
        span = inside if inside.sum() >= 3 else np.ones(len(x2), bool)
        ref = frag[e["top"]].sum(0)[span] if e["top"] else np.zeros(int(span.sum()))
        corr = []
        for t in range(len(ions)):
            y = frag[t, span]
            ok = len(y) >= 3 and y.std() > 0 and ref.std() > 0
            corr.append(round(float(np.corrcoef(y, ref)[0, 1]), 3) if ok else None)
        n_res = len(prec["residues"])
        top = set(e["top"])
        out({"precursor": prec, "run": run, "detected": run in obs, "obs": obs.get(run),
             "observed_in": sorted(obs), "rt": e["rt"], "rt_start": e["rt_start"], "rt_stop": e["rt_stop"],
             "window": e["window"], "tol_ppm": tol_ppm,
             "fragments": {"rt": r4(x2),
                           "series": [{"label": ions[t][0], "type": ions[t][1], "mz": round(ions[t][2], 4),
                                       "bond": bond(ions[t][0], ions[t][1], n_res), "top": t in top,
                                       "area": num(area[t]), "corr": corr[t], "y": sig(frag[t])}
                                      for t in sorted(range(len(ions)), key=lambda t: (t not in top, -area[t]))]},
             "ms1": {"rt": r4(e["x1"]),
                     "series": [{"label": "M" if k == 0 else "M+%d" % k, "mz": round(m, 4),
                                 "y": sig(e["ms1"][k])} for k, m in enumerate(e["iso"])]},
             "spectrum": spectrum_json(raw, apex, ions, tol_ppm) if apex is not None else None})
    finally:
        raw.close()


def cmd_spectrum(cache, prec_id, run, rt, tol_ppm=20.0):
    with _index(cache) as f:
        prec, _, _ = _prec(f, prec_id)
    raw = RawFile(cache, run)
    try:
        win = raw.window(prec["mz"])
        if win is None:
            fail("No MS2 window contains this precursor in %s." % run)
        cand = np.flatnonzero(raw.in_window(win))
        i = int(cand[np.argmin(np.abs(raw.rt[cand] - rt))])
        ions, _ = fragments(prec["modseq"], prec["charge"], prec["mz"])
        out(spectrum_json(raw, i, ions, tol_ppm))
    finally:
        raw.close()


def cmd_compare(cache, prec_id, tol_ppm=20.0, n_frag=6):
    """Summed top-fragment trace in every converted run. The fragments are
    chosen once, in the run where the precursor is most intense."""
    with _index(cache) as f:
        prec, obs, runs = _prec(f, prec_id)
    ions, _ = fragments(prec["modseq"], prec["charge"], prec["mz"])
    ref = max(obs, key=lambda r: obs[r]["quant"] or 0) if obs else None
    chosen = None
    res = []
    order = ([ref] if ref else []) + [r for r in runs if r != ref]
    for run in order:
        if not os.path.exists(os.path.join(cache, "raw", run + ".hdf")):
            res.append({"run": run, "missing": True})
            continue
        raw = RawFile(cache, run)
        try:
            e = extract(raw, prec, obs.get(run), obs, tol_ppm, n_frag,
                        ions=chosen if chosen is not None else ions)
            if chosen is None:
                chosen = [e["ions"][t] for t in e["top"]] or ions[:n_frag]
                e = extract(raw, prec, obs.get(run), obs, tol_ppm, n_frag, ions=chosen)
            res.append({"run": run, "detected": run in obs, "obs": obs.get(run),
                        "rt": e["rt"], "rt_start": e["rt_start"], "rt_stop": e["rt_stop"],
                        "x": r4(e["x2"]), "y": sig(e["frag"].sum(0))})
        except Fail as e:
            res.append({"run": run, "error": str(e)})
        finally:
            raw.close()
    res.sort(key=lambda r: runs.index(r["run"]))
    out({"precursor": prec, "fragments": [c[0] for c in (chosen or [])], "reference": ref,
         "runs": res})


# ---------------------------------------------------------------------------
# rtsum: spectra summed over an RT range
# ---------------------------------------------------------------------------

SUM_MAX_SPECTRA = 6000
SUM_MAX_PEAKS = 40000000
SUM_PEAKS = 3000
GAP_PEAKS = 200000  # read spectra closer than this (in peaks) as one slice


def _gather(raw, idx):
    """mz and intensity of every peak of spectra idx (sorted), read in a few
    contiguous slices that skip long stretches of other spectra."""
    mzs, ins = [], []
    k = 0
    while k < len(idx):
        j = k
        while j + 1 < len(idx) and raw.start[idx[j + 1]] - raw.stop[idx[j]] <= GAP_PEAKS:
            j += 1
        a, b = int(raw.start[idx[k]]), int(raw.stop[idx[j]])
        mz = raw.f[PEAK + "/mz"][a:b]
        inten = raw.f[PEAK + "/intensity"][a:b]
        if j > k:  # drop the peaks of spectra in between
            keep = np.zeros(b - a, bool)
            for s in idx[k:j + 1]:
                keep[raw.start[s] - a:raw.stop[s] - a] = True
            mz, inten = mz[keep], inten[keep]
        mzs.append(mz)
        ins.append(inten)
        k = j + 1
    return np.concatenate(mzs).astype(np.float64), np.concatenate(ins).astype(np.float64)


def sum_spectra(raw, idx, tol_ppm, n_peaks=SUM_PEAKS):
    """Peaks of spectra idx summed into m/z bins tol_ppm wide (neighbouring
    bins paired up, so a peak jittering across a bin edge stays one peak).
    Returns the n_peaks most intense, by m/z."""
    res = {"spectra": int(len(idx)), "mz": [], "intensity": []}
    if not len(idx):
        return res
    if len(idx) > SUM_MAX_SPECTRA:
        fail("%d spectra in this range (at most %d can be summed); select a narrower range."
             % (len(idx), SUM_MAX_SPECTRA))
    n = int((raw.stop[idx] - raw.start[idx]).sum())
    if n > SUM_MAX_PEAKS:
        fail("%d peaks in this range (at most %d can be summed); select a narrower range."
             % (n, SUM_MAX_PEAKS))
    mz, inten = _gather(raw, idx)
    ok = (mz > 0) & (inten > 0)
    mz, inten = mz[ok], inten[ok]
    if not len(mz):
        return res
    b = np.floor(np.log(mz) / np.log1p(max(tol_ppm, 0.5) * 1e-6)).astype(np.int64)
    u, inv = np.unique(b, return_inverse=True)
    # Runs of adjacent occupied bins; pair them up within each run.
    new_run = np.concatenate([[True], np.diff(u) != 1])
    run_start = np.maximum.accumulate(np.where(new_run, np.arange(len(u)), 0))
    cl = run_start + (np.arange(len(u)) - run_start) // 2
    _, cl = np.unique(cl, return_inverse=True)
    grp = cl[inv]
    tot = np.bincount(grp, weights=inten)
    cen = np.bincount(grp, weights=inten * mz) / tot
    top = np.sort(np.argsort(-tot)[:n_peaks])
    res.update(mz=r4(cen[top]), intensity=sig(tot[top]), bins=int(len(tot)),
               tic=num(inten.sum()))
    return res


def cmd_rtsum(cache, run, rt0, rt1, tol_ppm=20.0, mz=None, levels="12"):
    raw = RawFile(cache, run)
    try:
        a, b = sorted((rt0, rt1))
        inr = (raw.rt >= a) & (raw.rt <= b)
        ms2 = raw.level == 2
        wins = (np.unique(np.round(np.stack([raw.lo[ms2], raw.hi[ms2]], 1), 2), axis=0)
                if ms2.any() else np.zeros((0, 2)))
        res = {"run": run, "rt": [round(a, 4), round(b, 4)], "tol_ppm": tol_ppm,
               "windows": [[float(lo), float(hi)] for lo, hi in wins]}
        if "1" in levels:
            res["ms1"] = sum_spectra(raw, np.flatnonzero(inr & (raw.level == 1)), tol_ppm)
            m1 = res["ms1"]
            if mz is None and m1["mz"]:
                mz = m1["mz"][int(np.argmax(m1["intensity"]))]
        if "2" in levels and len(wins):
            win = raw.window(mz) if mz is not None else None
            if win is None:  # fall back to the middle window
                lo, hi = wins[len(wins) // 2]
                win = raw.window((lo + hi) / 2)
            s = sum_spectra(raw, np.flatnonzero(inr & raw.in_window(win)), tol_ppm)
            s["window"] = [float(win[0]), float(win[1])]
            res["ms2"] = s
        out(res)
    finally:
        raw.close()


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, args, opts = argv[0], [], {}
    rest = list(argv[1:])
    while rest:
        a = rest.pop(0)
        if a.startswith("--") and rest:
            opts[a[2:]] = rest.pop(0)
        else:
            args.append(a)
    if cmd == "convert":
        cmd_convert(args[0], args[1], int(opts.get("cpus", 4)))
        return 0
    if cmd == "index":
        cmd_index(args[0], args[1], float(opts.get("tol", 20)))
        return 0
    tol = float(opts.get("tol", 20))
    at = None
    if opts.get("at"):
        at = json.loads(opts["at"])
        at = {"run": str(at["run"]), "mz0": float(at["mz0"]), "mz1": float(at["mz1"]),
              "rt0": float(at["rt0"]), "rt1": float(at["rt1"]), "iso": int(at.get("iso") or 0),
              "fmz0": float(at["fmz0"]) if at.get("fmz0") is not None else None,
              "fmz1": float(at["fmz1"]) if at.get("fmz1") is not None else None}
    try:
        if cmd == "search":
            cmd_search(args[0], args[1] if len(args) > 1 else "", opts.get("protein"), at=at)
        elif cmd == "proteins":
            cmd_proteins(args[0], args[1] if len(args) > 1 else "", at=at)
        elif cmd == "protein":
            cmd_protein(args[0], args[1])
        elif cmd == "precursor":
            cmd_precursor(args[0], args[1])
        elif cmd == "xic":
            cmd_xic(args[0], args[1], args[2], tol)
        elif cmd == "spectrum":
            cmd_spectrum(args[0], args[1], args[2], float(args[3]), tol)
        elif cmd == "compare":
            cmd_compare(args[0], args[1], tol)
        elif cmd == "rtsum":
            cmd_rtsum(args[0], args[1], float(args[2]), float(args[3]), tol,
                      float(opts["mz"]) if opts.get("mz") else None, opts.get("levels", "12"))
        else:
            fail("unknown command %s" % cmd)
    except Fail as e:
        out({"error": str(e)})
        return 1
    except (IndexError, ValueError, KeyError, OSError) as e:
        out({"error": "%s: %s" % (type(e).__name__, e)})
        return 1
    return 0


if __name__ == "__main__":  # alpharaw's worker processes re-import this file
    sys.exit(main(sys.argv[1:]))
