from __future__ import annotations

import io
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from cvat_sdk import models
from cvat_sdk.core.proxies.annotations import AnnotationUpdateAction
from cvat_sdk.core.proxies.tasks import ResourceType
from PIL import Image, ImageOps

from app.core.cvat import get_cvat_client, list_organizations
from app.core.job_queue import Job, JobQueueManager, job_queue
from app.frameworks.yolo.annotations import (
    _value,
    clip_polygon_to_rect,
    clip_rectangle_to_rect,
    shapes_from,
)
from app.frameworks.yolo.dataset import get_cached_frame_bytes, resolve_crop_box
from app.modules.dataset_tools.schemas import StartCloneProjectRequest

logger = logging.getLogger("cvat_toolkit.dataset_tools")

ANNOTATION_BATCH_SIZE = 500


class CloneCancelledError(RuntimeError):
    """Raised when a dataset clone job is cancelled by the user."""


def _extract_shape_type(shape: Any) -> str:
    raw_type = _value(shape, "type", "")
    raw_val = getattr(raw_type, "value", raw_type)
    return str(raw_val).strip().lower()


def _extract_label_type(label: Any) -> str:
    raw_type = _value(label, "type", "any")
    raw_val = getattr(raw_type, "value", raw_type)
    val = str(raw_val or "any").strip().lower()
    return val or "any"


def _build_patched_label_request(
    name: str,
    color: Optional[str] = None,
    label_type: Optional[str] = None,
    label_id: Optional[int] = None,
) -> models.PatchedLabelRequest:
    kwargs: Dict[str, Any] = {"name": name}
    if label_id is not None:
        kwargs["id"] = int(label_id)
    if color:
        kwargs["color"] = str(color)
    if label_type:
        kwargs["type"] = str(label_type)
    return models.PatchedLabelRequest(**kwargs)


def _resolve_organization_slug(client: Any, org_value: str) -> str:
    cleaned = (org_value or "").strip()
    if not cleaned:
        try:
            client.organization_slug = ""
        except Exception:
            pass
        return ""

    slug = cleaned
    try:
        for org in list_organizations():
            if cleaned == str(org.get("id")) or cleaned == str(org.get("slug")) or cleaned == str(org.get("name")):
                slug = str(org.get("slug") or cleaned)
                break
    except Exception:
        slug = cleaned

    try:
        client.organization_slug = slug
    except Exception:
        pass
    return slug


def _extract_source_labels(source_project: Any, source_tasks: List[Any]) -> Tuple[Dict[int, Dict[str, Any]], List[Dict[str, Any]]]:
    id_to_spec: Dict[int, Dict[str, Any]] = {}
    ordered_specs: List[Dict[str, Any]] = []
    seen_names: set[str] = set()

    raw_labels: List[Any] = []
    try:
        raw_labels.extend(source_project.get_labels() or [])
    except Exception:
        pass

    if not raw_labels:
        for task in source_tasks:
            try:
                raw_labels.extend(task.get_labels() or [])
            except Exception:
                continue

    for lbl in raw_labels:
        lbl_id = _value(lbl, "id")
        name = str(_value(lbl, "name", "") or "").strip()
        if lbl_id is None or not name:
            continue
        spec = {
            "id": int(lbl_id),
            "name": name,
            "color": _value(lbl, "color", None),
            "type": _extract_label_type(lbl),
        }
        id_to_spec[int(lbl_id)] = spec
        key = name.lower()
        if key not in seen_names:
            seen_names.add(key)
            ordered_specs.append(spec)

    return id_to_spec, ordered_specs


