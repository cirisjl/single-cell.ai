"""Agent-run QC group: run all four QC tools on one dataset and compare them.

The model picked in the chatbot chooses parameters for each QC tool (Scanpy,
Seurat, Dropkick, Bioconductor) through the same :func:`engine.recommend` used by
Recommend parameters. Each tool then runs as its own ordinary QC job, so it shows
in My Tasks and has its own results page. When all four are done, the results
are compared in a table and the same model writes a summary and recommends one
tool's output. The summary sees only these numbers, never the data itself.

Flow: :func:`plan` -> :func:`submit` (right away, or after the user reviews the
parameters) -> :func:`status` (polled by the chatbot) -> :func:`summarize`.

By default the four jobs run one after another (``QC_GROUP_PARALLEL=0``): two of
the tools run in R, and four QC jobs at once can exhaust a laptop's memory. Each
job starts the next when it finishes, also after a failure (see
``tools:create_qc_group_task`` in celery_tasks/tasks.py).
"""
from __future__ import annotations

import base64
import copy
import gzip
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from agent import catalog, engine, grounding, prompt_log, providers, qc_compare
from schemas.agent_schemas import ChatMessage, QCGroupRequest, RecommendContext
from schemas.schemas import Dataset

CATEGORY = "quality_control"
PROCESS = "Quality Control"
# Schema file stems of the four QC tools, in the order they run.
METHODS = ["quality_control_scanpy", "quality_control_seurat",
           "quality_control_dropkick", "quality_control_bioconductor"]

PARALLEL = os.getenv("QC_GROUP_PARALLEL", "0").lower() in ("1", "true", "yes")
# run_qc() ends every job with one of these statuses.
FINISHED = {"Success", "Failure"}
# Celery states of a task that ended without run_qc() recording it: its worker
# process was killed (e.g. for using too much memory) or the job was cancelled.
_ENDED_STATES = {"FAILURE", "REVOKED"}

# A running group older than this no longer blocks a new one on the same dataset,
# in case one of its jobs never ends (e.g. its worker container was removed).
_RUNNING_FOR_AT_MOST = timedelta(hours=6)

GROUP_TASK = "tools:create_qc_group_task"   # runs one tool, then starts the next
QC_TASK = "tools:create_qc_task"            # the normal QC task, for parallel runs


class NotFound(Exception):
    pass


class NotReady(Exception):
    pass


# --------------------------------------------------------------------------- #
# Storage: Mongo collections, behind a small class so tests can swap it
# --------------------------------------------------------------------------- #
class MongoStore:
    def _db(self):
        return grounding._db()

    def get_group(self, group_id: str) -> Optional[Dict[str, Any]]:
        return self._db().qc_groups.find_one({"group_id": group_id}, {"_id": 0})

    def save_group(self, group: Dict[str, Any]) -> None:
        self._db().qc_groups.update_one({"group_id": group["group_id"]}, {"$set": group}, upsert=True)

    def find_running_group(self, userID: str, datasetId: str, since: datetime) -> Optional[Dict[str, Any]]:
        return self._db().qc_groups.find_one(
            {"userID": userID, "datasetId": datasetId, "status": "running", "submitted_on": {"$gte": since}},
            {"_id": 0}, sort=[("submitted_on", -1)])

    def create_job(self, job_id: str, ds_dict: Dict[str, Any], group_id: str) -> None:
        # The same record routers/tools.py creates for a QC job, plus the group.
        # run_qc() sets created_by only when a job starts; set it now so jobs
        # still waiting their turn are listed in My Tasks.
        self._db().jobs.update_one({"job_id": job_id}, {"$set": {
            "job_id": job_id,
            "created_by": ds_dict["userID"],
            "Description": ds_dict["description"],
            "datasetId": ds_dict["datasetId"],
            "Method": ds_dict["method"],
            "datasetURL": ds_dict["input"],
            "Process": ds_dict["process"],
            "Category": "tools",
            "Created on": datetime.now(),
            "Status": "Queued",
            "qc_group_id": group_id,
        }}, upsert=True)

    def get_job(self, job_id: str) -> Dict[str, Any]:
        return self._db().jobs.find_one({"job_id": job_id}, {"_id": 0}) or {}

    def mark_failed(self, job_id: str, reason: str) -> None:
        self._db().jobs.update_one({"job_id": job_id}, {"$set": {
            "Status": "Failure", "results": reason, "Completed on": datetime.now()}})

    def claim_next(self, job_id: str) -> bool:
        """Record that the job's next tool is being started; False if it already was.
        The worker task claims the same flag, so the next tool starts only once."""
        return self._db().jobs.update_one(
            {"job_id": job_id, "next_sent": {"$ne": True}}, {"$set": {"next_sent": True}}).modified_count == 1

    def get_pp_result(self, process_id: str) -> Dict[str, Any]:
        return self._db().pp_results.find_one(
            {"process_id": process_id},
            {"_id": 0, "nCells": 1, "nGenes": 1, "parameters": 1, "cell_metadata": 1, "method": 1}) or {}

    def get_large(self, document_id: str) -> str:
        """A field stored in chunks by utils/mongodb.py:create_pp_results."""
        chunks = self._db().large_documents.find({"document_id": document_id}).sort("chunk_index", 1)
        return "".join(c["data"] for c in chunks)


