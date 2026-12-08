from __future__ import annotations

import json
import os
from typing import Optional
from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.core.acquisition_manager import (
    acquisition_manager,
    delete_camera_url,
    delete_saved_acquisition_config,
    extract_camera_name_from_url,
    format_saved_camera_item,
    get_saved_acquisition_config,
    get_saved_acquisition_configs,
    get_saved_camera_urls,
)
from app.core.config import Settings
from app.core.cvat import get_project_tasks_summary, list_organizations, list_projects
from app.core.templates import templates
from app.frameworks.yolo.trainer import list_available_models
from app.modules.acquisition.schemas import (
    CreateWorkerRequest,
    SaveAcquisitionConfigRequest,
    TestSnapshotRequest,
)
from app.modules.acquisition.service import (
    control_worker_service,
    create_worker_service,
    delete_worker_service,
    get_filter_model_labels_service,
    list_active_workers_service,
    save_acquisition_config_service,
    test_camera_snapshot_service,
)
from app.modules.training.service import (
    group_models_by_project,
    get_training_sample_frame_service,
    list_trained_models_service,
)

router = APIRouter(prefix="/acquisition", tags=["Acquisition"])


@router.get("", response_class=HTMLResponse)
async def acquisition_index():
    return RedirectResponse(url="/acquisition/digifort")


@router.get("/digifort", response_class=HTMLResponse)
async def digifort_wizard_page(
    request: Request,
    config_id: Optional[str] = Query(None),
    worker_id: Optional[str] = Query(None),
):
    """Página do fluxo guiado passo a passo para configuração de câmera Digifort."""
    try:
        projects = list_projects()
        organizations = list_organizations()
        error = None
    except Exception as exc:
        projects = []
        organizations = []
        error = f"Não foi possível carregar projetos do CVAT: {str(exc)}"

    settings = Settings.load()
    default_org = os.getenv("CVAT_ORGANIZATION", "")
    saved_urls = get_saved_camera_urls()
    saved_cameras = [format_saved_camera_item(u) for u in saved_urls]
    saved_configs = get_saved_acquisition_configs()
    try:
        trained_models = list_trained_models_service()
        filter_models = [m for m in trained_models if m.get("has_weights")]
        if not filter_models:
            filter_models = list_available_models()
        filter_models_by_project = group_models_by_project(filter_models)
    except Exception:
        filter_models = []
        filter_models_by_project = {}

    initial_config = None
    if config_id:
        initial_config = get_saved_acquisition_config(config_id)
    elif worker_id:
        w = acquisition_manager.get_worker(worker_id)
        if w:
            wd = w.to_dict()
            wd["project_mode"] = "existing" if wd.get("cvat_project_id") else "new"
            initial_config = wd

    return templates.TemplateResponse(
        request=request,
        name="acquisition/templates/digifort.html",
        context={
            "active_tab": "acquisition",
            "active_source": "digifort",
            "active_subtab": "new",
            "projects": projects,
            "organizations": organizations,
            "error": error,
            "default_org": default_org,
            "cvat_host": settings.host,
            "saved_urls": saved_urls,
            "saved_cameras": saved_cameras,
            "saved_configs": saved_configs,
            "initial_config": initial_config,
            "filter_models": filter_models,
            "filter_models_by_project": filter_models_by_project,
        },
    )


@router.get("/model-labels")
async def get_model_labels_endpoint(model_checkpoint: str = Query(...)):
    """Retorna as labels cadastradas de um modelo treinado para seleção na etapa Filtro IA."""
    try:
        info = get_filter_model_labels_service(model_checkpoint)
        return JSONResponse({"success": True, **info})
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Não foi possível carregar labels do modelo: {exc}")


