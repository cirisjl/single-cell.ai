"""Explain the plots of a finished QC result.

The task page shows three plots for a QC result (celery_tasks/tasks.py):

- violin: n_counts, n_genes, pct_counts_mt and pct_counts_rb per kept cell;
- scatter: n_counts against n_genes, one point per kept cell;
- highest expressed genes: the % of each cell's counts taken by the 30 genes with
  the highest mean share.

The model gets the numbers behind these plots, not the images: this works with
every model in the dropdown (Qwen included), and numbers can't be misread. The
input's own distribution is added for comparison when the file can be read.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from agent import engine, grounding, prompt_log, providers, qc_compare, qc_evidence

_VIOLIN_FEATURES = ["n_counts", "n_genes", "pct_counts_mt", "pct_counts_rb"]
_TOP_GENES_SHOWN = 15
_GENE_GROUPS = {
    "mitochondrial": re.compile(r"^mt-", re.IGNORECASE),
    "ribosomal": re.compile(r"^rp[sl]\d", re.IGNORECASE),
    "MALAT1": re.compile(r"^malat1$", re.IGNORECASE),
    "hemoglobin": re.compile(r"^hb[ab]", re.IGNORECASE),
}

_SYSTEM = (
    "You are an expert bioinformatician on the OSCB single-cell platform. A biologist has "
    "just run quality control (QC) on a dataset and is looking at the QC plots. You explain "
    "what the plots show, using only the numbers you are given."
)

_INSTRUCTIONS = """\
The QC result page shows three plots:
1. Violin: n_counts, n_genes, pct_counts_mt and pct_counts_rb for each cell kept after QC.
2. Scatter: n_counts (x) against n_genes (y), one point per kept cell.
3. Highest expressed genes: for the 30 genes with the highest mean share of counts, the %
   of each cell's counts that each gene takes.

Using only the numbers below, explain each plot in turn:
- what it shows for this dataset;
- what looks healthy;
- any warning signs, such as a long tail or second peak in mitochondrial %, cells low in
  both counts and genes, a few genes (MALAT1, mitochondrial or ribosomal genes) taking a
  large share of counts, or hemoglobin genes in a non-blood tissue.
Then give an overall verdict. If a setting should change, name it, say in which direction,
and only suggest settings this tool actually uses (see "Tool"). Say so when something
can't be judged from these numbers. Never invent numbers.

Respond with a single JSON object, no markdown fences: {"reply": "<markdown explanation>"}

## Numbers behind the plots
"""


class NotFound(Exception):
    """No QC result with that process id."""


def _quantiles(values) -> Optional[Dict[str, float]]:
    return qc_compare._quantiles(values)  # p5, p25, p50, p75, p95


def _top_genes(raw: Any) -> Optional[Dict[str, Any]]:
    """Mean and median % of counts per cell for the top genes, and the share taken
    by gene groups worth a warning."""
    if not isinstance(raw, dict) or not raw.get("columns"):
        return None
    matrix = raw.get("counts_top_genes")
    if isinstance(matrix, str):
        import json_numpy  # what formating.py stored it with
        matrix = json_numpy.loads(matrix)
    matrix = np.asarray(matrix, dtype=float)
    names = [str(c) for c in raw["columns"]]
    if matrix.ndim != 2 or matrix.shape[1] != len(names):
        return None
    mean, median = matrix.mean(axis=0), np.median(matrix, axis=0)
    genes = [{"gene": n, "mean_pct": round(float(m), 2), "median_pct": round(float(d), 2)}
             for n, m, d in zip(names, mean, median)]
    genes.sort(key=lambda g: g["mean_pct"], reverse=True)
    groups = {}
    for label, pattern in _GENE_GROUPS.items():
        hits = [g for g in genes if pattern.match(g["gene"])]
        if hits:
            groups[label] = {"genes": [g["gene"] for g in hits],
                             "total_mean_pct": round(sum(g["mean_pct"] for g in hits), 2)}
    return {"top": genes[:_TOP_GENES_SHOWN], "groups_in_top_30": groups,
            "top_30_total_mean_pct": round(float(mean.sum()), 2)}


def summary(pp: Dict[str, Any], obs: Dict[str, List[Any]],
            before: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The numbers behind the three plots, plus what the tool did."""
    tool = _tool(pp)
    settings = (pp.get("parameters") or {}).get("qc_params") or pp.get("parameters") or {}
    used = qc_compare.USED_SETTINGS.get(tool)
    out: Dict[str, Any] = {
        "tool": tool,
        "tool_notes": qc_compare.TOOL_NOTES.get(tool),
        "settings_used": {k: settings[k] for k in (used if used is not None else settings) if k in settings},
        "cells_after": pp.get("nCells"),
        "genes_after": pp.get("nGenes"),
    }
    if before:
        n = len(before["n_genes"])
        out["cells_before"] = n
        if isinstance(pp.get("nCells"), (int, float)) and n:
            out["pct_cells_removed"] = round(100 * (n - pp["nCells"]) / n, 1)
        out["input_before_qc"] = {
            "n_genes": _quantiles(before["n_genes"]),
            "n_counts": _quantiles(before["total_counts"]),
            "pct_counts_mt": _quantiles(before["pct_mt"]) if before.get("pct_mt") is not None else None,
        }

    violin = {f: _quantiles(qc_compare._numbers(obs[f])) for f in _VIOLIN_FEATURES if f in obs}
    out["violin_after_qc"] = violin
    missing = [f for f in _VIOLIN_FEATURES if f not in obs]
    if missing:
        out["violin_missing"] = missing

    if "n_counts" in obs and "n_genes" in obs:
        counts, genes = qc_compare._numbers(obs["n_counts"]), qc_compare._numbers(obs["n_genes"])
        ok = np.isfinite(counts) & np.isfinite(genes) & (counts > 0) & (genes > 0)
        if ok.sum() > 2:
            out["scatter"] = {
                "cells": int(ok.sum()),
                "log_correlation": round(float(np.corrcoef(np.log10(counts[ok]), np.log10(genes[ok]))[0, 1]), 3),
                "genes_per_count": _quantiles(genes[ok] / counts[ok]),
            }

    top = _top_genes(pp.get("highest_expr_genes"))
    if top:
        out["highest_expressed_genes"] = top
    flags = qc_compare._flags(obs)
    if flags:
        out["flagged_not_removed"] = flags
    return out


