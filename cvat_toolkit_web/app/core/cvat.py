from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
from cvat_sdk import Client
from cvat_sdk.api_client import Configuration

from app.core.config import Settings


def get_cvat_client() -> Client:
    """Retorna uma instância conectada do CVAT SDK."""
    current_settings = Settings.load()
    if current_settings.token:
        client = Client(url=current_settings.host, check_server_version=False)
        client.api_client.set_default_header("Authorization", f"Token {current_settings.token}")
        return client
    if current_settings.username and current_settings.password:
        client = Client(url=current_settings.host, check_server_version=False)
        client.login((current_settings.username, current_settings.password))
        return client
    return Client(url=current_settings.host, check_server_version=False)


def check_cvat_connection() -> Dict[str, Any]:
    """Testa a conectividade com o CVAT e retorna status e versão."""
    current_settings = Settings.load()
    try:
        with get_cvat_client() as client:
            # Testa consulta listando projetos
            _ = next(iter(client.projects.list()), None)
            return {
                "connected": True,
                "host": current_settings.host,
                "message": "Conectado ao CVAT com sucesso",
            }
    except Exception as exc:
        return {
            "connected": False,
            "host": current_settings.host,
            "message": f"Falha na conexão: {str(exc)}",
        }


def list_projects() -> List[Dict[str, Any]]:
    """Lista todos os projetos disponíveis em todas as organizações visíveis pela conta e pessoais."""
    with get_cvat_client() as client:
        projects = []
        seen_ids = set()

        # 1. Projetos pessoais (sem organização)
        try:
            client.organization_slug = ""
            for p in client.projects.list():
                if p.id not in seen_ids:
                    seen_ids.add(p.id)
                    projects.append({
                        "id": int(p.id),
                        "name": str(p.name),
                        "organization": "",
                        "display_name": f"{p.name} (Sem organização)",
                    })
        except Exception:
            pass

        # 2. Projetos em cada organização acessível
        try:
            orgs = list(client.organizations.list())
            for org in orgs:
                slug = getattr(org, "slug", "")
                name = getattr(org, "name", slug)
                client.organization_slug = slug
                for p in client.projects.list():
                    if p.id not in seen_ids:
                        seen_ids.add(p.id)
                        projects.append({
                            "id": int(p.id),
                            "name": str(p.name),
                            "organization": slug,
                            "display_name": f"{p.name} [{slug}]",
                        })
        except Exception:
            pass

        return sorted(projects, key=lambda x: (x.get("organization") or "", x["name"].lower()))


def list_organizations() -> List[Dict[str, str]]:
    """Lista todas as organizações CVAT acessíveis pela conta."""
    with get_cvat_client() as client:
        try:
            return [
                {
                    "slug": str(getattr(org, "slug", "")),
                    "name": str(getattr(org, "name", "") or getattr(org, "slug", "")),
                }
                for org in client.organizations.list()
                if getattr(org, "slug", None)
            ]
        except Exception:
            return []


def inspect_task_workflow(task: Any) -> Dict[str, Any]:
    """
    Analisa os jobs e status da tarefa no CVAT e retorna indicadores estruturados:
    is_completed, stage, state, status, label amigável e classe de estilo.
    """
    try:
        jobs = list(task.get_jobs())
        if not jobs:
            return {
                "completed": False,
                "status": "empty",
                "stage": "annotation",
                "state": "sem jobs",
                "label": "Sem Jobs",
                "badge_class": "badge bg-secondary-subtle text-secondary border",
            }

        stages = [getattr(getattr(j, "stage", None), "value", str(getattr(j, "stage", ""))) for j in jobs]
        states = [getattr(getattr(j, "state", None), "value", str(getattr(j, "state", ""))) for j in jobs]
        raw_status = getattr(getattr(task, "status", None), "value", str(getattr(task, "status", ""))).lower()

        # Se todos os jobs estão 'completed'
        all_completed = all(s == "completed" for s in states)
        has_validation = any(s == "validation" for s in stages) or raw_status == "validation"
        has_in_progress = any(s == "in progress" for s in states)

        if all_completed:
            return {
                "completed": True,
                "status": "completed",
                "stage": stages[0] if stages else "annotation",
                "state": "completed",
                "label": "Validado / Concluído",
                "badge_class": "badge bg-success-subtle text-success border border-success-subtle",
            }

        if has_validation:
            if has_in_progress:
                return {
                    "completed": False,
                    "status": "validation",
                    "stage": "validation",
                    "state": "in progress",
                    "label": "Em Validação",
                    "badge_class": "badge bg-info-subtle text-info-emphasis border border-info-subtle",
                }
            return {
                "completed": False,
                "status": "validation",
                "stage": "validation",
                "state": "new",
                "label": "Pré-Anotado (Validação)",
                "badge_class": "badge bg-warning-subtle text-warning-emphasis border border-warning-subtle",
            }

        if has_in_progress:
            return {
                "completed": False,
                "status": "annotation",
                "stage": "annotation",
                "state": "in progress",
                "label": "Em Anotação",
                "badge_class": "badge bg-primary-subtle text-primary border border-primary-subtle",
            }

        return {
            "completed": False,
            "status": "annotation",
            "stage": "annotation",
            "state": states[0] if states else "new",
            "label": "Novo / Sem Anotação",
            "badge_class": "badge bg-secondary-subtle text-secondary border",
        }
    except Exception as exc:
        return {
            "completed": False,
            "status": "unknown",
            "stage": "unknown",
            "state": "erro",
            "label": f"Erro ({exc})",
            "badge_class": "badge bg-danger-subtle text-danger border",
        }