@router.get("/project-tasks")
async def acquisition_project_tasks(project_id: int = Query(...)):
    """Lista tasks e contagens para selecionar um frame de referência do projeto CVAT."""
    try:
        tasks = get_project_tasks_summary(project_id)
        return JSONResponse({"success": True, "tasks": [
            {"id": int(task["id"]), "name": str(task["name"]), "images_count": int(task.get("images_count", 0))}
            for task in tasks if int(task.get("images_count", 0)) > 0
        ]})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Não foi possível listar as tasks do projeto: {exc}")


@router.get("/project-frame")
async def acquisition_project_frame(
    project_id: int = Query(...),
    task_id: int = Query(...),
    frame_index: int = Query(0, ge=0),
):
    """Retorna um frame de referência, contando apenas imagens ativas da task."""
    try:
        result = get_training_sample_frame_service(project_id, [], task_id=task_id, frame_index=frame_index)
        if not result.get("success"):
            raise HTTPException(status_code=404, detail=result.get("error", "Frame não encontrado."))
        return JSONResponse(result)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Não foi possível carregar o frame do projeto: {exc}")


@router.get("/saved-urls")
async def list_saved_urls_endpoint():
    """Retorna lista de URLs de câmeras salvas no histórico com rótulos formatados."""
    urls = get_saved_camera_urls()
    cameras = [format_saved_camera_item(u) for u in urls]
    return JSONResponse({"urls": urls, "cameras": cameras})


@router.delete("/saved-urls")
async def delete_saved_url_endpoint(url: str = Query(...)):
    """Remove uma URL do histórico de câmeras."""
    ok = delete_camera_url(url)
    urls = get_saved_camera_urls()
    cameras = [format_saved_camera_item(u) for u in urls]
    return JSONResponse({"success": ok, "urls": urls, "cameras": cameras})


@router.get("/saved-configs")
async def list_saved_configs_endpoint():
    """Retorna todas as configurações completas de coleta salvas."""
    return JSONResponse({"configs": get_saved_acquisition_configs()})


@router.post("/saved-configs")
async def save_config_endpoint(req: SaveAcquisitionConfigRequest):
    """Salva ou atualiza uma configuração completa de coleta (Etapas 1 a 4)."""
    saved = save_acquisition_config_service(req)
    return JSONResponse(
        {
            "success": True,
            "config": saved,
            "configs": get_saved_acquisition_configs(),
        }
    )


