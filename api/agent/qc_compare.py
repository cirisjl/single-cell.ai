"""Comparable numbers for an agent QC group (agent/qc_group.py).

The four QC tools report their own per-cell metrics, and those aren't comparable:
Seurat recounts genes on its variable genes only, a tool can miss the
mitochondrial genes, and each names its columns differently. So the metrics are
computed once from the input file, on all genes, and each tool's kept cells are
matched to the input by cell name. From that:

- why each tool removed cells, and what it only flagged (``removal``, ``flagged``);
- the distribution of genes, counts and mitochondrial % per cell in the input,
  in each tool's kept cells and in the cells it removed;
- which cells the tools agree on (``overlap``);
- what fraction of each cluster each tool kept (``clusters``);
- warnings worked out here, so the summary model doesn't have to spot them.

The summary model gets only these numbers, never per-cell data.
"""
from __future__ import annotations

import os
import re
from itertools import combinations
from typing import Any, Dict, List, Optional

import numpy as np

# What each tool actually does with its settings (tools/run_qc.py, tools/qc/*).
# The summary model reads these instead of guessing from the parameter names.
TOOL_NOTES = {
    "Scanpy": (
        "Removes cells with fewer than min_genes or more than max_genes detected genes, and genes "
        "found in fewer than min_cells cells. pct_counts_mt is not a percentage: it is the number "
        "of MADs used to flag outliers. Outliers (MAD-based) and doublets (Scrublet, using "
        "doublet_rate, and DoubletDetection) are only flagged; flagged cells stay in the output. "
        "The output keeps the n_top_genes most variable genes."),
    "Seurat": (
        "Removes cells with at most min_genes or (if set) at least max_genes detected genes, at "
        "most min_cells counts (min_cells is used as the minimum counts per cell), or a "
        "mitochondrial % of pct_counts_mt or more. Then DoubletFinder removes doublet_rate of the "
        "remaining cells as doublets. The output keeps the n_top_genes most variable genes."),
    "Dropkick": (
        "Trains a classifier that separates real cells from empty droplets and keeps the cells it "
        "labels real. It is meant for unfiltered droplet data (all barcodes); on data already "
        "filtered to cells it can discard real cells. It uses none of the threshold settings."),
    "Bioconductor": (
        "scater's quickPerCellQC removes cells that are outliers (3 MADs) for low counts, few "
        "detected genes or high mitochondrial %. It drops genes with more than 1 count in fewer "
        "than 2 cells. It uses none of the threshold settings; n_top_genes sets its variable genes."),
}

# The QC settings each tool uses; the others in its form are ignored.
USED_SETTINGS = {
    "Scanpy": ["min_genes", "max_genes", "min_cells", "pct_counts_mt", "doublet_rate", "n_top_genes", "target_sum"],
    "Seurat": ["min_genes", "max_genes", "min_cells", "pct_counts_mt", "doublet_rate", "n_top_genes"],
    "Dropkick": [],
    "Bioconductor": ["n_top_genes"],
}

# Flag columns a tool leaves in its output, and what they mark. (Seurat's
# doublet_class and Bioconductor's discard aren't flags: those tools remove the
# marked cells, so the columns are left with none.)
_FLAG_COLUMNS = {
    "outlier": "outliers (MAD-based)",
    "predicted_doublet": "doublets (Scrublet)",
    "clf_doublet": "doublets (DoubletDetection)",
}
_FLAG_VALUES = {"true", "1", "1.0", "doublet", "yes"}
# Each tool's own mitochondrial % column, to check it against the input's.
_TOOL_MT_COLUMNS = ["pct_counts_mt", "pct_counts_mito", "percent.mt", "subsets_Mito_percent"]
_CLUSTER_COLUMNS = ["leiden", "seurat_clusters", "louvain"]
_SYMBOL_COLUMNS = ["gene_symbols", "gene_symbol", "gene_name", "gene_names", "feature_name", "symbol"]
_MT_PATTERN = re.compile(r"^mt-", re.IGNORECASE)   # human MT-, mouse mt-
_QUANTILES = (5, 25, 50, 75, 95)
_MAX_CLUSTERS = 25
_CHUNK = 20000


# --------------------------------------------------------------------------- #
# Per-cell metrics of the input
# --------------------------------------------------------------------------- #
def _dense(block):
    return block.toarray() if hasattr(block, "toarray") else np.asarray(block)


def _is_counts(block) -> bool:
    values = block.data if hasattr(block, "data") and hasattr(block, "indptr") else _dense(block).ravel()
    values = np.asarray(values)[:100000]
    return bool(values.size == 0 or (values.min() >= 0 and np.allclose(values, np.round(values))))