store = MongoStore()


def _send_task(name: str, args: List[Any], task_id: str) -> None:
    # By name, so the API doesn't import the worker's task modules. The "tools:"
    # prefix routes it to the tools queue (config/celery_config.py).
    from celery import current_app
    current_app.send_task(name, args=args, task_id=task_id)


def _celery_outcome(job_id: str):
    """(state, error text) from the Celery result backend, e.g. ("FAILURE", "Worker exited prematurely ...")."""
    from celery import current_app
    from celery.result import AsyncResult
    result = AsyncResult(job_id, app=current_app)
    return result.state, (str(result.result) if result.state in _ENDED_STATES else "")


# --------------------------------------------------------------------------- #
# Planning: one recommendation per tool
# --------------------------------------------------------------------------- #
def _tool_name(desc: Dict[str, Any]) -> str:
    """The value run_qc expects in qc_params.methods, e.g. "Scanpy"."""
    return (desc.get("methods") or [desc["method"].rsplit("_", 1)[-1].capitalize()])[0]


def _defaults(desc: Dict[str, Any]) -> Dict[str, Any]:
    """Schema defaults shaped like formData.parameters, as the tool form starts."""
    params = {p["name"]: p["default"] for p in desc["top_params"] if p.get("default") is not None}
    params[desc["group_key"]] = {p["name"]: p["default"] for p in desc["group_params"]
                                 if p.get("default") is not None}
    return params


