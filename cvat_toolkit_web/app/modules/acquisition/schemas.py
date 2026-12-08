from __future__ import annotations

from typing import Optional
from pydantic import BaseModel, Field


class TestSnapshotRequest(BaseModel):
    snapshot_url: Optional[str] = None
    direct_url: Optional[str] = None
    digifort_host: Optional[str] = None
    digifort_port: int = 8601
    camera_name: Optional[str] = None
    username: Optional[str] = ""
    password: Optional[str] = ""
    use_rtsp: bool = False


class CreateWorkerRequest(BaseModel):
    camera_name: Optional[str] = Field("camera_01", description="Nome de identificação da câmera/pasta (resolvido automaticamente)")
    source_type: str = Field("digifort", description="Tipo de origem ('digifort' ou 'rtsp')")
    direct_url: Optional[str] = Field(None, description="Link direto (RTSP ou HTTP) da câmera")
    digifort_host: Optional[str] = Field("", description="IP ou Hostname do servidor Digifort")
    digifort_port: int = Field(8601, description="Porta HTTP da API do Digifort")
    username: Optional[str] = Field("", description="Usuário de autenticação")
    password: Optional[str] = Field("", description="Senha de autenticação")
    use_rtsp: bool = Field(False, description="Utilizar stream RTSP em vez de HTTP snapshot")
    snapshot_url: Optional[str] = Field("", description="URL customizada de snapshot HTTP")
    cvat_project_id: Optional[int] = Field(None, description="ID do Projeto CVAT de destino")
    cvat_project_name: Optional[str] = Field("", description="Nome do Projeto CVAT")
    cvat_organization: Optional[str] = Field("", description="Slug da Organização no CVAT")
    task_prefix: Optional[str] = Field("", description="Nome inicial / prefixo de cada task criada no CVAT")
    interval_seconds: float = Field(600.0, description="Intervalo entre capturas em segundos")
    interval_mode: str = Field("fixed", description="'fixed' para intervalo fixo padrão, 'clock_aligned' para múltiplos no relógio")
    clock_minutes: Optional[int] = Field(None, ge=1, le=60, description="Múltiplo dos minutos (1 a 60) quando interval_mode='clock_aligned'")
    clock_seconds: Optional[int] = Field(None, ge=1, le=60, description="Múltiplo dos segundos (1 a 60, padrão 60 = :00s) quando interval_mode='clock_aligned'")
    images_per_task: int = Field(200, description="Quantidade de imagens por task no CVAT")
    auto_remove: bool = Field(True, description="Remover imagens locais após confirmação de upload no CVAT")
    auto_start: bool = Field(True, description="Iniciar worker imediatamente após criação")
    ptz_pan: Optional[float] = Field(None, description="Posição Pan atual da câmera")
    ptz_tilt: Optional[float] = Field(None, description="Posição Tilt atual da câmera")
    ptz_zoom: Optional[float] = Field(None, description="Posição Zoom atual da câmera")
    ptz_preset: Optional[str] = Field(None, description="Preset atual ou nome do preset")
    ptz_mode: str = Field("any", description="'any' para filmar em qualquer posição, 'presets' para apenas presets selecionados")
    selected_presets: list[int] = Field(default_factory=list, description="IDs dos presets autorizados para captura")
    capture_mode: str = Field("live", description="'live' para ao vivo, 'history' para gravações passadas")
    start_date: Optional[str] = Field(None, description="Data/hora inicial para histórico (ISO 8601)")
    end_date: Optional[str] = Field(None, description="Data/hora final para histórico")
    crop_enabled: bool = Field(False, description="Recortar a imagem para uma região específica ao salvar")
    crop_x: Optional[int] = Field(None, ge=0, description="Coordenada X inicial (esquerda) do recorte em pixels")
    crop_y: Optional[int] = Field(None, ge=0, description="Coordenada Y inicial (topo) do recorte em pixels")
    crop_width: Optional[int] = Field(None, ge=1, description="Largura do recorte em pixels")
    crop_height: Optional[int] = Field(None, ge=1, description="Altura do recorte em pixels")
    model_filter_enabled: bool = Field(False, description="Usar modelo YOLO para filtrar frames capturados (padrão: desativado)")
    filter_model_checkpoint: Optional[str] = Field(None, description="ID ou caminho do modelo treinado para filtrar frames")
    filter_labels: list[str] = Field(default_factory=list, description="Nomes das labels do modelo exigidas para aceitar o frame")
    filter_confidence: float = Field(0.50, ge=0.01, le=1.0, description="Limiar mínimo de confiança para detecção do filtro")
    filter_roi: Optional[list[float]] = Field(None, description="ROI normalizada [x1,y1,x2,y2] para filtrar detecções")
    filter_rois: list[list[float]] = Field(default_factory=list, description="Múltiplas ROIs normalizadas [x1,y1,x2,y2]")
    saved_config_id: Optional[str] = Field(None, description="ID do perfil salvo associado (para atualizar)")
    saved_config_name: Optional[str] = Field(None, description="Nome do perfil salvo")
    sync_pipeline: bool = Field(False, description="Compatibilidade legada")


class SaveAcquisitionConfigRequest(BaseModel):
    id: Optional[str] = Field(None, description="ID existente para atualizar a configuração salva")
    profile_name: Optional[str] = Field(None, description="Nome amigável para identificar a configuração")
    project_mode: Optional[str] = Field(None, description="'existing' ou 'new'")
    cvat_project_id: Optional[int] = None
    cvat_project_name: Optional[str] = ""
    cvat_organization: Optional[str] = ""
    task_prefix: Optional[str] = ""
    camera_name: Optional[str] = ""
    source_type: str = "digifort"
    direct_url: Optional[str] = None
    snapshot_url: Optional[str] = ""
    digifort_host: Optional[str] = ""
    digifort_port: int = 8601
    use_rtsp: bool = False
    ptz_pan: Optional[float] = None
    ptz_tilt: Optional[float] = None
    ptz_zoom: Optional[float] = None
    ptz_preset: Optional[str] = None
    ptz_mode: str = "any"
    selected_presets: list[int] = Field(default_factory=list)
    capture_mode: str = "live"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    interval_seconds: float = 600.0
    interval_mode: str = "fixed"
    clock_minutes: Optional[int] = Field(None, ge=1, le=60)
    clock_seconds: Optional[int] = Field(None, ge=1, le=60)
    images_per_task: int = 200
    auto_remove: bool = True
    crop_enabled: bool = False
    crop_x: Optional[int] = Field(None, ge=0)
    crop_y: Optional[int] = Field(None, ge=0)
    crop_width: Optional[int] = Field(None, ge=1)
    crop_height: Optional[int] = Field(None, ge=1)
    model_filter_enabled: bool = False
    filter_model_checkpoint: Optional[str] = None
    filter_labels: list[str] = Field(default_factory=list)
    filter_confidence: float = Field(0.50, ge=0.01, le=1.0)
    filter_roi: Optional[list[float]] = None
    filter_rois: list[list[float]] = Field(default_factory=list)
