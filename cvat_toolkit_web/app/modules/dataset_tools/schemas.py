from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator


class StartCloneProjectRequest(BaseModel):
    source_project_id: int
    task_ids: List[int] = Field(..., min_length=1)

    destination_mode: Literal["new", "existing"] = "new"
    destination_project_id: Optional[int] = None
    destination_project_name: Optional[str] = None
    destination_organization: str = ""

    task_name_prefix: str = ""
    include_empty_frames: bool = False
    min_area_ratio: float = Field(default=0.15, ge=0.0, le=1.0)

    treatment: Optional[Dict[str, Any]] = None

    @model_validator(mode="after")
    def validate_destination(self) -> "StartCloneProjectRequest":
        if self.destination_mode == "existing":
            if not self.destination_project_id:
                raise ValueError("Selecione o projeto CVAT de destino.")
        else:
            if not (self.destination_project_name or "").strip():
                raise ValueError("Informe o nome do novo projeto CVAT de destino.")
            self.destination_project_name = self.destination_project_name.strip()
        self.task_name_prefix = (self.task_name_prefix or "").strip()
        self.destination_organization = (self.destination_organization or "").strip()
        return self