def _symbols(var) -> List[str]:
    for column in _SYMBOL_COLUMNS:
        if column in var.columns:
            return [str(s) for s in var[column]]
    return [str(s) for s in var.index]


def input_metrics(path: Optional[str]) -> Optional[Dict[str, Any]]:
    """Per-cell genes, counts and mitochondrial % of the input, on all genes.

    None when the input isn't an .h5ad file or holds no raw counts. ``pct_mt`` is
    None when no mitochondrial genes can be identified (e.g. Ensembl IDs only).
    Read in chunks, so a large file isn't loaded whole.
    """
    if not path or not str(path).endswith(".h5ad") or not os.path.exists(path):
        return None
    import anndata
    adata = anndata.read_h5ad(path, backed="r")
    try:
        matrix = adata.X
        if matrix is None or not _is_counts(matrix[: min(adata.n_obs, 500)]):
            matrix = next((adata.layers[k] for k in ("counts", "raw_counts") if k in adata.layers), None)
            if matrix is None or not _is_counts(matrix[: min(adata.n_obs, 500)]):
                return None
        mt = np.array([bool(_MT_PATTERN.match(s)) for s in _symbols(adata.var)])
        n_genes, counts, mt_counts = [], [], []
        for start in range(0, adata.n_obs, _CHUNK):
            block = matrix[start:start + _CHUNK]
            if hasattr(block, "tocsr"):
                block = block.tocsr()
                n_genes.append(np.asarray((block > 0).sum(axis=1)).ravel())
                counts.append(np.asarray(block.sum(axis=1)).ravel())
                mt_counts.append(np.asarray(block[:, mt].sum(axis=1)).ravel())
            else:
                block = np.asarray(block)
                n_genes.append((block > 0).sum(axis=1))
                counts.append(block.sum(axis=1))
                mt_counts.append(block[:, mt].sum(axis=1))
        counts_all = np.concatenate(counts).astype(float)
        pct_mt = None
        if mt.any():
            with np.errstate(divide="ignore", invalid="ignore"):
                pct_mt = np.where(counts_all > 0, 100 * np.concatenate(mt_counts) / counts_all, np.nan)
        return {"names": [str(n) for n in adata.obs_names], "n_genes": np.concatenate(n_genes).astype(float),
                "total_counts": counts_all, "pct_mt": pct_mt, "mt_genes": int(mt.sum())}
    finally:
        adata.file.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _quantiles(values) -> Optional[Dict[str, float]]:
    if values is None:
        return None
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    if not values.size:
        return None
    return {f"p{q}": round(float(x), 2) for q, x in zip(_QUANTILES, np.percentile(values, _QUANTILES))}


def _distribution(metrics: Dict[str, Any], mask) -> Optional[Dict[str, Any]]:
    if not mask.any():
        return None
    out = {"cells": int(mask.sum()),
           "genes": _quantiles(metrics["n_genes"][mask]),
           "counts": _quantiles(metrics["total_counts"][mask])}
    if metrics["pct_mt"] is not None:
        out["pct_mt"] = _quantiles(metrics["pct_mt"][mask])
    return out


def _median(values) -> Optional[float]:
    q = _quantiles(values)
    return q["p50"] if q else None


def _numbers(values) -> np.ndarray:
    out = []
    for v in values or []:
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            out.append(np.nan)
    return np.array(out, dtype=float)


def _max_genes(settings: Dict[str, Any]) -> Optional[float]:
    value = settings.get("max_genes")
    return None if value in (None, 0, 50000) else float(value)   # 50000 is the form's "no limit"


def _flags(obs: Dict[str, List[Any]]) -> Dict[str, int]:
    out = {}
    for column, label in _FLAG_COLUMNS.items():
        if column in obs:
            out[label] = sum(1 for v in obs[column] if str(v).strip().lower() in _FLAG_VALUES)
    return out


