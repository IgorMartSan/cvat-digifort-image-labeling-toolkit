import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from app.main import app


class TestCvatToolkitWebApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.core.config import MODELS_DIR
        cls.test_run_dir = MODELS_DIR / "detection" / "run_001"
        training_dir = cls.test_run_dir / "training"
        training_dir.mkdir(parents=True, exist_ok=True)
        (cls.test_run_dir / "best.pt").write_bytes(b"dummy weights")
        (cls.test_run_dir / "metadata.json").write_text(
            '{"model_id": "detection/run_001", "framework": "yolo11", "mode": "detection", "run_name": "run_001", "task_ids": [1], "best_map50": 0.85}',
            encoding="utf-8",
        )
        (training_dir / "results.png").write_bytes(b"dummy png")
        (training_dir / "args.yaml").write_text("epochs: 10\nbatch: 16\n", encoding="utf-8")
        (training_dir / "results.csv").write_text("epoch,train/loss\n1,0.5\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        import shutil
        from app.core.config import MODELS_DIR
        test_mode_dir = MODELS_DIR / "detection"
        if test_mode_dir.exists():
            shutil.rmtree(test_mode_dir, ignore_errors=True)

    def setUp(self):
        self.client = TestClient(app)

    def test_root_redirect(self):
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/training")

    @patch("app.modules.training.router.list_projects")
    def test_training_page_renders(self, mock_list_projects):
        mock_list_projects.return_value = [{"id": 1, "name": "Projeto Teste"}]
        response = self.client.get("/training")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Treinamento de Modelos", response.text)
        self.assertIn("Projeto Teste", response.text)
        self.assertIn("step-nav-5", response.text)

    @patch("app.modules.prediction.router.list_projects")
    def test_prediction_page_renders(self, mock_projects):
        mock_projects.return_value = [{"id": 2, "name": "Projeto Destino"}]
        response = self.client.get("/prediction")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Auto-Anotação", response.text)
        self.assertIn("wizard-stepper", response.text)
        self.assertIn("step-nav-1", response.text)
        self.assertIn("step-nav-2", response.text)
        self.assertIn("step-nav-3", response.text)
        self.assertIn("step-nav-4", response.text)
        self.assertIn("model-select", response.text)
        self.assertIn("dest-project-select", response.text)
        self.assertIn("Projeto Destino", response.text)
        self.assertIn("<optgroup label=", response.text)

    def test_models_grouped_by_project_in_prediction_dropdown(self):
        """Valida que os modelos treinados são agrupados por projeto de origem com optgroup e informações ricas."""
        from app.modules.training.service import group_models_by_project

        sample_models = [
            {
                "id": "segmentation/run_001",
                "run_name": "run_001",
                "mode": "segmentation",
                "project_name": "VO2C01",
                "images_count": 319,
                "map50": 0.9882,
                "map50_display": "98.8%",
                "trained_at_short": "16/11/2026 13:26",
                "dropdown_label": "run_001 (Segmentação) • 16/11/2026 13:26 • 319 imgs • mAP50: 98.8%",
                "has_weights": True,
            },
            {
                "id": "detection/run_002",
                "run_name": "run_002",
                "mode": "detection",
                "project_name": "VO2C05",
                "images_count": 150,
                "map50": 0.854,
                "map50_display": "85.4%",
                "trained_at_short": "15/11/2026 10:00",
                "dropdown_label": "run_002 (Detecção) • 15/11/2026 10:00 • 150 imgs • mAP50: 85.4%",
                "has_weights": True,
            },
        ]
        grouped = group_models_by_project(sample_models)
        self.assertIn("VO2C01", grouped)
        self.assertIn("VO2C05", grouped)
        self.assertEqual(len(grouped["VO2C01"]), 1)
        self.assertEqual(len(grouped["VO2C05"]), 1)
        self.assertEqual(grouped["VO2C01"][0]["dropdown_label"], "run_001 (Segmentação) • 16/11/2026 13:26 • 319 imgs • mAP50: 98.8%")

    def test_prediction_model_info_endpoint(self):
        # detection/run_001 existe no disco de testes
        response = self.client.get("/prediction/model-info?model_id=detection/run_001")
        self.assertEqual(response.status_code, 200)
        self.assertIn("selected-model-details-card", response.text)
        self.assertIn("detection/run_001", response.text)
        self.assertIn("YOLO11", response.text)
        self.assertIn("Inspecionar Pasta & Gráficos YOLO", response.text)

    @patch("app.modules.prediction.router.get_project_tasks_summary")
    def test_prediction_tasks_endpoint_defaults_unselected(self, mock_tasks):
        mock_tasks.return_value = [
            {"id": 64, "name": "Task VO2C05", "completed": False, "state": "new", "images_count": 100},
            {"id": 74, "name": "Task VO2C05 Finished", "completed": True, "state": "completed", "images_count": 100},
        ]
        response = self.client.get("/prediction/tasks?project_id=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Marcar as Tarefas para Anotação", response.text)
        self.assertIn("Task VO2C05", response.text)
        # Nenhuma tag input checkbox deve vir com atributo 'checked' por padrão
        import re
        self.assertIsNone(re.search(r'<input[^>]*\bchecked\b', response.text))
        # Contador inicial padrão deve ser 0
        self.assertIn('id="selected-dest-tasks-count">\n                0', response.text)

    @patch("app.main.check_cvat_connection")
    def test_health_check(self, mock_check):
        mock_check.return_value = {"connected": True, "host": "http://localhost:8080"}
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "healthy")
        self.assertTrue(data["cvat"]["connected"])

    @patch("app.modules.training.router.get_project_tasks_summary")
    def test_training_tasks_endpoint(self, mock_tasks):
        mock_tasks.return_value = [
            {"id": 10, "name": "Task 1", "completed": True, "state": "completed", "images_count": 50}
        ]
        response = self.client.get("/training/tasks?project_id=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Marcar as Tarefas do Projeto", response.text)
        self.assertIn("Task 1", response.text)
        self.assertIn("step-2-card", response.text)

    @patch("app.modules.training.router.analyze_dataset_service")
    @patch("app.modules.training.router.list_available_models")
    def test_training_analyze_endpoint(self, mock_models, mock_analyze):
        mock_analyze.return_value = {
            "total_images": 100,
            "annotated_images": 80,
            "empty_images": 20,
            "rectangles": 150,
            "polygons": 0,
            "labels": {"car": 150},
            "incompatible": 0,
            "detection_compatible_frames": 80,
            "segmentation_compatible_frames": 0,
        }
        mock_models.return_value = []
        response = self.client.post("/training/analyze", data={"project_id": 1, "task_ids": [10]})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Escolha do Framework", response.text)
        self.assertIn("Configuração do Framework", response.text)
        self.assertIn("Iniciar Treinamento", response.text)
        self.assertIn("Conjunto de Imagens", response.text)
        self.assertIn("Apenas Imagens Marcadas / Anotadas", response.text)
        self.assertIn("Todas as Imagens da(s) Tarefa(s)", response.text)
        self.assertIn("YOLO11 Nano", response.text)
        self.assertIn("YOLO11 Medium", response.text)
        self.assertIn("step-3-card", response.text)
        self.assertIn("step-4-card", response.text)
        self.assertIn("step-5-card", response.text)
        self.assertIn("-- Selecione o Tipo (Obrigatório) --", response.text)
        self.assertIn('name="epochs" value="1000"', response.text)

    def test_start_train_request_mode_required_and_default_epochs(self):
        from pydantic import ValidationError
        from app.modules.training.schemas import StartTrainRequest

        # Falha se mode não for fornecido
        with self.assertRaises(ValidationError):
            StartTrainRequest(project_id=1, task_ids=[10])

        # Com mode fornecido, epochs padrão deve ser 1000
        req = StartTrainRequest(project_id=1, task_ids=[10], mode="detection")
        self.assertEqual(req.epochs, 1000)
        self.assertEqual(req.mode, "detection")

    def test_jobs_page_renders(self):
        response = self.client.get("/jobs")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Fila de Tarefas & Histórico", response.text)
        self.assertIn("Em Execução", response.text)
        self.assertIn("Fila de Espera", response.text)
        self.assertIn("Limpar Logs", response.text)

    def test_jobs_snapshot_api(self):
        response = self.client.get("/jobs/snapshot")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("counts", data)
        self.assertIn("queued_jobs", data)
        self.assertIn("history", data)
        self.assertIn("tasks", data)
        self.assertIn("total", data["counts"])
        self.assertIn("waiting", data["counts"])
        self.assertIn("success", data["counts"])
        self.assertIn("error", data["counts"])

    def test_job_status_labels_and_descriptions(self):
        from app.core.job_queue import Job

        # Teste de job com sucesso
        job_success = Job(
            id="job_1",
            job_type="training",
            title="Treino 1",
            status="completed",
            created_at="2026-11-05T10:00:00+00:00",
            payload={"project_id": 5, "task_ids": [10, 11], "model_name": "yolo11n", "epochs": 50, "batch": 16, "image_size": 640},
        )
        self.assertEqual(job_success.status_label, "Finalizado com sucesso")
        self.assertEqual(job_success.status_category, "success")
        self.assertIn("Treinamento yolo11n", job_success.description)
        self.assertIn("Projeto #5", job_success.description)

        # Teste de job com erro
        job_failed = Job(
            id="job_2",
            job_type="prediction",
            title="Predição 1",
            status="failed",
            created_at="2026-11-05T10:05:00+00:00",
            error="CUDA out of memory",
        )
        self.assertEqual(job_failed.status_label, "Finalizado com erro")
        self.assertEqual(job_failed.status_category, "error")

        # Teste de job em espera
        job_queued = Job(
            id="job_3",
            job_type="training",
            title="Treino 2",
            status="queued",
            created_at="2026-11-05T10:10:00+00:00",
        )
        self.assertEqual(job_queued.status_label, "Em espera")
        self.assertEqual(job_queued.status_category, "waiting")

    def test_job_tasks_by_arrival_ordering(self):
        from app.core.job_queue import JobQueueManager, Job

        mgr = JobQueueManager.__new__(JobQueueManager)
        import threading
        mgr._lock = threading.RLock()
        mgr._queued_jobs = [
            Job(id="job_c", job_type="training", title="Job C", status="queued", created_at="2026-11-05T12:00:00+00:00"),
        ]
        mgr._active_job = Job(id="job_b", job_type="training", title="Job B", status="running", created_at="2026-11-05T11:00:00+00:00")
        mgr._history = [
            Job(id="job_a", job_type="training", title="Job A", status="completed", created_at="2026-11-05T10:00:00+00:00"),
        ]

        tasks = mgr.get_tasks_by_arrival()
        self.assertEqual(len(tasks), 3)
        # Organizado do mais novo para o mais velho (espera -> executando -> finalizado)
        self.assertEqual(tasks[0]["id"], "job_c")
        self.assertEqual(tasks[0]["arrival_order"], 1)
        self.assertEqual(tasks[0]["status_label"], "Em espera")

        self.assertEqual(tasks[1]["id"], "job_b")
        self.assertEqual(tasks[1]["arrival_order"], 2)
        self.assertIn("Executando", tasks[1]["status_label"])

        self.assertEqual(tasks[2]["id"], "job_a")
        self.assertEqual(tasks[2]["arrival_order"], 3)
        self.assertEqual(tasks[2]["status_label"], "Finalizado com sucesso")

    def test_trained_models_page_renders(self):
        response = self.client.get("/training/models")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Modelos Treinados", response.text)
        self.assertIn("Framework:", response.text)
        self.assertIn("framework-select", response.text)
        self.assertIn("mode-select", response.text)

    def test_model_details_modal_endpoint(self):
        # detection/run_001 existe no disco de testes
        response = self.client.get("/training/models/detection/run_001/details")
        self.assertEqual(response.status_code, 200)
        self.assertIn("modelDetailModal", response.text)
        self.assertIn("results.png", response.text)
        self.assertIn("args.yaml", response.text)
        self.assertIn("results.csv", response.text)

    def test_model_details_json_endpoint(self):
        response = self.client.get("/training/models/detection/run_001/json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["mode"], "detection")
        self.assertEqual(data["run_name"], "run_001")
        self.assertIn("plots", data)
        self.assertIn("folder_files", data)
        self.assertIn("args", data)

    def test_cleanup_temp_endpoint(self):
        response = self.client.post("/training/cleanup-temp")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("cleaned_count", data)

    @patch("app.modules.training.router.delete_trained_model_service")
    def test_delete_model_endpoint(self, mock_delete):
        mock_delete.return_value = True
        response = self.client.delete("/training/models/detection/run_999")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        mock_delete.assert_called_once_with("detection", "run_999")

    def test_clear_logs_endpoint(self):
        response = self.client.delete("/jobs/logs")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("Logs limpos", data["message"])

    def test_circular_log_buffer(self):
        from app.core.config import MAX_LOG_ENTRIES
        from app.core.job_queue import Job, job_queue

        test_job = Job(
            id="job_buffer_test",
            job_type="training",
            title="Buffer Test",
            status="running",
            created_at="2026-11-05T10:00:00+00:00",
        )
        with job_queue._lock:
            job_queue._active_job = test_job

        # Adiciona mais logs que o limite MAX_LOG_ENTRIES
        for i in range(MAX_LOG_ENTRIES + 15):
            job_queue.append_log("job_buffer_test", f"Log line {i}")

        self.assertLessEqual(len(test_job.logs), MAX_LOG_ENTRIES)
        self.assertEqual(test_job.logs[-1], f"Log line {MAX_LOG_ENTRIES + 14}")

        # Limpeza
        with job_queue._lock:
            job_queue._active_job = None

    def test_system_resources_html_endpoint(self):
        response = self.client.get("/api/system/resources")
        self.assertEqual(response.status_code, 200)
        self.assertIn("system-telemetry-widget", response.text)
        self.assertIn("CPU", response.text)
        self.assertIn("RAM", response.text)
        self.assertIn("GPU", response.text)
        self.assertIn("CVAT Conectado", response.text)

    def test_system_resources_json_endpoint(self):
        response = self.client.get("/api/system/resources?format=json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("cpu", data)
        self.assertIn("ram", data)
        self.assertIn("gpu", data)
        self.assertIn("vram", data)
        self.assertIn("percent", data["cpu"])
        self.assertIn("percent", data["ram"])
        self.assertIn("available", data["gpu"])
        self.assertIn("available", data["vram"])



    def test_inspect_task_workflow(self):
        """Valida que inspect_task_workflow categoriza corretamente os estágios do CVAT."""
        from unittest.mock import MagicMock
        from app.core.cvat import inspect_task_workflow

        # 1. Tarefa com job novo em anotação
        task_new = MagicMock()
        task_new.status = "annotation"
        job_new = MagicMock()
        job_new.stage = "annotation"
        job_new.state = "new"
        task_new.get_jobs.return_value = [job_new]
        info_new = inspect_task_workflow(task_new)
        self.assertFalse(info_new["completed"])
        self.assertEqual(info_new["stage"], "annotation")
        self.assertEqual(info_new["label"], "Novo / Sem Anotação")

        # 2. Tarefa pós auto-anotação (estágio de validação)
        task_val = MagicMock()
        task_val.status = "validation"
        job_val = MagicMock()
        job_val.stage = "validation"
        job_val.state = "new"
        task_val.get_jobs.return_value = [job_val]
        info_val = inspect_task_workflow(task_val)
        self.assertFalse(info_val["completed"])
        self.assertEqual(info_val["stage"], "validation")
        self.assertEqual(info_val["label"], "Pré-Anotado (Validação)")

        # 3. Tarefa validada e concluída
        task_comp = MagicMock()
        task_comp.status = "completed"
        job_comp = MagicMock()
        job_comp.stage = "annotation"
        job_comp.state = "completed"
        task_comp.get_jobs.return_value = [job_comp]
        info_comp = inspect_task_workflow(task_comp)
        self.assertTrue(info_comp["completed"])
        self.assertEqual(info_comp["state"], "completed")
        self.assertEqual(info_comp["label"], "Validado / Concluído")

    def test_start_prediction_request_instance_limits(self):
        """Valida que StartPredictionRequest suporta os novos campos de limitação de instâncias."""
        from app.modules.prediction.schemas import StartPredictionRequest

        req = StartPredictionRequest(
            model_checkpoint="detection/run_001/best.pt",
            destination_project_id=1,
            task_ids=[10, 20],
            class_map={0: 101, 1: 102},
            confidence=0.6,
            max_instances_per_frame=1,
            instance_limit_mode="total",
            iou_threshold=0.35,
        )
        self.assertEqual(req.max_instances_per_frame, 1)
        self.assertEqual(req.instance_limit_mode, "total")
        self.assertEqual(req.iou_threshold, 0.35)

    def test_predict_task_with_max_instances_limit(self):
        """Valida que predict_task limita a quantidade de demarcações por imagem priorizando maior confiança."""
        from unittest.mock import MagicMock, patch
        import numpy as np
        import torch
        from app.frameworks.yolo.predictor import predict_task

        # Mock de tarefa do CVAT com 1 frame
        task = MagicMock()
        task.id = 99
        task.get_meta.return_value = {"size": 1}
        task.get_annotations.return_value = {"shapes": [], "tags": [], "tracks": []}

        # Mock do modelo retornando 3 caixas para a mesma foto com confianças 0.90, 0.70 e 0.50
        model = MagicMock()
        box1 = MagicMock()
        box1.cls.item.return_value = 0
        box1.conf.item.return_value = 0.90
        box1.xyxy = torch.tensor([[10.0, 10.0, 50.0, 50.0]])

        box2 = MagicMock()
        box2.cls.item.return_value = 0
        box2.conf.item.return_value = 0.70
        box2.xyxy = torch.tensor([[60.0, 60.0, 100.0, 100.0]])

        box3 = MagicMock()
        box3.cls.item.return_value = 0
        box3.conf.item.return_value = 0.50
        box3.xyxy = torch.tensor([[110.0, 110.0, 150.0, 150.0]])

        res_mock = MagicMock()
        res_mock.boxes = [box1, box2, box3]
        model.predict.return_value = [res_mock]

        import io
        from PIL import Image
        fake_img = Image.new("RGB", (200, 200))
        img_buf = io.BytesIO()
        fake_img.save(img_buf, format="JPEG")
        fake_bytes = img_buf.getvalue()

        with patch("app.frameworks.yolo.predictor.get_cached_frame_bytes", return_value=fake_bytes):
            # Teste 1: Limite de exatamente 1 demarcação
            counts = predict_task(
                task=task,
                model=model,
                mode="detection",
                class_map={0: 100},
                threshold=0.40,
                max_instances_per_frame=1,
            )
            self.assertEqual(counts["objects"], 1)
            self.assertEqual(counts["sent"], 1)

            # Teste 2: Limite de no máximo 2 demarcações
            task.get_annotations.return_value = {"shapes": [], "tags": [], "tracks": []}
            counts2 = predict_task(
                task=task,
                model=model,
                mode="detection",
                class_map={0: 100},
                threshold=0.40,
                max_instances_per_frame=2,
            )
            self.assertEqual(counts2["objects"], 2)
            self.assertEqual(counts2["sent"], 2)

            # Teste 3: Sem limite (max_instances_per_frame=0)
            task.get_annotations.return_value = {"shapes": [], "tags": [], "tracks": []}
            counts3 = predict_task(
                task=task,
                model=model,
                mode="detection",
                class_map={0: 100},
                threshold=0.40,
                max_instances_per_frame=0,
            )
            self.assertEqual(counts3["objects"], 3)
            self.assertEqual(counts3["sent"], 3)

    def test_get_project_tasks_summary_excludes_deleted_frames(self):
        from app.core.cvat import get_project_tasks_summary

        mock_client = MagicMock()
        mock_project = MagicMock()
        mock_task = MagicMock()
        mock_task.id = 101
        mock_task.name = "Task VO2C01"
        mock_task.jobs = []
        mock_task.status = "completed"
        mock_meta = MagicMock()
        mock_meta.size = 200
        mock_meta.deleted_frames = [5, 10, 15, 20, 25]  # 5 imagens deletadas
        mock_task.get_meta.return_value = mock_meta

        mock_project.get_tasks.return_value = [mock_task]
        mock_client.projects.retrieve.return_value = mock_project

        with patch("app.core.cvat.get_cvat_client") as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = mock_client
            summary = get_project_tasks_summary(1)

        self.assertEqual(len(summary), 1)
        item = summary[0]
        # Total deve ser 200 - 5 = 195
        self.assertEqual(item["images_count"], 195)
        self.assertEqual(item["deleted_count"], 5)
        self.assertEqual(item["total_size"], 200)

    def test_analyze_dataset_service_excludes_deleted_frames(self):
        from app.modules.training.service import analyze_dataset_service

        mock_client = MagicMock()
        mock_project = MagicMock()
        mock_task = MagicMock()
        mock_task.id = 101
        mock_meta = MagicMock()
        mock_meta.size = 200
        mock_meta.deleted_frames = [1, 2]  # frames 1 e 2 deletados
        mock_task.get_meta.return_value = mock_meta

        # Shape no frame 0 (válido), frame 1 (deletado no CVAT), frame 3 (válido)
        shape_f0 = {"frame": 0, "type": "rectangle", "label_id": 1, "points": [0, 0, 10, 10]}
        shape_f1 = {"frame": 1, "type": "rectangle", "label_id": 1, "points": [0, 0, 10, 10]}
        shape_f3 = {"frame": 3, "type": "rectangle", "label_id": 1, "points": [0, 0, 10, 10]}
        mock_task.get_annotations.return_value = {"shapes": [shape_f0, shape_f1, shape_f3], "tags": [], "tracks": []}

        mock_project.get_tasks.return_value = [mock_task]
        mock_client.projects.retrieve.return_value = mock_project

        with patch("app.modules.training.service.get_cvat_client") as mock_get_client, \
             patch("app.modules.training.service.get_project_labels", return_value={1: "objeto"}):
            mock_get_client.return_value.__enter__.return_value = mock_client
            stats = analyze_dataset_service(1, [101])

        # total_images: 200 - 2 = 198
        self.assertEqual(stats["total_images"], 198)
        # annotated_images deve ser 2 (frames 0 e 3; frame 1 foi ignorado pois foi deletado)
        self.assertEqual(stats["annotated_images"], 2)
        # empty_images: 198 - 2 = 196
        self.assertEqual(stats["empty_images"], 196)
        # rectangles válidos: 2
        self.assertEqual(stats["rectangles"], 2)

    def test_collect_task_items_excludes_deleted_frames(self):
        from app.frameworks.yolo.dataset import collect_task_items

        task = MagicMock()
        task.id = 101
        meta = MagicMock()
        meta.size = 5
        meta.deleted_frames = [1, 3]  # frames 1 e 3 deletados
        task.get_meta.return_value = meta

        # Shape no frame 0 e no frame 1 (deletado)
        shape_f0 = {"frame": 0, "type": "rectangle", "label_id": 1, "points": [0, 0, 10, 10]}
        shape_f1 = {"frame": 1, "type": "rectangle", "label_id": 1, "points": [0, 0, 10, 10]}
        task.get_annotations.return_value = {"shapes": [shape_f0, shape_f1], "tags": [], "tracks": []}

        with patch("app.frameworks.yolo.dataset.get_cached_frame_bytes", return_value=b"fake_image_bytes"):
            # Caso 1: Treinar com todas as imagens (include_empty=True)
            # Deve retornar apenas frames ativos: 0, 2, 4 (total 3). Frames 1 e 3 foram excluídos!
            items_all = collect_task_items(task, mode="detection", include_empty=True)
            frames_all = [it["frame"] for it in items_all]
            self.assertEqual(frames_all, [0, 2, 4])
            self.assertEqual(len(items_all), 3)

            # Caso 2: Treinar apenas com imagens marcadas (include_empty=False)
            # Frame 1 tem anotação mas foi deletado no CVAT, então só deve restar frame 0!
            items_annotated = collect_task_items(task, mode="detection", include_empty=False)
            frames_annotated = [it["frame"] for it in items_annotated]
            self.assertEqual(frames_annotated, [0])
            self.assertEqual(len(items_annotated), 1)

    def test_predict_task_skips_deleted_frames(self):
        import torch
        from app.frameworks.yolo.predictor import predict_task

        task = MagicMock()
        task.id = 101
        meta = MagicMock()
        meta.size = 4
        meta.deleted_frames = [0, 2]  # frames 0 e 2 deletados no CVAT
        task.get_meta.return_value = meta
        task.get_annotations.return_value = {"shapes": [], "tags": [], "tracks": []}

        model = MagicMock()
        box = MagicMock()
        box.cls.item.return_value = 0
        box.conf.item.return_value = 0.95
        box.xyxy = torch.tensor([[10.0, 10.0, 50.0, 50.0]])
        res_mock = MagicMock()
        res_mock.boxes = [box]
        model.predict.return_value = [res_mock]

        import io
        from PIL import Image
        fake_img = Image.new("RGB", (100, 100))
        img_buf = io.BytesIO()
        fake_img.save(img_buf, format="JPEG")
        fake_bytes = img_buf.getvalue()

        processed_frames = []

        def fake_get_cached(task_obj, frame_idx):
            processed_frames.append(frame_idx)
            return fake_bytes

        with patch("app.frameworks.yolo.predictor.get_cached_frame_bytes", side_effect=fake_get_cached):
            counts = predict_task(
                task=task,
                model=model,
                mode="detection",
                class_map={0: 100},
                threshold=0.40,
            )

        # Somente frames 1 e 3 devem ter sido processados! Frames 0 e 2 eram deletados.
        self.assertEqual(processed_frames, [1, 3])
        self.assertEqual(counts["processed"], 2)

    def test_yolo26_support_and_model_options(self):
        """Valida suporte ao framework e opções de modelos YOLO26."""
        from app.frameworks import TRAINERS, PREDICTORS
        from app.modules.training.schemas import StartTrainRequest

        # 1. Verifica registro de framework yolo26
        self.assertIn("yolo26", TRAINERS)
        self.assertIn("yolo26", PREDICTORS)

        # 2. Verifica StartTrainRequest com yolo26
        req = StartTrainRequest(
            project_id=1,
            task_ids=[10],
            mode="segmentation",
            model_name="yolo26m",
            framework="yolo26",
        )
        self.assertEqual(req.model_name, "yolo26m")
        self.assertEqual(req.framework, "yolo26")

        # 3. Verifica renderização do HTML com opções YOLO26
        with patch("app.modules.training.service.analyze_dataset_service", return_value={
            "total_images": 100,
            "annotated_images": 50,
            "empty_images": 50,
            "rectangles": 0,
            "polygons": 50,
            "labels": {"obj": 50},
            "incompatible": {},
            "detection_compatible_frames": 50,
            "segmentation_compatible_frames": 50,
        }):
            with patch("app.modules.training.router.list_available_models", return_value=[]):
                res = self.client.post("/training/analyze", data={"project_id": 1, "task_ids": [10]})
                self.assertEqual(res.status_code, 200)
                # Verifica que os modelos da família YOLO26 estão presentes na interface
                self.assertIn("yolo26n", res.text)
                self.assertIn("yolo26s", res.text)
                self.assertIn("yolo26m", res.text)
                self.assertIn("yolo26l", res.text)
                self.assertIn("yolo26x", res.text)
                # Verifica que os modelos YOLO11 continuam disponíveis
                self.assertIn("yolo11n", res.text)
                self.assertIn("yolo11m", res.text)

    def test_training_treatment_step_ui_and_camera_sources(self):
        """Valida a presença da Etapa Tratamento (igual Aquisição) e câmeras na aba Treinamento."""
        res_page = self.client.get("/training")
        self.assertEqual(res_page.status_code, 200)
        self.assertIn("Tratamento", res_page.text)

        mock_cameras = [
            {
                "id": "profile:cam1",
                "label": "⭐ Perfil PMPC15 (PMPC15)",
                "url": "http://10.247.72.5:8601/Interface/Cameras/GetJPEGStream?Camera=PMPC15",
                "camera_name": "PMPC15",
                "project_id": 1,
                "is_same_project": True,
                "crop_enabled": True,
                "crop_x": 640,
                "crop_y": 140,
                "crop_width": 600,
                "crop_height": 900,
            }
        ]
        with patch("app.modules.training.router.analyze_dataset_service", return_value={
            "total_images": 20,
            "annotated_images": 10,
            "empty_images": 10,
            "rectangles": 5,
            "polygons": 5,
            "labels": {"Branco": 10},
            "incompatible": {},
            "detection_compatible_frames": 10,
            "segmentation_compatible_frames": 5,
        }):
            with patch("app.modules.training.router.list_available_models", return_value=[]):
                with patch("app.modules.training.router.list_project_camera_sources_service", return_value=mock_cameras):
                    res = self.client.post("/training/analyze", data={"project_id": 1, "task_ids": [10]})
                    self.assertEqual(res.status_code, 200)
                    self.assertIn("Tratamento da Imagem", res.text)
                    self.assertIn("cropPositionModal", res.text)
                    self.assertIn("PMPC15", res.text)
                    self.assertIn("Visualizar Resultado", res.text)
                    self.assertIn("summary-treatment", res.text)

    def test_training_crop_clipping_and_preview_generation(self):
        """Valida recorte em dataset temporário preservando originais, clipping de polígonos/boxes e preview."""
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from app.frameworks.yolo.annotations import clip_polygon_to_rect, clip_rectangle_to_rect
        from app.frameworks.yolo.dataset import build_yolo_dataset, render_crop_preview_image

        # Polígono parcialmente dentro e caixa fora
        clipped_poly = clip_polygon_to_rect([600, 200, 800, 200, 800, 400, 600, 400], 640, 140, 1280, 780)
        self.assertIsNotNone(clipped_poly)
        self.assertAlmostEqual(min(clipped_poly[0::2]), 0.0, places=3)
        self.assertIsNone(clip_rectangle_to_rect([10, 10, 100, 100], 640, 140, 1280, 780))

        img = Image.new("RGB", (1920, 1080), color=(40, 80, 120))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw_bytes = buf.getvalue()

        items = [
            {
                "task_id": 1,
                "frame": i,
                "objects": [
                    {"type": "polygon", "label_id": 1, "points": [700, 200, 900, 200, 900, 500, 700, 500]},
                    {"type": "polygon", "label_id": 1, "points": [10, 10, 80, 10, 80, 80, 10, 80]},
                ],
                "image_bytes": raw_bytes,
            }
            for i in range(4)
        ]

        crop_cfg = {"crop_enabled": True, "crop_x": 640, "crop_y": 140, "crop_width": 640, "crop_height": 640}
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "ds"
            yaml_path, summary = build_yolo_dataset(
                items=items,
                mode="segmentation",
                label_names={1: "Branco"},
                output_dir=out_dir,
                crop_cfg=crop_cfg,
            )
            self.assertTrue(yaml_path.exists())
            self.assertEqual(summary["annotations_before"], 8)
            self.assertEqual(summary["annotations_kept"], 4)
            self.assertEqual(summary["treatment"]["crop_width"], 640)

            saved_img = next((out_dir / "images").rglob("*.jpg"))
            with Image.open(saved_img) as cropped_im:
                self.assertEqual(cropped_im.size, (640, 640))

            preview_bytes = render_crop_preview_image(raw_bytes, crop_cfg)
            self.assertTrue(preview_bytes.startswith(b"\xff\xd8"))

    def test_training_sample_frame_camera_snapshot_and_start_payload(self):
        """Valida endpoints /training/sample-frame, /training/camera-snapshot e StartTrainRequest com recorte."""
        with patch(
            "app.modules.training.router.get_training_sample_frame_service",
            return_value={
                "success": True,
                "image_base64": "data:image/jpeg;base64,/9j/4AAQ",
                "width": 1920,
                "height": 1080,
                "task_id": 10,
                "task_name": "PMPC15",
                "frame_index": 0,
                "actual_frame": 0,
                "total_frames": 50,
            },
        ):
            r_sample = self.client.get("/training/sample-frame?project_id=1&task_ids=10&frame_index=0")
            self.assertEqual(r_sample.status_code, 200)
            self.assertTrue(r_sample.json()["success"])
            self.assertEqual(r_sample.json()["width"], 1920)

        with patch(
            "app.modules.training.router.test_camera_snapshot_service",
            return_value={"success": True, "image_base64": "data:image/jpeg;base64,/9j/4AAQ"},
        ):
            r_cam = self.client.post(
                "/training/camera-snapshot",
                json={"direct_url": "rtsp://example/PMPC15", "camera_name": "PMPC15", "use_rtsp": True},
            )
            self.assertEqual(r_cam.status_code, 200)
            self.assertTrue(r_cam.json()["success"])

        fake_job = MagicMock()
        fake_job.id = "job-123"
        fake_job.title = "Treinamento YOLO"
        with patch("app.modules.training.router.start_training_job", return_value=fake_job) as mock_start:
            r_start = self.client.post(
                "/training/start",
                json={
                    "project_id": 1,
                    "task_ids": [10],
                    "mode": "segmentation",
                    "model_name": "yolo26n",
                    "framework": "yolo26",
                    "epochs": 10,
                    "batch": 8,
                    "image_size": 640,
                    "crop_enabled": True,
                    "crop_x": 640,
                    "crop_y": 140,
                    "crop_width": 640,
                    "crop_height": 640,
                    "treatment_reference_source": "camera:PMPC15",
                },
            )
            self.assertEqual(r_start.status_code, 200)
            called_req = mock_start.call_args[0][0]
            self.assertTrue(called_req.crop_enabled)
            self.assertEqual(called_req.crop_x, 640)
            self.assertEqual(called_req.crop_width, 640)

    def test_native_resolution_option_ui_dataset_and_training_execution(self):
        """Valida a opção Tamanho Normal da Imagem na UI, no payload e no cálculo de imgsz + rect=True."""
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from app.frameworks.yolo.dataset import build_yolo_dataset
        from app.modules.training.service import execute_training_job_sync

        with patch("app.modules.training.router.analyze_dataset_service", return_value={
            "total_images": 10,
            "annotated_images": 5,
            "empty_images": 5,
            "rectangles": 5,
            "polygons": 0,
            "labels": {"obj": 5},
            "incompatible": {},
            "detection_compatible_frames": 5,
            "segmentation_compatible_frames": 0,
        }):
            with patch("app.modules.training.router.list_available_models", return_value=[]):
                with patch("app.modules.training.router.list_project_camera_sources_service", return_value=[]):
                    res = self.client.post("/training/analyze", data={"project_id": 1, "task_ids": [10]})
                    self.assertEqual(res.status_code, 200)
                    self.assertIn("Tamanho Normal da Imagem", res.text)
                    self.assertIn("resolution_mode", res.text)

        # Verifica image_size_px e max_side no dataset 1920x1080
        img = Image.new("RGB", (1920, 1080), color=(20, 40, 60))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw_bytes = buf.getvalue()
        items = [
            {
                "task_id": 1,
                "frame": i,
                "objects": [{"type": "rectangle", "label_id": 1, "points": [100, 100, 300, 300]}],
                "image_bytes": raw_bytes,
            }
            for i in range(4)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            _, summary = build_yolo_dataset(items, "detection", {1: "obj"}, Path(tmp) / "ds")
            self.assertEqual(summary["image_size_px"], [1920, 1080])
            self.assertEqual(summary["max_side"], 1920)

        # Verifica que execute_training_job_sync passa imgsz=1920 e rect=True quando use_native_resolution=True
        fake_job = MagicMock()
        fake_job.id = "job-native"
        fake_job.metrics = {}
        fake_job.payload = {
            "project_id": 1,
            "task_ids": [10],
            "mode": "detection",
            "model_name": "yolo26n",
            "framework": "yolo11",
            "epochs": 1,
            "batch": 4,
            "image_size": 640,
            "use_native_resolution": True,
        }
        fake_queue = MagicMock()
        fake_queue.is_cancel_requested.return_value = False

        fake_trainer = MagicMock()
        fake_trainer.prepare_dataset.return_value = {
            "yaml_path": Path("/tmp/fake.yaml"),
            "counts": {"selected": 4, "image_size_px": [1920, 1080], "max_side": 1920},
        }
        fake_trainer.train.return_value = Path("/tmp/best.pt")

        fake_client = MagicMock()
        fake_proj = MagicMock()
        fake_proj.id = 1
        fake_proj.name = "Proj"
        fake_task = MagicMock()
        fake_task.id = 10
        fake_task.name = "Task10"
        fake_proj.get_tasks.return_value = [fake_task]
        fake_client.__enter__ = MagicMock(return_value=fake_client)
        fake_client.__exit__ = MagicMock(return_value=False)
        fake_client.projects.retrieve.return_value = fake_proj

        with tempfile.TemporaryDirectory() as tmp_train_dir:
            tmp_p = Path(tmp_train_dir)
            with patch("app.modules.training.service.MODELS_DIR", tmp_p / "models"):
                with patch("app.modules.training.service.DATA_DIR", tmp_p / "data"):
                    with patch("app.modules.training.service.get_cvat_client", return_value=fake_client):
                        with patch("app.modules.training.service.get_project_labels", return_value={1: "obj"}):
                            with patch("app.modules.training.service.collect_task_items", return_value=items):
                                with patch.dict("app.modules.training.service.TRAINERS", {"yolo11": fake_trainer}):
                                    execute_training_job_sync(fake_job, fake_queue)

        call_kwargs = fake_trainer.train.call_args.kwargs
        self.assertEqual(call_kwargs["image_size"], 1920)
        self.assertTrue(call_kwargs["rect"])
        self.assertTrue(call_kwargs["metadata"]["use_native_resolution"])
        self.assertEqual(call_kwargs["metadata"]["native_image_size"], [1920, 1080])

    def test_dataset_clone_endpoints_render_and_enqueue(self):
        fake_projects = [{"id": 10, "name": "Origem Seg"}, {"id": 20, "name": "Destino Existente"}]
        fake_tasks = [{"id": 101, "name": "cam01_dia", "status": "completed", "size": 5, "subset": "Train"}]
        fake_analysis = {
            "total_frames": 5,
            "total_shapes": 8,
            "classes": [{"name": "carro", "count": 5}, {"name": "pessoa", "count": 3}],
            "sample_task_id": 101,
        }
        fake_cams = [
            {
                "id": "profile:cam_1",
                "label": "⭐ Entrada Norte (CAM_01)",
                "url": "rtsp://10.0.0.1/stream1",
                "camera_name": "CAM_01",
                "crop_enabled": False,
            }
        ]

        with patch("app.modules.dataset_tools.router.list_projects", return_value=fake_projects):
            resp = self.client.get("/dataset-tools/clone")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Clonar Dataset com Tratamento", resp.text)
        self.assertIn("Origem Seg", resp.text)

        with patch("app.modules.dataset_tools.router.get_project_tasks_summary", return_value=fake_tasks):
            resp_tasks = self.client.get("/dataset-tools/tasks?project_id=10")
        self.assertEqual(resp_tasks.status_code, 200)
        self.assertIn("cam01_dia", resp_tasks.text)

        with (
            patch("app.modules.dataset_tools.router.analyze_dataset_service", return_value=fake_analysis),
            patch("app.modules.dataset_tools.router.list_project_camera_sources_service", return_value=fake_cams),
            patch("app.modules.dataset_tools.router.list_projects", return_value=fake_projects),
            patch("app.modules.dataset_tools.router.list_organizations", return_value=[{"id": 1, "slug": "eng", "name": "Eng"}]),
        ):
            resp_analyze = self.client.post("/dataset-tools/analyze", json={"project_id": 10, "task_ids": [101]})
        self.assertEqual(resp_analyze.status_code, 200)
        self.assertIn("cloneCropModal", resp_analyze.text)
        self.assertIn("clone-ref-cvat-task-select", resp_analyze.text)
        self.assertIn("clone-ref-camera-select", resp_analyze.text)
        self.assertIn("Entrada Norte (CAM_01)", resp_analyze.text)
        self.assertIn("/training/sample-frame", resp_analyze.text)
        self.assertIn("/training/camera-snapshot", resp_analyze.text)

        fake_job = MagicMock(id="job_clone_123")
        with patch("app.modules.dataset_tools.service.job_queue.enqueue", return_value=fake_job) as mock_enqueue:
            resp_start = self.client.post(
                "/dataset-tools/start",
                json={
                    "source_project_id": 10,
                    "task_ids": [101],
                    "destination_mode": "new",
                    "destination_project_name": "Origem Seg 640x640",
                    "destination_organization": "eng",
                    "treatment": {
                        "crop_enabled": True,
                        "crop_x": 100,
                        "crop_y": 50,
                        "crop_width": 640,
                        "crop_height": 640,
                    },
                },
            )
        self.assertEqual(resp_start.status_code, 200)
        data = resp_start.json()
        self.assertEqual(data["job_id"], "job_clone_123")
        self.assertEqual(data["redirect_url"], "/jobs?job_id=job_clone_123")
        self.assertEqual(mock_enqueue.call_args.kwargs["job_type"], "dataset_clone")

    def test_execute_clone_project_job_clips_shapes_and_remaps_frames_and_labels(self):
        import io
        from PIL import Image
        from types import SimpleNamespace
        from app.core.job_queue import Job
        from app.modules.dataset_tools.service import execute_clone_project_job_sync

        img_buf = io.BytesIO()
        Image.new("RGB", (1280, 720), color=(30, 60, 90)).save(img_buf, format="JPEG")
        raw_frame_bytes = img_buf.getvalue()

        # Frame 0: polygon crossing left crop edge (x=50..200) + rectangle inside crop + outside polygon
        # Frame 1: only shape outside crop (dropped when include_empty_frames=False)
        # Frame 2: rectangle inside crop -> must map to destination frame=1
        src_shapes = [
            SimpleNamespace(
                type="polygon",
                frame=0,
                label_id=1,
                occluded=False,
                outside=False,
                z_order=0,
                points=[50.0, 100.0, 200.0, 100.0, 200.0, 200.0, 50.0, 200.0],
            ),
            SimpleNamespace(
                type="rectangle",
                frame=0,
                label_id=2,
                occluded=False,
                outside=False,
                z_order=1,
                points=[200.0, 150.0, 300.0, 250.0],
            ),
            SimpleNamespace(
                type="polygon",
                frame=0,
                label_id=1,
                occluded=False,
                outside=False,
                z_order=0,
                points=[900.0, 100.0, 1050.0, 100.0, 1050.0, 200.0, 900.0, 200.0],
            ),
            SimpleNamespace(
                type="rectangle",
                frame=1,
                label_id=1,
                occluded=False,
                outside=False,
                z_order=0,
                points=[900.0, 100.0, 1000.0, 200.0],
            ),
            SimpleNamespace(
                type="rectangle",
                frame=2,
                label_id=1,
                occluded=False,
                outside=False,
                z_order=0,
                points=[150.0, 100.0, 250.0, 200.0],
            ),
        ]

        src_task = MagicMock()
        src_task.id = 101
        src_task.name = "cam_01"
        src_task.get_meta.return_value = SimpleNamespace(frames=[0, 1, 2], size=3)
        src_task.get_annotations.return_value = SimpleNamespace(shapes=src_shapes)

        src_project = MagicMock()
        src_project.get_labels.return_value = [
            SimpleNamespace(id=1, name="carro", color="#ff0000", type="any"),
            SimpleNamespace(id=2, name="pessoa", color="#00ff00", type="any"),
        ]

        dest_project = MagicMock()
        dest_project.id = 500
        dest_project.name = "Projeto Clonado"
        dest_project.get_labels.return_value = [
            SimpleNamespace(id=101, name="carro", color="#ff0000", type="any"),
            SimpleNamespace(id=102, name="pessoa", color="#00ff00", type="any"),
        ]

        uploaded_sizes = []
        uploaded_annotations = []

        dest_task = MagicMock()
        dest_task.id = 601

        def fake_upload_data(resources, resource_type, params):
            for p in resources:
                with Image.open(p) as im:
                    uploaded_sizes.append(im.size)

        def fake_update_annotations(req_data, action):
            uploaded_annotations.extend(req_data.shapes)

        dest_task.upload_data.side_effect = fake_upload_data
        dest_task.update_annotations.side_effect = fake_update_annotations

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = None
        fake_client.projects.retrieve.return_value = src_project
        fake_client.projects.create.return_value = dest_project
        fake_client.tasks.retrieve.return_value = src_task
        fake_client.tasks.create.return_value = dest_task

        fake_job = Job(
            id="clone_job_1",
            job_type="dataset_clone",
            title="Clonar",
            status="running",
            created_at="2026-12-02T00:00:00Z",
            payload={
                "source_project_id": 10,
                "task_ids": [101],
                "destination_mode": "new",
                "destination_project_name": "Projeto Clonado",
                "destination_organization": "eng",
                "task_name_prefix": "crop_",
                "include_empty_frames": False,
                "min_area_ratio": 0.15,
                "treatment": {
                    "crop_enabled": True,
                    "crop_x": 100,
                    "crop_y": 50,
                    "crop_width": 640,
                    "crop_height": 640,
                },
            },
        )
        fake_queue = MagicMock()
        fake_queue.is_cancel_requested.return_value = False

        with (
            patch("app.modules.dataset_tools.service.get_cvat_client", return_value=fake_client),
            patch("app.modules.dataset_tools.service.list_organizations", return_value=[{"id": 1, "slug": "eng", "name": "Eng"}]),
            patch("app.modules.dataset_tools.service.get_cached_frame_bytes", return_value=raw_frame_bytes),
        ):
            summary = execute_clone_project_job_sync(fake_job, fake_queue)

        self.assertEqual(summary["destination_project_id"], 500)
        self.assertEqual(summary["tasks_created"], 1)
        self.assertEqual(summary["copied_frames"], 2)
        self.assertEqual(summary["skipped_empty_frames"], 1)
        self.assertEqual(summary["copied_shapes"], 3)
        self.assertEqual(summary["dropped_outside_shapes"], 2)

        self.assertEqual(uploaded_sizes, [(640, 640), (640, 640)])
        self.assertEqual(len(uploaded_annotations), 3)

        # Frame 0 polygon clipped to x>=100 and translated by (-100, -50) -> x in [0, 100], y in [50, 150]
        poly_shape = uploaded_annotations[0]
        self.assertEqual(poly_shape.frame, 0)
        self.assertEqual(poly_shape.label_id, 101)
        poly_xs = poly_shape.points[0::2]
        poly_ys = poly_shape.points[1::2]
        self.assertGreaterEqual(min(poly_xs), 0.0)
        self.assertLessEqual(max(poly_xs), 100.0)
        self.assertAlmostEqual(min(poly_ys), 50.0)
        self.assertAlmostEqual(max(poly_ys), 150.0)

        # Frame 0 rectangle [200,150,300,250] - (100,50) = [100, 100, 200, 200]
        rect0 = uploaded_annotations[1]
        self.assertEqual(rect0.frame, 0)
        self.assertEqual(rect0.label_id, 102)
        self.assertEqual(rect0.points, [100.0, 100.0, 200.0, 200.0])

        # Frame 2 became Frame 1 because Frame 1 had 0 shapes inside crop!
        rect2 = uploaded_annotations[2]
        self.assertEqual(rect2.frame, 1)
        self.assertEqual(rect2.label_id, 101)
        self.assertEqual(rect2.points, [50.0, 50.0, 150.0, 150.0])

    def test_tasks_summary_counts_classes_and_empty_images_across_modules(self):
        from types import SimpleNamespace
        from app.core.cvat import get_project_tasks_summary

        fake_task = MagicMock()
        fake_task.id = 77
        fake_task.name = "cam_patio"
        fake_task.status = "annotation"
        fake_task.get_jobs.return_value = [SimpleNamespace(stage="annotation", state="in progress")]
        fake_task.get_meta.return_value = SimpleNamespace(size=6, deleted_frames=[5])  # 5 active frames: 0,1,2,3,4
        fake_task.get_annotations.return_value = SimpleNamespace(
            shapes=[
                SimpleNamespace(frame=0, label_id=1),
                SimpleNamespace(frame=0, label_id=2),
                SimpleNamespace(frame=2, label_id=1),
                SimpleNamespace(frame=5, label_id=1),  # deleted frame -> ignored
            ]
        )

        fake_project = MagicMock()
        fake_project.get_labels.return_value = [
            SimpleNamespace(id=1, name="carro"),
            SimpleNamespace(id=2, name="pessoa"),
        ]
        fake_project.get_tasks.return_value = [fake_task]

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = None
        fake_client.projects.retrieve.return_value = fake_project

        with patch("app.core.cvat.get_cvat_client", return_value=fake_client):
            summary = get_project_tasks_summary(10)

        self.assertEqual(len(summary), 1)
        item = summary[0]
        self.assertEqual(item["images_count"], 5)
        self.assertEqual(item["class_counts"], {"carro": 2, "pessoa": 1})
        self.assertEqual(item["total_labels"], 3)
        self.assertEqual(item["annotated_images_count"], 2)
        self.assertEqual(item["empty_images_count"], 3)

        # Render check across Clonar Dataset, Auto-Anotação e Treinamento
        with patch("app.modules.dataset_tools.router.get_project_tasks_summary", return_value=summary):
            r_clone = self.client.get("/dataset-tools/tasks?project_id=10")
        self.assertEqual(r_clone.status_code, 200)
        self.assertIn("Sem classe:", r_clone.text)
        self.assertIn("carro:", r_clone.text)
        self.assertIn("clone-selected-class-summary", r_clone.text)

        with patch("app.modules.prediction.router.get_project_tasks_summary", return_value=summary):
            r_pred = self.client.get("/prediction/tasks?project_id=10")
        self.assertEqual(r_pred.status_code, 200)
        self.assertIn("Sem classe:", r_pred.text)
        self.assertIn("carro:", r_pred.text)
        self.assertIn("pred-selected-class-summary", r_pred.text)

        with patch("app.modules.training.router.get_project_tasks_summary", return_value=summary):
            r_train = self.client.get("/training/tasks?project_id=10")
        self.assertEqual(r_train.status_code, 200)
        self.assertIn("Sem classe:", r_train.text)
        self.assertIn("carro:", r_train.text)
        self.assertIn("train-selected-class-summary", r_train.text)

        # Real analyze_dataset_service shape on both /dataset-tools/analyze and /training/analyze
        real_analysis = {
            "total_images": 10,
            "annotated_images": 7,
            "empty_images": 3,
            "rectangles": 5,
            "polygons": 4,
            "labels": {"carro": 6, "pessoa": 3},
            "incompatible": {},
            "detection_compatible_frames": 7,
            "segmentation_compatible_frames": 4,
        }
        with (
            patch("app.modules.dataset_tools.router.analyze_dataset_service", return_value=real_analysis),
            patch("app.modules.dataset_tools.router.list_project_camera_sources_service", return_value=[]),
            patch("app.modules.dataset_tools.router.list_projects", return_value=[{"id": 10, "name": "Proj"}]),
            patch("app.modules.dataset_tools.router.list_organizations", return_value=[]),
        ):
            r_clone_cfg = self.client.post("/dataset-tools/analyze", json={"project_id": 10, "task_ids": [77]})
        self.assertEqual(r_clone_cfg.status_code, 200)
        self.assertIn("window.CLONE_TOTAL_FRAMES = 10;", r_clone_cfg.text)
        self.assertIn("window.CLONE_EMPTY_FRAMES = 3;", r_clone_cfg.text)
        self.assertIn("window.CLONE_TOTAL_SHAPES = 9;", r_clone_cfg.text)

        with (
            patch("app.modules.training.router.analyze_dataset_service", return_value=real_analysis),
            patch("app.modules.training.router.list_project_camera_sources_service", return_value=[]),
            patch("app.modules.training.router.list_trained_models_service", return_value=[]),
        ):
            r_train_cfg = self.client.post("/training/analyze", data={"project_id": "10", "task_ids": ["77"]})
        self.assertEqual(r_train_cfg.status_code, 200)
        self.assertIn("summary-dataset-breakdown", r_train_cfg.text)
        self.assertIn("Sem classe / vazias:", r_train_cfg.text)
        self.assertIn("carro:", r_train_cfg.text)

    def test_pose_training_dataset_clipping_and_trainer_weights(self):
        """Valida coleta de skeletons/points, dataset YOLO Pose, clipping ROI, verify_image_label e pesos -pose.pt."""
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from ultralytics.data.utils import verify_image_label

        from app.frameworks import PREDICTORS, TRAINERS
        from app.frameworks.yolo.annotations import analyze_annotations, clip_pose_to_rect, infer_flip_idx
        from app.frameworks.yolo.dataset import build_yolo_dataset, collect_task_items
        from app.frameworks.yolo.trainer import YoloTrainer
        from app.modules.training.schemas import StartTrainRequest

        self.assertIn("pose", TRAINERS["yolo26"].supported_modes)
        self.assertIn("pose", PREDICTORS["yolo26"].supported_modes)

        req = StartTrainRequest(
            project_id=1,
            task_ids=[10],
            mode="pose",
            model_name="yolo26n",
            framework="yolo26",
        )
        self.assertEqual(req.mode, "pose")

        # 1. Verifica infer_flip_idx (simétrico vs assimétrico)
        self.assertEqual(infer_flip_idx(["nose", "left_eye", "right_eye"]), [0, 2, 1])
        self.assertEqual(infer_flip_idx(["ponto_a", "ponto_b", "ponto_c"]), [])

        # 2. Verifica analyze_annotations contando skeleton e points
        stats = analyze_annotations(
            {
                "shapes": [
                    {"frame": 0, "type": "skeleton", "label_id": 10},
                    {"frame": 1, "type": "points", "label_id": 11, "points": [10, 20]},
                ]
            },
            frame_count=3,
            label_names={10: "pessoa", 11: "chave"},
        )
        self.assertEqual(stats.skeletons, 1)
        self.assertEqual(stats.points, 1)
        self.assertEqual(stats.incompatible, {})

        # 3. Verifica collect_task_items com skeletons do CVAT (incluindo frame deletado)
        img = Image.new("RGB", (640, 480), color=(30, 60, 90))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw_bytes = buf.getvalue()

        skeleton_schemas = {
            10: {
                "id": 10,
                "name": "equipamento",
                "type": "skeleton",
                "sublabels": [
                    {"id": 101, "name": "base"},
                    {"id": 102, "name": "meio"},
                    {"id": 103, "name": "ponta"},
                ],
            }
        }
        task = MagicMock()
        task.id = 55
        meta = MagicMock()
        meta.size = 4
        meta.deleted_frames = [2]
        task.get_meta.return_value = meta
        task.get_annotations.return_value = {
            "shapes": [
                {
                    "frame": f,
                    "type": "skeleton",
                    "label_id": 10,
                    "group": 0,
                    "elements": [
                        {"type": "points", "label_id": 101, "points": [100.0, 100.0], "occluded": False, "outside": False},
                        {"type": "points", "label_id": 102, "points": [200.0, 200.0], "occluded": True, "outside": False},
                        {"type": "points", "label_id": 103, "points": [300.0, 250.0], "occluded": False, "outside": True},
                    ],
                }
                for f in (0, 1, 2, 3)
            ]
        }

        with patch("app.frameworks.yolo.dataset.get_cached_frame_bytes", return_value=raw_bytes):
            items = collect_task_items(task, mode="pose", skeleton_schemas=skeleton_schemas)

        self.assertEqual([it["frame"] for it in items], [0, 1, 3])
        self.assertEqual(items[0]["objects"][0]["keypoints"], [(100.0, 100.0, 2), (200.0, 200.0, 1), (0.0, 0.0, 0)])

        # 4. Verifica clipping de pose para ROI
        clipped = clip_pose_to_rect(
            [80.0, 80.0, 320.0, 280.0],
            [(100.0, 100.0, 2), (200.0, 200.0, 1), (500.0, 400.0, 2)],
            50, 50, 350, 350,
        )
        self.assertIsNotNone(clipped)
        self.assertEqual(clipped[1], [(50.0, 50.0, 2), (150.0, 150.0, 1), (0.0, 0.0, 0)])

        # 5. Verifica build_yolo_dataset para pose e validação com verify_image_label do Ultralytics
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "pose_ds"
            yaml_path, summary = build_yolo_dataset(
                items=items,
                mode="pose",
                label_names={10: "equipamento"},
                output_dir=out_dir,
            )
            self.assertEqual(summary["kpt_shape"], [3, 3])
            yaml_txt = yaml_path.read_text(encoding="utf-8")
            self.assertIn("kpt_shape: [3, 3]", yaml_txt)
            self.assertIn("kpt_names:", yaml_txt)
            self.assertIn("- \"base\"", yaml_txt)

            train_imgs = list((out_dir / "images" / "train").glob("*.jpg"))
            train_lbls = list((out_dir / "labels" / "train").glob("*.txt"))
            self.assertTrue(train_imgs and train_lbls)
            res_verify = verify_image_label((str(train_imgs[0]), str(train_lbls[0]), "", True, 1, 3, 3, False))
            self.assertIsNotNone(res_verify[0], f"Ultralytics rejeitou label pose: {res_verify[9]}")
            self.assertEqual(res_verify[8], 0)  # nc (corrupt) == 0

        # 6. Verifica resolução de pesos '-pose.pt' no YoloTrainer.train
        with tempfile.TemporaryDirectory() as tmp:
            fake_result = MagicMock()
            fake_save_dir = Path(tmp) / "train_out"
            (fake_save_dir / "weights").mkdir(parents=True)
            (fake_save_dir / "weights" / "best.pt").write_bytes(b"weights")
            fake_result.save_dir = str(fake_save_dir)
            fake_result.results_dict = {"metrics/mAP50(P)": 0.91, "metrics/mAP50(B)": 0.95}

            fake_yolo_instance = MagicMock()
            fake_yolo_instance.train.return_value = fake_result

            out_dir_train = Path(tmp) / "out"
            out_dir_train.mkdir(parents=True, exist_ok=True)
            with patch("ultralytics.YOLO", return_value=fake_yolo_instance) as mock_yolo_cls:
                trainer = YoloTrainer()
                ckpt = trainer.train(
                    dataset_info={"yaml_path": Path(tmp) / "dataset.yaml", "counts": {"kpt_shape": [3, 3]}},
                    mode="pose",
                    epochs=5,
                    batch=4,
                    image_size=640,
                    device="cpu",
                    output_dir=out_dir_train,
                    metadata={"model_name": "yolo26n", "framework": "yolo26"},
                    model_name="yolo26n",
                )
            self.assertTrue(ckpt.is_file())
            self.assertTrue(str(mock_yolo_cls.call_args[0][0]).endswith("yolo26n-pose.pt"))

    def test_pose_prediction_auto_annotation_skeleton_and_points(self):
        """Valida auto-anotação Pose enviando skeleton nativo ao CVAT e fallback para points."""
        import io
        import torch
        from PIL import Image
        from app.frameworks.yolo.predictor import YoloPredictor, predict_task

        img = Image.new("RGB", (200, 200))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        fake_bytes = buf.getvalue()

        box = MagicMock()
        box.cls.item.return_value = 0
        box.conf.item.return_value = 0.92
        box.xyxy = torch.tensor([[20.0, 20.0, 120.0, 140.0]])

        kpts = MagicMock()
        kpts.xy = torch.tensor([[[40.0, 50.0], [80.0, 90.0], [0.0, 0.0]]])
        kpts.conf = torch.tensor([[0.95, 0.88, 0.05]])

        res_mock = MagicMock()
        res_mock.boxes = [box]
        res_mock.keypoints = kpts
        res_mock.names = {0: "equipamento"}

        model = MagicMock()
        model.predict.return_value = [res_mock]

        # 1. Testa predict_frame em modo pose
        predictor = YoloPredictor()
        frame_preds = predictor.predict_frame(model, fake_bytes, mode="pose", confidence=0.5)
        self.assertEqual(len(frame_preds), 1)
        self.assertEqual(frame_preds[0]["type"], "pose")
        self.assertEqual(len(frame_preds[0]["keypoints"]), 3)

        # 2. Testa predict_task enviando skeleton com elements quando destino é skeleton
        task = MagicMock()
        task.id = 77
        meta = MagicMock()
        meta.size = 1
        meta.deleted_frames = []
        task.get_meta.return_value = meta
        task.get_annotations.return_value = {"shapes": [], "tags": [], "tracks": []}

        dest_skeletons = {
            500: {
                "id": 500,
                "name": "equipamento",
                "type": "skeleton",
                "sublabels": [
                    {"id": 501, "name": "base"},
                    {"id": 502, "name": "meio"},
                    {"id": 503, "name": "ponta"},
                ],
            }
        }
        with patch("app.frameworks.yolo.predictor.get_cached_frame_bytes", return_value=fake_bytes):
            counts = predict_task(
                task=task,
                model=model,
                mode="pose",
                class_map={0: 500},
                threshold=0.40,
                dest_skeleton_schemas=dest_skeletons,
                model_kpt_names={0: ["base", "meio", "ponta"]},
            )
        self.assertEqual(counts["sent"], 1)
        sent_req = task.update_annotations.call_args[0][0]
        sent_shape = sent_req.shapes[0]
        self.assertEqual(str(sent_shape.type), "skeleton")
        self.assertEqual(len(sent_shape.elements), 3)
        self.assertFalse(sent_shape.elements[0].outside)
        self.assertTrue(sent_shape.elements[2].outside)  # conf 0.05 < 0.25

        # 3. Testa fallback para 'points' quando label destino não é skeleton
        task.update_annotations.reset_mock()
        with patch("app.frameworks.yolo.predictor.get_cached_frame_bytes", return_value=fake_bytes):
            counts_pts = predict_task(
                task=task,
                model=model,
                mode="pose",
                class_map={0: 600},
                threshold=0.40,
                dest_skeleton_schemas={},
            )
        self.assertEqual(counts_pts["sent"], 1)
        fallback_shape = task.update_annotations.call_args[0][0].shapes[0]
        self.assertEqual(str(fallback_shape.type), "points")
        self.assertEqual(fallback_shape.points, [40.0, 50.0, 80.0, 90.0])

    def test_pose_ui_training_analyze_and_prediction_mapping(self):
        """Valida renderização da opção Pose na análise de treino e no mapeamento de predição."""
        with (
            patch("app.modules.training.router.analyze_dataset_service", return_value={
                "total_images": 15,
                "annotated_images": 10,
                "empty_images": 5,
                "rectangles": 0,
                "polygons": 0,
                "skeletons": 10,
                "points": 0,
                "labels": {"equipamento": 10},
                "incompatible": {},
                "detection_compatible_frames": 0,
                "segmentation_compatible_frames": 0,
                "pose_compatible_frames": 10,
                "skeleton_schemas": [{"id": 10, "name": "equipamento", "sublabels": [{"id": 1, "name": "base"}, {"id": 2, "name": "topo"}]}],
            }),
            patch("app.modules.training.router.list_available_models", return_value=[]),
            patch("app.modules.training.router.list_project_camera_sources_service", return_value=[]),
        ):
            r_train = self.client.post("/training/analyze", data={"project_id": 1, "task_ids": [10]})
        self.assertEqual(r_train.status_code, 200)
        self.assertIn("Pose (Keypoints / Esqueleto)", r_train.text)
        self.assertIn("Skeletons / Keypoints", r_train.text)
        self.assertIn("Esqueletos (Pose) no Projeto", r_train.text)

        with patch("app.modules.prediction.router.get_mapping_options", return_value={
            "source_classes": {0: "equipamento"},
            "destination_labels": {500: "equipamento"},
            "suggestions": {0: 500},
            "model_mode": "pose",
            "kpt_shape": [2, 3],
            "dest_skeletons": {500: {"id": 500, "name": "equipamento", "sublabels": [{"id": 1, "name": "base"}, {"id": 2, "name": "topo"}]}},
        }):
            r_map = self.client.post("/prediction/mapping", data={"model_checkpoint": "pose/run_001", "destination_project_id": 1})
        self.assertEqual(r_map.status_code, 200)
        self.assertIn("Modelo YOLO Pose (2 keypoints)", r_map.text)
        self.assertIn("[Skeleton: 2 pts]", r_map.text)


if __name__ == "__main__":
    unittest.main()
