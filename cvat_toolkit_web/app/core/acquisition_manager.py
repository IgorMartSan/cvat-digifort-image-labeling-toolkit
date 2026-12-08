from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

import httpx
from cvat_sdk import make_client
from cvat_sdk.core.proxies.tasks import ResourceType
from PIL import Image

from app.core.config import APP_ROOT, DATA_DIR, Settings

logger = logging.getLogger("cvat_toolkit.acquisition")

WORKERS_FILE = DATA_DIR / "acquisition_workers.json"
CAMERAS_DATA_DIR = DATA_DIR / "cameras"
CAMERA_URLS_HISTORY_FILE = DATA_DIR / "camera_urls_history.json"
ACQUISITION_CONFIGS_FILE = DATA_DIR / "acquisition_configs.json"
_SAVED_CONFIGS_LOCK = threading.RLock()
DEFAULT_RETRY_INTERVAL = 13.0
STAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"
DEFAULT_SEED_URL = "rtsp://ax12813:ims@2024@10.247.72.55/Interface/Cameras/Media?Camera=VO2C01"


def get_saved_camera_urls() -> List[str]:
    """Retorna lista de URLs de câmeras salvas no histórico, inicializando com seed se inexistente."""
    if not CAMERA_URLS_HISTORY_FILE.is_file():
        urls = [DEFAULT_SEED_URL]
        try:
            CAMERA_URLS_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            CAMERA_URLS_HISTORY_FILE.write_text(json.dumps(urls, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning(f"Não foi possível salvar seed de URLs: {exc}")
        return urls

    try:
        content = CAMERA_URLS_HISTORY_FILE.read_text(encoding="utf-8")
        data = json.loads(content)
        if isinstance(data, list):
            return [str(u).strip() for u in data if str(u).strip()]
    except Exception as exc:
        logger.error(f"Erro ao ler histórico de URLs de câmeras: {exc}")
    return []


def save_camera_url(url: str) -> None:
    """Adiciona uma URL ao início do histórico, evitando duplicatas."""
    clean = (url or "").strip()
    if not clean:
        return
    urls = get_saved_camera_urls()
    urls = [u for u in urls if u != clean]
    urls.insert(0, clean)
    urls = urls[:50]
    try:
        CAMERA_URLS_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        CAMERA_URLS_HISTORY_FILE.write_text(json.dumps(urls, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.error(f"Erro ao salvar URL no histórico: {exc}")


def delete_camera_url(url: str) -> bool:
    """Remove uma URL do histórico."""
    clean = (url or "").strip()
    urls = get_saved_camera_urls()
    if clean in urls:
        urls.remove(clean)
        try:
            CAMERA_URLS_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            CAMERA_URLS_HISTORY_FILE.write_text(json.dumps(urls, indent=2), encoding="utf-8")
            return True
        except Exception as exc:
            logger.error(f"Erro ao excluir URL do histórico: {exc}")
    return False


def _read_saved_acquisition_configs_unlocked() -> List[Dict[str, Any]]:
    if not ACQUISITION_CONFIGS_FILE.is_file():
        return []
    try:
        data = json.loads(ACQUISITION_CONFIGS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict) and item.get("id")]
    except Exception as exc:
        logger.error(f"Erro ao ler configurações salvas de aquisição: {exc}")
    return []


def _write_saved_acquisition_configs_unlocked(items: List[Dict[str, Any]]) -> None:
    ACQUISITION_CONFIGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ACQUISITION_CONFIGS_FILE.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(ACQUISITION_CONFIGS_FILE)


def get_saved_acquisition_configs() -> List[Dict[str, Any]]:
    """Retorna todas as configurações completas de aquisição salvas (mais recentes primeiro)."""
    with _SAVED_CONFIGS_LOCK:
        return _read_saved_acquisition_configs_unlocked()


def get_saved_acquisition_config(config_id: str) -> Optional[Dict[str, Any]]:
    """Busca uma configuração salva pelo ID."""
    target = (config_id or "").strip()
    if not target:
        return None
    for item in get_saved_acquisition_configs():
        if item.get("id") == target:
            return item
    return None


def _default_profile_name(entry: Dict[str, Any]) -> str:
    cam = (entry.get("camera_name") or "Câmera").strip()
    proj = (entry.get("cvat_project_name") or "").strip()
    prefix = (entry.get("task_prefix") or "").strip()
    base = f"{cam} • {proj}" if proj else cam
    if prefix and prefix != proj and prefix != cam:
        base = f"{base} [{prefix}]"
    if entry.get("crop_enabled") and entry.get("crop_width") and entry.get("crop_height"):
        base = f"{base} ({entry['crop_width']}x{entry['crop_height']})"
    return base


def _normalize_saved_config_entry(
    payload: Dict[str, Any],
    profile_id: Optional[str] = None,
    profile_name: Optional[str] = None,
) -> Dict[str, Any]:
    import uuid

    cam_name = str(payload.get("camera_name") or "").strip()
    if not cam_name:
        cam_name = extract_camera_name_from_url(str(payload.get("snapshot_url") or payload.get("direct_url") or "")) or "camera_01"

    snap_url = str(payload.get("snapshot_url") or payload.get("direct_url") or "").strip()
    cvat_proj_id = payload.get("cvat_project_id")
    if isinstance(cvat_proj_id, str) and cvat_proj_id.isdigit():
        cvat_proj_id = int(cvat_proj_id)
    elif not isinstance(cvat_proj_id, int):
        cvat_proj_id = None

    proj_mode = str(payload.get("project_mode") or "").strip().lower()
    if proj_mode not in {"existing", "new"}:
        proj_mode = "existing" if cvat_proj_id is not None else "new"

    selected_presets: List[int] = []
    for val in payload.get("selected_presets") or []:
        try:
            selected_presets.append(int(val))
        except Exception:
            pass

    crop_enabled = bool(payload.get("crop_enabled"))
    crop_w = int(payload["crop_width"]) if payload.get("crop_width") not in (None, "") else None
    crop_h = int(payload["crop_height"]) if payload.get("crop_height") not in (None, "") else None
    crop_x = int(payload["crop_x"]) if payload.get("crop_x") not in (None, "") else None
    crop_y = int(payload["crop_y"]) if payload.get("crop_y") not in (None, "") else None
    if not crop_enabled:
        crop_x = crop_y = crop_w = crop_h = None

    model_filter_enabled = bool(payload.get("model_filter_enabled", False))
    filter_model_checkpoint = str(payload.get("filter_model_checkpoint") or "").strip() if model_filter_enabled else ""
    filter_labels: List[str] = []
    if model_filter_enabled:
        seen_lbls = set()
        for lbl in payload.get("filter_labels") or []:
            clean_lbl = str(lbl).strip()
            if clean_lbl and clean_lbl.casefold() not in seen_lbls:
                seen_lbls.add(clean_lbl.casefold())
                filter_labels.append(clean_lbl)
    try:
        filter_confidence = max(0.01, min(1.0, float(payload.get("filter_confidence") or 0.50)))
    except Exception:
        filter_confidence = 0.50
    filter_rois = payload.get("filter_rois") or []
    if not isinstance(filter_rois, list):
        filter_rois = []
    filter_rois = [box for box in filter_rois if isinstance(box, (list, tuple)) and len(box) == 4]
    legacy_roi = payload.get("filter_roi")
    if not filter_rois and isinstance(legacy_roi, (list, tuple)) and len(legacy_roi) == 4:
        filter_rois = [list(legacy_roi)]
    filter_roi = filter_rois[0] if len(filter_rois) == 1 else None

    entry: Dict[str, Any] = {
        "id": (profile_id or "").strip() or f"cfg_{uuid.uuid4().hex[:8]}",
        "profile_name": "",
        "updated_at": datetime.now().isoformat(),
        # Etapa 1: Destino CVAT
        "project_mode": proj_mode,
        "cvat_project_id": cvat_proj_id,
        "cvat_project_name": str(payload.get("cvat_project_name") or "").strip(),
        "cvat_organization": str(payload.get("cvat_organization") or "").strip(),
        "task_prefix": str(payload.get("task_prefix") or "").strip(),
        # Etapa 2: Conexão Câmera
        "camera_name": cam_name,
        "source_type": str(payload.get("source_type") or ("rtsp" if snap_url.lower().startswith("rtsp://") else "digifort")),
        "digifort_host": str(payload.get("digifort_host") or "").strip(),
        "digifort_port": int(payload.get("digifort_port") or 8601),
        "snapshot_url": snap_url,
        "use_rtsp": bool(payload.get("use_rtsp")) or snap_url.lower().startswith("rtsp://"),
        "ptz_pan": payload.get("ptz_pan"),
        "ptz_tilt": payload.get("ptz_tilt"),
        "ptz_zoom": payload.get("ptz_zoom"),
        "ptz_preset": payload.get("ptz_preset"),
        # Etapa 3: Tratamento
        "crop_enabled": crop_enabled,
        "crop_x": crop_x,
        "crop_y": crop_y,
        "crop_width": crop_w,
        "crop_height": crop_h,
        # Etapa 4: Filtro por Modelo (IA)
        "model_filter_enabled": model_filter_enabled,
        "filter_model_checkpoint": filter_model_checkpoint,
        "filter_labels": filter_labels,
        "filter_confidence": filter_confidence,
        "filter_roi": filter_roi,
        "filter_rois": filter_rois,
        # Etapa 5: Lote & Coleta
        "capture_mode": "history" if payload.get("capture_mode") == "history" else "live",
        "start_date": payload.get("start_date") or None,
        "end_date": payload.get("end_date") or None,
        "interval_seconds": max(float(payload.get("interval_seconds") or 600.0), 1.0),
        "interval_mode": "clock_aligned" if payload.get("interval_mode") == "clock_aligned" else "fixed",
        "clock_minutes": int(payload["clock_minutes"]) if payload.get("clock_minutes") not in (None, "") else None,
        "clock_seconds": int(payload["clock_seconds"]) if payload.get("clock_seconds") not in (None, "") else None,
        "images_per_task": max(int(payload.get("images_per_task") or 200), 1),
        "auto_remove": bool(payload.get("auto_remove", True)),
        "ptz_mode": "presets" if payload.get("ptz_mode") == "presets" else "any",
        "selected_presets": selected_presets,
    }
    clean_name = (profile_name or payload.get("profile_name") or "").strip()
    entry["profile_name"] = clean_name or _default_profile_name(entry)
    return entry


def save_acquisition_config(
    payload: Dict[str, Any],
    profile_id: Optional[str] = None,
    profile_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Salva ou atualiza uma configuração completa (Etapas 1 a 4) em acquisition_configs.json."""
    with _SAVED_CONFIGS_LOCK:
        items = _read_saved_acquisition_configs_unlocked()
        req_id = (profile_id or payload.get("id") or "").strip()

        existing_idx = None
        if req_id:
            for idx, it in enumerate(items):
                if it.get("id") == req_id:
                    existing_idx = idx
                    break
        else:
            cam_key = str(payload.get("camera_name") or "").strip().casefold()
            proj_key = str(payload.get("cvat_project_name") or "").strip().casefold()
            prefix_key = str(payload.get("task_prefix") or "").strip().casefold()
            for idx, it in enumerate(items):
                if (
                    str(it.get("camera_name") or "").strip().casefold() == cam_key
                    and str(it.get("cvat_project_name") or "").strip().casefold() == proj_key
                    and str(it.get("task_prefix") or "").strip().casefold() == prefix_key
                ):
                    existing_idx = idx
                    req_id = it.get("id")
                    break

        prev = items[existing_idx] if existing_idx is not None else None
        chosen_name = (profile_name or payload.get("profile_name") or "").strip()
        if not chosen_name and prev and not payload.get("auto_rename"):
            # Preserva nome personalizado anterior se o usuário só alterou parâmetros internos
            chosen_name = prev.get("profile_name") or ""

        entry = _normalize_saved_config_entry(payload, profile_id=req_id or None, profile_name=chosen_name)
        if existing_idx is not None:
            items.pop(existing_idx)
        items.insert(0, entry)
        items = items[:50]
        try:
            _write_saved_acquisition_configs_unlocked(items)
        except Exception as exc:
            logger.error(f"Erro ao salvar configuração de aquisição: {exc}")
        return entry


def delete_saved_acquisition_config(config_id: str) -> bool:
    """Remove uma configuração salva pelo ID."""
    target = (config_id or "").strip()
    if not target:
        return False
    with _SAVED_CONFIGS_LOCK:
        items = _read_saved_acquisition_configs_unlocked()
        filtered = [it for it in items if it.get("id") != target]
        if len(filtered) == len(items):
            return False
        try:
            _write_saved_acquisition_configs_unlocked(filtered)
            return True
        except Exception as exc:
            logger.error(f"Erro ao excluir configuração salva de aquisição: {exc}")
            return False


def extract_camera_name_from_url(url: str) -> Optional[str]:
    """Extrai automaticamente o identificador da câmera da query string (?Camera=...) ou do path."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for key in ("Camera", "camera", "cam", "Cam"):
            if key in qs and qs[key]:
                return qs[key][0].strip()
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            last = parts[-1]
            if last.lower() not in {"media", "getsnapshot", "snapshot", "live", "mjpeg", "video"}:
                return last
    except Exception:
        pass
    return None


def format_saved_camera_item(url: str) -> Dict[str, Any]:
    """Formata os dados de uma URL salva no histórico para exibição limpa em dropdowns."""
    clean_url = (url or "").strip()
    is_rtsp = clean_url.lower().startswith("rtsp://")
    proto = "RTSP" if is_rtsp else "HTTP"
    cam_name = extract_camera_name_from_url(clean_url) or "Câmera"
    host = ""
    try:
        parsed = urlparse(clean_url.replace("rtsp://", "http://"))
        host = parsed.hostname or ""
    except Exception:
        pass
    label = f"{cam_name} • {host} ({proto})" if host else f"{cam_name} ({proto})"
    return {
        "url": clean_url,
        "name": cam_name,
        "host": host,
        "protocol": proto,
        "label": label,
    }


def build_digifort_http_url(
    host: str,
    camera: str,
    port: int = 8601,
    username: str = "",
    password: str = "",
    width: int = 1920,
    height: int = 1080,
    quality: int = 100,
) -> str:
    """Monta a URL HTTP padronizada da API do Digifort para captura de snapshots."""
    clean_host = host.strip()
    if not clean_host.startswith(("http://", "https://")):
        clean_host = f"http://{clean_host}"

    parsed = urlparse(clean_host)
    scheme = parsed.scheme
    netloc = parsed.netloc

    # Adiciona ou substitui porta se informada e ainda nao constar no netloc
    if ":" not in netloc and port:
        netloc = f"{netloc}:{port}"

    # Monta URL com credenciais embutidas se fornecidas
    auth_prefix = ""
    if username:
        user_enc = quote(username, safe="")
        pass_enc = quote(password, safe="") if password else ""
        auth_prefix = f"{user_enc}:{pass_enc}@"
        # Remove credenciais pre-existentes do netloc para nao duplicar
        if "@" in netloc:
            netloc = netloc.split("@", 1)[1]
        netloc = f"{auth_prefix}{netloc}"

    cam_param = quote(camera, safe="")
    return (
        f"{scheme}://{netloc}/Interface/Cameras/GetSnapshot"
        f"?Camera={cam_param}&Profile=Recording&Width={width}&Height={height}&KeepAspectRatio=TRUE&Quality={quality}"
    )


def fetch_digifort_camera_telemetry(
    url: str,
    camera_name: Optional[str] = None,
    timeout: float = 4.0,
) -> Dict[str, Any]:
    """Consulta o status e telemetria PTZ (Pan, Tilt, Zoom, Presets) da câmera na API HTTP do Digifort."""
    telemetry: Dict[str, Any] = {
        "available": False,
        "ptz_supported": False,
        "ptz_initialized": False,
        "pan": None,
        "tilt": None,
        "zoom": None,
        "current_preset": None,
        "current_preset_name": None,
        "presets": [],
        "active": None,
        "working": None,
        "in_use": False,
        "in_use_user": None,
        "error": None,
    }

    if not url:
        return telemetry

    try:
        clean = (url or "").strip()
        parsed = urlparse(clean.replace("rtsp://", "http://"))
        host = parsed.hostname
        if not host:
            return telemetry

        port = parsed.port or 8601
        cam = camera_name or extract_camera_name_from_url(clean) or ""
        auth = (parsed.username, parsed.password) if parsed.username else None

        with httpx.Client(timeout=timeout, verify=False) as client:
            # 1. Consulta PTZ Status
            try:
                ptz_url = f"http://{host}:{port}/Interface/Cameras/PTZ/GetStatus"
                params = {"Cameras": cam, "ResponseFormat": "JSON"} if cam else {"ResponseFormat": "JSON"}
                ptz_resp = client.get(ptz_url, params=params, auth=auth)
                if getattr(ptz_resp, "status_code", None) == 200:
                    data = ptz_resp.json()
                    if isinstance(data, dict):
                        ptz_list = data.get("Response", {}).get("Data", {}).get("PTZStatus", [])
                        if ptz_list and isinstance(ptz_list, list) and isinstance(ptz_list[0], dict):
                            cam_ptz = ptz_list[0]
                            pos = cam_ptz.get("CurrentPosition", {})
                            usage = cam_ptz.get("Usage", {})
                            telemetry["available"] = True
                            telemetry["ptz_supported"] = bool(pos.get("Supported"))
                            telemetry["ptz_initialized"] = bool(pos.get("Initialized"))
                            telemetry["pan"] = pos.get("Pan")
                            telemetry["tilt"] = pos.get("Tilt")
                            telemetry["zoom"] = pos.get("Zoom")
                            telemetry["current_preset"] = cam_ptz.get("CurrentPreset")
                            telemetry["in_use"] = bool(usage.get("InUse"))
                            telemetry["in_use_user"] = usage.get("User")
            except Exception as e:
                telemetry["error"] = f"PTZ query: {e}"

            # 2. Consulta Status Geral da Câmera (Active, Working)
            try:
                cam_url = f"http://{host}:{port}/Interface/Cameras/GetStatus"
                params = {"Cameras": cam, "ResponseFormat": "JSON"} if cam else {"ResponseFormat": "JSON"}
                cam_resp = client.get(cam_url, params=params, auth=auth)
                if getattr(cam_resp, "status_code", None) == 200:
                    data = cam_resp.json()
                    if isinstance(data, dict):
                        cams = data.get("Response", {}).get("Data", {}).get("Cameras", [])
                        if cams and isinstance(cams, list) and isinstance(cams[0], dict):
                            c_info = cams[0]
                            telemetry["available"] = True
                            telemetry["active"] = c_info.get("Active")
                            telemetry["working"] = c_info.get("Working")
            except Exception:
                pass

            # 3. Se houver PTZ e preset ativo, consulta lista de Presets para pegar o nome
            if telemetry.get("ptz_supported") and cam:
                try:
                    presets_url = f"http://{host}:{port}/Interface/Cameras/PTZ/GetPresets"
                    presets_resp = client.get(presets_url, params={"Camera": cam, "ResponseFormat": "JSON"}, auth=auth)
                    if getattr(presets_resp, "status_code", None) == 200:
                        p_data = presets_resp.json()
                        if isinstance(p_data, dict):
                            raw_presets = p_data.get("Response", {}).get("Data", {}).get("Presets", [])
                            if isinstance(raw_presets, list):
                                valid_presets = [
                                    {"id": p.get("ID"), "name": p.get("Description") or f"Preset {p.get('ID')}"}
                                    for p in raw_presets
                                    if isinstance(p, dict) and p.get("ID") is not None
                                ]
                                telemetry["presets"] = valid_presets
                                curr_id = telemetry.get("current_preset")
                                if curr_id is not None and curr_id >= 0:
                                    for p in valid_presets:
                                        if p["id"] == curr_id:
                                            telemetry["current_preset_name"] = p["name"]
                                            break
                except Exception:
                    pass

    except Exception as exc:
        logger.debug(f"Erro ao buscar telemetria Digifort: {exc}")
        telemetry["error"] = str(exc)

    return telemetry


def format_position_tag(telemetry: Optional[Dict[str, Any]]) -> str:
    """
    Gera sufixo de identificação da posição/preset da câmera para o nome do arquivo da imagem.
    Coloca o ID e o Nome do posicionamento após a data:
    - Se houver preset ativo com nome: _Preset-{ID}_{Nome} (ex: _Preset-1_Medicao)
    - Se houver preset ativo sem nome: _Preset-{ID} (ex: _Preset-1)
    - Se for câmera PTZ sem preset, mas com coordenadas: _Pan41_Tilt39_Zoom46
    - Se câmera fixa ou sem telemetria: string vazia
    """
    if not telemetry or not telemetry.get("available"):
        return ""

    preset = telemetry.get("current_preset")
    preset_name = telemetry.get("current_preset_name")

    # 1. Se houver preset ativo (>= 0)
    if preset is not None and preset >= 0:
        clean_name = ""
        if preset_name:
            import unicodedata
            nfkd = unicodedata.normalize("NFKD", str(preset_name))
            ascii_name = nfkd.encode("ASCII", "ignore").decode("ASCII")
            clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", ascii_name.replace(" ", "-"))

        if clean_name:
            return f"_Preset-{preset}_{clean_name}"
        return f"_Preset-{preset}"

    # 2. Se for câmera PTZ sem preset ativo, mas com coordenadas Pan/Tilt/Zoom
    if telemetry.get("ptz_supported"):
        pan = telemetry.get("pan")
        tilt = telemetry.get("tilt")
        zoom = telemetry.get("zoom")
        parts = []
        if pan is not None:
            parts.append(f"Pan{round(pan)}")
        if tilt is not None:
            parts.append(f"Tilt{round(tilt)}")
        if zoom is not None:
            parts.append(f"Zoom{round(zoom)}")
        if parts:
            return "_" + "_".join(parts)

    return ""


def test_snapshot_capture(
    url: str,
    timeout: float = 8.0,
    use_rtsp: bool = False,
    camera_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Testa captura de snapshot em memoria para preview visual instantaneo e le telemetria/PTZ."""
    clean_url = (url or "").strip()
    if not clean_url:
        return {"success": False, "error": "URL da câmera não informada."}

    is_rtsp = use_rtsp or clean_url.lower().startswith("rtsp://")
    extracted_cam = camera_name or extract_camera_name_from_url(clean_url)

    if is_rtsp:
        import cv2
        cap = None
        try:
            cap = cv2.VideoCapture(clean_url)
            if not cap.isOpened():
                return {"success": False, "error": "Não foi possível abrir o stream RTSP. Verifique endereço e credenciais."}
            ret, frame = cap.read()
            if not ret or frame is None:
                return {"success": False, "error": "Falha ao ler frame do stream RTSP da câmera."}
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
            if not ok:
                return {"success": False, "error": "Falha na codificação JPEG do frame."}
            b64_data = base64.b64encode(buf.tobytes()).decode("utf-8")
            h, w = frame.shape[:2]

            # Salva no histórico automaticamente em caso de sucesso
            save_camera_url(clean_url)

            # Busca telemetria / posicionamento PTZ
            telemetry = fetch_digifort_camera_telemetry(clean_url, camera_name=extracted_cam)

            return {
                "success": True,
                "preview_base64": f"data:image/jpeg;base64,{b64_data}",
                "width": w,
                "height": h,
                "size_kb": round(len(buf) / 1024, 1),
                "protocol": "RTSP",
                "extracted_camera": extracted_cam,
                "camera_info": telemetry,
            }
        except Exception as exc:
            return {"success": False, "error": f"Erro RTSP: {str(exc)}"}
        finally:
            if cap is not None:
                cap.release()

    # Captura HTTP Digifort
    try:
        with httpx.Client(timeout=timeout, verify=False) as client:
            resp = client.get(clean_url)
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            if not resp.content or ("image" not in content_type and "octet-stream" not in content_type):
                return {
                    "success": False,
                    "error": f"A resposta do Digifort não é uma imagem válida (Content-Type: {content_type}).",
                }
            b64_data = base64.b64encode(resp.content).decode("utf-8")
            img_w, img_h = None, None
            try:
                with Image.open(io.BytesIO(resp.content)) as im:
                    img_w, img_h = im.size
            except Exception:
                pass

            # Salva no histórico automaticamente em caso de sucesso
            save_camera_url(clean_url)

            # Busca telemetria / posicionamento PTZ
            telemetry = fetch_digifort_camera_telemetry(clean_url, camera_name=extracted_cam)

            return {
                "success": True,
                "preview_base64": f"data:image/jpeg;base64,{b64_data}",
                "width": img_w,
                "height": img_h,
                "size_kb": round(len(resp.content) / 1024, 1),
                "protocol": "HTTP Snapshot",
                "extracted_camera": extracted_cam,
                "camera_info": telemetry,
            }
    except Exception as exc:
        return {"success": False, "error": f"Erro de conexão com Digifort: {str(exc)}"}


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}


def is_valid_image_bytes(data: bytes) -> bool:
    """Verifica se os bytes formam uma imagem decodificável e não vazia."""
    if not data:
        return False
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            return img.width > 0 and img.height > 0
    except Exception:
        return False


def is_valid_image_file(path: Path) -> bool:
    """Verifica se o arquivo no disco existe, não está vazio e é uma imagem íntegra."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        with Image.open(path) as img:
            img.load()
            return img.width > 0 and img.height > 0
    except Exception:
        return False


def crop_and_prepare_image_bytes(
    data: bytes,
    crop_box: Optional[Tuple[int, int, int, int]] = None,
) -> Optional[bytes]:
    """Valida a imagem e aplica recorte (x, y, width, height) quando configurado."""
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            if img.width <= 0 or img.height <= 0:
                return None

            if crop_box is None:
                return data

            req_x, req_y, req_w, req_h = crop_box
            if req_w <= 0 or req_h <= 0:
                return data

            img_w, img_h = img.size
            x1 = max(0, min(int(req_x), max(0, img_w - int(req_w))))
            y1 = max(0, min(int(req_y), max(0, img_h - int(req_h))))
            x2 = min(img_w, x1 + int(req_w))
            y2 = min(img_h, y1 + int(req_h))
            if x2 <= x1 or y2 <= y1:
                return None

            cropped = img.crop((x1, y1, x2, y2))
            if cropped.mode not in ("RGB", "L"):
                cropped = cropped.convert("RGB")
            out_buf = io.BytesIO()
            cropped.save(out_buf, format="JPEG", quality=95)
            return out_buf.getvalue()
    except Exception:
        return None


def _write_atomic_bytes(target_path: Path, prepared: bytes) -> bool:
    """Grava bytes de imagem já validados atomicamente via arquivo temporário."""
    tmp_path = target_path.with_name(f".{target_path.name}.tmp")
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "wb") as fp:
            fp.write(prepared)
            fp.flush()
            os.fsync(fp.fileno())
        if not is_valid_image_file(tmp_path):
            return False
        os.replace(tmp_path, target_path)
        return True
    except Exception:
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


def atomic_save_image_bytes(
    target_path: Path,
    data: bytes,
    crop_box: Optional[Tuple[int, int, int, int]] = None,
) -> bool:
    """Valida, recorta (se configurado) e grava a imagem de forma atômica via arquivo temporário."""
    prepared = crop_and_prepare_image_bytes(data, crop_box=crop_box)
    if not prepared:
        return False
    return _write_atomic_bytes(target_path, prepared)


def _extract_rejected_image_paths(error_message: str, batch: List[Path]) -> List[Path]:
    """Identifica arquivos do lote citados em erros de parse/imagem inválida do CVAT."""
    if not error_message:
        return []
    lowered = error_message.lower()
    is_image_parse_error = (
        "invalidimageerror" in lowered
        or "failed to parse image" in lowered
        or "cannot identify image" in lowered
        or "truncated" in lowered
    )
    if not is_image_parse_error:
        return []
    return [p for p in batch if p.name in error_message]


def parse_digifort_api_error(content: bytes) -> Optional[Tuple[Optional[int], str]]:
    """Extrai código e mensagem de respostas de erro XML ou JSON da API HTTP do Digifort."""
    if not content:
        return None
    text = content.decode("utf-8", errors="replace").strip()
    if not text:
        return None

    if text.startswith("{"):
        try:
            payload = json.loads(text)
            resp_obj = payload.get("Response") if isinstance(payload, dict) else None
            if isinstance(resp_obj, dict) and ("Code" in resp_obj or "Message" in resp_obj):
                code_raw = resp_obj.get("Code")
                code = int(code_raw) if code_raw is not None and str(code_raw).lstrip("-").isdigit() else None
                msg = str(resp_obj.get("Message") or "").strip()
                return code, msg
        except Exception:
            pass

    if "<Response>" in text:
        code_match = re.search(r"<Code>\s*(-?\d+)\s*</Code>", text, re.IGNORECASE)
        msg_match = re.search(r"<Message>(.*?)</Message>", text, re.IGNORECASE | re.DOTALL)
        code = int(code_match.group(1)) if code_match else None
        msg = msg_match.group(1).strip() if msg_match else ""
        if code is not None or msg:
            return code, msg

    return None


def resolve_clock_multiples(
    interval_seconds: float,
    clock_minutes: Optional[int] = None,
    clock_seconds: Optional[int] = None,
) -> Tuple[int, int]:
    """Resolve (múltiplo_minutos, múltiplo_segundos) no intervalo 1..60."""
    step = max(float(interval_seconds), 1.0)
    if clock_minutes is not None:
        m_step = max(1, min(60, int(clock_minutes)))
    elif step >= 60.0:
        m_step = max(1, min(60, int(round(step / 60.0))))
    else:
        m_step = 1

    if clock_seconds is not None:
        s_step = max(1, min(60, int(clock_seconds)))
    elif clock_minutes is None and step < 60.0:
        s_step = max(1, min(60, int(round(step))))
    else:
        s_step = 60

    return m_step, s_step


def align_timestamp_to_clock(
    ts: float,
    interval_seconds: float,
    inclusive: bool = True,
    clock_minutes: Optional[int] = None,
    clock_seconds: Optional[int] = None,
) -> float:
    """Alinha um timestamp aos múltiplos exatos de minuto (1..60) e segundo (1..60) em cada hora.

    Exemplo:
    - clock_minutes=2, clock_seconds=60 -> minutos :00, :02, :04, ... sempre no segundo :00.
    - clock_minutes=2, clock_seconds=30 -> minutos :00, :02, :04, ... nos segundos :00 e :30.
    """
    m_step, s_step = resolve_clock_multiples(interval_seconds, clock_minutes, clock_seconds)
    valid_mins = [m for m in range(60) if m % m_step == 0]
    valid_secs = [s for s in range(60) if s % s_step == 0]

    dt = datetime.fromtimestamp(ts)
    hour_dt = dt.replace(minute=0, second=0, microsecond=0)
    eps = 1e-6

    for m in valid_mins:
        if m < dt.minute:
            continue
        for s in valid_secs:
            cand_ts = hour_dt.replace(minute=m, second=s).timestamp()
            if (inclusive and cand_ts >= ts - eps) or (not inclusive and cand_ts > ts + eps):
                return cand_ts

    return (hour_dt + timedelta(hours=1)).timestamp()


def advance_capture_cursor(
    current_ts: float,
    interval_seconds: float,
    interval_mode: str = "fixed",
    clock_minutes: Optional[int] = None,
    clock_seconds: Optional[int] = None,
) -> float:
    """Avança o cursor temporal respeitando o modo padrão ('fixed') ou múltiplos no relógio ('clock_aligned')."""
    step = max(float(interval_seconds), 1.0)
    if interval_mode == "clock_aligned":
        return align_timestamp_to_clock(
            current_ts,
            step,
            inclusive=False,
            clock_minutes=clock_minutes,
            clock_seconds=clock_seconds,
        )
    return current_ts + step


def estimate_capture_count(
    start_ts: float,
    end_ts: float,
    interval_seconds: float,
    interval_mode: str = "fixed",
    clock_minutes: Optional[int] = None,
    clock_seconds: Optional[int] = None,
) -> int:
    """Estima quantas capturas ocorrerão no intervalo [start_ts, end_ts) dado o modo escolhido."""
    step = max(float(interval_seconds), 1.0)
    if end_ts <= start_ts:
        return 0
    if interval_mode != "clock_aligned":
        return int(math.ceil((end_ts - start_ts) / step))

    m_step, s_step = resolve_clock_multiples(step, clock_minutes, clock_seconds)
    valid_mins = [m for m in range(60) if m % m_step == 0]
    valid_secs = [s for s in range(60) if s % s_step == 0]
    per_hour = len(valid_mins) * len(valid_secs)

    start_dt = datetime.fromtimestamp(start_ts)
    end_dt = datetime.fromtimestamp(end_ts)
    start_hour = start_dt.replace(minute=0, second=0, microsecond=0)
    end_hour = end_dt.replace(minute=0, second=0, microsecond=0)

    def _count_in_hour(hour_base: datetime, low_ts: float, high_ts: float) -> int:
        cnt = 0
        for m in valid_mins:
            for s in valid_secs:
                cand = hour_base.replace(minute=m, second=s).timestamp()
                if low_ts - 1e-6 <= cand < high_ts - 1e-6:
                    cnt += 1
        return cnt

    if start_hour == end_hour:
        return _count_in_hour(start_hour, start_ts, end_ts)

    next_hour = start_hour + timedelta(hours=1)
    first_hour_count = _count_in_hour(start_hour, start_ts, next_hour.timestamp())
    full_hours = max(0, int(round((end_hour - next_hour).total_seconds() / 3600.0)))
    last_hour_count = _count_in_hour(end_hour, end_hour.timestamp(), end_ts)
    return first_hour_count + (full_hours * per_hour) + last_hour_count


@dataclass
class AcquisitionWorkerConfig:
    id: str
    camera_name: str
    source_type: str = "digifort"  # "digifort" ou "rtsp"
    digifort_host: str = ""
    digifort_port: int = 8601
    username: str = ""
    password: str = ""
    snapshot_url: str = ""
    use_rtsp: bool = False
    cvat_project_id: Optional[int] = None
    cvat_project_name: str = ""
    cvat_organization: str = ""
    task_prefix: str = ""
    interval_seconds: float = 600.0
    interval_mode: str = "fixed"  # "fixed" (padrão) ou "clock_aligned" (múltiplos do minuto/relógio)
    clock_minutes: Optional[int] = None
    clock_seconds: Optional[int] = None
    images_per_task: int = 200
    auto_remove: bool = True
    ptz_pan: Optional[float] = None
    ptz_tilt: Optional[float] = None
    ptz_zoom: Optional[float] = None
    ptz_preset: Optional[str] = None
    ptz_mode: str = "any"  # "any" ou "presets"
    selected_presets: list[int] = field(default_factory=list)
    capture_mode: str = "live"  # "live" ou "history"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    crop_enabled: bool = False
    crop_x: Optional[int] = None
    crop_y: Optional[int] = None
    crop_width: Optional[int] = None
    crop_height: Optional[int] = None
    model_filter_enabled: bool = False
    filter_model_checkpoint: str = ""
    filter_labels: list[str] = field(default_factory=list)
    filter_confidence: float = 0.50
    filter_roi: Optional[List[float]] = None
    filter_rois: List[List[float]] = field(default_factory=list)
    sync_pipeline: bool = True
    auto_start: bool = True
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())


class ActiveWorker:
    def __init__(self, config: AcquisitionWorkerConfig, is_new: bool = False, on_state_change=None):
        self.config = config
        self.status: str = "stopped"  # "running", "paused", "stopped", "completed", "reconnecting", "error"
        self.last_status_message: str = "Pronto para iniciar"
        self.captured_count: int = 0
        self.filtered_ignored_count: int = 0
        self.tasks_created: int = 0
        self._filter_model: Any = None
        self._filter_model_path: Optional[str] = None
        self.last_capture_time: Optional[str] = None
        self.next_capture_time: Optional[str] = None
        self.current_recording_time: Optional[str] = None
        self._last_image_filename: Optional[str] = None
        self._last_image_iso: Optional[str] = None
        self.logs: deque = deque(maxlen=100)
        self.history_cursor: Optional[float] = None
        self._history_attempts: int = 0
        self._history_missing_count: int = 0
        self._last_failed_attempt: Optional[str] = None
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._history_finished: bool = False
        self._history_completed_ok: bool = False
        self._on_state_change = on_state_change
        self._thread: Optional[threading.Thread] = None
        self.camera_folder = CAMERAS_DATA_DIR / config.camera_name
        self.camera_folder.mkdir(parents=True, exist_ok=True)

        if is_new:
            self._reset_fresh_state()
        else:
            # Retomada pós-reboot: pré-carrega checkpoint se existir na pasta da câmera
            self.load_checkpoint()

    def _reset_fresh_state(self) -> None:
        """Reinicia o estado interno e os arquivos locais para garantir execução 100% nova."""
        try:
            if self.history_file.is_file():
                self.history_file.unlink(missing_ok=True)
            if self.camera_folder.is_dir():
                for p in self.camera_folder.glob("*.*"):
                    if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".tmp"}:
                        try:
                            p.unlink(missing_ok=True)
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning(f"[{self.config.camera_name}] Aviso ao limpar arquivos antigos para novo worker: {exc}")

        self.captured_count = 0
        self.filtered_ignored_count = 0
        self.tasks_created = 0
        self._last_image_filename = None
        self._last_image_iso = None
        self.last_capture_time = None
        self._history_attempts = 0
        self._history_missing_count = 0
        self._last_failed_attempt = None

        if self.config.capture_mode == "history":
            self.history_cursor = self._resolve_start_timestamp()
            self.current_recording_time = datetime.fromtimestamp(self.history_cursor).strftime("%d/%m/%Y %H:%M:%S")
            self.last_status_message = f"Iniciando gravação histórica a partir de {self.current_recording_time}"
        else:
            self.history_cursor = None
            self.current_recording_time = None
            self.last_status_message = "Worker pronto para iniciar captura ao vivo"

        self.save_checkpoint()

    @property
    def history_file(self) -> Path:
        """Caminho do arquivo .history.json que persiste o ponto exato de parada para retomada pós-reboot."""
        return self.camera_folder / ".history.json"

    def get_current_recording_time_display(self) -> Optional[str]:
        """Retorna a data e hora formatada em que a gravação se encontra atualmente."""
        if self.history_cursor is not None and self.config.capture_mode == "history":
            try:
                return datetime.fromtimestamp(self.history_cursor).strftime("%d/%m/%Y %H:%M:%S")
            except Exception:
                pass
        return self.current_recording_time

    def _clock_params(self) -> Tuple[Optional[int], Optional[int]]:
        return (
            getattr(self.config, "clock_minutes", None),
            getattr(self.config, "clock_seconds", None),
        )

    def _get_crop_box(self) -> Optional[Tuple[int, int, int, int]]:
        """Retorna (x, y, width, height) quando o recorte de imagem está habilitado e válido."""
        if not getattr(self.config, "crop_enabled", False):
            return None
        w = getattr(self.config, "crop_width", None)
        h = getattr(self.config, "crop_height", None)
        if not w or not h or int(w) <= 0 or int(h) <= 0:
            return None
        x = max(0, int(getattr(self.config, "crop_x", 0) or 0))
        y = max(0, int(getattr(self.config, "crop_y", 0) or 0))
        return (x, y, int(w), int(h))

    def _resolve_start_timestamp(self) -> float:
        start_ts = datetime.now().timestamp() - (30 * 86400)
        if self.config.start_date:
            try:
                raw = str(self.config.start_date).strip()
                if raw.replace(".", "", 1).isdigit():
                    days = float(raw)
                    start_ts = datetime.now().timestamp() - (days * 86400)
                else:
                    start_ts = datetime.fromisoformat(raw).timestamp()
            except Exception:
                pass

        if getattr(self.config, "interval_mode", "fixed") == "clock_aligned":
            c_min, c_sec = self._clock_params()
            return align_timestamp_to_clock(
                start_ts,
                self.config.interval_seconds,
                inclusive=True,
                clock_minutes=c_min,
                clock_seconds=c_sec,
            )
        return start_ts

    def _resolve_end_timestamp(self) -> float:
        now_ts = datetime.now().timestamp()
        if self.config.end_date:
            try:
                raw = str(self.config.end_date).strip()
                if raw == "0":
                    return now_ts
                if raw.replace(".", "", 1).isdigit():
                    return now_ts - (float(raw) * 86400)
                return datetime.fromisoformat(raw).timestamp()
            except Exception:
                pass
        return now_ts

    def get_history_progress(self) -> Dict[str, Any]:
        """Calcula o percentual e limites de início e fim da gravação histórica para exibição na UI."""
        if self.config.capture_mode != "history" or self.history_cursor is None:
            return {"percent": None, "start_formatted": None, "end_formatted": None}

        start_ts = self._resolve_start_timestamp()
        end_ts = self._resolve_end_timestamp()

        start_formatted = datetime.fromtimestamp(start_ts).strftime("%d/%m/%Y %H:%M") if start_ts else "-"
        end_formatted = datetime.fromtimestamp(end_ts).strftime("%d/%m/%Y %H:%M") if self.config.end_date else "Ao vivo"

        percent = None
        if start_ts and end_ts and end_ts > start_ts:
            ratio = (self.history_cursor - start_ts) / (end_ts - start_ts)
            percent = max(0.0, min(100.0, round(ratio * 100, 1)))

        return {
            "percent": percent,
            "start_formatted": start_formatted,
            "end_formatted": end_formatted,
        }

    def save_checkpoint(self, last_filename: Optional[str] = None, last_file_dt: Optional[datetime] = None) -> None:
        """
        Salva atomicamente o ponto de parada (.history.json) na pasta da câmera.
        Garante que, se o sistema reiniciar, a gravação continue exatamente do mesmo segundo.
        """
        try:
            curr_time_str = self.get_current_recording_time_display()
            rec_iso = datetime.fromtimestamp(self.history_cursor).isoformat() if self.history_cursor else None
            state = {
                "folder": self.config.camera_name,
                "worker_id": self.config.id,
                "capture_mode": self.config.capture_mode,
                "start_date": self.config.start_date,
                "history_cursor": self.history_cursor,
                "current_recording_time": curr_time_str,
                "current_recording_iso": rec_iso,
                "last_image": last_filename or self._last_image_filename,
                "last_image_at": last_file_dt.isoformat() if last_file_dt else self._last_image_iso,
                "captured_count": self.captured_count,
                "filtered_ignored_count": self.filtered_ignored_count,
                "tasks_created": self.tasks_created,
                "interval_seconds": self.config.interval_seconds,
                "last_status_message": self.last_status_message,
                "logs": list(self.logs)[-30:],
                "updated_at": datetime.now().isoformat(),
            }
            tmp_path = self.history_file.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp_path.replace(self.history_file)
        except Exception as exc:
            logger.warning(f"[{self.config.camera_name}] Erro ao salvar checkpoint .history.json: {exc}")

    def load_checkpoint(self) -> bool:
        """
        Carrega o ponto de parada salvo em .history.json ou infere a partir dos arquivos já salvos.
        Retorna True se um checkpoint anterior foi recuperado com sucesso.
        """
        # 1. Tenta carregar .history.json existente
        if self.history_file.is_file():
            try:
                data = json.loads(self.history_file.read_text(encoding="utf-8"))
                
                # Validação de identidade:
                # Se for outro worker_id, ou se a data inicial configurada for diferente da salva,
                # DESCARTA o checkpoint antigo e começa limpo a partir da nova data!
                saved_start_date = data.get("start_date")
                config_start_date = self.config.start_date
                saved_worker_id = data.get("worker_id")

                if self.config.capture_mode == "history":
                    if config_start_date and saved_start_date and saved_start_date != config_start_date:
                        logger.info(f"[{self.config.camera_name}] Data de início alterada ({config_start_date} vs {saved_start_date}). Descartando checkpoint anterior.")
                        return False
                    if saved_worker_id and saved_worker_id != self.config.id:
                        logger.info(f"[{self.config.camera_name}] Checkpoint pertence a outro worker ({saved_worker_id}). Descartando.")
                        return False

                saved_cursor = data.get("history_cursor")
                if saved_cursor is not None and isinstance(saved_cursor, (int, float)):
                    self.history_cursor = float(saved_cursor)
                    self.captured_count = max(self.captured_count, int(data.get("captured_count", 0)))
                    self.filtered_ignored_count = max(self.filtered_ignored_count, int(data.get("filtered_ignored_count", 0)))
                    self.tasks_created = max(self.tasks_created, int(data.get("tasks_created", 0)))
                    self._last_image_filename = data.get("last_image")
                    self._last_image_iso = data.get("last_image_at")
                    saved_rec_time = data.get("current_recording_time") or datetime.fromtimestamp(self.history_cursor).strftime("%d/%m/%Y %H:%M:%S")
                    self.current_recording_time = saved_rec_time
                    if data.get("last_status_message"):
                        self.last_status_message = str(data["last_status_message"])
                    if isinstance(data.get("logs"), list) and not self.logs:
                        for entry in data["logs"]:
                            self.logs.append(str(entry))
                    if self._last_image_iso:
                        try:
                            self.last_capture_time = datetime.fromisoformat(self._last_image_iso).strftime("%H:%M:%S")
                        except Exception:
                            pass
                    return True
            except Exception as exc:
                logger.warning(f"[{self.config.camera_name}] Falha ao ler .history.json: {exc}")

        # 2. Se não houver .history.json e o usuário NÃO configurou um start_date histórico explícito,
        # aí sim pode tentar verificar fotos já capturadas na pasta:
        if self.config.capture_mode != "history" or not self.config.start_date:
            try:
                images = sorted(
                    [p for p in self.camera_folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS and is_valid_image_file(p)],
                    key=lambda p: p.name,
                )
                if images:
                    last_img = images[-1]
                    match = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", last_img.stem)
                    if match:
                        dt_str = f"{match.group(1)} {match.group(2).replace('-', ':')}"
                        last_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                        interval_mode = getattr(self.config, "interval_mode", "fixed")
                        c_min, c_sec = self._clock_params()
                        resumed_cursor = advance_capture_cursor(
                            last_dt.timestamp(),
                            self.config.interval_seconds,
                            interval_mode,
                            clock_minutes=c_min,
                            clock_seconds=c_sec,
                        )
                        self.history_cursor = resumed_cursor
                        self.current_recording_time = datetime.fromtimestamp(resumed_cursor).strftime("%d/%m/%Y %H:%M:%S")
                        self.last_capture_time = last_dt.strftime("%H:%M:%S")
                        self._last_image_filename = last_img.name
                        self._last_image_iso = last_dt.isoformat()
                        self.save_checkpoint(last_filename=last_img.name, last_file_dt=last_dt)
                        return True
            except Exception as exc:
                logger.debug(f"[{self.config.camera_name}] Erro ao verificar imagens existentes: {exc}")

        return False

    def append_log(self, message: str) -> None:
        now_str = datetime.now().strftime("%H:%M:%S")
        entry = f"[{now_str}] {message}"
        self.logs.append(entry)
        logger.info(f"[{self.config.camera_name}] {message}")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._pause_event.clear()
        self._history_finished = False
        self._history_completed_ok = False
        self.status = "running"
        self.config.auto_start = True

        # Se o cursor ainda não foi definido (ex: boot sem is_new), tenta carregar checkpoint
        resumed = False
        if self.history_cursor is None and self.captured_count == 0:
            resumed = self.load_checkpoint()

        if resumed and self.current_recording_time and self.captured_count > 0:
            self.last_status_message = f"Retomando gravação histórica de onde parou ({self.current_recording_time})"
            self.append_log(f"🔄 Retomando gravação a partir do checkpoint salvo: {self.current_recording_time}")
        else:
            self.last_status_message = "Worker em execução contínua"
            self.append_log(f"Worker iniciado ({self.current_recording_time or 'ao vivo'}).")

        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()

    def pause(self) -> None:
        self._pause_event.set()
        self.status = "paused"
        self.config.auto_start = False
        self.save_checkpoint()
        self.last_status_message = "Worker pausado pelo usuário"
        self.append_log("Worker pausado.")

    def resume(self) -> None:
        self._pause_event.clear()
        self.status = "running"
        self.config.auto_start = True
        self.last_status_message = "Worker retomado"
        self.append_log("Worker retomado.")

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()
        self.status = "stopped"
        self.config.auto_start = False
        self.save_checkpoint()
        self.last_status_message = "Worker encerrado"
        self.append_log("Worker interrompido.")

    def _worker_loop(self) -> None:
        """Loop principal do worker com resiliencia total e retry a cada 13s."""
        next_aligned_live_ts: Optional[float] = None
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                next_aligned_live_ts = None
                time.sleep(1.0)
                continue

            try:
                interval_mode = getattr(self.config, "interval_mode", "fixed")
                is_live_phase = (self.config.capture_mode != "history") or getattr(self, "_caught_up_to_live", False)

                if is_live_phase and interval_mode == "clock_aligned":
                    now_ts = time.time()
                    c_min, c_sec = self._clock_params()
                    if next_aligned_live_ts is None:
                        next_aligned_live_ts = align_timestamp_to_clock(
                            now_ts,
                            self.config.interval_seconds,
                            inclusive=True,
                            clock_minutes=c_min,
                            clock_seconds=c_sec,
                        )
                    wait_for = next_aligned_live_ts - now_ts
                    if wait_for > 0.5:
                        self.next_capture_time = datetime.fromtimestamp(next_aligned_live_ts).strftime("%H:%M:%S")
                        self.last_status_message = f"Aguardando horário múltiplo ({self.next_capture_time})..."
                        self.append_log(f"⏰ Modo múltiplos do relógio: aguardando próximo horário ({self.next_capture_time})...")
                        self._wait_seconds(wait_for)
                        if self._stop_event.is_set() or self._pause_event.is_set():
                            next_aligned_live_ts = None
                            continue

                # 1. Captura snapshot da camera (retorna sucesso e se é download histórico acelerado)
                success, is_history_download = self._capture_frame()
                if self._history_finished:
                    self._finalize_history_collection()
                    break
                if self._stop_event.is_set():
                    break
                if not success:
                    next_aligned_live_ts = None
                    self.status = "reconnecting"
                    self.last_status_message = f"Câmera offline. Tentando reconectar a cada {int(DEFAULT_RETRY_INTERVAL)}s..."
                    self.append_log(f"⚠️ Falha de captura. Tentando novamente em {int(DEFAULT_RETRY_INTERVAL)}s...")
                    self._wait_seconds(DEFAULT_RETRY_INTERVAL)
                    continue

                self.status = "running"
                if is_history_download:
                    hist_time = self.get_current_recording_time_display() or ""
                    self.last_status_message = f"Baixando gravações históricas acelerado ({hist_time})..."
                else:
                    self.last_status_message = "Câmera conectada. Captura ao vivo ativa."

                # 2. Verifica se atingiu lote para criar tarefa no CVAT
                self._check_and_upload_batch()

                # 3. Aguarda próximo ciclo:
                if is_history_download:
                    next_aligned_live_ts = None
                    # No modo histórico, o download é rápido/acelerado (sem esperar 10 min na vida real)
                    self._wait_seconds(0.2)
                elif interval_mode == "clock_aligned":
                    base_ts = max(time.time(), next_aligned_live_ts or time.time())
                    c_min, c_sec = self._clock_params()
                    next_aligned_live_ts = align_timestamp_to_clock(
                        base_ts,
                        self.config.interval_seconds,
                        inclusive=False,
                        clock_minutes=c_min,
                        clock_seconds=c_sec,
                    )
                    self.next_capture_time = datetime.fromtimestamp(next_aligned_live_ts).strftime("%H:%M:%S")
                    self._wait_seconds(max(0.0, next_aligned_live_ts - time.time()))
                else:
                    next_aligned_live_ts = None
                    # No modo ao vivo padrão, aguarda o intervalo configurado em tempo real
                    next_dt = datetime.now().timestamp() + self.config.interval_seconds
                    self.next_capture_time = datetime.fromtimestamp(next_dt).strftime("%H:%M:%S")
                    self._wait_seconds(self.config.interval_seconds)

            except Exception as exc:
                next_aligned_live_ts = None
                self.status = "reconnecting"
                self.last_status_message = f"Erro no ciclo: {str(exc)}"
                self.append_log(f"❌ Erro: {exc}. Retentando em {int(DEFAULT_RETRY_INTERVAL)}s...")
                self._wait_seconds(DEFAULT_RETRY_INTERVAL)

        if self._history_finished and self._history_completed_ok:
            self.status = "completed"
        elif self.status != "error":
            self.status = "stopped"

    def _finalize_history_collection(self) -> None:
        """Envia imagens pendentes (< images_per_task) ao concluir o período histórico configurado."""
        uploaded_ok = self._check_and_upload_batch(flush_partial=True)
        self._history_completed_ok = uploaded_ok
        if uploaded_ok:
            self.config.auto_start = False
            if self.captured_count == 0 and self._history_missing_count > 0:
                self.last_status_message = (
                    f"Concluído sem imagens: 0 salvas em {self._history_attempts} tentativa(s) (sem gravação no período)."
                )
                self.append_log(
                    f"⚠️ Coleta finalizada sem salvar imagens ({self._history_missing_count}/{self._history_attempts} "
                    f"tentativas sem gravação no Digifort). Última tentativa: {self._last_failed_attempt or '-'}"
                )
            elif self.captured_count == 0 and self.filtered_ignored_count > 0:
                self.last_status_message = (
                    f"Concluído sem imagens: 0 salvas ({self.filtered_ignored_count} ignorada(s) pelo filtro IA)."
                )
                self.append_log(
                    f"🏁 Coleta histórica finalizada: {self.filtered_ignored_count} frame(s) ignorado(s) pelo filtro IA."
                )
            else:
                self.last_status_message = "Coleta histórica concluída (imagens enviadas ao CVAT)."
                self.append_log("🏁 Coleta histórica finalizada com envio das imagens pendentes.")
        else:
            self.last_status_message = "Período histórico concluído, mas houve falha ao enviar lote final ao CVAT."
            self.append_log("⚠️ Período histórico concluído, porém o envio do lote final ao CVAT falhou.")
        self.save_checkpoint()
        if self._on_state_change:
            try:
                self._on_state_change()
            except Exception as exc:
                logger.warning(f"[{self.config.camera_name}] Erro ao persistir estado após finalização: {exc}")

    def _wait_seconds(self, seconds: float) -> None:
        start_wait = time.time()
        while time.time() - start_wait < seconds:
            if self._stop_event.is_set() or self._pause_event.is_set():
                break
            time.sleep(0.1)

    def _advance_history_cursor(self, last_filename: Optional[str] = None, last_file_dt: Optional[datetime] = None) -> None:
        """Avança o cursor histórico conforme o modo de intervalo e persiste o checkpoint."""
        interval_mode = getattr(self.config, "interval_mode", "fixed")
        c_min, c_sec = self._clock_params()
        self.history_cursor = advance_capture_cursor(
            self.history_cursor,
            self.config.interval_seconds,
            interval_mode,
            clock_minutes=c_min,
            clock_seconds=c_sec,
        )
        self.current_recording_time = self.get_current_recording_time_display()
        self.save_checkpoint(last_filename=last_filename, last_file_dt=last_file_dt)
        if self.config.end_date and self.history_cursor is not None:
            end_ts = self._resolve_end_timestamp()
            if self.history_cursor >= end_ts:
                self._history_finished = True
                self.append_log("🏁 Fim do período histórico configurado atingido. Enviando lote final ao CVAT...")
                self._stop_event.set()

    def _ensure_filter_model_loaded(self) -> Any:
        """Carrega e reutiliza em cache o modelo YOLO configurado para filtro de frames."""
        from app.frameworks.yolo.predictor import YoloPredictor, resolve_model_checkpoint_path

        ckpt_ref = (getattr(self.config, "filter_model_checkpoint", "") or "").strip()
        ckpt_path = resolve_model_checkpoint_path(ckpt_ref)
        resolved = str(ckpt_path.resolve())
        if self._filter_model is None or self._filter_model_path != resolved:
            self._filter_model = YoloPredictor().load_model(ckpt_path)
            self._filter_model_path = resolved
        return self._filter_model

    def _passes_model_filter(self, prepared_bytes: bytes) -> Tuple[bool, List[str]]:
        """Verifica se o frame contém alguma das labels selecionadas usando o modelo configurado."""
        if not getattr(self.config, "model_filter_enabled", False):
            return True, []

        model = self._ensure_filter_model_loaded()
        conf = max(0.01, min(1.0, float(getattr(self.config, "filter_confidence", 0.50) or 0.50)))
        with Image.open(io.BytesIO(prepared_bytes)) as img:
            rgb_img = img.convert("RGB")
            results = model.predict(source=rgb_img, conf=conf, verbose=False)

        detected_names: List[str] = []
        configured_rois = getattr(self.config, "filter_rois", None) or []
        legacy_roi = getattr(self.config, "filter_roi", None)
        if not configured_rois and isinstance(legacy_roi, (list, tuple)) and len(legacy_roi) == 4:
            configured_rois = [legacy_roi]
        rois = []
        for candidate in configured_rois:
            if not isinstance(candidate, (list, tuple)) or len(candidate) != 4:
                continue
            box_roi = [max(0.0, min(1.0, float(v))) for v in candidate]
            if box_roi[0] <= box_roi[2] and box_roi[1] <= box_roi[3]:
                rois.append(box_roi)
        seen_det = set()
        for result in results or []:
            boxes = getattr(result, "boxes", None)
            if boxes is None:
                continue
            names_map = getattr(result, "names", None) or getattr(model, "names", {}) or {}
            for box in boxes:
                if rois:
                    xyxy = getattr(box, "xyxyn", None)
                    if xyxy is None:
                        continue
                    coords = xyxy[0].tolist() if hasattr(xyxy[0], "tolist") else list(xyxy[0])
                    # A detection passes if it intersects or touches any configured ROI.
                    if not any(not (coords[2] < roi[0] or coords[0] > roi[2] or coords[3] < roi[1] or coords[1] > roi[3]) for roi in rois):
                        continue
                cls_id = int(box.cls.item())
                if isinstance(names_map, list):
                    cname = str(names_map[cls_id]) if 0 <= cls_id < len(names_map) else str(cls_id)
                else:
                    cname = str(names_map.get(cls_id, cls_id))
                if cname.casefold() not in seen_det:
                    seen_det.add(cname.casefold())
                    detected_names.append(cname)

        target_labels = [
            str(lbl).strip()
            for lbl in (getattr(self.config, "filter_labels", []) or [])
            if str(lbl).strip()
        ]
        if not target_labels:
            return False, detected_names

        target_set = {lbl.casefold() for lbl in target_labels}
        matched = any(name.strip().casefold() in target_set for name in detected_names)
        return matched, detected_names

    def _save_captured_bytes(
        self,
        target_path: Path,
        raw_bytes: bytes,
        crop_box: Optional[Tuple[int, int, int, int]] = None,
    ) -> Tuple[str, List[str]]:
        """Prepara (valida/recorta), aplica filtro IA se habilitado e salva atomicamente."""
        if getattr(self.config, "model_filter_enabled", False):
            try:
                # The user draws the ROI on the original camera snapshot, so infer on
                # the same full frame even when a separate output crop is configured.
                inference_bytes = crop_and_prepare_image_bytes(raw_bytes)
                if not inference_bytes:
                    return "invalid", []
                matched, detected_names = self._passes_model_filter(inference_bytes)
            except Exception as exc:
                self.append_log(f"❌ Erro no filtro por modelo IA: {exc}")
                self.last_status_message = f"Erro no filtro IA: {exc}"
                return "filter_error", []
            if not matched:
                return "ignored_filter", detected_names

        prepared = crop_and_prepare_image_bytes(raw_bytes, crop_box=crop_box)
        if not prepared:
            return "invalid", []

        if not _write_atomic_bytes(target_path, prepared):
            return "invalid", []
        return "saved", []

    def _capture_frame(self) -> Tuple[bool, bool]:
        """
        Captura um snapshot (ao vivo ou histórico) e salva na pasta da câmera respeitando filtros PTZ.
        Retorna (sucesso, is_history_download).
        """
        now = datetime.now()
        url = (self.config.snapshot_url or "").strip()
        if not url:
            url = build_digifort_http_url(
                host=self.config.digifort_host,
                camera=self.config.camera_name,
                port=self.config.digifort_port,
                username=self.config.username,
                password=self.config.password,
            )

        # 1. Modo Histórico ou Ao Vivo
        is_history = (self.config.capture_mode == "history" and bool(self.config.start_date))

        # Consulta telemetria (posição, preset, Pan/Tilt/Zoom) se for câmera ao vivo ou se houver parâmetros PTZ
        telemetry: Dict[str, Any] = {}
        if not is_history or (self.config.ptz_mode == "presets" and self.config.selected_presets):
            try:
                telemetry = fetch_digifort_camera_telemetry(url, camera_name=self.config.camera_name, timeout=3.0)
            except Exception as e:
                logger.debug(f"Aviso ao consultar telemetria PTZ: {e}")

        # 2. Filtro PTZ: Apenas aplicável em captura AO VIVO (Live), pois a telemetria PTZ da API Digifort (PTZ/GetStatus)
        # mede a rotação física real dos motores da câmera AGORA, e não durante uma gravação de dias atrás.
        if not is_history and self.config.ptz_mode == "presets" and self.config.selected_presets:
            curr_preset = telemetry.get("current_preset")
            if curr_preset is not None and curr_preset not in self.config.selected_presets:
                preset_label = telemetry.get("current_preset_name") or f"Preset {curr_preset}"
                self.append_log(f"⏸️ Câmera em #{curr_preset} ({preset_label}). Fora dos presets autorizados {self.config.selected_presets}. Foto ignorada.")
                return True, False

        # Gera sufixo de identificação da posição/preset da câmera (ex: _P1-Medicao ou _Pan41_Tilt39_Zoom46)
        pos_tag = format_position_tag(telemetry)
        if not pos_tag and is_history and len(self.config.selected_presets) == 1:
            pos_tag = f"_P{self.config.selected_presets[0]}"

        # 3. Modo Histórico (Gravações passadas do Digifort com avanço temporal de intervalo)
        if is_history:
            if self.history_cursor is None:
                if not self.load_checkpoint():
                    self.history_cursor = self._resolve_start_timestamp()
                    self.save_checkpoint()

            now_ts = datetime.now().timestamp()
            if self.config.end_date:
                end_ts = self._resolve_end_timestamp()
                if self.history_cursor >= end_ts:
                    self._history_finished = True
                    self.append_log("🏁 Fim do período histórico configurado atingido. Verificando lote final...")
                    self.save_checkpoint()
                    self._stop_event.set()
                    return True, False
            elif self.history_cursor >= now_ts:
                if not getattr(self, "_caught_up_to_live", False):
                    self._caught_up_to_live = True
                    self.append_log(f"🏁 Gravações passadas concluídas! Transicionando para captura contínua ao vivo a cada {int(self.config.interval_seconds)}s.")
                is_history = False
                if getattr(self.config, "interval_mode", "fixed") == "clock_aligned":
                    wait_to_tick = self.history_cursor - now_ts
                    if wait_to_tick > 0.5:
                        self.next_capture_time = datetime.fromtimestamp(self.history_cursor).strftime("%H:%M:%S")
                        self._wait_seconds(wait_to_tick)
                        if self._stop_event.is_set() or self._pause_event.is_set():
                            return True, False
                        now = datetime.now()

        crop_box = self._get_crop_box()
        if is_history:
            captured_dt = datetime.fromtimestamp(self.history_cursor)
            stamp_str = captured_dt.strftime(STAMP_FORMAT)
            filename = f"{stamp_str}{pos_tag}.jpg"
            target_path = self.camera_folder / filename
            if target_path.exists():
                filename = f"{stamp_str}_{captured_dt.microsecond}{pos_tag}.jpg"
                target_path = self.camera_folder / filename

            parsed = urlparse(url.replace("rtsp://", "http://"))
            host = parsed.hostname or self.config.digifort_host or "10.247.72.55"
            port = parsed.port or self.config.digifort_port or 8601
            auth = (parsed.username, parsed.password) if parsed.username else None
            playback_url = f"http://{host}:{port}/Interface/Cameras/Playback/GetSnapshot"
            params = {
                "Camera": self.config.camera_name,
                "Date": captured_dt.strftime("%Y.%m.%d"),
                "Time": captured_dt.strftime("%H.%M.%S.000"),
                "Width": "-1",
                "Height": "-1",
                "Quality": "100",
            }
            attempt_label = captured_dt.strftime("%d/%m/%Y %H:%M:%S")
            self._history_attempts += 1
            try:
                with httpx.Client(timeout=10.0, verify=False) as client:
                    resp = client.get(playback_url, params=params, auth=auth)
                    resp.raise_for_status()
                    content_type = resp.headers.get("content-type", "").lower()
                    if not resp.content or "image" not in content_type:
                        self._history_missing_count += 1
                        api_err = parse_digifort_api_error(resp.content)
                        if api_err is not None:
                            err_code, err_msg = api_err
                            if err_code in {3, 4, 5}:
                                detail = f"Sem permissão de Playback no Digifort (Code {err_code}): {err_msg}"
                                self.status = "error"
                                self.last_status_message = detail
                                self.config.auto_start = False
                                self.append_log(f"❌ {detail}. Verifique as permissões do usuário informado na URL.")
                                self.save_checkpoint()
                                self._stop_event.set()
                                return True, False
                            if err_code == 10200:
                                fail_msg = (
                                    f"⏭️ Tentativa em {attempt_label} ({host}:{port} Cam={self.config.camera_name}): "
                                    f"sem gravação no Digifort (Code 10200: {err_msg})"
                                )
                            else:
                                fail_msg = (
                                    f"⚠️ Tentativa em {attempt_label} ({host}:{port} Cam={self.config.camera_name}) "
                                    f"falhou (Code {err_code}: {err_msg})"
                                )
                        else:
                            fail_msg = (
                                f"⚠️ Tentativa em {attempt_label} ({host}:{port} Cam={self.config.camera_name}) "
                                f"sem imagem retornada (Content-Type: {content_type or 'vazio'})"
                            )
                        self._last_failed_attempt = fail_msg
                        self.last_status_message = fail_msg
                        self.append_log(fail_msg)
                        self._advance_history_cursor()
                        return True, True
                    save_status, detected_names = self._save_captured_bytes(target_path, resp.content, crop_box=crop_box)
                    if save_status == "ignored_filter":
                        self.filtered_ignored_count += 1
                        expected_str = ", ".join(self.config.filter_labels or []) or "-"
                        found_str = ", ".join(detected_names) if detected_names else "nenhuma"
                        msg = (
                            f"⏭️ Frame histórico ignorado pelo filtro IA ({attempt_label}): "
                            f"esperado [{expected_str}], detectado [{found_str}]"
                        )
                        self.last_status_message = msg
                        self.append_log(msg)
                        self._advance_history_cursor()
                        return True, True
                    if save_status == "filter_error":
                        self._history_missing_count += 1
                        self._advance_history_cursor()
                        return True, True
                    if save_status != "saved":
                        self._history_missing_count += 1
                        fail_msg = f"⚠️ Tentativa em {attempt_label}: frame corrompido/inválido ignorado ({filename})"
                        self._last_failed_attempt = fail_msg
                        self.append_log(fail_msg)
                        self._advance_history_cursor()
                        return True, True
                self.captured_count += 1
                self.last_capture_time = captured_dt.strftime("%H:%M:%S")
                self._last_image_filename = filename
                self._last_image_iso = captured_dt.isoformat()
                self._advance_history_cursor(last_filename=filename, last_file_dt=captured_dt)
                self.append_log(f"📸 Foto histórica salva ({attempt_label}): {filename}")
                return True, True
            except Exception as e:
                self._history_missing_count += 1
                fail_msg = f"⚠️ Tentativa em {attempt_label} ({host}:{port} Cam={self.config.camera_name}) falhou: {e}"
                self._last_failed_attempt = fail_msg
                self.last_status_message = fail_msg
                self.append_log(fail_msg)
                self._advance_history_cursor()
                return True, True

        # 3. Captura Ao Vivo (Tempo Real)
        stamp_str = now.strftime(STAMP_FORMAT)
        filename = f"{stamp_str}{pos_tag}.jpg"
        target_path = self.camera_folder / filename
        if target_path.exists():
            filename = f"{stamp_str}_{now.microsecond}{pos_tag}.jpg"
            target_path = self.camera_folder / filename

        safe_url = url
        try:
            parsed_live = urlparse(url)
            if parsed_live.password:
                safe_url = url.replace(f":{parsed_live.password}@", ":***@")
        except Exception:
            pass

        live_bytes: Optional[bytes] = None
        is_rtsp = self.config.use_rtsp or url.lower().startswith("rtsp://")
        if is_rtsp:
            import cv2
            cap = None
            try:
                cap = cv2.VideoCapture(url)
                if not cap.isOpened():
                    self.append_log(f"⚠️ Tentativa ao vivo falhou (RTSP não abriu): {safe_url}")
                    return False, False
                ret, frame = cap.read()
                if not ret or frame is None:
                    self.append_log(f"⚠️ Tentativa ao vivo falhou (sem frame RTSP): {safe_url}")
                    return False, False
                ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
                if not ok:
                    self.append_log(f"⚠️ Tentativa ao vivo falhou ao codificar JPEG de {safe_url}")
                    return False, False
                live_bytes = encoded.tobytes()
            except Exception as exc:
                self.append_log(f"⚠️ Tentativa ao vivo RTSP falhou ({safe_url}): {exc}")
                return False, False
            finally:
                if cap is not None:
                    cap.release()
        else:
            try:
                with httpx.Client(timeout=10.0, verify=False) as client:
                    resp = client.get(url)
                    resp.raise_for_status()
                    content_type = resp.headers.get("content-type", "").lower()
                    if not resp.content or ("image" not in content_type and "octet-stream" not in content_type):
                        self.append_log(f"⚠️ Tentativa ao vivo HTTP sem imagem ({safe_url} • Content-Type: {content_type or 'vazio'})")
                        return False, False
                    live_bytes = resp.content
            except Exception as exc:
                self.append_log(f"⚠️ Tentativa ao vivo HTTP falhou ({safe_url}): {exc}")
                return False, False

        save_status, detected_names = self._save_captured_bytes(target_path, live_bytes, crop_box=crop_box)
        if save_status == "ignored_filter":
            self.filtered_ignored_count += 1
            expected_str = ", ".join(self.config.filter_labels or []) or "-"
            found_str = ", ".join(detected_names) if detected_names else "nenhuma"
            msg = f"⏭️ Frame ao vivo ignorado pelo filtro IA: esperado [{expected_str}], detectado [{found_str}]"
            self.last_status_message = msg
            self.append_log(msg)
            return True, False
        if save_status == "filter_error":
            return False, False
        if save_status != "saved":
            self.append_log(f"⚠️ Snapshot ao vivo corrompido descartado: {filename}")
            return False, False

        self.captured_count += 1
        self.last_capture_time = now.strftime("%H:%M:%S")
        self.append_log(f"📸 Foto salva: {filename}")
        return True, False

    def _check_and_upload_batch(self, flush_partial: bool = False) -> bool:
        """
        Verifica se há imagens válidas suficientes para fechar um lote e enviar ao CVAT.
        Quando `flush_partial=True` (fim do período histórico), envia também lotes finais
        menores que `images_per_task`.
        """
        for tmp_file in self.camera_folder.glob("*.tmp"):
            try:
                tmp_file.unlink(missing_ok=True)
            except Exception:
                pass

        candidates = sorted(
            [p for p in self.camera_folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS],
            key=lambda p: p.name,
        )

        needed = max(1, int(self.config.images_per_task))
        if not candidates:
            return True
        if not flush_partial and len(candidates) < needed:
            return True

        valid_images: List[Path] = []
        removed_corrupt = 0
        for p in candidates:
            if is_valid_image_file(p):
                valid_images.append(p)
                if not flush_partial and len(valid_images) >= needed:
                    break
            else:
                removed_corrupt += 1
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
                self.append_log(f"🗑️ Imagem corrompida/vazia removida localmente: {p.name}")

        if not valid_images:
            if removed_corrupt:
                self.append_log(
                    f"⏳ {removed_corrupt} imagem(ns) inválida(s) removida(s). Nenhuma imagem válida restante para envio."
                )
            return True

        if not flush_partial and len(valid_images) < needed:
            if removed_corrupt:
                self.append_log(
                    f"⏳ {removed_corrupt} imagem(ns) inválida(s) removida(s). Aguardando completar lote ({len(valid_images)}/{needed} válidas)."
                )
            return True

        batches = [
            valid_images[i : i + needed]
            for i in range(0, len(valid_images), needed)
            if flush_partial or len(valid_images[i : i + needed]) >= needed
        ]

        all_ok = True
        for batch in batches:
            if not self._upload_batch_to_cvat(batch, needed=needed, allow_partial_retry=flush_partial):
                all_ok = False
        return all_ok

    def _upload_batch_to_cvat(self, batch: List[Path], needed: int, allow_partial_retry: bool = False) -> bool:
        """Envia um lote de imagens para uma nova task no CVAT e aplica limpeza local se configurado."""
        def format_task_dt(stem_name: str) -> str:
            parts = stem_name.split("_")
            if len(parts) >= 2:
                d = parts[0]
                t = parts[1].replace("-", ":")
                return f"{d} {t}"
            return stem_name

        current_batch = list(batch)
        while current_batch:
            first_dt = format_task_dt(current_batch[0].stem)
            last_dt = format_task_dt(current_batch[-1].stem)
            prefix = (getattr(self.config, "task_prefix", None) or "").strip() or self.config.cvat_project_name or self.config.camera_name
            task_name = f"{prefix} | {first_dt} a {last_dt}"

            if len(current_batch) < needed:
                self.append_log(
                    f"📦 Lote final ({len(current_batch)}/{needed} fotos). Criando task no CVAT: '{task_name}'..."
                )
            else:
                self.append_log(
                    f"📦 Lote completo atingido ({len(current_batch)} fotos). Criando task no CVAT: '{task_name}'..."
                )

            created_task = None
            try:
                settings = Settings.load()
                with make_client(host=settings.host, credentials=(settings.username, settings.password)) as client:
                    if self.config.cvat_organization:
                        client.organization_slug = self.config.cvat_organization

                    # Resolve projeto destino
                    project_id = self.config.cvat_project_id
                    if not project_id:
                        # Busca ou cria projeto com nome especificado ou da camera
                        target_name = self.config.cvat_project_name or self.config.camera_name
                        matching = [p for p in client.projects.list() if p.name.casefold() == target_name.casefold()]
                        if matching:
                            project_id = int(matching[0].id)
                        else:
                            new_proj = client.projects.create(spec={"name": target_name})
                            project_id = int(new_proj.id)
                            self.append_log(f"📁 Novo projeto criado no CVAT: '{target_name}' (ID {project_id})")

                    # Garante que client.organization_slug corresponda à organização real do projeto destino
                    try:
                        proj_obj = client.projects.retrieve(project_id)
                        proj_org = getattr(proj_obj, "organization", None)
                        if proj_org is None:
                            client.organization_slug = ""
                        elif isinstance(proj_org, int) and not isinstance(proj_org, bool):
                            for org in client.organizations.list():
                                if getattr(org, "id", None) == proj_org and isinstance(getattr(org, "slug", None), str):
                                    client.organization_slug = org.slug
                                    break
                        elif isinstance(proj_org, str):
                            client.organization_slug = proj_org
                        elif isinstance(getattr(proj_org, "slug", None), str):
                            client.organization_slug = proj_org.slug
                    except Exception:
                        pass

                    # Cria a task
                    created_task = client.tasks.create(spec={"name": task_name, "project_id": project_id})
                    created_task.upload_data(
                        resources=[str(p) for p in current_batch],
                        resource_type=ResourceType.LOCAL,
                        params={"image_quality": 100, "sorting_method": "predefined"},
                    )

                    self.tasks_created += 1
                    self.append_log(
                        f"✅ Task criada com sucesso no CVAT (ID {created_task.id}) com {len(current_batch)} imagens!"
                    )

                    # Limpeza automatica das imagens do lote se configurado
                    if self.config.auto_remove:
                        for p in current_batch:
                            try:
                                p.unlink(missing_ok=True)
                            except Exception:
                                pass
                        self.append_log(
                            f"🧹 {len(current_batch)} imagens locais removidas após confirmação no CVAT."
                        )
                    return True

            except Exception as exc:
                if created_task is not None:
                    try:
                        created_task.remove()
                        self.append_log(f"🧹 Task órfã removida no CVAT após falha no upload (ID {created_task.id}).")
                    except Exception:
                        pass

                bad_files = _extract_rejected_image_paths(str(exc), current_batch)
                if bad_files:
                    for bad_path in bad_files:
                        try:
                            bad_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                        self.append_log(f"🗑️ Imagem rejeitada pelo CVAT removida localmente: {bad_path.name}")
                    current_batch = [p for p in current_batch if p not in bad_files]
                    if allow_partial_retry and current_batch:
                        continue
                    if allow_partial_retry and not current_batch:
                        return True
                    return False

                self.append_log(f"⚠️ Falha no envio ao CVAT: {exc}. As imagens válidas serão mantidas para nova tentativa.")
                return False

        return True

    def to_dict(self) -> Dict[str, Any]:
        host_display = self.config.digifort_host
        if not host_display and self.config.snapshot_url:
            try:
                parsed = urlparse(self.config.snapshot_url)
                host_display = parsed.hostname or "stream"
            except Exception:
                host_display = "stream"

        prog = self.get_history_progress()
        curr_rec_time = self.get_current_recording_time_display()

        c_min, c_sec = resolve_clock_multiples(
            self.config.interval_seconds,
            getattr(self.config, "clock_minutes", None),
            getattr(self.config, "clock_seconds", None),
        )

        return {
            "id": self.config.id,
            "camera_name": self.config.camera_name,
            "source_type": self.config.source_type,
            "digifort_host": host_display,
            "snapshot_url": self.config.snapshot_url,
            "cvat_project_id": self.config.cvat_project_id,
            "cvat_project_name": self.config.cvat_project_name,
            "cvat_organization": self.config.cvat_organization,
            "task_prefix": getattr(self.config, "task_prefix", ""),
            "interval_seconds": self.config.interval_seconds,
            "interval_mode": getattr(self.config, "interval_mode", "fixed"),
            "clock_minutes": c_min,
            "clock_seconds": c_sec,
            "images_per_task": self.config.images_per_task,
            "auto_remove": self.config.auto_remove,
            "ptz_pan": self.config.ptz_pan,
            "ptz_tilt": self.config.ptz_tilt,
            "ptz_zoom": self.config.ptz_zoom,
            "ptz_preset": self.config.ptz_preset,
            "ptz_mode": self.config.ptz_mode,
            "selected_presets": self.config.selected_presets,
            "capture_mode": self.config.capture_mode,
            "start_date": self.config.start_date,
            "end_date": self.config.end_date,
            "crop_enabled": bool(getattr(self.config, "crop_enabled", False)),
            "crop_x": getattr(self.config, "crop_x", None),
            "crop_y": getattr(self.config, "crop_y", None),
            "crop_width": getattr(self.config, "crop_width", None),
            "crop_height": getattr(self.config, "crop_height", None),
            "model_filter_enabled": bool(getattr(self.config, "model_filter_enabled", False)),
            "filter_model_checkpoint": getattr(self.config, "filter_model_checkpoint", "") or "",
            "filter_labels": list(getattr(self.config, "filter_labels", []) or []),
            "filter_confidence": float(getattr(self.config, "filter_confidence", 0.50) or 0.50),
            "filter_roi": getattr(self.config, "filter_roi", None),
            "filter_rois": getattr(self.config, "filter_rois", []) or [],
            "filtered_ignored_count": self.filtered_ignored_count,
            "sync_pipeline": self.config.sync_pipeline,
            "auto_start": getattr(self.config, "auto_start", True),
            "status": self.status,
            "last_status_message": self.last_status_message,
            "current_recording_time": curr_rec_time,
            "history_progress_percent": prog["percent"],
            "history_start_formatted": prog["start_formatted"],
            "history_end_formatted": prog["end_formatted"],
            "has_checkpoint": self.history_file.is_file(),
            "captured_count": self.captured_count,
            "tasks_created": self.tasks_created,
            "last_capture_time": self.last_capture_time,
            "next_capture_time": self.next_capture_time,
            "logs": list(self.logs)[-30:],
            "created_at": self.config.created_at,
        }


class AcquisitionManager:
    """Gerenciador central de todos os workers de aquisição de câmeras."""

    def __init__(self):
        self._workers: Dict[str, ActiveWorker] = {}
        self._lock = threading.RLock()
        self.load_workers()

    def load_workers(self) -> None:
        if not WORKERS_FILE.is_file():
            return
        try:
            data = json.loads(WORKERS_FILE.read_text(encoding="utf-8"))
            for item in data:
                cfg = AcquisitionWorkerConfig(**item)
                worker = ActiveWorker(cfg, is_new=False, on_state_change=self.save_workers)
                self._workers[cfg.id] = worker
        except Exception as exc:
            logger.error(f"Erro ao carregar workers de aquisicao: {exc}")

    def save_workers(self) -> None:
        try:
            with self._lock:
                data = [asdict(w.config) for w in self._workers.values()]
            WORKERS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = WORKERS_FILE.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp_path.replace(WORKERS_FILE)
        except Exception as exc:
            logger.error(f"Erro ao salvar workers de aquisicao: {exc}")

    def resume_saved_workers(self) -> None:
        """Inicia os workers marcados como ativos após reinício do serviço."""
        with self._lock:
            for worker in self._workers.values():
                if getattr(worker.config, "auto_start", True):
                    try:
                        worker.start()
                        logger.info(f"Worker {worker.config.id} ({worker.config.camera_name}) retomado com sucesso.")
                    except Exception as exc:
                        logger.error(f"Erro ao retomar worker {worker.config.id}: {exc}")

    def stop_all_workers(self) -> None:
        """Encerra graciosamente todos os workers salvando seus pontos de parada."""
        with self._lock:
            for worker in self._workers.values():
                try:
                    worker.save_checkpoint()
                    worker.stop()
                except Exception:
                    pass

    def create_worker(self, config: AcquisitionWorkerConfig, auto_start: bool = True) -> ActiveWorker:
        with self._lock:
            # 1. Se já existir worker para a mesma câmera (ou mesmo ID), para, limpa e substitui
            for existing_id, existing_w in list(self._workers.items()):
                if (existing_id == config.id or 
                    existing_w.config.camera_name.casefold() == config.camera_name.casefold()):
                    logger.info(f"Substituindo worker anterior '{existing_id}' da câmera '{config.camera_name}'.")
                    existing_w.stop()
                    del self._workers[existing_id]

            # 2. Garante que qualquer resquício em disco (imagens antigas, checkpoints antigos)
            # seja completamente apagado para que o novo worker comece 100% do zero.
            cam_folder = CAMERAS_DATA_DIR / config.camera_name
            if cam_folder.is_dir():
                try:
                    shutil.rmtree(cam_folder, ignore_errors=True)
                except Exception as exc:
                    logger.warning(f"Erro ao limpar pasta da câmera {config.camera_name}: {exc}")
            cam_folder.mkdir(parents=True, exist_ok=True)

            config.auto_start = auto_start
            worker = ActiveWorker(config, is_new=True, on_state_change=self.save_workers)
            self._workers[config.id] = worker
            self.save_workers()
            if auto_start:
                worker.start()
            return worker

    def get_worker(self, worker_id: str) -> Optional[ActiveWorker]:
        return self._workers.get(worker_id)

    def list_workers(self) -> List[Dict[str, Any]]:
        return [w.to_dict() for w in self._workers.values()]

    def pause_worker(self, worker_id: str) -> bool:
        w = self.get_worker(worker_id)
        if w:
            w.pause()
            w.config.auto_start = False
            self.save_workers()
            return True
        return False

    def resume_worker(self, worker_id: str) -> bool:
        w = self.get_worker(worker_id)
        if w:
            w.resume()
            w.config.auto_start = True
            self.save_workers()
            return True
        return False

    def stop_worker(self, worker_id: str) -> bool:
        w = self.get_worker(worker_id)
        if w:
            w.stop()
            w.config.auto_start = False
            self.save_workers()
            return True
        return False

    def start_worker(self, worker_id: str) -> bool:
        w = self.get_worker(worker_id)
        if w:
            w.start()
            w.config.auto_start = True
            self.save_workers()
            return True
        return False

    def delete_worker(self, worker_id: str, delete_images: bool = True) -> bool:
        with self._lock:
            w = self._workers.pop(worker_id, None)
            cam_name = None
            if w:
                w.stop()
                cam_name = w.config.camera_name
                # 1. Remove checkpoint .history.json
                if w.history_file.is_file():
                    try:
                        w.history_file.unlink(missing_ok=True)
                    except Exception as e:
                        logger.warning(f"Erro ao remover .history.json de {w.config.camera_name}: {e}")

                # 2. Se delete_images for True (padrão), remove completamente a pasta de imagens locais
                if delete_images and w.camera_folder.is_dir():
                    try:
                        shutil.rmtree(w.camera_folder, ignore_errors=True)
                    except Exception as e:
                        logger.warning(f"Erro ao remover pasta da câmera {w.config.camera_name}: {e}")

                # 3. Remove a sincronização das configurações de pipeline.env e digifort-scripts/.env
                try:
                    unsync_pipeline_files(w.config.camera_name)
                except Exception:
                    pass

                self.save_workers()
                return True

            # Se não estava em memória, tenta remover diretamente da persistência JSON
            if WORKERS_FILE.is_file():
                try:
                    content = WORKERS_FILE.read_text(encoding="utf-8")
                    items = json.loads(content)
                    filtered = []
                    for it in items:
                        if it.get("id") == worker_id:
                            cam_name = it.get("camera_name")
                        else:
                            filtered.append(it)
                    if len(filtered) != len(items):
                        WORKERS_FILE.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
                        if cam_name:
                            cam_dir = CAMERAS_DATA_DIR / cam_name
                            if delete_images and cam_dir.is_dir():
                                shutil.rmtree(cam_dir, ignore_errors=True)
                            elif (cam_dir / ".history.json").is_file():
                                (cam_dir / ".history.json").unlink(missing_ok=True)
                            try:
                                unsync_pipeline_files(cam_name)
                            except Exception:
                                pass
                        return True
                except Exception:
                    pass

            return False


acquisition_manager = AcquisitionManager()


def sync_pipeline_files(config: AcquisitionWorkerConfig) -> Dict[str, Any]:
    """Compatibilidade legada: o toolkit web opera de forma 100% autônoma."""
    return {}


def unsync_pipeline_files(camera_name: str) -> None:
    """Compatibilidade legada: o toolkit web opera de forma 100% autônoma."""
    pass