@router.delete("/saved-configs/{config_id}")
async def delete_saved_config_endpoint(config_id: str):
    """Exclui uma configuração completa salva."""
    ok = delete_saved_acquisition_config(config_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Configuração salva não encontrada.")
    return JSONResponse({"success": True, "configs": get_saved_acquisition_configs()})


@router.get("/workers", response_class=HTMLResponse)
async def workers_dashboard_page(request: Request):
    """Painel de monitoramento de todos os workers de aquisição ativos."""
    workers = list_active_workers_service()
    return templates.TemplateResponse(
        request=request,
        name="acquisition/templates/workers.html",
        context={
            "active_tab": "acquisition",
            "active_source": "digifort",
            "active_subtab": "workers",
            "workers": workers,
        },
    )


@router.get("/workers/cards", response_class=HTMLResponse)
async def workers_cards_fragment(request: Request):
    """Fragmento HTMX para auto-refresh da lista de cards de workers a cada 3s."""
    workers = list_active_workers_service()
    return templates.TemplateResponse(
        request=request,
        name="acquisition/templates/_workers_cards.html",
        context={"workers": workers},
    )


@router.post("/test-snapshot")
async def test_snapshot_endpoint(request: Request):
    """Testa a conexão e captura um snapshot para preview em tempo real."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        req = TestSnapshotRequest(**body)
    else:
        form = await request.form()
        req = TestSnapshotRequest(
            direct_url=form.get("direct_url") or form.get("snapshot_url"),
            snapshot_url=form.get("snapshot_url", ""),
            digifort_host=form.get("digifort_host"),
            digifort_port=int(form.get("digifort_port") or 8601),
            camera_name=form.get("camera_name"),
            username=form.get("username", ""),
            password=form.get("password", ""),
            use_rtsp=form.get("use_rtsp") in {"true", "1", "on"},
        )

    res = test_camera_snapshot_service(req)
    return JSONResponse(res)


@router.post("/workers")
async def create_worker_endpoint(request: Request):
    """Cria um novo worker de aquisição e inicia a coleta/envio ao CVAT."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        req = CreateWorkerRequest(**body)
    else:
        form = await request.form()
        project_id = form.get("cvat_project_id")
        direct_url = form.get("direct_url") or form.get("snapshot_url") or ""
        pan_val = form.get("ptz_pan")
        tilt_val = form.get("ptz_tilt")
        zoom_val = form.get("ptz_zoom")
        preset_val = form.get("ptz_preset")

        presets_raw = form.getlist("selected_presets")
        selected_presets: list[int] = []
        for p in presets_raw:
            try:
                for sub in str(p).split(","):
                    if sub.strip().isdigit():
                        selected_presets.append(int(sub.strip()))
            except Exception:
                pass

        ptz_mode = str(form.get("ptz_mode") or "any")
        capture_mode = str(form.get("capture_mode") or "live")
        interval_mode_raw = str(form.get("interval_mode") or "fixed").strip().lower()
        interval_mode = interval_mode_raw if interval_mode_raw in {"fixed", "clock_aligned"} else "fixed"
        clock_min_raw = form.get("clock_minutes")
        clock_sec_raw = form.get("clock_seconds")
        clock_minutes = max(1, min(60, int(clock_min_raw))) if clock_min_raw and str(clock_min_raw).strip().isdigit() else None
        clock_seconds = max(1, min(60, int(clock_sec_raw))) if clock_sec_raw and str(clock_sec_raw).strip().isdigit() else None
        start_date = form.get("start_date") or None
        end_date = form.get("end_date") or None
        sync_pipeline = str(form.get("sync_pipeline", "")).lower() in {"true", "1", "on"}
        task_prefix = (form.get("task_prefix") or "").strip()

        def _opt_int(val: Any, min_val: int = 0) -> Optional[int]:
            if val is None or str(val).strip() == "":
                return None
            try:
                parsed = int(float(str(val).strip()))
                return max(min_val, parsed)
            except Exception:
                return None

        crop_enabled = str(form.get("crop_enabled", "")).lower() in {"true", "1", "on"}
        crop_x = _opt_int(form.get("crop_x"), 0)
        crop_y = _opt_int(form.get("crop_y"), 0)
        crop_width = _opt_int(form.get("crop_width"), 1)
        crop_height = _opt_int(form.get("crop_height"), 1)

        model_filter_enabled = str(form.get("model_filter_enabled", "")).lower() in {"true", "1", "on"}
        filter_model_checkpoint = (form.get("filter_model_checkpoint") or "").strip() or None
        filter_labels_raw = form.getlist("filter_labels")
        filter_labels: list[str] = []
        for item in filter_labels_raw:
            for part in str(item).split(","):
                clean = part.strip()
                if clean and clean not in filter_labels:
                    filter_labels.append(clean)
        try:
            filter_conf_raw = form.get("filter_confidence")
            filter_confidence = max(0.01, min(1.0, float(filter_conf_raw))) if filter_conf_raw not in (None, "") else 0.50
        except Exception:
            filter_confidence = 0.50
        filter_rois = []
        try:
            raw_rois = json.loads(str(form.get("filter_rois") or "[]"))
            if isinstance(raw_rois, list):
                for box in raw_rois:
                    vals = [float(v) for v in box]
                    if len(vals) == 4 and all(0 <= v <= 1 for v in vals) and vals[0] < vals[2] and vals[1] < vals[3]:
                        filter_rois.append(vals)
        except (TypeError, ValueError, json.JSONDecodeError):
            filter_rois = []
        filter_roi = filter_rois[0] if len(filter_rois) == 1 else None
        if not filter_rois:
            try:
                legacy_roi = [float(v) for v in str(form.get("filter_roi") or "").split(",")]
                if len(legacy_roi) == 4 and all(0 <= v <= 1 for v in legacy_roi) and legacy_roi[0] < legacy_roi[2] and legacy_roi[1] < legacy_roi[3]:
                    filter_roi, filter_rois = legacy_roi, [legacy_roi]
            except (TypeError, ValueError):
                pass

        cam_name = (form.get("camera_name") or "").strip()
        if not cam_name or cam_name == "camera_01":
            auto_cam = extract_camera_name_from_url(direct_url)
            if auto_cam:
                cam_name = auto_cam
            elif form.get("cvat_project_name"):
                cam_name = form.get("cvat_project_name")
            else:
                cam_name = "camera_01"

        req = CreateWorkerRequest(
            camera_name=cam_name,
            source_type=form.get("source_type", "digifort"),
            direct_url=direct_url,
            snapshot_url=form.get("snapshot_url", direct_url),
            digifort_host=form.get("digifort_host", ""),
            digifort_port=int(form.get("digifort_port") or 8601),
            username=form.get("username", ""),
            password=form.get("password", ""),
            use_rtsp=form.get("use_rtsp") in {"true", "1", "on"},
            cvat_project_id=int(project_id) if project_id and project_id.isdigit() else None,
            cvat_project_name=form.get("cvat_project_name", ""),
            cvat_organization=form.get("cvat_organization", ""),
            task_prefix=task_prefix,
            interval_seconds=float(form.get("interval_seconds") or 600.0),
            interval_mode=interval_mode,
            clock_minutes=clock_minutes,
            clock_seconds=clock_seconds,
            images_per_task=int(form.get("images_per_task") or 200),
            auto_remove=form.get("auto_remove") in {"true", "1", "on"},
            auto_start=True,
            ptz_pan=float(pan_val) if pan_val not in (None, "") else None,
            ptz_tilt=float(tilt_val) if tilt_val not in (None, "") else None,
            ptz_zoom=float(zoom_val) if zoom_val not in (None, "") else None,
            ptz_preset=str(preset_val) if preset_val not in (None, "") else None,
            ptz_mode=ptz_mode,
            selected_presets=selected_presets,
            capture_mode=capture_mode,
            start_date=start_date,
            end_date=end_date,
            crop_enabled=crop_enabled,
            crop_x=crop_x,
            crop_y=crop_y,
            crop_width=crop_width,
            crop_height=crop_height,
            model_filter_enabled=model_filter_enabled,
            filter_model_checkpoint=filter_model_checkpoint,
            filter_labels=filter_labels,
            filter_confidence=filter_confidence,
            filter_roi=filter_roi,
            filter_rois=filter_rois,
            saved_config_id=(form.get("saved_config_id") or "").strip() or None,
            saved_config_name=(form.get("saved_config_name") or "").strip() or None,
            sync_pipeline=sync_pipeline,
        )

    try:
        worker = create_worker_service(req)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Se chamada via formulário tradicional ou HTMX
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(url="/acquisition/workers", status_code=303)
    return JSONResponse(worker)


@router.post("/workers/{worker_id}/control")
async def control_worker_endpoint(worker_id: str, action: str = Query(...)):
    """Controla o ciclo de vida do worker (start, pause, resume, stop)."""
    ok = control_worker_service(worker_id, action)
    if not ok:
        raise HTTPException(status_code=400, detail="Ação inválida ou worker não encontrado.")
    return JSONResponse({"status": "success", "worker_id": worker_id, "action": action})


@router.delete("/workers/{worker_id}")
async def delete_worker_endpoint(worker_id: str, delete_images: bool = Query(True)):
    """Exclui o worker e remove todos os seus registros e imagens não enviadas do disco."""
    ok = delete_worker_service(worker_id, delete_images=delete_images)
    if not ok:
        raise HTTPException(status_code=404, detail="Worker não encontrado.")
    return JSONResponse({"status": "success", "worker_id": worker_id})