def _tool(pp: Dict[str, Any]) -> str:
    methods = ((pp.get("parameters") or {}).get("qc_params") or {}).get("methods") or []
    text = " ".join([str(pp.get("method") or "")] + [str(m) for m in methods]).lower()
    for key in ("scanpy", "seurat", "dropkick", "bioconductor"):
        if key in text:
            return qc_evidence.tool_name(key)
    return pp.get("method") or "unknown"


def _load(process_id: str) -> Dict[str, Any]:
    from agent import qc_group  # Mongo store and obs decoding
    pp = qc_group.store._db().pp_results.find_one(
        {"process_id": process_id},
        {"_id": 0, "process": 1, "method": 1, "parameters": 1, "nCells": 1, "nGenes": 1,
         "cell_metadata": 1, "highest_expr_genes": 1, "datasetId": 1})
    if not pp:
        raise NotFound(f"No result with process id {process_id}.")
    if pp.get("process") != "QC":
        raise ValueError("Only quality-control results can be explained.")
    pp["obs"] = qc_group._decode_obs(pp.pop("cell_metadata", None))
    return pp


def explain(process_id: str, model: Optional[str] = None) -> Dict[str, Any]:
    """The picked model's explanation of a QC result's plots.

    Raises :class:`NotFound`, ValueError (not a QC result) or
    :class:`engine.ModelUnavailable`.
    """
    p = providers.get(model)
    log: Dict[str, Any] = {"id": uuid.uuid4().hex[:8], "timestamp": datetime.now().isoformat(timespec="seconds"),
                           "kind": "explain_qc", "selected_model": model, "provider": p.key,
                           "context": {"process_id": process_id}, "llm_calls": []}
    started = time.time()
    try:
        pp = _load(process_id)
        meta = grounding.get_dataset_metadata(pp.get("datasetId"))
        numbers = summary(pp, pp["obs"], qc_evidence.dataset_metrics(pp.get("datasetId")))
        user = (_INSTRUCTIONS + "## Dataset\n" + grounding.summarize_metadata(meta) + "\n\n"
                + json.dumps(numbers, indent=1, default=str))
        data = engine.complete_json(p, _SYSTEM, user, log)
        reply = str(data.get("reply") or "").strip() or "The model returned no explanation."
        result = {"reply": reply, "model": p.model, "summary": numbers}
        log["result"] = {"reply": reply, "model": p.model}
        return result
    except Exception as exc:
        log["error"] = repr(exc)
        raise
    finally:
        log["duration_s"] = round(time.time() - started, 2)
        prompt_log.write(log)