def _removal(tool: str, settings: Dict[str, Any], metrics: Dict[str, Any], kept) -> Dict[str, int]:
    """Why the cells were removed, as far as the tool's rules can be replayed on the input."""
    removed = ~kept
    genes, counts, pct = metrics["n_genes"], metrics["total_counts"], metrics["pct_mt"]
    high = _max_genes(settings)
    if tool == "Scanpy":
        fails = genes < (settings.get("min_genes") or 0)
        if high is not None:
            fails |= genes > high
        out = {"by min_genes/max_genes": int((removed & fails).sum())}
        other = int((removed & ~fails).sum())
        if other:
            out["for other reasons"] = other
        return out
    if tool == "Seurat":
        fails = (genes <= (settings.get("min_genes") or 0)) | (counts <= (settings.get("min_cells") or 0))
        if high is not None:
            fails |= genes >= high
        if pct is not None and settings.get("pct_counts_mt") is not None:
            fails |= ~(pct < settings["pct_counts_mt"])
            return {"by min_genes/max_genes/min_cells/pct_counts_mt": int((removed & fails).sum()),
                    "as doublets (DoubletFinder)": int((removed & ~fails).sum())}
        return {"by min_genes/max_genes/min_cells/pct_counts_mt and as doublets": int(removed.sum())}
    if tool == "Dropkick":
        return {"by its empty-droplet classifier": int(removed.sum())}
    if tool == "Bioconductor":
        return {"as scater outliers (low counts, few genes or high mitochondrial %)": int(removed.sum())}
    return {"removed": int(removed.sum())}


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #
def compare(tools: List[Dict[str, Any]], metrics: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``tools``: [{"tool", "status", "settings" (qc_params), "obs" (decoded cell metadata)}].

    Returns {"metrics_source", "input", "tools": {tool: {...}}, "overlap", "clusters",
    "warnings"}; ``tools[tool]["row"]`` holds the fields merged into the comparison table.
    """
    warnings: List[str] = []
    out: Dict[str, Any] = {"metrics_source": "input" if metrics else "tool", "tools": {}, "warnings": warnings}
    index = {name: i for i, name in enumerate(metrics["names"])} if metrics else {}
    kept_names: Dict[str, set] = {}
    kept_masks: Dict[str, np.ndarray] = {}

    if metrics:
        everyone = np.ones(len(metrics["names"]), dtype=bool)
        out["input"] = _distribution(metrics, everyone)
        out["input"]["mitochondrial_genes_found"] = metrics["mt_genes"]
        if metrics["pct_mt"] is None:
            warnings.append("No mitochondrial genes could be identified in the input (no MT- gene symbols), "
                            "so mitochondrial percentages aren't compared.")
    else:
        warnings.append("The input file couldn't be read for per-cell metrics, so the per-cell numbers are each "
                        "tool's own and not directly comparable (e.g. Seurat counts genes on its variable genes only).")

    for t in tools:
        if t.get("status") != "Success":
            continue
        tool, obs, settings = t["tool"], t.get("obs") or {}, t.get("settings") or {}
        info: Dict[str, Any] = {"flagged_in_output": _flags(obs)}
        row: Dict[str, Any] = {}
        names = [str(n) for n in obs.get("index") or []]
        if names:
            kept_names[tool] = set(names)

        if metrics and names:
            matched = [index[n] for n in names if n in index]
            if len(matched) < 0.95 * len(names):
                warnings.append(f"{tool}'s cell names don't match the input's ({len(matched)} of {len(names)} "
                                "found), so its cells couldn't be compared one by one.")
            else:
                kept = np.zeros(len(metrics["names"]), dtype=bool)
                kept[matched] = True
                kept_masks[tool] = kept
                info["kept"] = _distribution(metrics, kept)
                info["removed"] = _distribution(metrics, ~kept)
                info["removal"] = _removal(tool, settings, metrics, kept)
                row.update(median_genes_per_cell=_median(metrics["n_genes"][kept]),
                           median_counts_per_cell=_median(metrics["total_counts"][kept]),
                           median_pct_mt=_median(metrics["pct_mt"][kept]) if metrics["pct_mt"] is not None else None)
        if "median_genes_per_cell" not in row:
            # Each tool's own numbers, the first column present.
            pick = lambda cols: next((obs[c] for c in cols if c in obs), None)  # noqa: E731
            row.update(median_genes_per_cell=_median(_numbers(pick(["n_genes_by_counts", "detected", "n_genes"]))),
                       median_counts_per_cell=_median(_numbers(pick(["total_counts", "sum", "n_counts"]))),
                       median_pct_mt=_median(_numbers(pick(_TOOL_MT_COLUMNS))))

        flagged = info["flagged_in_output"]
        row["doublets_flagged"] = {k: v for k, v in flagged.items() if k.startswith("doublets")} or None
        row["outliers_flagged"] = sum(v for k, v in flagged.items() if k.startswith("outliers")) if any(
            k.startswith("outliers") for k in flagged) else None
        removal = info.get("removal", {})
        row["doublets_removed"] = removal.get("as doublets (DoubletFinder)")
        row["outliers_removed"] = next((v for k, v in removal.items() if k.startswith("as scater outliers")), None)
        info["row"] = row
        out["tools"][tool] = info
        _tool_warnings(tool, info, obs, metrics, warnings)

    out["overlap"] = _overlap(kept_names, kept_masks, metrics)
    out["clusters"] = _clusters(tools, kept_names, kept_masks, metrics, index)
    if metrics and "Dropkick" in out["tools"]:
        p5 = out["input"]["genes"]["p5"]
        if p5 >= 200:
            warnings.append(f"The input looks already filtered to cells (95% of its cells have at least {p5:.0f} "
                            "genes). Dropkick is meant for unfiltered droplet data, so it may have removed real cells.")
    return out


def _tool_warnings(tool, info, obs, metrics, warnings) -> None:
    kept, removed = info.get("kept"), info.get("removed")
    total = (kept or {}).get("cells", 0) + (removed or {}).get("cells", 0)
    if removed and total and removed["cells"] / total > 0.5:
        warnings.append(f"{tool} removed {100 * removed['cells'] / total:.1f}% of the cells.")
    if metrics and removed and removed["cells"] >= max(20, 0.1 * total):
        input_median = _median(metrics["n_genes"])
        removed_median = removed["genes"]["p50"]
        if input_median and removed_median >= 0.6 * input_median:
            warnings.append(f"The cells {tool} removed have a median of {removed_median:.0f} genes, against "
                            f"{input_median:.0f} in the input: many look like real cells, not empty droplets or debris.")
    flagged = {k: v for k, v in info["flagged_in_output"].items() if v}
    if flagged:
        warnings.append(f"{tool}'s output still contains flagged cells, which it marks but doesn't remove: "
                        + ", ".join(f"{v} {k}" for k, v in flagged.items()) + ".")
    if metrics and metrics["pct_mt"] is not None:
        own = next((obs[c] for c in _TOOL_MT_COLUMNS if c in obs), None)
        own_median, input_median = _median(_numbers(own)), _median(metrics["pct_mt"])
        if own_median is not None and input_median is not None and own_median < 0.1 and input_median >= 0.5:
            warnings.append(f"{tool} found almost no mitochondrial reads (median {own_median}% against "
                            f"{input_median}% in the input), so it didn't filter on mitochondrial %.")


def _overlap(kept_names, kept_masks, metrics) -> Optional[Dict[str, Any]]:
    if len(kept_names) < 2:
        return None
    tools = list(kept_names)
    sets = [kept_names[t] for t in tools]
    out: Dict[str, Any] = {
        "kept_by_all": len(set.intersection(*sets)),
        "shared_kept_cells": {f"{a} & {b}": len(kept_names[a] & kept_names[b]) for a, b in combinations(tools, 2)},
    }
    if metrics and len(kept_masks) == len(kept_names):
        masks = np.array([kept_masks[t] for t in tools])
        out["removed_by_all"] = int((~masks.any(axis=0)).sum())
        out["removed_only_by"] = {t: int((~masks[i] & np.delete(masks, i, axis=0).all(axis=0)).sum())
                                  for i, t in enumerate(tools)}
    return out


def _clusters(tools, kept_names, kept_masks, metrics, index) -> Optional[Dict[str, Any]]:
    """Clusters of the tool that kept the most cells, and how much of each the tools kept."""
    candidates = [t for t in tools if t.get("status") == "Success" and t["tool"] in kept_names
                  and any(c in (t.get("obs") or {}) for c in _CLUSTER_COLUMNS)]
    if len(kept_names) < 2 or not candidates:
        return None
    ref = max(candidates, key=lambda t: len(kept_names[t["tool"]]))
    obs = ref["obs"]
    column = next(c for c in _CLUSTER_COLUMNS if c in obs)
    by_cluster: Dict[str, List[str]] = {}
    for name, label in zip(obs["index"], obs[column]):
        by_cluster.setdefault(str(label), []).append(str(name))
    rows = []
    for label, names in sorted(by_cluster.items(), key=lambda kv: -len(kv[1]))[:_MAX_CLUSTERS]:
        row: Dict[str, Any] = {"cluster": label, "cells": len(names)}
        if metrics:
            idx = [index[n] for n in names if n in index]
            row["median_genes"] = _median(metrics["n_genes"][idx])
            if metrics["pct_mt"] is not None:
                row["median_pct_mt"] = _median(metrics["pct_mt"][idx])
        row["pct_kept"] = {t: round(100 * len(kept_names[t].intersection(names)) / len(names), 1)
                           for t in kept_names if t != ref["tool"]}
        rows.append(row)
    return {"reference": f"{ref['tool']}'s {column} clusters (the tool that kept the most cells)", "rows": rows}
