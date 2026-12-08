from __future__ import annotations

from typing import List, Optional
from pydantic import BaseModel, Field


class AnalyzeRequest(BaseModel):
    project_id: int
    task_ids: List[int]


class StartTrainRequest(BaseModel):
    project_id: int
    task_ids: List[int]
    mode: str = Field(pattern="^(detection|segmentation|pose)$")
    derive_polygons: bool = True
    train_all_images: bool = False
    model_name: str = "yolo11n"
    custom_weights: Optional[str] = None
    sample_limit: Optional[int] = None
    epochs: int = Field(default=1000, ge=1, le=10000)
    batch: int = Field(default=16, ge=-1)
    image_size: int = Field(default=640, ge=32)
    use_native_resolution: bool = False
    device: str = "auto"
    framework: str = "yolo11"
    crop_enabled: bool = False
    crop_x: Optional[int] = Field(default=None, ge=0)
    crop_y: Optional[int] = Field(default=None, ge=0)
    crop_width: Optional[int] = Field(default=None, ge=1)
    crop_height: Optional[int] = Field(default=None, ge=1)
    treatment_reference_source: Optional[str] = None