def _ensure_destination_project_and_labels(
    client: Any,
    req: StartCloneProjectRequest,
    source_specs: List[Dict[str, Any]],
    log_fn: Callable[[str], None],
) -> Tuple[int, str, Dict[str, int]]:
    if req.destination_mode == "new":
        org_slug = _resolve_organization_slug(client, req.destination_organization)
        label_reqs = [
            _build_patched_label_request(
                name=spec["name"],
                color=spec.get("color"),
                label_type=spec.get("type"),
            )
            for spec in source_specs
        ]
        log_fn(
            f"Criando novo projeto CVAT '{req.destination_project_name}' "
            f"(org: '{org_slug or 'pessoal'}', {len(label_reqs)} classes)..."
        )
        created_project = client.projects.create(
            models.ProjectWriteRequest(
                name=req.destination_project_name,
                labels=label_reqs,
            )
        )
        dest_labels = created_project.get_labels()
        name_to_id = {
            str(_value(lbl, "name", "")).strip().lower(): int(_value(lbl, "id"))
            for lbl in dest_labels
            if _value(lbl, "id") is not None and str(_value(lbl, "name", "")).strip()
        }
        return int(created_project.id), str(_value(created_project, "name", req.destination_project_name)), name_to_id

    dest_project = client.projects.retrieve(int(req.destination_project_id))
    dest_org = _value(dest_project, "organization", None)
    dest_org_slug = str(_value(dest_org, "slug", "") or "").strip() if dest_org else ""
    try:
        client.organization_slug = dest_org_slug
    except Exception:
        pass

    existing_labels = list(dest_project.get_labels() or [])
    existing_by_name = {
        str(_value(lbl, "name", "")).strip().lower(): lbl
        for lbl in existing_labels
        if _value(lbl, "id") is not None and str(_value(lbl, "name", "")).strip()
    }

    missing_specs = [spec for spec in source_specs if spec["name"].lower() not in existing_by_name]
    if missing_specs:
        log_fn(
            f"Adicionando {len(missing_specs)} classe(s) ausente(s) ao projeto destino "
            f"'{_value(dest_project, 'name', dest_project.id)}': "
            f"{', '.join(s['name'] for s in missing_specs)}"
        )
        patched_labels = [
            _build_patched_label_request(
                label_id=int(_value(lbl, "id")),
                name=str(_value(lbl, "name", "")).strip(),
                color=_value(lbl, "color", None),
                label_type=_extract_label_type(lbl),
            )
            for lbl in existing_labels
            if _value(lbl, "id") is not None and str(_value(lbl, "name", "")).strip()
        ]
        patched_labels.extend(
            _build_patched_label_request(
                name=spec["name"],
                color=spec.get("color"),
                label_type=spec.get("type"),
            )
            for spec in missing_specs
        )
        dest_project.update(models.PatchedProjectWriteRequest(labels=patched_labels))
        existing_labels = list(dest_project.get_labels() or [])

    name_to_id = {
        str(_value(lbl, "name", "")).strip().lower(): int(_value(lbl, "id"))
        for lbl in existing_labels
        if _value(lbl, "id") is not None and str(_value(lbl, "name", "")).strip()
    }
    return int(dest_project.id), str(_value(dest_project, "name", f"Projeto #{dest_project.id}")), name_to_id


def _clip_shape_to_crop(
    shape: Any,
    crop_box: Tuple[int, int, int, int],
    min_area_ratio: float,
) -> Optional[Tuple[str, List[float]]]:
    shape_type = _extract_shape_type(shape)
    points = [float(p) for p in (_value(shape, "points", []) or [])]
    rx1, ry1, rx2, ry2 = crop_box

    if shape_type == "polygon":
        clipped = clip_polygon_to_rect(points, rx1, ry1, rx2, ry2, min_area_ratio=min_area_ratio)
        if clipped is None:
            return None
        return ("polygon", clipped)

    if shape_type == "rectangle":
        clipped = clip_rectangle_to_rect(points, rx1, ry1, rx2, ry2, min_area_ratio=min_area_ratio)
        if clipped is None:
            return None
        return ("rectangle", clipped)

    return None


