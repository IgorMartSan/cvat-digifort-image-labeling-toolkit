from __future__ import annotations

from typing import List
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app.core.cvat import (
    get_project_tasks_summary,
    list_organizations,
    list_projects,
)
from app.core.templates import templates
from app.modules.dataset_tools.schemas import StartCloneProjectRequest
from app.modules.dataset_tools.service import (
    list_clone_task_frames,
    preview_clone_task_frame,
    start_clone_project_job,
)
from app.modules.training.service import analyze_dataset_service

router = APIRouter(prefix="/dataset-tools", tags=["dataset_tools"])


class AnalyzeCloneRequest(BaseModel):
    project_id: int
    task_ids: List[int]


class ClonePreviewRequest(BaseModel):
    project_id: int
    task_id: int
    frame_index: int
    treatment: dict = Field(default_factory=dict)


@router.get("/clone", response_class=HTMLResponse)
def clone_project_page(request: Request):
    projects = []
    cvat_error = None
    try:
        projects = list_projects()
    except Exception as exc:
        cvat_error = str(exc)

    return templates.TemplateResponse(
        request=request,
        name="dataset_tools/templates/clone.html",
        context={
            "active_tab": "dataset_tools",
            "active_subtab": "clone",
            "projects": projects,
            "cvat_error": cvat_error,
        },
    )


@router.get("/tasks", response_class=HTMLResponse)
def list_source_tasks_partial(
    request: Request,
    project_id: int = Query(..., description="ID do projeto origem no CVAT"),
):
    tasks = []
    error_msg = None
    try:
        tasks = get_project_tasks_summary(project_id)
    except Exception as exc:
        error_msg = str(exc)

    return templates.TemplateResponse(
        request=request,
        name="dataset_tools/templates/_tasks_table.html",
        context={
            "project_id": project_id,
            "tasks": tasks,
            "error_msg": error_msg,
        },
    )


def _normalize_clone_analysis(raw: dict, task_ids: List[int]) -> dict:
    """Normaliza o retorno de analyze_dataset_service para o template de clonagem."""
    total_frames = int(raw.get("total_frames") if raw.get("total_frames") is not None else raw.get("total_images", 0))
    annotated_images = int(raw.get("annotated_images", 0) or 0)
    empty_images = int(raw.get("empty_images") if raw.get("empty_images") is not None else max(0, total_frames - annotated_images))
    rectangles = int(raw.get("rectangles", 0) or 0)
    polygons = int(raw.get("polygons", 0) or 0)

    classes = raw.get("classes")
    if classes is None:
        labels_dict = raw.get("labels") or {}
        classes = [
            {"name": str(name), "count": int(cnt)}
            for name, cnt in sorted(labels_dict.items(), key=lambda x: (-int(x[1]), str(x[0]).lower()))
        ]

    total_shapes = raw.get("total_shapes")
    if total_shapes is None:
        total_shapes = sum(int(c.get("count", 0)) for c in classes) or (rectangles + polygons)

    return {
        "total_frames": total_frames,
        "annotated_images": annotated_images,
        "empty_images": empty_images,
        "rectangles": rectangles,
        "polygons": polygons,
        "total_shapes": int(total_shapes),
        "classes": classes,
        "sample_task_id": raw.get("sample_task_id") or (task_ids[0] if task_ids else None),
    }


@router.post("/analyze", response_class=HTMLResponse)
def analyze_for_clone(request: Request, req: AnalyzeCloneRequest):
    if not req.task_ids:
        raise HTTPException(status_code=400, detail="Selecione pelo menos uma task origem.")

    try:
        raw_analysis = analyze_dataset_service(req.project_id, req.task_ids)
        analysis = _normalize_clone_analysis(raw_analysis, req.task_ids)
        projects = list_projects()
        organizations = list_organizations()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Falha ao analisar dataset no CVAT: {exc}")

    source_project_name = f"Projeto #{req.project_id}"
    for proj in projects:
        if int(proj.get("id", -1)) == int(req.project_id):
            source_project_name = str(proj.get("name") or source_project_name)
            break

    return templates.TemplateResponse(
        request=request,
        name="dataset_tools/templates/_clone_config_card.html",
        context={
            "project_id": req.project_id,
            "source_project_name": source_project_name,
            "task_ids": req.task_ids,
            "analysis": analysis,
            "projects": projects,
            "organizations": organizations,
        },
    )


@router.get("/task-frames")
def list_clone_task_frames_endpoint(project_id: int = Query(...), task_id: int = Query(...)):
    try:
        return {"success": True, "frames": list_clone_task_frames(project_id, task_id)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/preview")
def preview_clone_task_frame_endpoint(req: ClonePreviewRequest):
    try:
        return preview_clone_task_frame(req.project_id, req.task_id, req.frame_index, req.treatment)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/start", response_class=JSONResponse)
def start_clone_job(req: StartCloneProjectRequest):
    try:
        job = start_clone_project_job(req)
        return {
            "status": "queued",
            "job_id": job.id,
            "redirect_url": f"/jobs?job_id={job.id}",
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
