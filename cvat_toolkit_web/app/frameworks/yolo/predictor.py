from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from cvat_sdk import models
from cvat_sdk.core.proxies.annotations import AnnotationUpdateAction
from PIL import Image

from app.core.base_framework import BasePredictor
from app.core.config import LOGS_DIR, MODELS_DIR
from app.frameworks.yolo.annotations import _value, shapes_from
from app.frameworks.yolo.dataset import get_cached_frame_bytes


def resolve_model_checkpoint_path(model_checkpoint: str) -> Path:
    """Resolve um identificador ('mode/run_name') ou caminho para o arquivo best.pt existente."""
    raw = (model_checkpoint or "").strip()
    if not raw:
        raise FileNotFoundError("Checkpoint de modelo não informado.")

    ckpt_path = Path(raw)
    if ckpt_path.is_file():
        return ckpt_path

    parts = raw.split("/", 1)
    if len(parts) == 2:
        cand = MODELS_DIR / parts[0] / parts[1] / "best.pt"
        if cand.is_file():
            return cand
        cand_tw = MODELS_DIR / parts[0] / parts[1] / "training" / "weights" / "best.pt"
        if cand_tw.is_file():
            return cand_tw

    raise FileNotFoundError(f"Checkpoint não encontrado: {model_checkpoint}")


def get_model_labels_info(model_checkpoint: str) -> Dict[str, Any]:
    """Carrega o checkpoint informado e retorna suas labels cadastradas e modo."""
    ckpt_path = resolve_model_checkpoint_path(model_checkpoint)
    predictor = YoloPredictor()
    model = predictor.load_model(ckpt_path)

    mode = "detection"
    metadata_file = ckpt_path.parent / "metadata.json"
    if metadata_file.is_file():
        try:
            meta = json.loads(metadata_file.read_text(encoding="utf-8"))
            mode = str(meta.get("mode") or "detection")
        except Exception:
            pass

    names = getattr(model, "names", {}) or {}
    if isinstance(names, list):
        labels = [{"id": idx, "name": str(name)} for idx, name in enumerate(names)]
    else:
        labels = [{"id": int(k), "name": str(v)} for k, v in sorted(names.items(), key=lambda kv: int(kv[0]))]

    return {
        "checkpoint_path": str(ckpt_path),
        "mode": mode,
        "labels": labels,
    }


def existing_annotations(task: Any) -> Tuple[Set[int], Dict[int, List[int]], bool]:
    annotations = task.get_annotations()
    protected = set()
    automatic: Dict[int, List[int]] = {}

    for shape in shapes_from(annotations):
        frame = int(_value(shape, "frame", -1))
        if str(_value(shape, "source", "manual")).lower() == "auto":
            automatic.setdefault(frame, []).append(int(_value(shape, "id")))
        else:
            protected.add(frame)

    protected.update(int(_value(tag, "frame", -1)) for tag in (_value(annotations, "tags", []) or []))
    tracks = list(_value(annotations, "tracks", []) or [])
    return protected, automatic, bool(tracks)


class YoloPredictor(BasePredictor):
    @property
    def name(self) -> str:
        return "yolo11"

    @property
    def supported_modes(self) -> List[str]:
        return ["detection", "segmentation", "pose"]

    def load_model(self, checkpoint_path: Path) -> Any:
        from ultralytics import YOLO

        if not checkpoint_path.is_file():
            raise FileNotFoundError(f"Checkpoint não encontrado: {checkpoint_path}")
        return YOLO(str(checkpoint_path))

    def predict_frame(
        self,
        model: Any,
        image_bytes: bytes,
        mode: str,
        confidence: float,
    ) -> List[Dict[str, Any]]:
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        results = model.predict(source=image, conf=confidence, verbose=False)
        detected = []

        for result in results:
            if result.boxes is None:
                continue
            for index, box in enumerate(result.boxes):
                source_id = int(box.cls.item())
                class_name = str(result.names.get(source_id, source_id))
                score = float(box.conf.item())

                if mode == "detection":
                    xyxy = box.xyxy[0].tolist()
                    detected.append({
                        "class_index": source_id,
                        "class_name": class_name,
                        "confidence": score,
                        "type": "rectangle",
                        "points": [float(v) for v in xyxy],
                    })
                elif mode == "pose":
                    if getattr(result, "keypoints", None) is None or result.keypoints.xy is None or index >= len(result.keypoints.xy):
                        continue
                    kpts_xy = result.keypoints.xy[index].tolist()
                    kpts_conf = result.keypoints.conf[index].tolist() if result.keypoints.conf is not None else [1.0] * len(kpts_xy)
                    keypoints = [
                        [float(pt[0]), float(pt[1]), float(kpts_conf[ki] if ki < len(kpts_conf) else 1.0)]
                        for ki, pt in enumerate(kpts_xy)
                    ]
                    detected.append({
                        "class_index": source_id,
                        "class_name": class_name,
                        "confidence": score,
                        "type": "pose",
                        "bbox": [float(v) for v in box.xyxy[0].tolist()],
                        "keypoints": keypoints,
                    })
                else:
                    if result.masks is None or index >= len(result.masks.xy):
                        continue
                    polygon = result.masks.xy[index].reshape(-1).tolist()
                    if len(polygon) < 6:
                        continue
                    detected.append({
                        "class_index": source_id,
                        "class_name": class_name,
                        "confidence": score,
                        "type": "polygon",
                        "points": [float(v) for v in polygon],
                    })
        return detected


