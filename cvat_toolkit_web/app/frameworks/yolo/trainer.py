from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.core.base_framework import BaseTrainer
from app.core.config import MODELS_DIR
from app.frameworks.yolo.dataset import build_yolo_dataset


class YoloTrainer(BaseTrainer):
    @property
    def name(self) -> str:
        return "yolo11"

    @property
    def supported_modes(self) -> List[str]:
        return ["detection", "segmentation", "pose"]

    def prepare_dataset(
        self,
        items: List[Dict[str, Any]],
        mode: str,
        label_names: Dict[int, str],
        output_dir: Path,
        seed: int = 42,
        include_empty: bool = False,
        crop_cfg: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        yaml_path, counts = build_yolo_dataset(
            items, mode, label_names, output_dir, seed=seed, include_empty=include_empty, crop_cfg=crop_cfg
        )
        return {"yaml_path": yaml_path, "counts": counts}

    def train(
        self,
        dataset_info: Dict[str, Any],
        mode: str,
        epochs: int,
        batch: int,
        image_size: int,
        device: str,
        output_dir: Path,
        metadata: Dict[str, Any],
        weights: Optional[str] = None,
        model_name: Optional[str] = None,
        log_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        rect: bool = False,
    ) -> Path:
        from ultralytics import YOLO

        yaml_path = dataset_info["yaml_path"]

        # Determina os pesos base (Nano, Small, Medium, Large ou custom)
        resolved_weights = weights
        if not resolved_weights:
            base_model = (model_name or "yolo11n").strip()
            if base_model.endswith(".pt"):
                base_name = base_model[:-3]
            else:
                base_name = base_model

            # Normaliza sufixo de acordo com a modalidade
            clean_base = base_name.replace("-seg", "").replace("-pose", "")
            if mode == "segmentation":
                resolved_weights = f"{clean_base}-seg.pt"
            elif mode == "pose":
                resolved_weights = f"{clean_base}-pose.pt"
            else:
                resolved_weights = f"{clean_base}.pt"

        from app.core.config import WEIGHTS_DIR

        # Se for um nome de modelo base oficial, direciona para a pasta de cache de pesos
        weights_path = Path(resolved_weights)
        if not weights_path.is_file():
            WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
            candidate = WEIGHTS_DIR / weights_path.name
            if candidate.is_file():
                resolved_weights = str(candidate)
            elif not weights_path.is_absolute():
                resolved_weights = str(candidate)

        if log_callback:
            rect_tag = " (rect=True, tamanho normal)" if rect else ""
            log_callback({
                "type": "log",
                "text": f"Iniciando treinamento com pesos base '{resolved_weights}', {epochs} épocas, batch {batch}, imgsz {image_size}{rect_tag}...",
            })

        model = YOLO(resolved_weights)

        # Registra callbacks do Ultralytics para capturar progresso das épocas
        def on_fit_epoch_end(trainer: Any) -> None:
            try:
                epoch = int(trainer.epoch) + 1
                total_epochs = int(trainer.epochs)
                metrics = trainer.metrics or {}
                # Obtém perdas
                loss_val = float(getattr(trainer, "loss", 0.0) or 0.0)
                # Formata log limpo
                if mode == "pose":
                    map50 = metrics.get("metrics/mAP50(P)", metrics.get("metrics/mAP50(B)", 0.0))
                elif mode == "segmentation":
                    map50 = metrics.get("metrics/mAP50(M)", metrics.get("metrics/mAP50(B)", 0.0))
                else:
                    map50 = metrics.get("metrics/mAP50(B)", metrics.get("metrics/mAP50(M)", 0.0))
                if log_callback:
                    log_callback({
                        "type": "epoch",
                        "epoch": epoch,
                        "total_epochs": total_epochs,
                        "percent": round((epoch / total_epochs) * 100, 1),
                        "loss": round(loss_val, 4),
                        "map50": round(float(map50), 4),
                        "text": f"Época {epoch}/{total_epochs} concluída - Loss: {loss_val:.4f} | mAP50: {float(map50):.4f}",
                    })
            except Exception:
                pass

        model.add_callback("on_fit_epoch_end", on_fit_epoch_end)

        result = model.train(
            data=str(yaml_path),
            epochs=epochs,
            batch=batch,
            imgsz=image_size,
            device=None if device == "auto" else device,
            project=str(output_dir),
            name="training",
            exist_ok=True,
            cache="disk",
            rect=rect,
            verbose=False,
            workers=2,
        )

        best = Path(result.save_dir) / "weights" / "best.pt"
        if not best.exists():
            raise RuntimeError(f"Treinamento encerrou sem gerar 'best.pt': {best}")

        destination = output_dir / "best.pt"
        destination.write_bytes(best.read_bytes())

        metrics = {
            key: float(value)
            for key, value in getattr(result, "results_dict", {}).items()
            if isinstance(value, (int, float))
        }

        now_utc = datetime.now(timezone.utc)
        resolved_fw = metadata.get("framework")
        if not resolved_fw or resolved_fw == "yolo11":
            if str(metadata.get("model_name", "")).startswith("yolo26") or "yolo26" in str(resolved_weights):
                resolved_fw = "yolo26"
            else:
                resolved_fw = self.name

        counts_meta = dataset_info.get("counts") or {}
        if mode == "pose" and counts_meta.get("kpt_shape") and "kpt_shape" not in metadata:
            metadata["kpt_shape"] = counts_meta["kpt_shape"]
            if counts_meta.get("kpt_names"):
                metadata["kpt_names"] = counts_meta["kpt_names"]

        metadata.update({
            "framework": resolved_fw,
            "mode": mode,
            "trained_at": now_utc.isoformat(),
            "trained_at_formatted": now_utc.strftime("%d/%m/%Y %H:%M:%S"),
            "epochs": epochs,
            "batch": batch,
            "image_size": image_size,
            "images_count": metadata.get("images_count") or metadata.get("images_selected", 0),
            "metrics": metrics,
            "ultralytics_version": __import__("ultralytics").__version__,
        })

        (output_dir / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if log_callback:
            log_callback({
                "type": "completed",
                "checkpoint": str(destination),
                "text": f"Treinamento concluído com sucesso! Modelo salvo em: {destination.name}",
            })

        return destination


def list_available_models() -> List[Dict[str, Any]]:
    """Varre models/ em busca de checkpoints com metadata.json."""
    found = []
    for metadata_path in MODELS_DIR.glob("*/run_*/metadata.json"):
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            checkpoint = metadata_path.parent / "best.pt"
            if checkpoint.is_file():
                run_name = f"{metadata_path.parent.parent.name}/{metadata_path.parent.name}"
                mode = metadata.get("mode", "detection")
                images_count = metadata.get("images_count") or metadata.get("images_selected", 0)
                metrics = metadata.get("metrics", {})
                if mode == "segmentation":
                    map50_val = metrics.get("metrics/mAP50(M)")
                elif mode == "pose":
                    map50_val = metrics.get("metrics/mAP50(P)")
                else:
                    map50_val = metrics.get("metrics/mAP50(B)")
                if map50_val is None:
                    map50_val = metrics.get("metrics/mAP50(B)") or metrics.get("map50")
                map50_str = f"{round(float(map50_val)*100, 1)}%" if isinstance(map50_val, (int, float)) else "-"

                trained_at = metadata.get("trained_at", "")
                trained_at_short = "-"
                if trained_at:
                    try:
                        trained_at_short = datetime.fromisoformat(trained_at.replace("Z", "+00:00")).strftime("%d/%m/%Y %H:%M")
                    except Exception:
                        trained_at_short = trained_at[:16].replace("T", " ")

                proj_name = metadata.get("project", {}).get("name") or metadata.get("project_name", "Manual/Importado")
                run_display = metadata_path.parent.name
                mode_desc = "Segmentação" if mode == "segmentation" else ("Pose" if mode == "pose" else "Detecção")
                parts = [run_display, f"({mode_desc})"]
                if trained_at_short != "-":
                    parts.append(f"• {trained_at_short}")
                if images_count:
                    parts.append(f"• {images_count} imgs")
                if map50_str != "-":
                    parts.append(f"• mAP50: {map50_str}")

                dropdown_label = " ".join(parts)

                found.append({
                    "id": run_name,
                    "checkpoint_path": str(checkpoint),
                    "run_dir": str(metadata_path.parent),
                    "mode": mode,
                    "framework": metadata.get("framework", "yolo11"),
                    "trained_at": trained_at,
                    "trained_at_short": trained_at_short,
                    "images_count": images_count,
                    "images_selected": images_count,
                    "epochs": metadata.get("epochs", 0),
                    "metrics": metrics,
                    "map50": map50_str,
                    "label_ids": metadata.get("label_ids", {}),
                    "class_mapping": metadata.get("class_mapping", {}),
                    "project_name": proj_name,
                    "dropdown_label": dropdown_label,
                })
        except Exception:
            continue
    return sorted(found, key=lambda x: x["trained_at"], reverse=True)
