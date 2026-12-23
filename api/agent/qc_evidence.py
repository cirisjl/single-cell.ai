"""Evidence for QC thresholds, worked out step by step before the model is asked.

For each QC threshold a tool uses, this module looks the value up in a reference
table (agent/reference/*.csv), calculates it from the dataset's metadata, or
reads it from the dataset's own per-cell distribution. When none of these gives
an answer, the tool's default is kept: a value is never made up.

Each result is a dict::

    {"parameter": "pct_counts_mt", "value": 10, "default": 3,
     "source": "reference" | "calculated" | "from data" | "default",
     "steps": ["...", "..."], "citation": "..." or None}

The model gets these as evidence (agent/engine.py), and the chat shows the steps.
Arithmetic is done here, not by the model.
"""
from __future__ import annotations

import csv
import math
import os
import re
import threading
from functools import lru_cache
from typing import Any, Dict, List, Optional

import numpy as np

from agent import grounding, qc_compare

REFERENCE = "reference"
CALCULATED = "calculated"
FROM_DATA = "from data"
DEFAULT = "default"

# The thresholds this module works out. The other QC settings (n_top_genes,
# target_sum, clustering) are left to the model and the tool notes.
PARAMETERS = ("min_genes", "max_genes", "min_cells", "pct_counts_mt", "doublet_rate")

# Outliers are cells more than this many median absolute deviations from the
# median, as in scater's isOutlier (nmads=3) used by Bioconductor's quickPerCellQC.
N_MADS = 3
# Below this median number of genes per cell the file is most likely unfiltered
# droplets (mostly empty barcodes), whose distribution says little about cells.
_MIN_MEDIAN_GENES = 50
# The 10x rates are linear up to about 10,000 cells recovered; above that the
# estimate is capped.
_MAX_DOUBLET_RATE = 0.10
# A cutoff that removes more than this fraction of cells gets a warning step.
_HIGH_REMOVAL = 0.20

_REFERENCE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference")


# --------------------------------------------------------------------------- #
# Reference tables
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=None)
def _table(name: str) -> List[Dict[str, str]]:
    with open(os.path.join(_REFERENCE_DIR, name), newline="", encoding="utf-8") as fh:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(fh)]


def _matches(pattern: str, text: str) -> bool:
    return bool(pattern) and bool(re.search(pattern, text or "", flags=re.IGNORECASE))


def mito_reference(species: Optional[str], tissue: str) -> Dict[str, Any]:
    """The species-wide threshold row (or None) and the elevated-tissue rows that
    match ``tissue`` (organ part and cell types)."""
    rows = [r for r in _table("mito_reference.csv") if r["species"] == (species or "")]
    base = next((r for r in rows if r["tissue"] == "any"), None)
    elevated = [r for r in rows if r["elevated"] == "yes" and _matches(r["match"], tissue)]
    return {"base": base, "elevated": elevated}


def doublet_reference(method: Optional[str]) -> Optional[Dict[str, str]]:
    """The first doublet-table row whose pattern fits the library method, or None."""
    if not method:
        return None
    return next((r for r in _table("doublet_reference.csv") if _matches(r["match"], method)), None)


# --------------------------------------------------------------------------- #
# The dataset's own per-cell numbers
# --------------------------------------------------------------------------- #
_metrics_lock = threading.Lock()


@lru_cache(maxsize=4)
def _cached_metrics(path: str, mtime: float, size: int) -> Optional[Dict[str, Any]]:
    return qc_compare.input_metrics(path)


