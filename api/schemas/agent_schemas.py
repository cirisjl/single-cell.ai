"""Pydantic contracts for the parameter-recommendation assistant.

The response is intentionally shaped as ``{reply, actions[]}`` so the UI stays
decoupled from the engine behind ``/api/agent/recommend``: whether that engine is
a GPT, Gemini, Claude or Qwen model today or a Deep-Agents pipeline later, the frontend
contract is the same.
"""
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant" | "system"
    content: str


class RecommendContext(BaseModel):
    """What the frontend knows about the current tool form."""
    category: Optional[str] = None       # e.g. "quality_control"  (schema dir name)
    method: Optional[str] = None         # e.g. "quality_control_scanpy" (schema file name)
    datasetId: Optional[str] = None      # e.g. "DS-123" or "U-abc"
    formData: Optional[Dict[str, Any]] = None  # current form values (the `.parameters` object)
    # Only these settings, e.g. ["min_genes", "max_genes"] from a suggested question;
    # None means every setting of the tool.
    focus: Optional[List[str]] = None


class RecommendRequest(BaseModel):
    messages: List[ChatMessage] = []
    context: Optional[RecommendContext] = None
    # Model picked in the chatbot dropdown: "gpt" | "gemini" | "claude" | "qwen"
    # (see agent/providers.py). Only that model is called; missing means "gpt".
    model: Optional[str] = None


class PrefillAction(BaseModel):
    """A recommendation the UI can apply directly onto the RJSF form's `.parameters`."""
    type: str = "prefill_form"
    category: Optional[str] = None
    method: Optional[str] = None
    # `parameters` mirrors the shape of formData.parameters, e.g.
    # {"species": "human", "qc_params": {"min_genes": 500, "doublet_rate": 0.08}}
    parameters: Dict[str, Any] = Field(default_factory=dict)
    rationale: Optional[str] = None


class RecommendResponse(BaseModel):
    reply: str
    actions: List[PrefillAction] = Field(default_factory=list)
    # "openai" | "gemini" | "claude" | "qwen" | "heuristic" | "chat" | "unavailable"
    # — how the answer was produced
    source: Optional[str] = None
    # The exact model that answered (e.g. "gpt-5.6-terra"); None for the offline heuristic.
    model: Optional[str] = None
    # How each QC threshold was worked out (agent/qc_evidence.py), one entry per
    # setting: {parameter, value, source, steps[], citation, note}.
    steps: List[Dict[str, Any]] = Field(default_factory=list)


class ExplainQCRequest(BaseModel):
    """Explain the plots of a finished QC result (agent/qc_explain.py)."""
    process_id: str
    model: Optional[str] = None       # chatbot dropdown value, as in RecommendRequest


class QCGroupRequest(BaseModel):
    """Start an agent QC group: all four QC tools on one dataset (agent/qc_group.py).

    From the QC tools page the UI sends the selected dataset's details; after an
    upload it sends only ``datasetId`` and the rest is looked up.
    """
    datasetId: str
    userID: str
    dataset: Optional[str] = None     # title; looked up when missing
    input: Optional[str] = None       # data file path; looked up when missing
    output: Optional[str] = None      # output dir; defaults to <input dir>/quality_control
    species: Optional[str] = None
    organ_part: Optional[str] = None
    model: Optional[str] = None       # chatbot dropdown value, as in RecommendRequest
    review: bool = False              # True: return the parameters without running anything
