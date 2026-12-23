"""Parameter-recommendation assistant endpoint.

GET /api/agent/models
  The models the chatbot dropdown offers, with the exact model behind each.

POST /api/agent/recommend
  Given the current tool context (+ dataset) and the conversation, returns a
  natural-language reply plus zero or more `prefill_form` actions the UI can
  apply onto the RJSF form. It never submits jobs.

POST /api/agent/qc-group, POST /api/agent/qc-group/{id}/run,
GET /api/agent/qc-group/{id}, POST /api/agent/qc-group/{id}/summary
  Agent QC group: the agent picks parameters for all four QC tools and runs each
  as a QC job, then compares the results (see agent/qc_group.py).

POST /api/agent/explain-qc
  The picked model explains the plots of a finished QC result (agent/qc_explain.py).
"""
from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool

from schemas.agent_schemas import (
    ExplainQCRequest, QCGroupRequest, RecommendContext, RecommendRequest, RecommendResponse,
)
from agent import engine, catalog, providers, qc_explain, qc_group

router = APIRouter(prefix="/api/agent", tags=["agent"],
                   responses={404: {"Description": "API Not found"}})


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/catalog/{category}")
async def catalog_for_category(category: str) -> dict:
    """List the methods available for a category (handy for debugging/UX)."""
    return {"category": category, "methods": catalog.list_methods(category)}


@router.get("/models")
async def models() -> dict:
    """Dropdown options for the chatbot; the free-form chat uses the same models."""
    return {"default": providers.DEFAULT, "models": providers.listing()}


@router.post("/recommend", response_model=RecommendResponse)
async def recommend(req: RecommendRequest) -> RecommendResponse:
    context = req.context or RecommendContext()
    # engine.recommend() does blocking I/O (model SDKs, pymongo). Run it in a
    # worker thread so a slow model call never blocks the FastAPI event loop.
    return await run_in_threadpool(engine.recommend, req.messages, context, req.model)


async def _qc_group_call(fn, *args) -> dict:
    # Model calls and Mongo are blocking, as in /recommend.
    try:
        return await run_in_threadpool(fn, *args)
    except qc_group.NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except qc_group.NotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/qc-group")
async def create_qc_group(req: QCGroupRequest) -> dict:
    """Pick parameters for the four QC tools; run them unless `review` is set."""
    group = await _qc_group_call(qc_group.plan, req)
    return qc_group.view(group)


@router.post("/qc-group/{group_id}/run")
async def run_qc_group(group_id: str) -> dict:
    """Run a group whose parameters the user reviewed."""
    group = await _qc_group_call(qc_group.run, group_id)
    return qc_group.view(group)


@router.get("/qc-group/{group_id}")
async def get_qc_group(group_id: str) -> dict:
    """Each tool's job status, plus its comparison row once it has finished."""
    return await _qc_group_call(qc_group.status, group_id)


@router.post("/qc-group/{group_id}/summary")
async def summarize_qc_group(group_id: str, refresh: bool = False) -> dict:
    """The model's comparison and recommendation; 409 until every job has finished.
    ``?refresh=true`` replaces a kept summary with a new one."""
    return await _qc_group_call(qc_group.summarize, group_id, refresh)


@router.post("/explain-qc")
async def explain_qc(req: ExplainQCRequest) -> dict:
    """Explain a QC result's violin, scatter and top-genes plots: {reply, model, summary}."""
    try:
        return await run_in_threadpool(qc_explain.explain, req.process_id, req.model)
    except qc_explain.NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except engine.ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
