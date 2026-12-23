"""QC evidence, its use in recommendations, and the QC plot summary.

No model is called: model replies are mocked. Run from api/: python -m pytest test/test_qc_evidence.py
"""
import json
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agent import catalog, engine, qc_evidence, qc_explain  # noqa: E402
from schemas.agent_schemas import ChatMessage, RecommendContext  # noqa: E402

CATEGORY = "quality_control"


def _desc(tool):
    return catalog.describe_tool(CATEGORY, f"quality_control_{tool}")


def _metrics(n=600, genes_median=1500, mt_median=8.0, seed=0):
    rng = np.random.default_rng(seed)
    genes = rng.lognormal(np.log(genes_median), 0.35, n)
    return {"names": [f"c{i}" for i in range(n)], "n_genes": genes,
            "total_counts": genes * 2.5, "pct_mt": np.abs(rng.normal(mt_median, 2.0, n)), "mt_genes": 13}


MOUSE_HEART = {"Species": {"value": "mm", "label": "Mouse"}, "Organ Part": "Heart",
               "Cell Count Estimate": "574", "Library Construction Method": {"label": "10x 3' v3"}}


def _by_name(results):
    return {r["parameter"]: r for r in results}


# --------------------------------------------------------------------------- #
# Reference tables
# --------------------------------------------------------------------------- #
def test_mito_reference_species_and_elevated_tissue():
    ref = qc_evidence.mito_reference("mouse", "Heart")
    assert ref["base"]["threshold_pct"] == "5"
    assert [r["tissue"] for r in ref["elevated"]] == ["heart"]
    assert qc_evidence.mito_reference("human", "PBMC")["elevated"] == []
    assert qc_evidence.mito_reference("human", "bone marrow")["base"]["threshold_pct"] == "10"
    assert qc_evidence.mito_reference("zebrafish", "heart")["base"] is None
    # "atri" must not match inside unrelated words
    assert qc_evidence.mito_reference("mouse", "extracellular matrix")["elevated"] == []


@pytest.mark.parametrize("method, expected_rate", [
    ("10x 3' v3", "0.8"),
    ("10X Genomics Chromium Next GEM 3' v3.1", "0.8"),
    ("Chromium Next GEM 3' HT v3.1", "0.4"),
    ("Smart-seq2", ""),
    ("Chromium GEM-X 3' v4", ""),
    ("Drop-seq", ""),
])
def test_doublet_reference(method, expected_rate):
    assert qc_evidence.doublet_reference(method)["rate_pct_per_1000_cells"] == expected_rate


def test_doublet_reference_unknown_method():
    assert qc_evidence.doublet_reference("Microwell-seq") is None
    assert qc_evidence.doublet_reference(None) is None


# --------------------------------------------------------------------------- #
# derive()
# --------------------------------------------------------------------------- #
def test_seurat_mouse_heart_uses_data_above_reference():
    res = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), MOUSE_HEART, _metrics()))
    mt = res["pct_counts_mt"]
    # Heart runs higher than the mouse 5% threshold; the data's outlier bound (> 5) wins.
    assert mt["source"] == qc_evidence.FROM_DATA and mt["value"] > 5
    assert "Osorio" in mt["citation"]
    assert isinstance(mt["value"], int)  # the schema field is an integer

    dr = res["doublet_rate"]
    assert dr["source"] == qc_evidence.CALCULATED
    assert dr["value"] == 0.005  # 0.8% per 1,000 cells x 574 cells = 0.46%
    assert res["min_genes"]["source"] == qc_evidence.FROM_DATA
    assert res["min_cells"]["source"] == qc_evidence.FROM_DATA  # Seurat: min counts per cell


def test_seurat_mouse_not_elevated_uses_reference():
    meta = dict(MOUSE_HEART, **{"Organ Part": "Lung"})
    mt = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), meta, _metrics()))["pct_counts_mt"]
    assert (mt["value"], mt["source"]) == (5, qc_evidence.REFERENCE)


def test_seurat_without_data_or_species_keeps_defaults():
    res = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), {}, None))
    for name in ("min_genes", "max_genes", "min_cells", "pct_counts_mt", "doublet_rate"):
        assert res[name]["source"] == qc_evidence.DEFAULT
        assert res[name]["value"] == res[name]["default"]


def test_scanpy_mad_setting_and_gene_filter_keep_defaults():
    res = _by_name(qc_evidence.derive("quality_control_scanpy", _desc("scanpy"), MOUSE_HEART, _metrics()))
    assert res["pct_counts_mt"]["source"] == qc_evidence.DEFAULT  # a number of MADs, not a %
    assert res["min_cells"]["source"] == qc_evidence.DEFAULT      # filters genes
    assert res["doublet_rate"]["value"] == 0.005


def test_unused_settings_keep_defaults():
    for tool in ("dropkick", "bioconductor"):
        res = qc_evidence.derive(f"quality_control_{tool}", _desc(tool), MOUSE_HEART, _metrics())
        assert res and all(r["source"] == qc_evidence.DEFAULT for r in res)


def test_unknown_library_method_keeps_default_doublet_rate():
    meta = {k: v for k, v in MOUSE_HEART.items() if k != "Library Construction Method"}
    dr = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), meta, None))["doublet_rate"]
    assert dr["source"] == qc_evidence.DEFAULT and dr["value"] == 0.08


def test_unfiltered_droplets_are_not_used():
    res = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), MOUSE_HEART,
                                      _metrics(genes_median=8)))
    assert res["min_genes"]["source"] == qc_evidence.DEFAULT
    assert "unfiltered" in qc_evidence.metrics_text(_metrics(genes_median=8))


