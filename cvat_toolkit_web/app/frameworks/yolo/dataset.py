from __future__ import annotations

import io
import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from app.core.config import DATA_DIR
from app.frameworks.yolo.annotations import (
    _value,
    clip_polygon_to_rect,
    clip_pose_to_rect,
    clip_rectangle_to_rect,
    infer_flip_idx,
    polygon_to_bbox,
    polygon_to_yolo,
    pose_to_yolo,
    rectangle_to_yolo,
    shapes_from,
)


def get_cached_frame_bytes(task: Any, frame: int) -> bytes:
    cache = DATA_DIR / "cache" / f"task_{int(task.id)}" / f"frame_{frame:08d}.bin"
    if cache.is_file() and cache.stat().st_size:
        return cache.read_bytes()
    cache.parent.mkdir(parents=True, exist_ok=True)
    content = task.get_frame(frame, quality="original").read()
    temp = cache.with_suffix(".part")
    temp.write_bytes(content)
    temp.replace(cache)
    return content


def _extract_point_pair(points: Any) -> Optional[Tuple[float, float]]:
    if isinstance(points, str):
        vals = [float(p) for p in points.replace(",", " ").split() if p.strip()]
    else:
        vals = [float(p) for p in (points or [])]
    if len(vals) < 2:
        return None
    return vals[0], vals[1]