def _crop_frame_to_jpeg(
    raw_bytes: bytes,
    treatment: Optional[Dict[str, Any]],
) -> Tuple[bytes, Tuple[int, int, int, int], Tuple[int, int]]:
    import cv2
    import numpy as np

    with Image.open(io.BytesIO(raw_bytes)) as img_raw:
        img = ImageOps.exif_transpose(img_raw)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img_w, img_h = img.size
        if treatment and bool(treatment.get("crop_enabled")):
            crop_box = resolve_crop_box(img_w, img_h, treatment)
        else:
            crop_box = (0, 0, img_w, img_h)

        rx1, ry1, rx2, ry2 = crop_box
        cropped = img if crop_box == (0, 0, img_w, img_h) else img.crop(crop_box)
        rgb = np.asarray(cropped, dtype=np.uint8)
        cfg = treatment or {}

        if cfg.get("tone_mapping"):
            mapper = cv2.createTonemapReinhard(gamma=1.0, intensity=0.0, light_adapt=0.8, color_adapt=0.0)
            rgb = np.clip(mapper.process(rgb.astype(np.float32) / 255.0) * 255.0, 0, 255).astype(np.uint8)
        exposure_ev = max(-3.0, min(3.0, float(cfg.get("exposure_ev", 0) or 0))) if cfg.get("exposure") else 0.0
        brightness = max(0.3, min(2.0, float(cfg.get("brightness", 1) or 1)))
        contrast = max(0.3, min(2.0, float(cfg.get("contrast", 1) or 1)))
        rgb = np.clip(((rgb.astype(np.float32) - 127.5) * contrast + 127.5) * brightness * (2.0 ** exposure_ev), 0, 255).astype(np.uint8)

        gamma = max(0.3, min(2.5, float(cfg.get("gamma", 1) or 1)))
        if abs(gamma - 1.0) > 0.001:
            lut = np.clip(((np.arange(256, dtype=np.float32) / 255.0) ** (1.0 / gamma)) * 255.0, 0, 255).astype(np.uint8)
            rgb = cv2.LUT(rgb, lut)

        if cfg.get("grayscale"):
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
        if cfg.get("white_balance"):
            means = rgb.astype(np.float32).mean(axis=(0, 1))
            gray_mean = float(means.mean())
            gains = gray_mean / np.maximum(means, 1.0)
            rgb = np.clip(rgb.astype(np.float32) * gains.reshape(1, 1, 3), 0, 255).astype(np.uint8)
        if cfg.get("color_normalize"):
            normalized = []
            for channel in cv2.split(rgb):
                low, high = np.percentile(channel, (1, 99))
                if high <= low:
                    normalized.append(channel)
                else:
                    normalized.append(np.clip((channel.astype(np.float32) - low) * (255.0 / (high - low)), 0, 255).astype(np.uint8))
            rgb = cv2.merge(normalized)

        if cfg.get("clahe") or cfg.get("shadows_highlights"):
            lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
            clip_limit = 2.0 if cfg.get("clahe") else 1.4
            lab[:, :, 0] = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=(8, 8)).apply(lab[:, :, 0])
            rgb = cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
        if cfg.get("histogram_equalization"):
            lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
            lab[:, :, 0] = cv2.equalizeHist(lab[:, :, 0])
            rgb = cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
        if cfg.get("retinex"):
            float_rgb = rgb.astype(np.float32) + 1.0
            illumination = cv2.GaussianBlur(float_rgb, (0, 0), sigmaX=30)
            retinex = np.log(float_rgb) - np.log(illumination + 1.0)
            low, high = np.percentile(retinex, (1, 99))
            rgb = np.clip((retinex - low) * (255.0 / max(high - low, 1e-3)), 0, 255).astype(np.uint8)

        saturation = max(0.0, min(2.0, float(cfg.get("saturation", 1) or 0)))
        if abs(saturation - 1.0) > 0.001 and not cfg.get("grayscale"):
            hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
            hsv[:, :, 1] = np.clip(hsv[:, :, 1] * saturation, 0, 255)
            rgb = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB)
        if cfg.get("invert"):
            rgb = 255 - rgb

        denoise = cfg.get("denoise", "none")
        if denoise == "gaussian":
            rgb = cv2.GaussianBlur(rgb, (5, 5), 0)
        elif denoise == "median":
            rgb = cv2.medianBlur(rgb, 5)
        elif denoise == "bilateral":
            rgb = cv2.bilateralFilter(rgb, 9, 75, 75)

        if cfg.get("dehaze"):
            normalized = rgb.astype(np.float32) / 255.0
            dark = cv2.erode(np.min(normalized, axis=2), np.ones((15, 15), np.uint8))
            atmosphere = np.percentile(normalized.reshape(-1, 3), 99, axis=0)
            transmission = np.clip(1.0 - 0.75 * dark[:, :, None], 0.15, 1.0)
            rgb = np.clip((normalized - atmosphere.reshape(1, 1, 3)) / transmission + atmosphere.reshape(1, 1, 3), 0, 1)
            rgb = (rgb * 255.0).astype(np.uint8)

        sharpen = max(0.0, min(2.0, float(cfg.get("sharpen", 0) or 0)))
        if sharpen > 0:
            if cfg.get("sharpen_method") == "laplacian":
                edges = cv2.Laplacian(rgb, cv2.CV_32F, ksize=3)
                rgb = np.clip(rgb.astype(np.float32) - sharpen * edges, 0, 255).astype(np.uint8)
            else:
                blurred = cv2.GaussianBlur(rgb, (0, 0), 1.2)
                rgb = np.clip(rgb.astype(np.float32) + sharpen * (rgb.astype(np.float32) - blurred.astype(np.float32)), 0, 255).astype(np.uint8)

        output_size = (rx2 - rx1, ry2 - ry1)
        if cfg.get("resize_enabled"):
            out_w = max(32, min(10000, int(cfg.get("resize_width", output_size[0]) or output_size[0])))
            out_h = max(32, min(10000, int(cfg.get("resize_height", output_size[1]) or output_size[1])))
            rgb = cv2.resize(rgb, (out_w, out_h), interpolation=cv2.INTER_AREA if out_w < output_size[0] else cv2.INTER_CUBIC)
            output_size = (out_w, out_h)

        buf = io.BytesIO()
        Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=95, subsampling=0)
        return buf.getvalue(), crop_box, output_size