def _build_pose_cvat_shape(
    frame: int,
    label_id: int,
    score: float,
    kpts_xy: List[List[float]],
    kpts_conf: List[float],
    dest_skeleton_schema: Optional[Dict[str, Any]],
    model_kpt_names: Optional[List[str]] = None,
    kpt_conf_threshold: float = 0.25,
) -> Optional[models.LabeledShapeRequest]:
    """Constrói LabeledShapeRequest para CVAT em modo Pose (skeleton nativo ou fallback para points)."""
    if not kpts_xy:
        return None

    sublabels = (dest_skeleton_schema or {}).get("sublabels") or []
    if sublabels:
        # Mapeia sublabels por nome (se kpt_names disponível) ou por índice posicional
        name_to_idx: Dict[str, int] = {}
        if model_kpt_names:
            name_to_idx = {str(n).strip().casefold(): idx for idx, n in enumerate(model_kpt_names)}

        elements: List[models.SubLabeledShapeRequest] = []
        used_indices: set = set()
        for pos_idx, sl in enumerate(sublabels):
            sl_id = int(sl["id"])
            sl_name_norm = str(sl.get("name", "")).strip().casefold()
            kpt_idx = name_to_idx.get(sl_name_norm)
            if kpt_idx is None or kpt_idx in used_indices:
                kpt_idx = pos_idx
            if kpt_idx >= len(kpts_xy):
                continue
            used_indices.add(kpt_idx)
            kx, ky = float(kpts_xy[kpt_idx][0]), float(kpts_xy[kpt_idx][1])
            kconf = float(kpts_conf[kpt_idx]) if kpt_idx < len(kpts_conf) else 1.0
            is_outside = (kconf < kpt_conf_threshold) or (kx <= 0.0 and ky <= 0.0)
            elements.append(
                models.SubLabeledShapeRequest(
                    frame=frame,
                    label_id=sl_id,
                    type="points",
                    points=[0.0, 0.0] if is_outside else [kx, ky],
                    occluded=False,
                    outside=is_outside,
                    z_order=0,
                    rotation=0.0,
                    source="auto",
                    score=kconf,
                    attributes=[],
                )
            )
        if not elements:
            return None
        return models.LabeledShapeRequest(
            frame=frame,
            label_id=label_id,
            type="skeleton",
            points=[],
            occluded=False,
            outside=False,
            z_order=0,
            rotation=0.0,
            source="auto",
            score=score,
            attributes=[],
            elements=elements,
        )

    # Fallback se a label de destino no CVAT não for skeleton (envia pontos visíveis como 'points')
    flat_points: List[float] = []
    for ki, pt in enumerate(kpts_xy):
        kx, ky = float(pt[0]), float(pt[1])
        kconf = float(kpts_conf[ki]) if ki < len(kpts_conf) else 1.0
        if kconf >= kpt_conf_threshold and (kx > 0.0 or ky > 0.0):
            flat_points.extend([kx, ky])
    if len(flat_points) < 2:
        return None
    return models.LabeledShapeRequest(
        frame=frame,
        label_id=label_id,
        type="points",
        points=flat_points,
        occluded=False,
        outside=False,
        z_order=0,
        rotation=0.0,
        source="auto",
        score=score,
        attributes=[],
    )