def collect_task_items(
    task: Any,
    mode: str,
    derive_polygons: bool = True,
    include_empty: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    skeleton_schemas: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    meta = task.get_meta()
    frame_count = int(_value(meta, "size", 0))
    deleted_frames = set(_value(meta, "deleted_frames", []) or [])

    annotations = task.get_annotations()
    all_shapes = shapes_from(annotations)
    by_frame: Dict[int, List[Dict[str, Any]]] = {}

    if mode == "pose":
        rects_by_group: Dict[Tuple[int, int], Tuple[int, List[float]]] = {}
        standalone_points_by_frame: Dict[int, List[Any]] = defaultdict(list)
        frames_with_skeleton: set = set()

        for shape in all_shapes:
            kind = str(_value(shape, "type", "")).lower()
            frame_idx = int(_value(shape, "frame", 0))
            if frame_idx in deleted_frames:
                continue
            group_id = int(_value(shape, "group", 0) or 0)
            if kind == "rectangle" and group_id > 0:
                pts = _value(shape, "points", []) or []
                if len(pts) >= 4:
                    rects_by_group[(frame_idx, group_id)] = (int(_value(shape, "label_id")), list(pts[:4]))

        for shape in all_shapes:
            kind = str(_value(shape, "type", "")).lower()
            frame_idx = int(_value(shape, "frame", 0))
            if frame_idx in deleted_frames:
                continue
            if kind == "skeleton":
                frames_with_skeleton.add(frame_idx)
                label_id = int(_value(shape, "label_id"))
                elements = list(_value(shape, "elements", []) or [])
                schema = (skeleton_schemas or {}).get(label_id)
                if schema and schema.get("sublabels"):
                    sublabels = schema["sublabels"]
                    sub_ids = [int(sl["id"]) for sl in sublabels]
                    kpt_names = [str(sl["name"]) for sl in sublabels]
                else:
                    sub_ids = sorted({int(_value(el, "label_id")) for el in elements})
                    kpt_names = [str(sid) for sid in sub_ids]

                elem_map = {int(_value(el, "label_id")): el for el in elements}
                keypoints: List[Tuple[float, float, int]] = []
                for sid in sub_ids:
                    el = elem_map.get(sid)
                    if el is None or bool(_value(el, "outside", False)):
                        keypoints.append((0.0, 0.0, 0))
                        continue
                    pair = _extract_point_pair(_value(el, "points", []))
                    if pair is None:
                        keypoints.append((0.0, 0.0, 0))
                        continue
                    vis = 1 if bool(_value(el, "occluded", False)) else 2
                    keypoints.append((pair[0], pair[1], vis))

                if any(v > 0 for _, _, v in keypoints):
                    group_id = int(_value(shape, "group", 0) or 0)
                    bbox_info = rects_by_group.get((frame_idx, group_id)) if group_id > 0 else None
                    by_frame.setdefault(frame_idx, []).append({
                        "type": "pose",
                        "label_id": label_id,
                        "bbox": bbox_info[1] if bbox_info else None,
                        "keypoints": keypoints,
                        "kpt_names": kpt_names,
                    })
            elif kind == "points":
                standalone_points_by_frame[frame_idx].append(shape)

        # Fallback para projetos que usam shapes 'points' (agrupados ou multiponto) sem skeleton
        for frame_idx, pt_shapes in standalone_points_by_frame.items():
            if frame_idx in frames_with_skeleton:
                continue
            by_group: Dict[int, List[Any]] = defaultdict(list)
            ungrouped: List[Any] = []
            for s in pt_shapes:
                gid = int(_value(s, "group", 0) or 0)
                if gid > 0:
                    by_group[gid].append(s)
                else:
                    ungrouped.append(s)

            for gid, grp_shapes in by_group.items():
                grp_shapes_sorted = sorted(grp_shapes, key=lambda s: int(_value(s, "label_id", 0)))
                keypoints = []
                kpt_names = []
                for gs in grp_shapes_sorted:
                    raw_pts = list(_value(gs, "points", []) or [])
                    vis = 0 if bool(_value(gs, "outside", False)) else (1 if bool(_value(gs, "occluded", False)) else 2)
                    for i in range(0, len(raw_pts) - 1, 2):
                        keypoints.append((float(raw_pts[i]), float(raw_pts[i + 1]), vis))
                        kpt_names.append(str(_value(gs, "label_id", len(kpt_names))))
                if any(v > 0 for _, _, v in keypoints):
                    bbox_info = rects_by_group.get((frame_idx, gid))
                    lbl = bbox_info[0] if bbox_info else int(_value(grp_shapes_sorted[0], "label_id"))
                    by_frame.setdefault(frame_idx, []).append({
                        "type": "pose",
                        "label_id": lbl,
                        "bbox": bbox_info[1] if bbox_info else None,
                        "keypoints": keypoints,
                        "kpt_names": kpt_names,
                    })

            if ungrouped:
                # Se houver shapes multiponto (>= 4 coords), cada shape é uma instância; caso contrário agrupa os pontos do frame
                multi_shapes = [s for s in ungrouped if len(_value(s, "points", []) or []) >= 4]
                single_shapes = [s for s in ungrouped if len(_value(s, "points", []) or []) == 2]
                for ms in multi_shapes:
                    raw_pts = list(_value(ms, "points", []) or [])
                    vis = 0 if bool(_value(ms, "outside", False)) else (1 if bool(_value(ms, "occluded", False)) else 2)
                    keypoints = [
                        (float(raw_pts[i]), float(raw_pts[i + 1]), vis)
                        for i in range(0, len(raw_pts) - 1, 2)
                    ]
                    if any(v > 0 for _, _, v in keypoints):
                        by_frame.setdefault(frame_idx, []).append({
                            "type": "pose",
                            "label_id": int(_value(ms, "label_id")),
                            "bbox": None,
                            "keypoints": keypoints,
                            "kpt_names": [f"kpt_{i}" for i in range(len(keypoints))],
                        })
                if single_shapes:
                    single_sorted = sorted(single_shapes, key=lambda s: int(_value(s, "label_id", 0)))
                    keypoints = []
                    kpt_names = []
                    for ss in single_sorted:
                        pair = _extract_point_pair(_value(ss, "points", []))
                        if pair:
                            vis = 0 if bool(_value(ss, "outside", False)) else (1 if bool(_value(ss, "occluded", False)) else 2)
                            keypoints.append((pair[0], pair[1], vis))
                            kpt_names.append(str(_value(ss, "label_id", len(kpt_names))))
                    if any(v > 0 for _, _, v in keypoints):
                        by_frame.setdefault(frame_idx, []).append({
                            "type": "pose",
                            "label_id": int(_value(single_sorted[0], "label_id")),
                            "bbox": None,
                            "keypoints": keypoints,
                            "kpt_names": kpt_names,
                        })
    else:
        for shape in all_shapes:
            kind = str(_value(shape, "type", "")).lower()
            if kind not in {"rectangle", "polygon"}:
                continue
            frame_idx = int(_value(shape, "frame", 0))
            if frame_idx in deleted_frames:
                continue
            if (mode == "detection" and (kind == "rectangle" or derive_polygons)) or (
                mode == "segmentation" and kind == "polygon"
            ):
                by_frame.setdefault(frame_idx, []).append({
                    "type": kind,
                    "label_id": int(_value(shape, "label_id")),
                    "points": _value(shape, "points", []),
                })

    active_frames = [f for f in range(frame_count) if f not in deleted_frames]
    total_active = len(active_frames)
    items = []
    for idx, frame in enumerate(active_frames):
        objects = by_frame.get(frame, [])
        if not objects and not include_empty:
            continue

        if on_progress and (idx % 5 == 0 or idx == total_active - 1):
            on_progress(
                idx + 1,
                total_active,
                f"📥 Baixando e verificando frame {idx + 1}/{total_active} (Tarefa #{task.id})...",
            )

        items.append({
            "task_id": int(task.id),
            "frame": frame,
            "objects": objects,
            "image_bytes": get_cached_frame_bytes(task, frame),
        })
    return items


def split_dataset(
    items: List[Dict[str, Any]], seed: int = 42
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Separa treino e validação por tarefa ou com janela temporal se tarefa única."""
    if len(items) < 2:
        raise ValueError("São necessárias pelo menos duas imagens anotadas para treino e validação.")
    task_ids = sorted({item["task_id"] for item in items})
    rng = random.Random(seed)
    if len(task_ids) > 1:
        rng.shuffle(task_ids)
        val_tasks = set(task_ids[: max(1, round(len(task_ids) * 0.2))])
        train = [item for item in items if item["task_id"] not in val_tasks]
        val = [item for item in items if item["task_id"] in val_tasks]
        if train and val:
            return train, val

    ordered = sorted(items, key=lambda item: item["frame"])
    split_at = max(1, min(len(ordered) - 1, round(len(ordered) * 0.8)))
    gap = max(1, len(ordered) // 50)
    train, val = ordered[: max(1, split_at - gap)], ordered[min(len(ordered) - 1, split_at + gap) :]
    if not train or not val:
        raise ValueError("Uma única tarefa precisa de mais imagens para separar treino e validação com intervalo temporal.")
    return train, val


def select_stratified(
    items: List[Dict[str, Any]], count: int, seed: int = 42
) -> List[Dict[str, Any]]:
    groups: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for item in items:
        counts: Dict[int, int] = defaultdict(int)
        for obj in item["objects"]:
            counts[int(obj["label_id"])] += 1
        dominant = min(counts, key=lambda label: (-counts[label], label))
        groups[dominant].append(item)

    rng = random.Random(seed)
    chosen = []
    fractions = {label: count * len(group) / len(items) for label, group in groups.items()}
    allocations = {label: min(len(group), int(fractions[label])) for label, group in groups.items()}
    remaining = count - sum(allocations.values())

    for label in sorted(groups, key=lambda key: fractions[key] - allocations[key], reverse=True):
        if remaining <= 0:
            break
        extra = min(remaining, len(groups[label]) - allocations[label])
        allocations[label] += extra
        remaining -= extra

    for label, group in groups.items():
        rng.shuffle(group)
        chosen.extend(group[: allocations[label]])
    rng.shuffle(chosen)
    return chosen


def resolve_crop_box(img_w: int, img_h: int, crop_cfg: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """Resolve (x1, y1, x2, y2) dentro dos limites da imagem, alinhado com a prévia do frontend."""
    req_w = max(1, int(crop_cfg.get("crop_width") or img_w))
    req_h = max(1, int(crop_cfg.get("crop_height") or img_h))
    req_x = max(0, int(crop_cfg.get("crop_x") or 0))
    req_y = max(0, int(crop_cfg.get("crop_y") or 0))

    sw = min(req_w, img_w)
    sh = min(req_h, img_h)
    sx = max(0, min(req_x, img_w - sw))
    sy = max(0, min(req_y, img_h - sh))
    return sx, sy, sx + sw, sy + sh


def _clip_item_objects_for_crop(
    objects: List[Dict[str, Any]],
    mode: str,
    rx1: int,
    ry1: int,
    rx2: int,
    ry2: int,
) -> List[Dict[str, Any]]:
    """Recorta objetos de um frame para dentro de [rx1, ry1, rx2, ry2] sem alterar o original."""
    kept: List[Dict[str, Any]] = []
    for obj in objects:
        kind = obj["type"]
        if kind == "pose":
            clipped_pose = clip_pose_to_rect(obj.get("bbox"), obj["keypoints"], rx1, ry1, rx2, ry2)
            if clipped_pose is not None:
                c_bbox, c_kpts = clipped_pose
                kept.append({
                    "type": "pose",
                    "label_id": obj["label_id"],
                    "bbox": c_bbox,
                    "keypoints": c_kpts,
                    "kpt_names": obj.get("kpt_names", []),
                })
            continue
        points = obj["points"]
        if kind == "polygon":
            if mode == "detection":
                min_x, min_y, max_x, max_y = polygon_to_bbox(points)
                clipped = clip_rectangle_to_rect([min_x, min_y, max_x, max_y], rx1, ry1, rx2, ry2)
                if clipped is not None:
                    kept.append({"type": "rectangle", "label_id": obj["label_id"], "points": clipped})
            else:
                clipped = clip_polygon_to_rect(points, rx1, ry1, rx2, ry2)
                if clipped is not None:
                    kept.append({"type": "polygon", "label_id": obj["label_id"], "points": clipped})
        else:
            clipped = clip_rectangle_to_rect(points, rx1, ry1, rx2, ry2)
            if clipped is not None:
                kept.append({"type": "rectangle", "label_id": obj["label_id"], "points": clipped})
    return kept


def render_crop_preview_image(image_bytes: bytes, crop_cfg: Dict[str, Any]) -> bytes:
    """Gera imagem comparativa (Original com caixa ciano + coordenadas | Recorte) para salvar junto ao modelo."""
    orig = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    orig_w, orig_h = orig.size
    rx1, ry1, rx2, ry2 = resolve_crop_box(orig_w, orig_h, crop_cfg)
    crop_w, crop_h = rx2 - rx1, ry2 - ry1

    cropped = orig.crop((rx1, ry1, rx2, ry2))

    # Escurece fora da área recortada para destacar o posicionamento exato
    darkened = Image.eval(orig, lambda p: int(p * 0.35))
    highlighted = darkened.copy()
    highlighted.paste(cropped, (rx1, ry1))

    draw = ImageDraw.Draw(highlighted)
    line_w = max(3, orig_w // 450)
    draw.rectangle([rx1, ry1, rx2 - 1, ry2 - 1], outline=(0, 229, 255), width=line_w)

    font = ImageFont.load_default()
    tag = f"{crop_w}x{crop_h} px (X={rx1}, Y={ry1})"
    draw.rectangle([rx1 + 4, ry1 + 4, rx1 + 4 + len(tag) * 7 + 8, ry1 + 22], fill=(0, 229, 255))
    draw.text((rx1 + 8, ry1 + 7), tag, fill=(10, 15, 20), font=font)

    target_h = 540
    left_w = max(1, round(orig_w * (target_h / orig_h)))
    right_w = max(1, round(crop_w * (target_h / crop_h)))
    left_img = highlighted.resize((left_w, target_h), Image.Resampling.LANCZOS)
    right_img = cropped.resize((right_w, target_h), Image.Resampling.LANCZOS)

    header_h = 46
    gap = 12
    canvas = Image.new("RGB", (left_w + gap + right_w, header_h + target_h), (24, 26, 32))
    canvas.paste(left_img, (0, header_h))
    canvas.paste(right_img, (left_w + gap, header_h))

    cdraw = ImageDraw.Draw(canvas)
    cdraw.text(
        (12, 8),
        f"TRATAMENTO DE TREINO | Original: {orig_w}x{orig_h}px -> Recorte: {crop_w}x{crop_h}px em (X={rx1}, Y={ry1})",
        fill=(235, 240, 245),
        font=font,
    )
    cdraw.text(
        (12, 26),
        f"Esquerda: Posicionamento na imagem original | Direita: Entrada exata usada no treinamento",
        fill=(0, 229, 255),
        font=font,
    )

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def build_yolo_dataset(
    items: List[Dict[str, Any]],
    mode: str,
    label_names: Dict[int, str],
    output_dir: Path,
    seed: int = 42,
    include_empty: bool = False,
    crop_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, Dict[str, Any]]:
    crop_active = bool(crop_cfg and crop_cfg.get("crop_enabled"))
    prepared_items: List[Dict[str, Any]] = []
    annotations_before = 0
    annotations_kept = 0
    ref_orig_size: Optional[Tuple[int, int]] = None
    ref_crop_box: Optional[Tuple[int, int, int, int]] = None

    if crop_active and crop_cfg is not None:
        for item in items:
            annotations_before += len(item["objects"])
            with Image.open(io.BytesIO(item["image_bytes"])) as probe:
                orig_w, orig_h = probe.size
            rx1, ry1, rx2, ry2 = resolve_crop_box(orig_w, orig_h, crop_cfg)
            if ref_orig_size is None:
                ref_orig_size = (orig_w, orig_h)
                ref_crop_box = (rx1, ry1, rx2, ry2)
            clipped_objs = _clip_item_objects_for_crop(item["objects"], mode, rx1, ry1, rx2, ry2)
            annotations_kept += len(clipped_objs)
            prepared_items.append({
                **item,
                "objects": clipped_objs,
                "_crop_box": (rx1, ry1, rx2, ry2),
            })
    else:
        for item in items:
            annotations_before += len(item["objects"])
            annotations_kept += len(item["objects"])
            prepared_items.append(item)

    annotated = [item for item in prepared_items if item["objects"]]
    if len(annotated) < 2:
        if crop_active:
            raise ValueError(
                "Após aplicar o recorte selecionado, restaram menos de 2 imagens com anotações dentro da área recortada."
            )
        raise ValueError("O dataset precisa de ao menos duas imagens compatíveis anotadas.")

    selected = prepared_items if include_empty else annotated
    rng = random.Random(seed)
    rng.shuffle(selected)
    train, val = split_dataset(selected, seed)
    classes = sorted(
        {obj["label_id"] for item in annotated for obj in item["objects"]},
        key=lambda x: label_names.get(x, str(x)).casefold(),
    )
    class_index = {label_id: index for index, label_id in enumerate(classes)}

    nkpt = 0
    kpt_names_by_cls: Dict[int, List[str]] = {}
    flip_idx: List[int] = []
    if mode == "pose":
        nkpt = max((len(obj.get("keypoints", [])) for item in annotated for obj in item["objects"]), default=0)
        if nkpt < 1:
            raise ValueError("Nenhum keypoint válido encontrado para o treinamento de Pose.")
        for item in annotated:
            for obj in item["objects"]:
                cidx = class_index[obj["label_id"]]
                if cidx not in kpt_names_by_cls and obj.get("kpt_names"):
                    names_list = list(obj["kpt_names"])
                    while len(names_list) < nkpt:
                        names_list.append(f"kpt_{len(names_list)}")
                    kpt_names_by_cls[cidx] = names_list[:nkpt]
        if kpt_names_by_cls:
            first_names = next(iter(kpt_names_by_cls.values()))
            if all(names == first_names for names in kpt_names_by_cls.values()):
                flip_idx = infer_flip_idx(first_names)

    output_dir.mkdir(parents=True, exist_ok=False)
    first_image_size: Optional[Tuple[int, int]] = None
    max_side = 0
    for split_name, split_items in (("train", train), ("val", val)):
        for item in split_items:
            image = Image.open(io.BytesIO(item["image_bytes"])).convert("RGB")
            if "_crop_box" in item:
                image = image.crop(item["_crop_box"])
            width, height = image.size
            if first_image_size is None:
                first_image_size = (width, height)
            max_side = max(max_side, width, height)
            image_path = output_dir / "images" / split_name / f"task_{item['task_id']}_frame_{item['frame']:08d}.jpg"
            label_path = output_dir / "labels" / split_name / f"task_{item['task_id']}_frame_{item['frame']:08d}.txt"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            label_path.parent.mkdir(parents=True, exist_ok=True)
            image.save(image_path, quality=95)

            rows: List[str] = []
            for obj in item["objects"]:
                if mode == "pose":
                    kpts = list(obj["keypoints"])
                    while len(kpts) < nkpt:
                        kpts.append((0.0, 0.0, 0))
                    coords = pose_to_yolo(obj.get("bbox"), kpts[:nkpt], width, height)
                    bbox_str = " ".join(f"{value:.6f}" for value in coords[:4])
                    kpt_parts: List[str] = []
                    for i in range(4, len(coords), 3):
                        kpt_parts.append(f"{coords[i]:.6f} {coords[i + 1]:.6f} {int(coords[i + 2])}")
                    rows.append(f"{class_index[obj['label_id']]} {bbox_str} " + " ".join(kpt_parts))
                    continue

                points = obj["points"]
                if mode == "detection":
                    if obj["type"] == "polygon":
                        min_x, min_y, max_x, max_y = polygon_to_bbox(points)
                        coords = rectangle_to_yolo([min_x, min_y, max_x, max_y], width, height)
                    else:
                        coords = rectangle_to_yolo(points, width, height)
                else:
                    coords = polygon_to_yolo(points, width, height)
                rows.append(f"{class_index[obj['label_id']]} " + " ".join(f"{value:.6f}" for value in coords))
            label_path.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")

    yaml_lines = [
        "path: " + str(output_dir.resolve()).replace("\\", "/"),
        "train: images/train",
        "val: images/val",
    ]
    if mode == "pose":
        yaml_lines.append(f"kpt_shape: [{nkpt}, 3]")
        if flip_idx:
            yaml_lines.append("flip_idx: " + json.dumps(flip_idx))
    yaml_lines.append("names:")
    for i, label_id in enumerate(classes):
        yaml_lines.append(f"  {i}: {json.dumps(label_names.get(label_id, str(label_id)), ensure_ascii=False)}")
    if mode == "pose" and kpt_names_by_cls:
        yaml_lines.append("kpt_names:")
        for i in range(len(classes)):
            names_for_cls = kpt_names_by_cls.get(i, [f"kpt_{k}" for k in range(nkpt)])
            yaml_lines.append(f"  {i}:")
            for kname in names_for_cls:
                yaml_lines.append(f"    - {json.dumps(kname, ensure_ascii=False)}")

    yaml_path = output_dir / "dataset.yaml"
    yaml_path.write_text("\n".join(yaml_lines) + "\n", encoding="utf-8")
    summary: Dict[str, Any] = {
        "selected": len(selected),
        "train": len(train),
        "val": len(val),
        "annotations_before": annotations_before,
        "annotations_kept": annotations_kept,
        "image_size_px": list(first_image_size) if first_image_size else None,
        "max_side": max_side,
    }
    if mode == "pose":
        summary["kpt_shape"] = [nkpt, 3]
        summary["kpt_names"] = kpt_names_by_cls
        summary["has_flip_idx"] = bool(flip_idx)
    if crop_active and ref_orig_size and ref_crop_box:
        rx1, ry1, rx2, ry2 = ref_crop_box
        summary["treatment"] = {
            "crop_enabled": True,
            "original_width": ref_orig_size[0],
            "original_height": ref_orig_size[1],
            "crop_x": rx1,
            "crop_y": ry1,
            "crop_width": rx2 - rx1,
            "crop_height": ry2 - ry1,
        }
    return yaml_path, summary