def task_is_completed(task: Any) -> Tuple[bool, str]:
    """
    Verifica se todos os jobs da tarefa estão com estado 'completed'.
    """
    info = inspect_task_workflow(task)
    return info["completed"], info["state"]


def _summarize_task_annotations(
    task: Any,
    project_labels: Dict[int, str],
    deleted_frames: set,
    active_size: int,
) -> Dict[str, Any]:
    """Conta anotações por classe e frames sem marcação em frames ativos da task."""
    class_counts: Counter = Counter()
    annotated_frames: set = set()
    try:
        annotations = task.get_annotations()
        shapes = annotations.get("shapes", []) if isinstance(annotations, dict) else (getattr(annotations, "shapes", []) or [])
        for shape in shapes:
            is_dict = isinstance(shape, dict)
            frame_idx = int(shape.get("frame", 0) if is_dict else getattr(shape, "frame", 0))
            if frame_idx in deleted_frames:
                continue
            label_id = shape.get("label_id") if is_dict else getattr(shape, "label_id", None)
            try:
                lbl_name = project_labels.get(int(label_id), "Sem Classe") if label_id is not None else "Sem Classe"
            except (TypeError, ValueError):
                lbl_name = "Sem Classe"
            class_counts[lbl_name] += 1
            annotated_frames.add(frame_idx)
    except Exception:
        return {
            "class_counts": {},
            "total_labels": 0,
            "annotated_images_count": 0,
            "empty_images_count": active_size,
        }

    ordered_counts = dict(sorted(class_counts.items(), key=lambda item: (-item[1], item[0].lower())))
    annotated_count = min(active_size, len(annotated_frames)) if active_size > 0 else len(annotated_frames)
    empty_count = max(0, active_size - annotated_count)
    return {
        "class_counts": ordered_counts,
        "total_labels": int(sum(ordered_counts.values())),
        "annotated_images_count": int(annotated_count),
        "empty_images_count": int(empty_count),
    }


def get_project_tasks_summary(project_id: int) -> List[Dict[str, Any]]:
    """
    Retorna as tarefas de um projeto com status dos jobs, contagem de imagens ativas e labels por classe.
    """
    with get_cvat_client() as client:
        project = client.projects.retrieve(project_id)
        try:
            project_labels = {int(lbl.id): str(lbl.name) for lbl in (project.get_labels() or [])}
        except Exception:
            project_labels = {}

        tasks_data = []
        for task in project.get_tasks():
            info = inspect_task_workflow(task)
            meta = task.get_meta()
            size = getattr(meta, "size", 0)
            deleted_frames = getattr(meta, "deleted_frames", []) or []
            if isinstance(meta, dict):
                size = meta.get("size", 0)
                deleted_frames = meta.get("deleted_frames", []) or []
            deleted_set = set(deleted_frames)
            deleted_count = len(deleted_set)
            active_size = max(0, int(size) - deleted_count)
            ann_summary = _summarize_task_annotations(task, project_labels, deleted_set, active_size)
            tasks_data.append({
                "id": int(task.id),
                "name": str(task.name),
                "completed": info["completed"],
                "status": info["status"],
                "stage": info["stage"],
                "state": info["state"],
                "status_label": info["label"],
                "badge_class": info["badge_class"],
                "images_count": active_size,
                "total_size": int(size),
                "deleted_count": deleted_count,
                **ann_summary,
            })
        return sorted(tasks_data, key=lambda x: x["id"])


def get_project_labels(project_id: int) -> Dict[int, str]:
    """Retorna dicionário {label_id: label_name} para o projeto."""
    with get_cvat_client() as client:
        project = client.projects.retrieve(project_id)
        labels = {}
        for lbl in project.get_labels():
            labels[int(lbl.id)] = str(lbl.name)
        return labels


def extract_skeleton_schemas(raw_labels: Any) -> Dict[int, Dict[str, Any]]:
    """Extrai metadados das labels de tipo 'skeleton' e suas sublabels ordenadas."""
    schemas: Dict[int, Dict[str, Any]] = {}
    for lbl in (raw_labels or []):
        is_dict = isinstance(lbl, dict)
        lid = int(lbl.get("id") if is_dict else getattr(lbl, "id"))
        lname = str(lbl.get("name") if is_dict else getattr(lbl, "name", lid))
        raw_type = lbl.get("type") if is_dict else getattr(lbl, "type", "")
        ltype = str(getattr(raw_type, "value", raw_type) or "").lower()
        raw_sublabels = lbl.get("sublabels") if is_dict else getattr(lbl, "sublabels", None)
        sublabels_list: List[Dict[str, Any]] = []
        for sl in (raw_sublabels or []):
            sl_dict = isinstance(sl, dict)
            sl_id = int(sl.get("id") if sl_dict else getattr(sl, "id"))
            sl_name = str(sl.get("name") if sl_dict else getattr(sl, "name", sl_id))
            sublabels_list.append({"id": sl_id, "name": sl_name})
        if ltype == "skeleton" or sublabels_list:
            schemas[lid] = {
                "id": lid,
                "name": lname,
                "type": ltype or "skeleton",
                "sublabels": sublabels_list,
            }
    return schemas


def get_project_skeleton_schemas(project_id: int) -> Dict[int, Dict[str, Any]]:
    """Retorna os schemas de skeletons (keypoints) cadastrados no projeto CVAT."""
    with get_cvat_client() as client:
        project = client.projects.retrieve(project_id)
        return extract_skeleton_schemas(project.get_labels())