def predict_task(
    task: Any,
    model: Any,
    mode: str,
    class_map: Dict[int, int],
    threshold: float,
    overwrite_auto: bool = False,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    max_instances_per_frame: int = 0,
    instance_limit_mode: str = "total",
    iou_threshold: float = 0.45,
    dest_skeleton_schemas: Optional[Dict[int, Dict[str, Any]]] = None,
    model_kpt_names: Optional[Dict[int, List[str]]] = None,
) -> Dict[str, int]:
    meta = task.get_meta()
    frame_count = int(_value(meta, "size", 0))
    deleted_frames = set(_value(meta, "deleted_frames", []) or [])
    active_frames = [f for f in range(frame_count) if f not in deleted_frames]
    total_active = len(active_frames)
    protected_frames, automatic_frames, has_tracks = existing_annotations(task)

    if has_tracks:
        if progress_callback:
            progress_callback({
                "type": "task_skipped",
                "task_id": int(task.id),
                "reason": "Tarefa possui tracks interpolados e foi ignorada por segurança.",
            })
        return {"processed": 0, "objects": 0, "sent": 0, "failed": 0, "skipped": total_active}

    totals = {"processed": 0, "objects": 0, "sent": 0, "failed": 0, "skipped": 0}

    for idx, frame in enumerate(active_frames):
        if frame in protected_frames or (frame in automatic_frames and not overwrite_auto):
            totals["skipped"] += 1
            if progress_callback and idx % 10 == 0:
                progress_callback({
                    "type": "frame",
                    "task_id": int(task.id),
                    "frame": idx + 1,
                    "total_frames": total_active,
                    "totals": totals,
                })
            continue

        try:
            raw = get_cached_frame_bytes(task, frame)
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            predict_kwargs = {"source": image, "conf": threshold, "verbose": False}
            if iou_threshold is not None and iou_threshold > 0:
                predict_kwargs["iou"] = iou_threshold
            results = model.predict(**predict_kwargs)
            shapes = []

            for result in results:
                if result.boxes is None:
                    continue
                for index, box in enumerate(result.boxes):
                    source_id = int(box.cls.item())
                    if source_id not in class_map:
                        continue
                    label_id = class_map[source_id]

                    if mode == "detection":
                        xyxy = box.xyxy[0].tolist()
                        shape_type, points = "rectangle", [float(v) for v in xyxy]
                    elif mode == "pose":
                        if getattr(result, "keypoints", None) is None or result.keypoints.xy is None or index >= len(result.keypoints.xy):
                            continue
                        kpts_xy = result.keypoints.xy[index].tolist()
                        kpts_conf = result.keypoints.conf[index].tolist() if result.keypoints.conf is not None else [1.0] * len(kpts_xy)
                        kpt_names_for_cls = (model_kpt_names or {}).get(source_id) or (model_kpt_names or {}).get(str(source_id))
                        pose_shape = _build_pose_cvat_shape(
                            frame=frame,
                            label_id=label_id,
                            score=float(box.conf.item()),
                            kpts_xy=kpts_xy,
                            kpts_conf=kpts_conf,
                            dest_skeleton_schema=(dest_skeleton_schemas or {}).get(label_id),
                            model_kpt_names=kpt_names_for_cls,
                        )
                        if pose_shape is not None:
                            shapes.append(pose_shape)
                        continue
                    else:
                        if result.masks is None or index >= len(result.masks.xy):
                            continue
                        polygon = result.masks.xy[index].reshape(-1).tolist()
                        if len(polygon) < 6:
                            continue
                        shape_type, points = "polygon", [float(v) for v in polygon]

                    shapes.append(
                        models.LabeledShapeRequest(
                            frame=frame,
                            label_id=label_id,
                            type=shape_type,
                            points=points,
                            occluded=False,
                            outside=False,
                            z_order=0,
                            rotation=0.0,
                            source="auto",
                            score=float(box.conf.item()),
                            attributes=[],
                        )
                    )

            # Ordena as demarcações por pontuação de confiança decrescente (mais certas primeiro)
            shapes.sort(key=lambda s: getattr(s, "score", 0.0) or 0.0, reverse=True)

            # Aplica limitação de instâncias se configurado (> 0)
            if max_instances_per_frame and max_instances_per_frame > 0:
                if instance_limit_mode == "per_class":
                    filtered_shapes = []
                    counts_per_label: Dict[int, int] = {}
                    for s in shapes:
                        lid = getattr(s, "label_id", None)
                        if counts_per_label.get(lid, 0) < max_instances_per_frame:
                            filtered_shapes.append(s)
                            counts_per_label[lid] = counts_per_label.get(lid, 0) + 1
                    shapes = filtered_shapes
                else:
                    shapes = shapes[:max_instances_per_frame]

            detected = len(shapes)
            totals["processed"] += 1
            totals["objects"] += detected

            if shapes:
                request = models.PatchedLabeledDataRequest(shapes=shapes)
                task.update_annotations(request, action=AnnotationUpdateAction.CREATE)
                totals["sent"] += len(shapes)
                if frame in automatic_frames and overwrite_auto:
                    task.remove_annotations(ids=automatic_frames[frame])

            if progress_callback:
                progress_callback({
                    "type": "frame",
                    "task_id": int(task.id),
                    "frame": frame + 1,
                    "total_frames": frame_count,
                    "totals": totals,
                })

        except Exception as exc:
            totals["failed"] += 1
            if progress_callback:
                progress_callback({
                    "type": "error",
                    "task_id": int(task.id),
                    "frame": frame + 1,
                    "error": str(exc),
                })

    return totals


def log_prediction_run(task_ids: List[int], model_name: str, summary: Dict[str, Any]) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = LOGS_DIR / "predictions.jsonl"
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "task_ids": task_ids,
        "model": model_name,
        **summary,
    }
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