def list_clone_task_frames(project_id: int, task_id: int) -> List[Dict[str, Any]]:
    """Lista os frames ativos da task para os seletores de imagem da prévia."""
    with get_cvat_client() as client:
        project = client.projects.retrieve(int(project_id))
        task = next((t for t in project.get_tasks() if int(t.id) == int(task_id)), None)
        if task is None:
            raise ValueError(f"Task #{task_id} não pertence ao projeto #{project_id}.")
        meta = task.get_meta()
        size = int(_value(meta, "size", 0) or 0)
        deleted = set(_value(meta, "deleted_frames", []) or [])
        return [
            {"position": position, "frame_index": frame, "label": f"Imagem {position + 1} · Frame CVAT {frame}"}
            for position, frame in enumerate(frame for frame in range(size) if frame not in deleted)
        ]


def preview_clone_task_frame(project_id: int, task_id: int, frame_index: int, treatment: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Retorna o frame CVAT original e sua cópia processada para a prévia ao vivo."""
    with get_cvat_client() as client:
        project = client.projects.retrieve(int(project_id))
        task = next((t for t in project.get_tasks() if int(t.id) == int(task_id)), None)
        if task is None:
            raise ValueError(f"Task #{task_id} não pertence ao projeto #{project_id}.")
        meta = task.get_meta()
        size = int(_value(meta, "size", 0) or 0)
        deleted = set(_value(meta, "deleted_frames", []) or [])
        if frame_index < 0 or frame_index >= size or frame_index in deleted:
            raise ValueError(f"Frame CVAT #{frame_index} não está disponível nesta task.")
        raw = get_cached_frame_bytes(task, frame_index)
    result = preview_clone_image_bytes(raw, treatment)
    result.update({"task_id": int(task_id), "frame_index": int(frame_index)})
    return result


def preview_clone_image_bytes(raw: bytes, treatment: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Retorna uma imagem enviada pelo navegador e seu resultado tratado."""
    import base64
    import io

    from PIL import Image

    jpeg_bytes, _, output_size = _crop_frame_to_jpeg(raw, treatment)
    with Image.open(io.BytesIO(raw)) as src:
        src_buf = io.BytesIO()
        src.convert("RGB").save(src_buf, format="JPEG", quality=90)
        original_b64 = base64.b64encode(src_buf.getvalue()).decode("ascii")
    processed_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    return {
        "success": True,
        "original_image_base64": f"data:image/jpeg;base64,{original_b64}",
        "image_base64": f"data:image/jpeg;base64,{processed_b64}",
        "width": output_size[0],
        "height": output_size[1],
    }


def _group_shapes_by_frame(annotations: Any) -> Dict[int, List[Any]]:
    grouped: Dict[int, List[Any]] = {}
    for shape in shapes_from(annotations):
        frame_idx = int(_value(shape, "frame", -1))
        if frame_idx >= 0:
            grouped.setdefault(frame_idx, []).append(shape)
    return grouped


def _prepare_cloned_task_dir(
    source_task: Any,
    out_dir: Path,
    req: StartCloneProjectRequest,
    source_id_to_spec: Dict[int, Dict[str, Any]],
    dest_name_to_id: Dict[str, int],
    is_cancelled: Callable[[], bool],
) -> Tuple[List[Path], List[models.LabeledShapeRequest], Dict[str, int]]:
    meta = source_task.get_meta()
    frames_meta = _value(meta, "frames", []) or []
    num_frames = len(frames_meta) if frames_meta else int(_value(meta, "size", 0) or 0)
    shapes_by_frame = _group_shapes_by_frame(source_task.get_annotations())

    image_paths: List[Path] = []
    shape_requests: List[models.LabeledShapeRequest] = []
    stats = {
        "source_frames": num_frames,
        "copied_frames": 0,
        "skipped_empty_frames": 0,
        "source_shapes": sum(len(v) for v in shapes_by_frame.values()),
        "copied_shapes": 0,
        "dropped_outside_shapes": 0,
        "unsupported_shapes": 0,
    }

    dest_frame_idx = 0
    for src_frame_idx in range(num_frames):
        if is_cancelled():
            raise CloneCancelledError("Cancelado pelo usuário.")

        raw_bytes = get_cached_frame_bytes(source_task, src_frame_idx)
        jpeg_bytes, crop_box, output_size = _crop_frame_to_jpeg(raw_bytes, req.treatment)

        frame_shapes_reqs: List[models.LabeledShapeRequest] = []
        for shape in shapes_by_frame.get(src_frame_idx, []):
            shape_type = _extract_shape_type(shape)
            if shape_type not in ("polygon", "rectangle"):
                stats["unsupported_shapes"] += 1
                continue

            src_label_id = int(_value(shape, "label_id", -1))
            src_spec = source_id_to_spec.get(src_label_id)
            if not src_spec:
                stats["dropped_outside_shapes"] += 1
                continue

            dest_label_id = dest_name_to_id.get(src_spec["name"].lower())
            if dest_label_id is None:
                stats["dropped_outside_shapes"] += 1
                continue

            clipped = _clip_shape_to_crop(shape, crop_box, req.min_area_ratio)
            if clipped is None:
                stats["dropped_outside_shapes"] += 1
                continue

            clipped_type, clipped_points = clipped
            source_w = max(1, crop_box[2] - crop_box[0])
            source_h = max(1, crop_box[3] - crop_box[1])
            scale_x = output_size[0] / source_w
            scale_y = output_size[1] / source_h
            clipped_points = [round(float(value) * (scale_x if idx % 2 == 0 else scale_y), 2) for idx, value in enumerate(clipped_points)]
            frame_shapes_reqs.append(
                models.LabeledShapeRequest(
                    type=clipped_type,
                    frame=dest_frame_idx,
                    label_id=dest_label_id,
                    occluded=bool(_value(shape, "occluded", False)),
                    outside=bool(_value(shape, "outside", False)),
                    z_order=int(_value(shape, "z_order", 0) or 0),
                    rotation=0.0,
                    points=[round(float(v), 2) for v in clipped_points],
                    source="manual",
                )
            )

        if not frame_shapes_reqs and not req.include_empty_frames:
            stats["skipped_empty_frames"] += 1
            continue

        img_path = out_dir / f"frame_{dest_frame_idx:06d}.jpg"
        img_path.write_bytes(jpeg_bytes)
        image_paths.append(img_path)
        shape_requests.extend(frame_shapes_reqs)
        stats["copied_frames"] += 1
        stats["copied_shapes"] += len(frame_shapes_reqs)
        dest_frame_idx += 1

    return image_paths, shape_requests, stats


def _upload_annotations_in_batches(
    dest_task: Any,
    shape_requests: List[models.LabeledShapeRequest],
    batch_size: int = ANNOTATION_BATCH_SIZE,
) -> None:
    if not shape_requests:
        return
    for idx in range(0, len(shape_requests), batch_size):
        chunk = shape_requests[idx : idx + batch_size]
        dest_task.update_annotations(
            models.PatchedLabeledDataRequest(shapes=chunk),
            action=AnnotationUpdateAction.CREATE,
        )


def start_clone_project_job(req: StartCloneProjectRequest) -> Job:
    target_label = (
        f"Novo: {req.destination_project_name}"
        if req.destination_mode == "new"
        else f"Projeto #{req.destination_project_id}"
    )
    title = f"Clonar Dataset: Proj #{req.source_project_id} -> {target_label} ({len(req.task_ids)} tasks)"
    return job_queue.enqueue(
        job_type="dataset_clone",
        title=title,
        payload=req.model_dump(),
    )


def execute_clone_project_job_sync(job: Job, queue: JobQueueManager) -> Dict[str, Any]:
    req = StartCloneProjectRequest(**job.payload)

    def log(msg: str) -> None:
        logger.info("[job:%s] %s", job.id, msg)
        queue.append_log(job.id, msg)

    def is_cancelled() -> bool:
        return queue.is_cancel_requested(job.id)

    tmp_root = Path(tempfile.mkdtemp(prefix=f"cvat_clone_{job.id}_"))
    try:
        queue.update_job_progress(job.id, 5.0, "Conectando ao CVAT e validando projeto origem...")
        log(f"Iniciando clonagem do projeto origem #{req.source_project_id} ({len(req.task_ids)} task(s)).")

        with get_cvat_client() as client:
            source_project = client.projects.retrieve(req.source_project_id)
            source_tasks = [client.tasks.retrieve(tid) for tid in req.task_ids]
            source_id_to_spec, ordered_specs = _extract_source_labels(source_project, source_tasks)

            if not source_id_to_spec:
                log("Aviso: Nenhuma label encontrada no projeto origem.")

            queue.update_job_progress(job.id, 12.0, "Preparando projeto destino e sincronizando labels...")
            dest_project_id, dest_project_name, dest_name_to_id = _ensure_destination_project_and_labels(
                client, req, ordered_specs, log
            )
            log(f"Projeto destino pronto: '{dest_project_name}' (ID #{dest_project_id}).")

            created_tasks: List[Dict[str, Any]] = []
            totals = {
                "tasks_created": 0,
                "tasks_skipped_empty": 0,
                "source_frames": 0,
                "copied_frames": 0,
                "skipped_empty_frames": 0,
                "source_shapes": 0,
                "copied_shapes": 0,
                "dropped_outside_shapes": 0,
                "unsupported_shapes": 0,
            }

            total_tasks = len(source_tasks)
            for idx, source_task in enumerate(source_tasks):
                if is_cancelled():
                    raise CloneCancelledError("Cancelado pelo usuário.")

                src_task_name = str(_value(source_task, "name", f"task_{source_task.id}") or f"task_{source_task.id}")
                new_task_name = f"{req.task_name_prefix}{src_task_name}" if req.task_name_prefix else src_task_name

                pct = 15.0 + (idx / max(total_tasks, 1)) * 80.0
                queue.update_job_progress(
                    job.id,
                    pct,
                    f"Processando task {idx + 1}/{total_tasks}: {src_task_name}...",
                )

                task_dir = tmp_root / f"task_{source_task.id}"
                task_dir.mkdir(parents=True, exist_ok=True)

                image_paths, shape_requests, task_stats = _prepare_cloned_task_dir(
                    source_task=source_task,
                    out_dir=task_dir,
                    req=req,
                    source_id_to_spec=source_id_to_spec,
                    dest_name_to_id=dest_name_to_id,
                    is_cancelled=is_cancelled,
                )

                for k, v in task_stats.items():
                    totals[k] += v

                if not image_paths:
                    totals["tasks_skipped_empty"] += 1
                    log(
                        f"Task '{src_task_name}' (#{source_task.id}): 0 imagens restaram após recorte/filtro "
                        f"({task_stats['skipped_empty_frames']} frames vazios pulados). Task não criada."
                    )
                    shutil.rmtree(task_dir, ignore_errors=True)
                    continue

                dest_task = client.tasks.create(
                    models.TaskWriteRequest(
                        name=new_task_name,
                        project_id=dest_project_id,
                    )
                )
                dest_task.upload_data(
                    resources=[str(p) for p in image_paths],
                    resource_type=ResourceType.LOCAL,
                    params={"image_quality": 95},
                )
                _upload_annotations_in_batches(dest_task, shape_requests)

                totals["tasks_created"] += 1
                created_tasks.append(
                    {
                        "source_task_id": int(source_task.id),
                        "dest_task_id": int(dest_task.id),
                        "name": new_task_name,
                        "copied_frames": task_stats["copied_frames"],
                        "copied_shapes": task_stats["copied_shapes"],
                    }
                )
                log(
                    f"Task '{new_task_name}' (#{dest_task.id}) criada: "
                    f"{task_stats['copied_frames']}/{task_stats['source_frames']} frames, "
                    f"{task_stats['copied_shapes']} anotações preservadas "
                    f"({task_stats['dropped_outside_shapes']} fora do recorte)."
                )
                shutil.rmtree(task_dir, ignore_errors=True)

        queue.update_job_progress(
            job.id,
            100.0,
            f"Clonagem concluída: {totals['tasks_created']} task(s), {totals['copied_frames']} imagens.",
        )
        log(
            f"Resumo final: {totals['tasks_created']} task(s) criada(s) no projeto '{dest_project_name}' (#{dest_project_id}), "
            f"{totals['copied_frames']} imagens copiadas, {totals['copied_shapes']} anotações recortadas/preservadas, "
            f"{totals['dropped_outside_shapes']} anotações descartadas fora da área de recorte."
        )

        return {
            "source_project_id": req.source_project_id,
            "destination_project_id": dest_project_id,
            "destination_project_name": dest_project_name,
            "created_tasks": created_tasks,
            **totals,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