def _merge(base: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Like mergeParams in toolsDetailsComponent.js: groups merge key by key."""
    out = copy.deepcopy(base)
    for key, value in (incoming or {}).items():
        if isinstance(value, dict):
            out[key] = {**out.get(key, {}), **value}
        else:
            out[key] = value
    return out


def _changed(desc: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """The settings that differ from the tool's defaults, flattened, for display."""
    defaults = _defaults(desc)
    group_key = desc["group_key"]
    out = {k: v for k, v in params.items() if k != group_key and defaults.get(k) != v}
    out.update({k: v for k, v in params.get(group_key, {}).items()
                if k != "use_default" and defaults[group_key].get(k) != v})
    return out


def _recommend_one(method: str, datasetId: str, model: Optional[str]) -> Dict[str, Any]:
    desc = catalog.describe_tool(CATEGORY, method)
    tool = _tool_name(desc)
    prompt = (f"Recommend parameter values for the Quality Control tool ({method}) for my "
              "dataset, and explain briefly why. It will run alongside the other QC tools "
              "and the results will be compared.")
    rec = engine.recommend([ChatMessage(role="user", content=prompt)],
                           RecommendContext(category=CATEGORY, method=method, datasetId=datasetId),
                           model)
    action = rec.actions[0] if rec.actions else None
    params = _merge(_defaults(desc), action.parameters if action else {})
    return {
        "tool": tool,
        "method": method,
        "job_id": str(uuid.uuid4()),
        "params": params,
        "changed": _changed(desc, params),
        "rationale": (action.rationale if action else None) or "",
        "reply": rec.reply,
        "source": rec.source,      # the provider, or "heuristic" for schema defaults
        "model": rec.model,
    }


def _running_group(userID: str, datasetId: str) -> Optional[Dict[str, Any]]:
    """The user's group still running on this dataset, if any."""
    group = store.find_running_group(userID, datasetId, datetime.now() - _RUNNING_FOR_AT_MOST)
    if not group:
        return None
    status(group["group_id"])  # records jobs whose worker died, so the group can finish
    group = _load(group["group_id"])
    return group if group["status"] == "running" else None


def plan(req: QCGroupRequest) -> Dict[str, Any]:
    """Pick parameters for all four tools; submit them unless the user wants to review.

    If the user already has a group running on this dataset, that group is returned
    instead (marked ``already_running``): two groups side by side double the memory
    the tools need, and the second run would only repeat the first."""
    running = _running_group(req.userID, req.datasetId)
    if running:
        return {**running, "already_running": True}
    record =grounding.get_dataset_record(req.datasetId) if not req.input else {}
    input_path = req.input or record.get("adata_path")
    if not input_path:
        raise ValueError(f"Dataset {req.datasetId} was not found or has no data file.")
    meta = grounding.get_dataset_metadata(req.datasetId)
    p = providers.get(req.model)

    def one(method: str) -> Dict[str, Any]:
        return _recommend_one(method, req.datasetId, req.model)

    # Hosted models answer in parallel; a local Qwen runs on the CPU, one at a time.
    if p.key == "qwen":
        members = [one(m) for m in METHODS]
    else:
        with ThreadPoolExecutor(max_workers=len(METHODS)) as pool:
            members = list(pool.map(one, METHODS))

    group = {
        "group_id": uuid.uuid4().hex[:12],
        "userID": req.userID,
        "datasetId": req.datasetId,
        "dataset": req.dataset or record.get("Title") or req.datasetId,
        "input": input_path,
        # Same place the tool form writes QC output: next to the input file.
        "output": req.output or f"{os.path.dirname(input_path)}/{CATEGORY}",
        "species": req.species or grounding.species_name(record) or "",
        "organ_part": req.organ_part or grounding.organ_part(record) or "",
        "model": p.key,
        "model_label": providers.label(p),
        "review": bool(req.review),
        "parallel": PARALLEL,
        "status": "planned",
        "created_on": datetime.now(),
        "cells_before": grounding.cell_count(meta),
        "genes_before": meta.get("file_n_vars", meta.get("nGenes")),
        "members": members,
    }
    store.save_group(group)
    if not group["review"]:
        submit(group)
    return group


# --------------------------------------------------------------------------- #
# Running: four ordinary QC jobs
# --------------------------------------------------------------------------- #
def _ds_dict(group: Dict[str, Any], member: Dict[str, Any]) -> Dict[str, Any]:
    """The QC request the tool form would send for this tool (see onSubmit in
    toolsDetailsComponent.js), validated by the same model as POST /api/tools/qc."""
    params = copy.deepcopy(member["params"])
    qc = params.pop("qc_params", {})
    qc["methods"] = [member["tool"]]
    ds = {
        **params,
        "qc_params": qc,
        "dataset": group["dataset"],
        "datasetId": group["datasetId"],
        "input": group["input"],
        "output": group["output"],
        "userID": group["userID"],
        "species": params.get("species") or group["species"],
        "organ_part": params.get("organ_part") or group["organ_part"],
        "method": [member["tool"]],
        "process": PROCESS,
        "description": f"{member['tool']} {PROCESS} for {group['dataset']} (agent QC group)",
    }
    return Dataset(**ds).model_dump()


def submit(group: Dict[str, Any]) -> Dict[str, Any]:
    """Create the four job records and start the first job (or all four in parallel)."""
    if group["status"] != "planned":
        return group  # already submitted, e.g. a double click on Run
    queue = []
    for member in group["members"]:
        ds = _ds_dict(group, member)
        store.create_job(member["job_id"], ds, group["group_id"])
        queue.append({"job_id": member["job_id"], "ds_dict": ds})

    if group.get("parallel"):
        for item in queue:
            _send_task(QC_TASK, [item["ds_dict"]], item["job_id"])
    else:
        first, rest = queue[0], queue[1:]
        _send_task(GROUP_TASK, [first["ds_dict"], rest], first["job_id"])

    group["status"] = "running"
    group["submitted_on"] = datetime.now()
    store.save_group(group)
    return group


def run(group_id: str) -> Dict[str, Any]:
    """Submit a group the user reviewed."""
    return submit(_load(group_id))


# --------------------------------------------------------------------------- #
# Comparing results
# --------------------------------------------------------------------------- #
def _decode_obs(raw: Any) -> Dict[str, List[Any]]:
    """pp_results.cell_metadata: gzipped JSON of the obs table, base64-encoded
    (utils/gzip_str.py), possibly stored in chunks."""
    if not isinstance(raw, str):
        return {}
    try:
        if raw.startswith("chunked_data::"):
            raw = store.get_large(raw.split("::", 1)[1])
        return json.loads(gzip.decompress(base64.b64decode(raw)).decode())
    except Exception as exc:  # noqa: BLE001 - the table shows "–" instead
        print(f"[agent.qc_group] could not decode cell metadata: {exc}")
        return {}


def _seconds(start: Any, end: Any) -> Optional[int]:
    try:
        return int((end - start).total_seconds())
    except (TypeError, AttributeError):
        return None


def _pp_result(job: Dict[str, Any]) -> Dict[str, Any]:
    process_ids = job.get("process_ids") or []
    return store.get_pp_result(process_ids[0]) if process_ids else {}


def _used_settings(member: Dict[str, Any]) -> Dict[str, Any]:
    """Only the settings the tool uses; its form shows the others too."""
    qc = member["params"].get("qc_params", {})
    return {k: qc[k] for k in qc_compare.USED_SETTINGS.get(member["tool"], []) if k in qc}


def _row(group: Dict[str, Any], member: Dict[str, Any], job: Dict[str, Any]) -> Dict[str, Any]:
    """One comparison row for a finished job. The per-cell numbers are added when the
    whole group has finished (_compare)."""
    row: Dict[str, Any] = {
        "tool": member["tool"],
        "status": job.get("Status"),
        "error": job.get("results") if job.get("Status") == "Failure" and isinstance(job.get("results"), str) else None,
        "runtime_s": _seconds(job.get("Started on") or job.get("Created on"), job.get("Completed on")),
        "settings": _used_settings(member),
        "cells_before": group.get("cells_before"),
    }
    if job.get("Status") != "Success":
        return row

    pp = _pp_result(job)
    cells_after = pp.get("nCells") or job.get("nCells")
    before = group.get("cells_before")
    row.update({
        "cells_after": cells_after,
        "cells_removed": before - cells_after if before and cells_after is not None else None,
        "pct_removed": round(100 * (before - cells_after) / before, 1) if before and cells_after is not None else None,
        "genes_before": group.get("genes_before"),
        "genes_after": pp.get("nGenes"),
    })
    return row


def _compare(group: Dict[str, Any]) -> Dict[str, Any]:
    """Comparable numbers across the tools (agent/qc_compare.py), worked out once when
    the group has finished. Each tool's row gets its per-cell numbers from it."""
    tools = []
    for m in group["members"]:
        status_ = (m.get("row") or {}).get("status")
        obs = _decode_obs(_pp_result(store.get_job(m["job_id"])).get("cell_metadata")) if status_ == "Success" else {}
        tools.append({"tool": m["tool"], "status": status_, "settings": m["params"].get("qc_params", {}), "obs": obs})
    try:
        metrics = qc_compare.input_metrics(group.get("input"))
    except Exception as exc:  # noqa: BLE001 - compared on each tool's own numbers instead
        print(f"[agent.qc_group] {group['group_id']}: could not read the input's per-cell metrics: {exc}")
        metrics = None
    try:
        comparison = qc_compare.compare(tools, metrics)
    except Exception as exc:  # noqa: BLE001 - the table and summary still work without it
        print(f"[agent.qc_group] {group['group_id']}: comparison failed: {exc}")
        return {"error": str(exc), "tools": {}, "warnings": []}
    for m in group["members"]:
        extra = comparison["tools"].get(m["tool"], {}).pop("row", None)
        if m.get("row"):
            # Rows made before the comparison existed list every setting, and per-cell
            # numbers that weren't comparable; both are replaced.
            m["row"]["settings"] = _used_settings(m)
            m["row"].update(extra or {})
    return comparison


def _load(group_id: str) -> Dict[str, Any]:
    group = store.get_group(group_id)
    if not group:
        raise NotFound(f"QC group {group_id} not found.")
    return group


def _end_reason(tool: str, state: str, error: str) -> str:
    if state == "REVOKED":
        return f"The {tool} QC job was cancelled."
    if "SIGKILL" in error or "signal 9" in error:
        return (f"The worker process was killed while running {tool} QC (signal 9), most likely "
                "because it ran out of memory.")
    return f"The {tool} QC job stopped unexpectedly: {error or state}"


def _recover(group: Dict[str, Any], index: int, state: str, error: str) -> Dict[str, Any]:
    """A job whose task ended without run_qc() recording it. Record the failure and,
    in a sequential group, start the next tool, which the dead task never did."""
    member = group["members"][index]
    reason = _end_reason(member["tool"], state, error)
    print(f"[agent.qc_group] {group['group_id']}: {reason}")
    store.mark_failed(member["job_id"], reason)
    rest = group["members"][index + 1:]
    if rest and not group.get("parallel") and store.claim_next(member["job_id"]):
        queued = [{"job_id": m["job_id"], "ds_dict": _ds_dict(group, m)} for m in rest[1:]]
        _send_task(GROUP_TASK, [_ds_dict(group, rest[0]), queued], rest[0]["job_id"])
    return store.get_job(member["job_id"])


def status(group_id: str) -> Dict[str, Any]:
    """Each tool's job status; a finished job also gets its comparison row (computed once)."""
    group = _load(group_id)
    changed = False
    if group["status"] in ("running", "done"):
        for index, member in enumerate(group["members"]):
            if member.get("row"):
                continue
            job = store.get_job(member["job_id"])
            if job.get("Status") not in FINISHED:
                state, error = _celery_outcome(member["job_id"])
                if state in _ENDED_STATES:
                    job = _recover(group, index, state, error)
            member["job_status"] = job.get("Status", "Queued")
            if job.get("Status") in FINISHED:
                member["row"] = _row(group, member, job)
                changed = True
        if group["status"] == "running" and all(m.get("row") for m in group["members"]):
            group["status"] = "done"
            group["finished_on"] = datetime.now()
            changed = True
    # Also for groups that finished before the comparison existed.
    if group["status"] == "done" and "comparison" not in group:
        group["comparison"] = _compare(group)
        changed = True
    if changed:
        store.save_group(group)
    return view(group)


def view(group: Dict[str, Any]) -> Dict[str, Any]:
    """What the chatbot card shows."""
    members = [{
        "tool": m["tool"], "method": m["method"], "job_id": m["job_id"],
        "status": (m.get("row") or {}).get("status") or m.get("job_status")
                  or ("Not started" if group["status"] == "planned" else "Queued"),
        "changed": m.get("changed", {}), "rationale": m.get("rationale", ""),
        "source": m.get("source"), "model": m.get("model"), "row": m.get("row"),
    } for m in group["members"]]
    return {
        "group_id": group["group_id"], "status": group["status"], "review": group.get("review"),
        "parallel": group.get("parallel"), "dataset": group.get("dataset"),
        "datasetId": group.get("datasetId"), "input": group.get("input"), "model": group.get("model"),
        "model_label": group.get("model_label"), "cells_before": group.get("cells_before"),
        "members": members, "summary": group.get("summary"),
        "already_running": bool(group.get("already_running")),
        "comparison": group.get("comparison"),
    }


# --------------------------------------------------------------------------- #
# Summary and recommendation
# --------------------------------------------------------------------------- #
_SUMMARY_SYSTEM = (
    "You are an expert bioinformatician on the OSCB single-cell platform. The same "
    "dataset was processed by four quality-control tools (Scanpy, Seurat, Dropkick and "
    "Bioconductor), each with its own parameters. Compare their results for the user: "
    "how much each one filtered and why the results differ, given each tool's method and "
    "settings. Then recommend which tool's output to carry forward and why. Use only the "
    "numbers given; a missing value means the tool doesn't record it, so don't guess it. "
    "A tool that failed can't be recommended. If none succeeded, recommend none.\n\n"
    "How to read the results:\n"
    "- `what_it_does` says what each tool actually does with its settings. Trust it over "
    "the setting names (e.g. a setting called pct_counts_mt may not be a percentage).\n"
    "- `settings` lists only the settings the tool uses.\n"
    "- `removal` says why cells were removed; `flagged_in_output` counts cells a tool "
    "marked but kept, which are still in its output.\n"
    "- `kept` and `removed` give percentiles (p5 to p95) of genes, counts and mitochondrial "
    "% per cell, computed from the input on all genes, the same way for every tool, so "
    "they can be compared directly.\n"
    "- `agreement` says which cells the tools kept in common; `clusters` says what share "
    "of each cluster each tool kept, which shows whether a tool removed whole cell populations.\n"
    "- Address every item under Warnings in the summary or the caveats.\n\n"
    "Respond with a single JSON object, no markdown fences, of exactly this shape:\n"
    '{"summary": "<markdown comparison, a short paragraph or a few bullets>", '
    '"recommended_tool": "<Scanpy | Seurat | Dropkick | Bioconductor, or null>", '
    '"reasons": ["<why, one point each>"], '
    '"caveats": ["<what to check before relying on it>"]}'
)


def _summary_prompt(group: Dict[str, Any]) -> str:
    meta = grounding.get_dataset_metadata(group.get("datasetId"))
    comparison = group.get("comparison") or {}
    per_tool = comparison.get("tools", {})
    tools = [{
        "tool": m["tool"],
        "what_it_does": qc_compare.TOOL_NOTES.get(m["tool"]),
        "parameter_choice": m.get("rationale") or "tool defaults",
        "changed_from_defaults": m.get("changed", {}),
        "result": {k: v for k, v in (m.get("row") or {}).items() if k != "tool"},
        **{k: v for k, v in per_tool.get(m["tool"], {}).items() if k in ("removal", "flagged_in_output", "kept", "removed")},
    } for m in group["members"]]
    if comparison.get("metrics_source") == "input":
        source = ("Per-cell numbers (genes, counts, mitochondrial %) are computed from the input on all "
                  "genes and matched to each tool's kept cells by cell name.")
    else:
        source = "Per-cell numbers are each tool's own, so they may not be comparable."
    parts = ["## Dataset\n" + grounding.summarize_metadata(meta)]
    if comparison.get("input"):
        parts.append("Input, per cell: " + json.dumps(comparison["input"], default=str))
    parts.append(f"## QC results by tool\n{source}\n" + json.dumps(tools, indent=1, default=str))
    if comparison.get("overlap"):
        parts.append("## Agreement between tools (cells kept)\n" + json.dumps(comparison["overlap"], indent=1))
    if comparison.get("clusters"):
        parts.append("## Clusters\n" + json.dumps(comparison["clusters"], indent=1))
    warnings = comparison.get("warnings") or []
    parts.append("## Warnings\n" + ("\n".join(f"- {w}" for w in warnings) if warnings else "None."))
    return "\n\n".join(parts)


def summarize(group_id: str, refresh: bool = False) -> Dict[str, Any]:
    """The model's comparison and recommendation, made once and kept with the group;
    ``refresh`` makes a new one."""
    group = _load(group_id)
    if group.get("summary") and not refresh:
        return group["summary"]
    if group["status"] != "done":
        raise NotReady("The QC jobs haven't all finished yet.")
    if "comparison" not in group:
        group["comparison"] = _compare(group)

    p = providers.get(group.get("model"))
    log: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:8], "timestamp": datetime.now().isoformat(timespec="seconds"),
        "kind": "qc_group_summary", "selected_model": group.get("model"), "provider": p.key,
        "context": {"category": CATEGORY, "method": "qc_group_summary",
                    "datasetId": group.get("datasetId"), "group_id": group_id},
        "llm_calls": [],
    }
    started = time.time()
    try:
        data = engine.complete_json(p, _SUMMARY_SYSTEM, _summary_prompt(group), log)
    except engine.ModelUnavailable as exc:
        # Not kept, so the user can try again once the model is reachable.
        log.update(error=str(exc), duration_s=round(time.time() - started, 2))
        prompt_log.write(log)
        return {"summary": None, "unavailable": str(exc), "model": p.model}

    succeeded = {m["tool"] for m in group["members"] if (m.get("row") or {}).get("status") == "Success"}
    pick = data.get("recommended_tool")
    summary = {
        "summary": str(data.get("summary") or "").strip(),
        "recommended_tool": pick if pick in succeeded else None,
        "reasons": [str(r) for r in data.get("reasons") or []],
        "caveats": [str(c) for c in data.get("caveats") or []],
        "model": p.model,
    }
    log.update(result={"source": p.source, "model": p.model, **summary},
               duration_s=round(time.time() - started, 2))
    prompt_log.write(log)
    group["summary"] = summary
    store.save_group(group)
    return summary