def test_doublet_rate_is_capped():
    meta = dict(MOUSE_HEART, **{"Cell Count Estimate": "40000"})
    dr = _by_name(qc_evidence.derive("quality_control_seurat", _desc("seurat"), meta, None))["doublet_rate"]
    assert dr["value"] == 0.1


# --------------------------------------------------------------------------- #
# Recommendations held to the evidence
# --------------------------------------------------------------------------- #
def _fake_model(monkeypatch, reply):
    def fake_call(client, p, system, convo, log_call):
        fake_call.system = system
        log_call({"messages": []})
        return json.dumps(reply)
    monkeypatch.setattr(engine, "_call_openai", fake_call)
    monkeypatch.setattr(engine, "_call_anthropic", fake_call)
    return fake_call


def _run(monkeypatch, reply, focus=None, metrics=None):
    monkeypatch.setattr(engine.grounding, "get_dataset_metadata", lambda _id: dict(MOUSE_HEART))
    monkeypatch.setattr(engine.qc_evidence, "dataset_metrics", lambda _id: metrics)
    monkeypatch.setattr(engine.providers, "make_client", lambda p: object())
    monkeypatch.setattr(engine.prompt_log, "write", lambda record: None)
    fake = _fake_model(monkeypatch, reply)
    ctx = RecommendContext(category=CATEGORY, method="quality_control_seurat", datasetId="U-x", focus=focus)
    return engine.recommend([ChatMessage(role="user", content="Recommend")], ctx, "gpt"), fake


def test_model_value_without_evidence_is_reset_to_default(monkeypatch):
    reply = {"reply": "ok", "actions": [{"parameters": {"qc_params": {"min_genes": 400, "doublet_rate": 0.02}}}],
             "steps": []}
    rec, fake = _run(monkeypatch, reply)  # no per-cell data: min_genes has no evidence
    qc = rec.actions[0].parameters["qc_params"]
    assert qc["min_genes"] == 200                 # reset to the default
    assert qc["doublet_rate"] == 0.02             # has evidence; the model's choice is kept, with a note
    steps = {s["parameter"]: s for s in rec.steps}
    assert "without evidence" in steps["min_genes"]["note"]
    assert "instead of 0.005" in steps["doublet_rate"]["note"]
    assert "Evidence for the QC thresholds" in fake.system and "0.8% per 1,000 cells" in fake.system


def test_missing_values_are_filled_from_evidence(monkeypatch):
    rec, _ = _run(monkeypatch, {"reply": "ok", "actions": []}, metrics=_metrics())
    qc = rec.actions[0].parameters["qc_params"]
    assert qc["doublet_rate"] == 0.005 and qc["pct_counts_mt"] > 5
    assert qc["use_default"] is False


def test_focus_keeps_only_the_asked_settings(monkeypatch):
    reply = {"reply": "ok", "actions": [{"parameters": {"qc_params": {"pct_counts_mt": 12, "n_top_genes": 2000}}}]}
    rec, fake = _run(monkeypatch, reply, focus=["pct_counts_mt"], metrics=_metrics())
    assert set(rec.actions[0].parameters["qc_params"]) == {"pct_counts_mt", "use_default"}
    assert [s["parameter"] for s in rec.steps] == ["pct_counts_mt"]
    assert "asked only about: pct_counts_mt" in fake.system


def test_offline_fallback_uses_evidence(monkeypatch):
    monkeypatch.setattr(engine.grounding, "get_dataset_metadata", lambda _id: dict(MOUSE_HEART))
    monkeypatch.setattr(engine.qc_evidence, "dataset_metrics", lambda _id: _metrics())
    monkeypatch.setattr(engine.providers, "make_client", lambda p: None)
    monkeypatch.setattr(engine.prompt_log, "write", lambda record: None)
    ctx = RecommendContext(category=CATEGORY, method="quality_control_seurat", datasetId="U-x")
    rec = engine.recommend([], ctx, "gpt")
    assert rec.source == "heuristic"
    assert rec.actions[0].parameters["qc_params"]["doublet_rate"] == 0.005
    assert rec.steps


# --------------------------------------------------------------------------- #
# QC plot summary
# --------------------------------------------------------------------------- #
def test_plot_summary():
    rng = np.random.default_rng(1)
    n = 200
    genes = rng.lognormal(np.log(1200), 0.3, n)
    obs = {"n_genes": genes.tolist(), "n_counts": (genes * 2.4).tolist(),
           "pct_counts_mt": rng.normal(6, 1.5, n).tolist(), "predicted_doublet": ["False"] * 195 + ["True"] * 5}
    top = rng.random((n, 3)) * [1, 5, 2]
    pp = {"method": "seurat", "nCells": n, "nGenes": 15000,
          "parameters": {"qc_params": {"methods": ["Seurat"], "pct_counts_mt": 9, "target_sum": 1e4}},
          "highest_expr_genes": {"counts_top_genes": top.tolist(), "columns": ["Actb", "mt-Co1", "Malat1"]}}
    out = qc_explain.summary(pp, obs, _metrics(n=250))
    assert out["tool"] == "Seurat"
    assert "target_sum" not in out["settings_used"]          # Seurat doesn't use it
    assert out["cells_before"] == 250 and out["pct_cells_removed"] == 20.0
    assert set(out["violin_after_qc"]) == {"n_genes", "n_counts", "pct_counts_mt"}
    assert out["violin_missing"] == ["pct_counts_rb"]
    assert out["scatter"]["log_correlation"] > 0.99
    tg = out["highest_expressed_genes"]
    assert tg["top"][0]["gene"] == "mt-Co1"
    assert set(tg["groups_in_top_30"]) == {"mitochondrial", "MALAT1"}
    assert out["flagged_not_removed"] == {"doublets (Scrublet)": 5}
    json.dumps(out)  # goes into the prompt