def dataset_metrics(dataset_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Per-cell genes, counts and mitochondrial % of the dataset's file, or None.

    Read once per file version: the QC group asks for all four tools at the same
    time, so the lock makes the others wait for the first read.
    """
    path = grounding.get_dataset_record(dataset_id).get("adata_path") if dataset_id else None
    if not path or not os.path.exists(path):
        return None
    try:
        stat = os.stat(path)
        with _metrics_lock:
            return _cached_metrics(path, stat.st_mtime, stat.st_size)
    except Exception as exc:  # noqa: BLE001 - evidence is best-effort
        print(f"[agent.qc_evidence] could not read per-cell metrics of {path}: {exc}")
        return None


def _finite(values) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    return values[np.isfinite(values)]


def _mad_bounds(values, log: bool) -> Optional[Dict[str, float]]:
    """Median and the bounds N_MADS scaled MADs either side, on a log scale if asked."""
    values = _finite(values)
    if not values.size:
        return None
    x = np.log1p(values) if log else values
    median = float(np.median(x))
    mad = 1.4826 * float(np.median(np.abs(x - median)))  # scaled like R's mad()
    if mad == 0:
        return None
    lower, upper = median - N_MADS * mad, median + N_MADS * mad
    back = np.expm1 if log else (lambda v: v)
    return {"median": float(back(median)), "lower": float(back(lower)), "upper": float(back(upper))}


def _usable(metrics: Optional[Dict[str, Any]]) -> bool:
    if not metrics or not len(metrics.get("n_genes", [])):
        return False
    return float(np.median(metrics["n_genes"])) >= _MIN_MEDIAN_GENES


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "0%"


def _cells(n: int) -> str:
    return f"{n:,} cell" + ("" if n == 1 else "s")


def _q(values, q) -> float:
    return float(np.percentile(_finite(values), q))


def _fmt(x: float) -> str:
    return f"{x:,.0f}" if abs(x) >= 100 else f"{x:.1f}"


def _describe(label: str, values) -> str:
    return (f"{label} in your data: median {_fmt(_q(values, 50))} "
            f"(5th–95th percentile {_fmt(_q(values, 5))}–{_fmt(_q(values, 95))}).")


def metrics_text(metrics: Optional[Dict[str, Any]]) -> str:
    """The distributions, for the prompt."""
    if not metrics:
        return ("The dataset's per-cell numbers could not be read (only .h5ad files with raw "
                "counts can be).")
    lines = [f"Cells in the file: {len(metrics['n_genes']):,}",
             _describe("Genes per cell", metrics["n_genes"]),
             _describe("Counts per cell", metrics["total_counts"])]
    if metrics.get("pct_mt") is not None:
        lines.append(_describe("Mitochondrial % per cell", metrics["pct_mt"]))
    else:
        lines.append("Mitochondrial %: no mitochondrial genes found by name (MT-/mt-).")
    if not _usable(metrics):
        lines.append(f"The median cell has fewer than {_MIN_MEDIAN_GENES} genes, so the file is "
                     "probably unfiltered droplets; its distribution is not used for thresholds.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# One result per threshold
# --------------------------------------------------------------------------- #
def _result(parameter: str, value: Any, default: Any, source: str, steps: List[str],
            citation: Optional[str] = None) -> Dict[str, Any]:
    return {"parameter": parameter, "value": value, "default": default, "source": source,
            "steps": steps, "citation": citation}


def _keep_default(parameter: str, default: Any, *steps: str) -> Dict[str, Any]:
    return _result(parameter, default, default, DEFAULT,
                   list(steps) + [f"Nothing more specific was found, so the default ({default}) is kept."])


def _gene_bounds(tool: str, parameter: str, default: Any, metrics) -> Dict[str, Any]:
    if not _usable(metrics):
        return _keep_default(parameter, default, "The dataset's genes per cell could not be used.")
    genes = _finite(metrics["n_genes"])
    bounds = _mad_bounds(genes, log=True)
    if bounds is None:
        return _keep_default(parameter, default, "Genes per cell barely vary, so there are no outliers to cut.")
    steps = [_describe("Genes per cell", genes)]
    # Seurat removes cells AT the threshold too (nFeature > min, < max); Scanpy keeps them.
    strict = tool == "Seurat"
    if parameter == "min_genes":
        value = max(0, int(math.floor(bounds["lower"])))
        removed = int((genes <= value).sum() if strict else (genes < value).sum())
        steps.append(f"Low outliers are cells more than {N_MADS} MADs below the median on a log "
                     f"scale: below {bounds['lower']:,.1f} genes.")
        steps.append(f"min_genes = {value} removes {removed:,} of {genes.size:,} cells ({_pct(removed, genes.size)}).")
    else:
        value = int(math.ceil(bounds["upper"]))
        removed = int((genes >= value).sum() if strict else (genes > value).sum())
        steps.append(f"High outliers (likely doublets) are cells more than {N_MADS} MADs above the "
                     f"median on a log scale: above {bounds['upper']:,.1f} genes.")
        if removed == 0:
            return _result(parameter, default, default, FROM_DATA, steps + [
                f"No cell is above that, so the upper limit stays off ({default})."])
        steps.append(f"max_genes = {value} removes {_cells(removed)} ({_pct(removed, genes.size)}).")
    return _result(parameter, value, default, FROM_DATA, steps)


def _min_cells(tool: str, default: Any, metrics) -> Dict[str, Any]:
    if tool == "Scanpy":
        return _keep_default("min_cells", default,
                             "For Scanpy, min_cells removes GENES seen in fewer cells; it doesn't depend "
                             "on the tissue, and there is no dataset-specific reference for it.")
    # Seurat uses min_cells as the minimum total counts per cell.
    if not _usable(metrics):
        return _keep_default("min_cells", default,
                             "For Seurat, min_cells is the minimum counts per cell, and the dataset's "
                             "counts per cell could not be used.")
    counts = _finite(metrics["total_counts"])
    bounds = _mad_bounds(counts, log=True)
    if bounds is None:
        return _keep_default("min_cells", default, "Counts per cell barely vary, so there are no outliers to cut.")
    value = max(int(default or 0), int(math.floor(bounds["lower"])))
    removed = int((counts <= value).sum())
    return _result("min_cells", value, default, FROM_DATA, [
        "For Seurat, min_cells is the minimum total counts (UMIs) per cell.",
        _describe("Counts per cell", counts),
        f"Low outliers are cells more than {N_MADS} MADs below the median on a log scale: "
        f"below {bounds['lower']:,.1f} counts.",
        f"min_cells = {value} removes {_cells(removed)} ({_pct(removed, counts.size)}).",
    ])


def _pct_mt(tool: str, default: Any, meta: Dict[str, Any], metrics) -> Dict[str, Any]:
    if tool == "Scanpy":
        return _keep_default("pct_counts_mt", default,
                             f"For Scanpy, pct_counts_mt is a number of MADs, not a percentage, and cells "
                             f"past it are only flagged. {N_MADS} MADs is the usual outlier width.")
    species = grounding.species_name(meta)
    tissue = grounding.tissue_text(meta)
    ref = mito_reference(species, tissue)
    steps: List[str] = []
    citation = None

    base = float(ref["base"]["threshold_pct"]) if ref["base"] else None
    if ref["base"]:
        steps.append(f"Species {species}: reference threshold {base:g}%. {ref['base']['evidence']}")
        citation = ref["base"]["source"]
    else:
        steps.append(f"No reference threshold for species '{species or 'unknown'}' (the table covers human and mouse).")
    for row in ref["elevated"]:
        steps.append(f"Tissue '{tissue}' matches '{row['tissue']}', which runs higher: {row['evidence']}")
        if row["source"] and row["source"] not in (citation or ""):
            citation = row["source"] if not citation else f"{citation}; {row['source']}"

    pct = metrics.get("pct_mt") if _usable(metrics) else None
    bounds = _mad_bounds(pct, log=False) if pct is not None else None
    data_cut = int(math.ceil(bounds["upper"])) if bounds else None
    if pct is not None:
        steps.append(_describe("Mitochondrial % per cell", pct))
        if data_cut is not None:
            steps.append(f"High outliers in your data are cells more than {N_MADS} MADs above the median: "
                         f"over {bounds['upper']:.1f}%.")
    elif metrics:
        steps.append("No mitochondrial genes were found by name (MT-/mt-) in the data file.")

    if base is not None and not ref["elevated"]:
        value, source = int(math.ceil(base)), REFERENCE
    elif base is not None and data_cut is not None:
        # A tissue that runs higher: don't cut healthy cells at the species threshold.
        value = max(int(math.ceil(base)), data_cut)
        source = REFERENCE if value == int(math.ceil(base)) else FROM_DATA
        steps.append(f"For a tissue that runs higher, the larger of the reference ({base:g}%) and your "
                     f"data's outlier bound ({data_cut}%) is used.")
    elif base is not None:
        value, source = int(math.ceil(base)), REFERENCE
        steps.append("Your data's distribution isn't available to check how high this tissue runs; "
                     "look at the violin plot after QC before trusting this cutoff.")
    elif data_cut is not None:
        value, source = data_cut, FROM_DATA
    else:
        return _keep_default("pct_counts_mt", default, *steps)

    value = min(value, 100)
    if pct is not None:
        values = _finite(pct)
        removed = int((values >= value).sum())
        steps.append(f"pct_counts_mt = {value} removes {_cells(removed)} ({_pct(removed, values.size)}).")
        if values.size and removed / values.size > _HIGH_REMOVAL:
            steps.append("That is more than 20% of cells; check the violin plot after QC.")
    return _result("pct_counts_mt", value, default, source, steps, citation)


def _doublet_rate(default: Any, meta: Dict[str, Any]) -> Dict[str, Any]:
    method = grounding.library_method(meta)
    if not method:
        return _keep_default("doublet_rate", default, "The dataset's library construction method is not recorded.")
    row = doublet_reference(method)
    if row is None:
        return _keep_default("doublet_rate", default,
                             f"Library construction method '{method}' is not in the reference table.")
    if not row["rate_pct_per_1000_cells"]:
        return _keep_default("doublet_rate", default,
                             f"Library construction method '{method}' matches '{row['method']}': {row['evidence']}")
    n_cells = grounding.cell_count(meta)
    if not n_cells:
        return _keep_default("doublet_rate", default, "The dataset's cell count is not known.")
    per_1000 = float(row["rate_pct_per_1000_cells"]) / 100
    raw = per_1000 * n_cells / 1000
    value = round(min(_MAX_DOUBLET_RATE, max(0.001, raw)), 3)
    steps = [f"Library construction method '{method}' matches '{row['method']}': {row['evidence']}",
             f"{per_1000 * 100:g}% per 1,000 cells × {n_cells:,} cells = {raw * 100:.2f}% → doublet_rate {value}."]
    if raw > _MAX_DOUBLET_RATE:
        steps.append(f"Capped at {_MAX_DOUBLET_RATE}: the rate is only known up to about 10,000 cells recovered.")
    steps.append(f"That is about {round(value * n_cells):,} expected doublets.")
    return _result("doublet_rate", value, default, CALCULATED, steps, row["source"] or None)


def tool_name(method: str) -> str:
    """"quality_control_seurat" -> "Seurat", the names qc_compare uses."""
    return {"scanpy": "Scanpy", "seurat": "Seurat", "dropkick": "Dropkick",
            "bioconductor": "Bioconductor"}.get((method or "").rsplit("_", 1)[-1].lower(), method)


def derive(method: str, desc: Dict[str, Any], meta: Dict[str, Any],
           metrics: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One result per QC threshold in the tool's form."""
    tool = tool_name(method)
    used = qc_compare.USED_SETTINGS.get(tool)
    defaults = {p["name"]: p.get("default") for p in desc.get("group_params", [])}
    out = []
    for parameter in PARAMETERS:
        if parameter not in defaults:
            continue
        default = defaults[parameter]
        if used is not None and parameter not in used:
            out.append(_result(parameter, default, default, DEFAULT,
                               [f"{tool} doesn't use {parameter}, so the default ({default}) is kept."]))
        elif parameter in ("min_genes", "max_genes"):
            out.append(_gene_bounds(tool, parameter, default, metrics))
        elif parameter == "min_cells":
            out.append(_min_cells(tool, default, metrics))
        elif parameter == "pct_counts_mt":
            out.append(_pct_mt(tool, default, meta, metrics))
        else:
            out.append(_doublet_rate(default, meta))
    return out


def prompt_text(results: List[Dict[str, Any]], metrics: Optional[Dict[str, Any]]) -> str:
    """The evidence section of the recommendation prompt."""
    lines = ["### The dataset's per-cell numbers", metrics_text(metrics), "",
             "### Each threshold, worked out step by step"]
    for r in results:
        lines.append(f"- {r['parameter']}: {r['value']} ({r['source']}; tool default {r['default']})")
        lines.extend(f"    {i}. {step}" for i, step in enumerate(r["steps"], 1))
        if r.get("citation"):
            lines.append(f"    Source: {r['citation']}")
    return "\n".join(lines)
