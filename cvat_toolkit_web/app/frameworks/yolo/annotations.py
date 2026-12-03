from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class DatasetStats:
    images: int
    annotated_images: int
    empty_images: int
    rectangles: int
    polygons: int
    labels: Dict[str, int]
    incompatible: Dict[str, int]


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def shapes_from(annotations: Any) -> List[Any]:
    return list(_value(annotations, "shapes", []) or [])


def normalize_points(points: Any) -> List[float]:
    if isinstance(points, str):
        values = [float(part) for part in points.replace(",", " ").split()]
    else:
        values = [float(part) for part in points]
    if len(values) < 4 or len(values) % 2:
        raise ValueError("A shape precisa de pelo menos dois pares de coordenadas.")
    return values


def polygon_to_bbox(points: Any) -> Tuple[float, float, float, float]:
    values = normalize_points(points)
    xs = values[0::2]
    ys = values[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def rectangle_to_yolo(points: Any, width: int, height: int) -> Tuple[float, float, float, float]:
    x1, y1, x2, y2 = normalize_points(points)[:4]
    left, right = sorted((max(0.0, min(float(width), x1)), max(0.0, min(float(width), x2))))
    top, bottom = sorted((max(0.0, min(float(height), y1)), max(0.0, min(float(height), y2))))
    if right <= left or bottom <= top:
        raise ValueError("Bounding box vazio ou fora da imagem.")
    return ((left + right) / (2 * width), (top + bottom) / (2 * height), (right - left) / width, (bottom - top) / height)


def polygon_to_yolo(points: Any, width: int, height: int) -> List[float]:
    values = normalize_points(points)
    if len(values) < 6:
        raise ValueError("Um polígono precisa de pelo menos três pontos.")
    result: List[float] = []
    for index, value in enumerate(values):
        limit = width if index % 2 == 0 else height
        result.append(max(0.0, min(float(limit), value)) / limit)
    return result


def polygon_area(points: Any) -> float:
    """Calcula a área de um polígono [x1, y1, x2, y2, ...] pela fórmula do cadarço."""
    values = normalize_points(points) if not isinstance(points, list) or (points and not isinstance(points[0], (int, float))) else points
    n = len(values) // 2
    if n < 3:
        return 0.0
    xs = values[0::2]
    ys = values[1::2]
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += xs[i] * ys[j] - xs[j] * ys[i]
    return abs(area) * 0.5


def _clip_poly_edge(poly: List[Tuple[float, float]], inside_fn, intersect_fn) -> List[Tuple[float, float]]:
    if not poly:
        return []
    out: List[Tuple[float, float]] = []
    prev = poly[-1]
    prev_in = inside_fn(prev)
    for curr in poly:
        curr_in = inside_fn(curr)
        if curr_in:
            if not prev_in:
                out.append(intersect_fn(prev, curr))
            out.append(curr)
        elif prev_in:
            out.append(intersect_fn(prev, curr))
        prev = curr
        prev_in = curr_in
    return out


def clip_polygon_to_rect(
    points: Any,
    rx1: float,
    ry1: float,
    rx2: float,
    ry2: float,
    min_area_ratio: float = 0.15,
) -> Optional[List[float]]:
    """Recorta um polígono pela caixa [rx1, ry1, rx2, ry2] e translada para a origem (0, 0) do recorte."""
    values = normalize_points(points)
    if len(values) < 6:
        return None
    poly = [(values[i], values[i + 1]) for i in range(0, len(values), 2)]
    orig_area = polygon_area(values)
    if orig_area <= 1.0:
        return None

    def _lerp_x(p1: Tuple[float, float], p2: Tuple[float, float], bx: float) -> Tuple[float, float]:
        dx = p2[0] - p1[0]
        t = 0.0 if abs(dx) < 1e-9 else (bx - p1[0]) / dx
        return (bx, p1[1] + t * (p2[1] - p1[1]))

    def _lerp_y(p1: Tuple[float, float], p2: Tuple[float, float], by: float) -> Tuple[float, float]:
        dy = p2[1] - p1[1]
        t = 0.0 if abs(dy) < 1e-9 else (by - p1[1]) / dy
        return (p1[0] + t * (p2[0] - p1[0]), by)

    poly = _clip_poly_edge(poly, lambda p: p[0] >= rx1, lambda a, b: _lerp_x(a, b, rx1))
    poly = _clip_poly_edge(poly, lambda p: p[0] <= rx2, lambda a, b: _lerp_x(a, b, rx2))
    poly = _clip_poly_edge(poly, lambda p: p[1] >= ry1, lambda a, b: _lerp_y(a, b, ry1))
    poly = _clip_poly_edge(poly, lambda p: p[1] <= ry2, lambda a, b: _lerp_y(a, b, ry2))

    # Remove vértices consecutivos duplicados
    dedup: List[Tuple[float, float]] = []
    for x, y in poly:
        tx = max(0.0, min(rx2 - rx1, x - rx1))
        ty = max(0.0, min(ry2 - ry1, y - ry1))
        if not dedup or abs(dedup[-1][0] - tx) > 1e-3 or abs(dedup[-1][1] - ty) > 1e-3:
            dedup.append((tx, ty))
    if len(dedup) >= 2 and abs(dedup[0][0] - dedup[-1][0]) <= 1e-3 and abs(dedup[0][1] - dedup[-1][1]) <= 1e-3:
        dedup.pop()
    if len(dedup) < 3:
        return None

    flat: List[float] = []
    for tx, ty in dedup:
        flat.extend([tx, ty])
    new_area = polygon_area(flat)
    if new_area < max(4.0, orig_area * min_area_ratio):
        return None
    return flat


def clip_rectangle_to_rect(
    points: Any,
    rx1: float,
    ry1: float,
    rx2: float,
    ry2: float,
    min_area_ratio: float = 0.15,
) -> Optional[List[float]]:
    """Recorta uma bounding box [x1, y1, x2, y2] para dentro de [rx1, ry1, rx2, ry2] e translada para (0, 0)."""
    x1, y1, x2, y2 = normalize_points(points)[:4]
    bx1, bx2 = sorted((x1, x2))
    by1, by2 = sorted((y1, y2))
    orig_area = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    if orig_area <= 1.0:
        return None

    nx1 = max(rx1, bx1)
    ny1 = max(ry1, by1)
    nx2 = min(rx2, bx2)
    ny2 = min(ry2, by2)
    if nx2 <= nx1 or ny2 <= ny1:
        return None
    new_area = (nx2 - nx1) * (ny2 - ny1)
    if new_area < max(4.0, orig_area * min_area_ratio):
        return None
    return [nx1 - rx1, ny1 - ry1, nx2 - rx1, ny2 - ry1]


def analyze_annotations(annotations: Any, frame_count: int, label_names: Dict[int, str]) -> DatasetStats:
    shapes = shapes_from(annotations)
    frames = {int(_value(shape, "frame", -1)) for shape in shapes}
    labels: Counter[str] = Counter()
    incompatible: Counter[str] = Counter()
    rectangles = polygons = 0

    for shape in shapes:
        kind = str(_value(shape, "type", "unknown")).lower()
        label_id = int(_value(shape, "label_id", -1))
        labels[label_names.get(label_id, f"ID {label_id}")] += 1
        if kind == "rectangle":
            rectangles += 1
        elif kind == "polygon":
            polygons += 1
        else:
            incompatible[kind] += 1

    for key in ("tracks", "tags"):
        values = list(_value(annotations, key, []) or [])
        if values:
            incompatible[key] += len(values)

    return DatasetStats(
        images=frame_count,
        annotated_images=len(frames),
        empty_images=max(0, frame_count - len(frames)),
        rectangles=rectangles,
        polygons=polygons,
        labels=dict(labels),
        incompatible=dict(incompatible),
    )
