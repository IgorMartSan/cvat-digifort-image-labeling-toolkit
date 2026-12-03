import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

import app.core.acquisition_manager as acq_mgr_mod
from app.main import app
from app.core.acquisition_manager import (
    AcquisitionWorkerConfig,
    acquisition_manager,
    build_digifort_http_url,
    format_position_tag,
)


class TestAcquisitionModule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_cfg_dir = tempfile.TemporaryDirectory()
        cls._orig_cfg_file = acq_mgr_mod.ACQUISITION_CONFIGS_FILE
        acq_mgr_mod.ACQUISITION_CONFIGS_FILE = Path(cls._tmp_cfg_dir.name) / "acquisition_configs.json"

    @classmethod
    def tearDownClass(cls):
        acq_mgr_mod.ACQUISITION_CONFIGS_FILE = cls._orig_cfg_file
        cls._tmp_cfg_dir.cleanup()

    def setUp(self):
        self.client = TestClient(app)

    def test_build_digifort_http_url(self):
        url = build_digifort_http_url(
            host="10.247.72.55",
            camera="VO2C01",
            port=8601,
            username="admin",
            password="123",
        )
        self.assertIn("http://admin:123@10.247.72.55:8601/Interface/Cameras/GetSnapshot", url)
        self.assertIn("Camera=VO2C01", url)
        self.assertIn("Width=1920", url)
        self.assertIn("Quality=100", url)

    def test_acquisition_redirect(self):
        resp = self.client.get("/acquisition", follow_redirects=False)
        self.assertEqual(resp.status_code, 307)
        self.assertEqual(resp.headers["location"], "/acquisition/digifort")

    @patch("app.modules.acquisition.router.list_projects")
    def test_digifort_wizard_page_renders(self, mock_projects):
        mock_projects.return_value = [{"id": 1, "name": "Projeto Teste"}]
        resp = self.client.get("/acquisition/digifort")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Aquisição de Câmeras", resp.text)
        self.assertIn("Digifort VMS", resp.text)
        self.assertIn("step-nav-1", resp.text)
        self.assertIn("step-nav-4", resp.text)
        self.assertIn("step-nav-5", resp.text)
        self.assertIn("Tratamento", resp.text)
        self.assertIn('value="200"', resp.text)
        self.assertIn("200 imagens por tarefa", resp.text)

    def test_workers_page_renders(self):
        resp = self.client.get("/acquisition/workers")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Painel de Workers", resp.text)

    def test_workers_cards_fragment(self):
        resp = self.client.get("/acquisition/workers/cards")
        self.assertEqual(resp.status_code, 200)

    @patch("app.core.acquisition_manager.httpx.Client")
    def test_test_snapshot_api_success(self, mock_httpx_cls):
        mock_client = MagicMock()
        mock_httpx_cls.return_value.__enter__.return_value = mock_client
        mock_resp = MagicMock()
        mock_resp.headers = {"content-type": "image/jpeg"}
        mock_resp.content = b"fake_jpeg_content"
        mock_client.get.return_value = mock_resp

        payload = {
            "digifort_host": "10.247.72.55",
            "digifort_port": 8601,
            "camera_name": "VO2C01",
            "username": "user",
            "password": "pwd",
        }
        resp = self.client.post("/acquisition/test-snapshot", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success"))
        self.assertIn("data:image/jpeg;base64,", data.get("preview_base64", ""))

    def test_create_control_delete_worker(self):
        payload = {
            "camera_name": "TEST_CAM_01",
            "source_type": "digifort",
            "digifort_host": "10.247.72.55",
            "digifort_port": 8601,
            "cvat_project_name": "TEST_PROJ",
            "interval_seconds": 60,
            "images_per_task": 50,
            "auto_remove": True,
            "auto_start": False,  # Don't spin real background loop in unit test
        }
        # 1. Create
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        worker_data = create_resp.json()
        worker_id = worker_data["id"]
        self.assertEqual(worker_data["camera_name"], "TEST_CAM_01")

        # 2. Control
        pause_resp = self.client.post(f"/acquisition/workers/{worker_id}/control?action=pause")
        self.assertEqual(pause_resp.status_code, 200)

        # 3. List
        list_resp = self.client.get("/acquisition/workers/cards")
        self.assertEqual(list_resp.status_code, 200)
        self.assertIn("TEST_CAM_01", list_resp.text)

        # 4. Delete
        del_resp = self.client.delete(f"/acquisition/workers/{worker_id}")
        self.assertEqual(del_resp.status_code, 200)

    def test_saved_urls_api_lifecycle(self):
        # 1. Get initial saved urls
        resp = self.client.get("/acquisition/saved-urls")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("urls", data)
        self.assertTrue(isinstance(data["urls"], list))

        # 2. Delete an existing url
        if data["urls"]:
            target_url = data["urls"][0]
            del_resp = self.client.delete(f"/acquisition/saved-urls?url={target_url}")
            self.assertEqual(del_resp.status_code, 200)
            self.assertTrue(del_resp.json().get("success"))

    @patch("app.core.acquisition_manager.httpx.Client")
    def test_snapshot_with_direct_url_saves_history(self, mock_httpx_cls):
        mock_client = MagicMock()
        mock_httpx_cls.return_value.__enter__.return_value = mock_client
        mock_resp = MagicMock()
        mock_resp.headers = {"content-type": "image/jpeg"}
        mock_resp.content = b"fake_jpeg_content"
        mock_client.get.return_value = mock_resp

        direct_url = "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_HISTORY_TEST"
        payload = {"direct_url": direct_url}
        resp = self.client.post("/acquisition/test-snapshot", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("extracted_camera"), "CAM_HISTORY_TEST")

        # Verifica se URL foi para o histórico
        urls_resp = self.client.get("/acquisition/saved-urls")
        self.assertIn(direct_url, urls_resp.json().get("urls", []))

    def test_create_worker_with_direct_rtsp_url(self):
        payload = {
            "camera_name": "RTSP_CAM_01",
            "direct_url": "rtsp://ax12813:ims@2024@10.247.72.55/Interface/Cameras/Media?Camera=VO2C02",
            "interval_seconds": 300,
            "images_per_task": 50,
            "auto_start": False,
        }
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        worker_data = create_resp.json()
        self.assertEqual(worker_data["source_type"], "rtsp")
        self.assertEqual(worker_data["digifort_host"], "10.247.72.55")

        # Cleanup
        self.client.delete(f"/acquisition/workers/{worker_data['id']}")

    @patch("app.core.acquisition_manager.httpx.Client")
    def test_snapshot_ptz_telemetry_extraction(self, mock_httpx_cls):
        mock_client = MagicMock()
        mock_httpx_cls.return_value.__enter__.return_value = mock_client

        def mock_get(url, **kwargs):
            resp = MagicMock()
            if "GetSnapshot" in url:
                resp.status_code = 200
                resp.headers = {"content-type": "image/jpeg"}
                resp.content = b"fake_jpeg_content"
            elif "PTZ/GetStatus" in url:
                resp.status_code = 200
                resp.headers = {"content-type": "application/json"}
                resp.json.return_value = {
                    "Response": {
                        "Code": 0,
                        "Message": "OK",
                        "Data": {
                            "PTZStatus": [{
                                "Name": "VO2C01",
                                "CurrentPreset": 1,
                                "CurrentPosition": {
                                    "Supported": True,
                                    "Initialized": True,
                                    "Pan": 41,
                                    "Tilt": 39,
                                    "Zoom": 46
                                },
                                "Usage": {"InUse": False, "User": "", "IP": ""},
                            }]
                        }
                    }
                }
            elif "PTZ/GetPresets" in url:
                resp.status_code = 200
                resp.headers = {"content-type": "application/json"}
                resp.json.return_value = {
                    "Response": {
                        "Code": 0,
                        "Message": "OK",
                        "Data": {
                            "Presets": [{"ID": 1, "Description": "Medicao"}]
                        }
                    }
                }
            else:
                resp.status_code = 200
                resp.headers = {"content-type": "application/json"}
                resp.json.return_value = {
                    "Response": {
                        "Code": 0,
                        "Message": "OK",
                        "Data": {
                            "Cameras": [{"Name": "VO2C01", "Active": True, "Working": True}]
                        }
                    }
                }
            return resp

        mock_client.get.side_effect = mock_get

        payload = {
            "direct_url": "http://admin:123@10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=VO2C01",
            "camera_name": "VO2C01"
        }
        resp = self.client.post("/acquisition/test-snapshot", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success"))
        info = data.get("camera_info", {})
        self.assertTrue(info.get("available"))
        self.assertTrue(info.get("ptz_supported"))
        self.assertEqual(info.get("pan"), 41)
        self.assertEqual(info.get("tilt"), 39)
        self.assertEqual(info.get("zoom"), 46)
        self.assertEqual(info.get("current_preset"), 1)
        self.assertEqual(info.get("current_preset_name"), "Medicao")

    def test_create_worker_with_ptz_presets_and_historical_mode(self):
        payload = {
            "camera_name": "VO2C01_TEST",
            "direct_url": "http://user:pwd@10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=VO2C01",
            "cvat_project_name": "Projeto_Monitoramento",
            "cvat_organization": "VOD",
            "interval_seconds": 600,
            "images_per_task": 50,
            "auto_remove": True,
            "auto_start": False,
            "ptz_mode": "presets",
            "selected_presets": [1, 5],
            "capture_mode": "history",
            "start_date": "2026-11-01T08:00:00",
            "end_date": "2026-11-02T18:00:00",
            "sync_pipeline": False,
        }
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        worker_data = create_resp.json()
        self.assertEqual(worker_data["ptz_mode"], "presets")
        self.assertEqual(worker_data["selected_presets"], [1, 5])
        self.assertEqual(worker_data["capture_mode"], "history")
        self.assertEqual(worker_data["start_date"], "2026-11-01T08:00:00")
        self.assertEqual(worker_data["cvat_project_name"], "Projeto_Monitoramento")

        # Cleanup
        self.client.delete(f"/acquisition/workers/{worker_data['id']}")

    def test_create_worker_auto_resolves_camera_name_from_url(self):
        # Envia payload sem camera_name explícito
        payload = {
            "direct_url": "http://user:pwd@10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_AUTO_EXTRACT",
            "cvat_project_name": "Projeto_Auto",
            "interval_seconds": 60,
            "images_per_task": 50,
            "auto_start": False,
        }
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        worker_data = create_resp.json()
        self.assertEqual(worker_data["camera_name"], "CAM_AUTO_EXTRACT")

        # Cleanup
        self.client.delete(f"/acquisition/workers/{worker_data['id']}")

    def test_checkpoint_persistence_and_resume(self):
        """Valida que o checkpoint .history.json persiste a posição e retoma exatamente onde parou."""
        from datetime import datetime
        import shutil
        from app.core.acquisition_manager import ActiveWorker, AcquisitionWorkerConfig

        cam_name = "CAM_TEST_CHECKPOINT"
        cfg = AcquisitionWorkerConfig(
            id="worker_test_cp",
            camera_name=cam_name,
            capture_mode="history",
            start_date="2026-11-01T10:00:00",
            end_date="2026-11-05T18:00:00",
            interval_seconds=60.0,
            auto_start=False,
        )
        worker = ActiveWorker(cfg)
        test_dt = datetime(2026, 11, 2, 14, 30, 0)
        worker.history_cursor = test_dt.timestamp()
        worker.captured_count = 120
        worker.tasks_created = 2
        worker.save_checkpoint(last_filename="2026-11-02_14-30-00_000000.jpg", last_file_dt=test_dt)

        # Verifica se o arquivo .history.json foi criado no disco
        self.assertTrue(worker.history_file.is_file())

        # Cria novo worker simulando reinício completo do servidor
        worker_rebooted = ActiveWorker(cfg)
        self.assertTrue(worker_rebooted.load_checkpoint())
        self.assertEqual(worker_rebooted.history_cursor, test_dt.timestamp())
        self.assertEqual(worker_rebooted.captured_count, 120)
        self.assertEqual(worker_rebooted.tasks_created, 2)
        self.assertEqual(worker_rebooted.current_recording_time, "02/11/2026 14:30:00")

        # Verifica dados no to_dict()
        worker_dict = worker_rebooted.to_dict()
        self.assertEqual(worker_dict["current_recording_time"], "02/11/2026 14:30:00")
        self.assertTrue(worker_dict["has_checkpoint"])
        self.assertIsNotNone(worker_dict["history_progress_percent"])
        self.assertGreater(worker_dict["history_progress_percent"], 0)

        # Cleanup
        if worker.camera_folder.is_dir():
            shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_workers_cards_renders_recording_time_and_checkpoint_status(self):
        """Valida que o fragmento HTML dos cards renderiza o tempo da gravação e status de checkpoint."""
        payload = {
            "camera_name": "CAM_UI_RECORDING_TEST",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_UI_RECORDING_TEST",
            "capture_mode": "history",
            "start_date": "2026-11-01T10:00:00",
            "end_date": "2026-11-05T18:00:00",
            "interval_seconds": 60,
            "images_per_task": 100,
            "auto_start": False,
        }
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        w_id = create_resp.json()["id"]

        resp = self.client.get("/acquisition/workers/cards")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Posição Atual da Gravação", resp.text)
        self.assertIn(".history.json", resp.text)
        self.assertIn("Retomada Contínua", resp.text)

        # Cleanup
        self.client.delete(f"/acquisition/workers/{w_id}", params={"delete_images": True})

    def test_delete_worker_removes_folder_and_checkpoint(self):
        """Valida que excluir o worker remove o worker, .history.json e a pasta do disco."""
        payload = {
            "camera_name": "CAM_DELETE_CLEANUP_TEST",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_DELETE_CLEANUP_TEST",
            "capture_mode": "history",
            "start_date": "2026-11-01T10:00:00",
            "auto_start": False,
        }
        create_resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(create_resp.status_code, 200)
        w_id = create_resp.json()["id"]

        worker = acquisition_manager.get_worker(w_id)
        self.assertIsNotNone(worker)
        # Salva checkpoint simulado
        worker.save_checkpoint()
        self.assertTrue(worker.history_file.is_file())
        self.assertTrue(worker.camera_folder.is_dir())

        # Exclui worker via API
        del_resp = self.client.delete(f"/acquisition/workers/{w_id}")
        self.assertEqual(del_resp.status_code, 200)

        # Worker não deve mais existir na memória nem no storage
        self.assertIsNone(acquisition_manager.get_worker(w_id))
        self.assertFalse(worker.history_file.is_file())
        self.assertFalse(worker.camera_folder.is_dir())

    def test_new_worker_with_different_start_date_resets_history(self):
        """Valida que criar um novo worker com outra data de início não herda o checkpoint antigo."""
        from datetime import datetime
        from app.core.acquisition_manager import ActiveWorker, AcquisitionWorkerConfig

        cam_name = "CAM_RESET_DATE_TEST"
        cfg1 = AcquisitionWorkerConfig(
            id="worker_old_1",
            camera_name=cam_name,
            capture_mode="history",
            start_date="2026-11-01T08:00:00",
            interval_seconds=60.0,
            auto_start=False,
        )
        w1 = ActiveWorker(cfg1)
        w1.history_cursor = datetime(2026, 11, 4, 12, 0, 0).timestamp()
        w1.captured_count = 500
        w1.tasks_created = 5
        w1.save_checkpoint()
        self.assertTrue(w1.history_file.is_file())

        # Novo worker com data de início diferente (06/11 em vez de 01/11)
        cfg2 = AcquisitionWorkerConfig(
            id="worker_new_2",
            camera_name=cam_name,
            capture_mode="history",
            start_date="2026-11-06T08:55:00",
            interval_seconds=60.0,
            auto_start=False,
        )
        w2 = ActiveWorker(cfg2)
        # Não deve carregar o checkpoint do worker antigo
        self.assertFalse(w2.load_checkpoint())
        self.assertIsNone(w2.history_cursor)
        self.assertEqual(w2.captured_count, 0)
        self.assertEqual(w2.tasks_created, 0)

        # Cleanup
        if w1.camera_folder.is_dir():
            shutil.rmtree(w1.camera_folder, ignore_errors=True)

    def test_new_worker_with_same_start_date_starts_fresh_and_does_not_inherit_history(self):
        """Valida que criar um novo worker com a MESMA data de início não herda o checkpoint nem fotos do worker anterior."""
        same_date = "2026-11-06T08:55:00"
        cam_name = "CAM_SAME_DATE_FRESH_TEST"

        # 1. Cria primeiro worker
        p1 = {
            "camera_name": cam_name,
            "direct_url": f"http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera={cam_name}",
            "capture_mode": "history",
            "start_date": same_date,
            "interval_seconds": 60,
            "auto_start": False,
        }
        resp1 = self.client.post("/acquisition/workers", json=p1)
        self.assertEqual(resp1.status_code, 200)
        w1_id = resp1.json()["id"]

        w1 = acquisition_manager.get_worker(w1_id)
        self.assertIsNotNone(w1)
        # Simula progresso do worker 1 (avançou 3 dias e tirou 450 fotos)
        advanced_dt = datetime(2026, 11, 9, 14, 0, 0)
        w1.history_cursor = advanced_dt.timestamp()
        w1.captured_count = 450
        w1.tasks_created = 4
        w1.save_checkpoint(last_filename="2026-11-09_14-00-00.jpg", last_file_dt=advanced_dt)
        # Cria arquivos fictícios na pasta da câmera
        dummy_img = w1.camera_folder / "2026-11-09_14-00-00.jpg"
        dummy_img.write_bytes(b"dummy")

        # 2. Cria segundo worker para a mesma câmera com a EXATA MESMA data de início
        p2 = {
            "camera_name": cam_name,
            "direct_url": f"http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera={cam_name}",
            "capture_mode": "history",
            "start_date": same_date,
            "interval_seconds": 60,
            "auto_start": False,
        }
        resp2 = self.client.post("/acquisition/workers", json=p2)
        self.assertEqual(resp2.status_code, 200)
        w2_id = resp2.json()["id"]

        w2 = acquisition_manager.get_worker(w2_id)
        self.assertIsNotNone(w2)
        # O novo worker deve começar do absoluto zero:
        expected_start_ts = datetime.fromisoformat(same_date).timestamp()
        self.assertEqual(w2.history_cursor, expected_start_ts)
        self.assertEqual(w2.captured_count, 0)
        self.assertEqual(w2.tasks_created, 0)
        self.assertEqual(w2.current_recording_time, "06/11/2026 08:55:00")
        # As imagens antigas do worker anterior foram apagadas
        self.assertFalse(dummy_img.exists())

        # Cleanup
        self.client.delete(f"/acquisition/workers/{w2_id}")

    def test_create_worker_replaces_existing_camera_worker(self):
        """Valida que criar um novo worker para a mesma câmera substitui o worker anterior."""
        p1 = {
            "camera_name": "CAM_REPLACE_TEST",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_REPLACE_TEST",
            "interval_seconds": 60,
            "auto_start": False,
        }
        resp1 = self.client.post("/acquisition/workers", json=p1)
        self.assertEqual(resp1.status_code, 200)
        w1_id = resp1.json()["id"]

        p2 = {
            "camera_name": "CAM_REPLACE_TEST",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_REPLACE_TEST",
            "interval_seconds": 300,
            "auto_start": False,
        }
        resp2 = self.client.post("/acquisition/workers", json=p2)
        self.assertEqual(resp2.status_code, 200)
        w2_id = resp2.json()["id"]

        self.assertNotEqual(w1_id, w2_id)
        # O worker 1 deve ter sido substituído e removido
        self.assertIsNone(acquisition_manager.get_worker(w1_id))
        self.assertIsNotNone(acquisition_manager.get_worker(w2_id))

        # Cleanup
        self.client.delete(f"/acquisition/workers/{w2_id}")

    def test_format_position_tag(self):
        # 1. Preset com nome
        t1 = {
            "available": True,
            "ptz_supported": True,
            "current_preset": 1,
            "current_preset_name": "Medição",
        }
        self.assertEqual(format_position_tag(t1), "_Preset-1_Medicao")

        # 2. Preset sem nome
        t2 = {
            "available": True,
            "ptz_supported": True,
            "current_preset": 3,
            "current_preset_name": None,
        }
        self.assertEqual(format_position_tag(t2), "_Preset-3")

        # 3. PTZ sem preset ativo, mas com Pan/Tilt/Zoom
        t3 = {
            "available": True,
            "ptz_supported": True,
            "current_preset": None,
            "pan": 41.2,
            "tilt": 39.0,
            "zoom": 46.0,
        }
        self.assertEqual(format_position_tag(t3), "_Pan41_Tilt39_Zoom46")

        # 4. Câmera fixa ou sem telemetria
        t4 = {"available": False}
        self.assertEqual(format_position_tag(t4), "")
        self.assertEqual(format_position_tag(None), "")

    def test_task_prefix_input_rendered_in_wizard_page(self):
        """Valida que a página do wizard contém os campos de prefixo/nome inicial da task no CVAT."""
        resp = self.client.get("/acquisition/digifort")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("panel-existing-project", html)
        self.assertIn('id="input_task_prefix"', html)
        self.assertIn('id="form_task_prefix"', html)
        self.assertIn("Nome Inicial / Prefixo de Cada Task no CVAT", html)
        self.assertIn("Diferenciar Múltiplos Workers", html)

    def test_create_worker_with_task_prefix(self):
        """Valida a criação de um worker com task_prefix customizado e sua exibição nos cards."""
        payload = {
            "camera_name": "CAM_PREFIX_TEST",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_PREFIX_TEST",
            "cvat_project_name": "ARGUS_DEFEITOS",
            "task_prefix": "CAM_PREFIX_TEST_SETOR_A",
            "interval_seconds": 60,
            "images_per_task": 50,
            "auto_start": False,
        }
        resp = self.client.post("/acquisition/workers", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        w_id = data["id"]
        self.assertEqual(data.get("task_prefix"), "CAM_PREFIX_TEST_SETOR_A")

        # Verifica renderização nos cards
        cards_resp = self.client.get("/acquisition/workers/cards")
        self.assertEqual(cards_resp.status_code, 200)
        self.assertIn("CAM_PREFIX_TEST_SETOR_A", cards_resp.text)
        self.assertIn("Prefixo da Task:", cards_resp.text)

        # Cleanup
        self.client.delete(f"/acquisition/workers/{w_id}")

    def test_two_workers_same_project_different_task_prefixes(self):
        """Valida que dois workers coletando no mesmo projeto podem ter câmeras e prefixos de tasks diferentes sem colidir."""
        p1 = {
            "camera_name": "CAM_WORKER_1",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_WORKER_1",
            "cvat_project_name": "ARGUS_DEFEITOS",
            "cvat_project_id": 2,
            "task_prefix": "CAM1_NORTE",
            "interval_seconds": 60,
            "images_per_task": 50,
            "auto_start": False,
        }
        r1 = self.client.post("/acquisition/workers", json=p1)
        self.assertEqual(r1.status_code, 200)
        w1_id = r1.json()["id"]

        p2 = {
            "camera_name": "CAM_WORKER_2",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_WORKER_2",
            "cvat_project_name": "ARGUS_DEFEITOS",
            "cvat_project_id": 2,
            "task_prefix": "CAM2_SUL",
            "interval_seconds": 60,
            "images_per_task": 50,
            "auto_start": False,
        }
        r2 = self.client.post("/acquisition/workers", json=p2)
        self.assertEqual(r2.status_code, 200)
        w2_id = r2.json()["id"]

        self.assertNotEqual(w1_id, w2_id)
        w1 = acquisition_manager.get_worker(w1_id)
        w2 = acquisition_manager.get_worker(w2_id)
        self.assertIsNotNone(w1)
        self.assertIsNotNone(w2)
        self.assertEqual(w1.config.task_prefix, "CAM1_NORTE")
        self.assertEqual(w2.config.task_prefix, "CAM2_SUL")
        self.assertEqual(w1.config.cvat_project_name, "ARGUS_DEFEITOS")
        self.assertEqual(w2.config.cvat_project_name, "ARGUS_DEFEITOS")

        # Cleanup
        self.client.delete(f"/acquisition/workers/{w1_id}")
        self.client.delete(f"/acquisition/workers/{w2_id}")

    def test_atomic_save_and_corrupt_image_cleanup_before_upload(self):
        """Valida gravação atômica, rejeição de bytes corrompidos e remoção automática de imagens inválidas antes do upload."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import (
            ActiveWorker,
            atomic_save_image_bytes,
            is_valid_image_bytes,
            is_valid_image_file,
        )

        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(10, 20, 30)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        self.assertTrue(is_valid_image_bytes(valid_jpeg))
        self.assertFalse(is_valid_image_bytes(b""))
        self.assertFalse(is_valid_image_bytes(b"not-an-image"))
        self.assertFalse(is_valid_image_bytes(valid_jpeg[:20]))

        cfg = AcquisitionWorkerConfig(
            id="worker_corrupt_test",
            camera_name="CAM_CORRUPT_CLEANUP_TEST",
            cvat_project_id=2,
            cvat_project_name="ARGUS_DEFEITOS",
            images_per_task=2,
            auto_remove=True,
            auto_start=False,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            # Tentar salvar bytes inválidos não deve criar o arquivo nem deixar .tmp
            bad_target = worker.camera_folder / "2026-11-22_19-26-00_P1.jpg"
            self.assertFalse(atomic_save_image_bytes(bad_target, b"corrupted"))
            self.assertFalse(bad_target.exists())
            self.assertEqual(list(worker.camera_folder.glob("*.tmp")), [])

            # Cria 1 imagem vazia (0 bytes), 1 imagem truncada e 2 imagens válidas
            zero_file = worker.camera_folder / "2026-11-22_19-27-00_P1.jpg"
            zero_file.write_bytes(b"")
            trunc_file = worker.camera_folder / "2026-11-22_19-28-00_P1.jpg"
            trunc_file.write_bytes(valid_jpeg[:25])

            good1 = worker.camera_folder / "2026-11-22_19-29-00_P1.jpg"
            good2 = worker.camera_folder / "2026-11-22_19-30-00_P1.jpg"
            self.assertTrue(atomic_save_image_bytes(good1, valid_jpeg))
            self.assertTrue(atomic_save_image_bytes(good2, valid_jpeg))
            self.assertTrue(is_valid_image_file(good1))
            self.assertFalse(is_valid_image_file(zero_file))

            mock_client = MagicMock()
            mock_task = MagicMock()
            mock_task.id = 999
            mock_client.tasks.create.return_value = mock_task

            with patch("app.core.acquisition_manager.make_client") as mock_make_client:
                mock_make_client.return_value.__enter__.return_value = mock_client
                worker._check_and_upload_batch()

            # As 2 imagens corrompidas devem ter sido apagadas e apenas as 2 válidas enviadas
            self.assertFalse(zero_file.exists())
            self.assertFalse(trunc_file.exists())
            mock_task.upload_data.assert_called_once()
            uploaded_resources = mock_task.upload_data.call_args.kwargs["resources"]
            self.assertEqual(uploaded_resources, [str(good1), str(good2)])
            self.assertEqual(worker.tasks_created, 1)
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_upload_invalid_image_error_deletes_offending_file_and_cleans_orphan_task(self):
        """Valida que InvalidImageError retornado pelo CVAT remove a task órfã e deleta a imagem rejeitada."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import ActiveWorker, atomic_save_image_bytes

        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(50, 60, 70)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        cfg = AcquisitionWorkerConfig(
            id="worker_cvat_reject_test",
            camera_name="CAM_CVAT_REJECT_TEST",
            cvat_project_id=2,
            cvat_project_name="ARGUS_DEFEITOS",
            images_per_task=2,
            auto_remove=True,
            auto_start=False,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            f1 = worker.camera_folder / "2026-11-22_19-27-00_P1.jpg"
            f2 = worker.camera_folder / "2026-11-22_19-28-00_P1.jpg"
            self.assertTrue(atomic_save_image_bytes(f1, valid_jpeg))
            self.assertTrue(atomic_save_image_bytes(f2, valid_jpeg))

            mock_client = MagicMock()
            mock_task = MagicMock()
            mock_task.id = 888
            mock_task.upload_data.side_effect = RuntimeError(
                "utils.dataset_manifest.errors.InvalidImageError: failed to parse image file '2026-11-22_19-27-00_P1.jpg'"
            )
            mock_client.tasks.create.return_value = mock_task

            with patch("app.core.acquisition_manager.make_client") as mock_make_client:
                mock_make_client.return_value.__enter__.return_value = mock_client
                worker._check_and_upload_batch()

            mock_task.remove.assert_called_once()
            self.assertFalse(f1.exists())
            self.assertTrue(f2.exists())
            self.assertEqual(worker.tasks_created, 0)
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_clock_aligned_schedule_and_estimation(self):
        """Valida alinhamento aos múltiplos do relógio (ex: 30 min -> :30 e :00) e estimativa de imagens."""
        from app.core.acquisition_manager import (
            ActiveWorker,
            advance_capture_cursor,
            align_timestamp_to_clock,
            estimate_capture_count,
        )

        # 30 minutos (1800s) a partir de 09:12:00 deve alinhar para 09:30:00 e depois 10:00:00
        start_ts = datetime(2026, 11, 26, 9, 12, 0).timestamp()
        first_aligned = align_timestamp_to_clock(start_ts, 1800, inclusive=True)
        self.assertEqual(datetime.fromtimestamp(first_aligned), datetime(2026, 11, 26, 9, 30, 0))

        second_aligned = advance_capture_cursor(first_aligned, 1800, "clock_aligned")
        self.assertEqual(datetime.fromtimestamp(second_aligned), datetime(2026, 11, 26, 10, 0, 0))

        third_aligned = advance_capture_cursor(second_aligned, 1800, "clock_aligned")
        self.assertEqual(datetime.fromtimestamp(third_aligned), datetime(2026, 11, 26, 10, 30, 0))

        # 1 minuto (60s) com segundos quebrados alinha para o segundo :00 do próximo minuto
        t_sec = datetime(2026, 11, 26, 9, 12, 25).timestamp()
        aligned_1m = align_timestamp_to_clock(t_sec, 60, inclusive=True)
        self.assertEqual(datetime.fromtimestamp(aligned_1m), datetime(2026, 11, 26, 9, 13, 0))

        # Estimativa de 09:00 até 10:00 de 1 em 1 minuto -> 60 imagens
        est_1m = estimate_capture_count(
            datetime(2026, 11, 26, 9, 0, 0).timestamp(),
            datetime(2026, 11, 26, 10, 0, 0).timestamp(),
            60,
            "fixed",
        )
        self.assertEqual(est_1m, 60)

        # Estimativa de 09:12 até 10:10 em múltiplos de 30 min -> 09:30 e 10:00 -> 2 imagens
        est_30m_clock = estimate_capture_count(
            datetime(2026, 11, 26, 9, 12, 0).timestamp(),
            datetime(2026, 11, 26, 10, 10, 0).timestamp(),
            1800,
            "clock_aligned",
        )
        self.assertEqual(est_30m_clock, 2)

        # Múltiplo de minutos = 2 e múltiplo de segundos = 60 (padrão = :00s) -> 09:00:00, 09:02:00, 09:04:00 (30 imgs/hora)
        t_m2 = align_timestamp_to_clock(
            datetime(2026, 11, 26, 9, 1, 10).timestamp(),
            120,
            inclusive=True,
            clock_minutes=2,
            clock_seconds=60,
        )
        self.assertEqual(datetime.fromtimestamp(t_m2), datetime(2026, 11, 26, 9, 2, 0))
        t_m2_next = advance_capture_cursor(t_m2, 120, "clock_aligned", clock_minutes=2, clock_seconds=60)
        self.assertEqual(datetime.fromtimestamp(t_m2_next), datetime(2026, 11, 26, 9, 4, 0))

        est_m2_1h = estimate_capture_count(
            datetime(2026, 11, 26, 9, 0, 0).timestamp(),
            datetime(2026, 11, 26, 10, 0, 0).timestamp(),
            120,
            "clock_aligned",
            clock_minutes=2,
            clock_seconds=60,
        )
        self.assertEqual(est_m2_1h, 30)

        # Múltiplo de minutos = 2 e múltiplo de segundos = 30 -> :00 e :30 de cada minuto par (60 imgs/hora)
        t_m2_s30_next = advance_capture_cursor(t_m2, 120, "clock_aligned", clock_minutes=2, clock_seconds=30)
        self.assertEqual(datetime.fromtimestamp(t_m2_s30_next), datetime(2026, 11, 26, 9, 2, 30))
        est_m2_s30 = estimate_capture_count(
            datetime(2026, 11, 26, 9, 0, 0).timestamp(),
            datetime(2026, 11, 26, 10, 0, 0).timestamp(),
            60,
            "clock_aligned",
            clock_minutes=2,
            clock_seconds=30,
        )
        self.assertEqual(est_m2_s30, 60)

        # Worker histórico em modo clock_aligned inicia no primeiro horário múltiplo
        cfg = AcquisitionWorkerConfig(
            id="worker_clock_hist",
            camera_name="CAM_CLOCK_HIST_TEST",
            capture_mode="history",
            start_date="2026-11-26T09:12:00",
            interval_seconds=1800.0,
            interval_mode="clock_aligned",
            auto_start=False,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            self.assertEqual(
                datetime.fromtimestamp(worker.history_cursor),
                datetime(2026, 11, 26, 9, 30, 0),
            )
            worker._advance_history_cursor()
            self.assertEqual(
                datetime.fromtimestamp(worker.history_cursor),
                datetime(2026, 11, 26, 10, 0, 0),
            )
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    @patch("app.modules.acquisition.router.list_projects")
    def test_wizard_and_worker_interval_mode_default_and_clock_aligned(self, mock_projects):
        """Valida que o modo padrão é 'fixed', que a UI exibe estimativa/opção múltipla e que a API persiste 'clock_aligned'."""
        mock_projects.return_value = [{"id": 1, "name": "Projeto Teste"}]
        wizard_resp = self.client.get("/acquisition/digifort")
        self.assertEqual(wizard_resp.status_code, 200)
        html = wizard_resp.text
        self.assertIn('id="interval_mode_fixed"', html)
        self.assertIn('id="interval_mode_clock"', html)
        self.assertIn('id="panel-interval-fixed"', html)
        self.assertIn('id="panel-interval-clock"', html)
        self.assertIn('id="interval_seconds_fixed"', html)
        self.assertIn('id="interval_minutes_clock"', html)
        self.assertIn('id="interval_seconds_clock"', html)
        self.assertIn('min="1" max="60"', html)
        self.assertIn('id="collection-estimate-card"', html)
        self.assertIn("Múltiplos no Relógio", html)

        # Sem informar interval_mode -> deve assumir 'fixed' por padrão
        resp_default = self.client.post(
            "/acquisition/workers",
            json={
                "camera_name": "CAM_INT_DEFAULT",
                "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_INT_DEFAULT",
                "interval_seconds": 60,
                "auto_start": False,
            },
        )
        self.assertEqual(resp_default.status_code, 200)
        w_def = resp_default.json()
        self.assertEqual(w_def["interval_mode"], "fixed")

        # Com interval_mode='clock_aligned' e clock_minutes=2, clock_seconds=60 -> deve persistir e exibir nos cards
        resp_clock = self.client.post(
            "/acquisition/workers",
            json={
                "camera_name": "CAM_INT_CLOCK",
                "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_INT_CLOCK",
                "interval_seconds": 120,
                "interval_mode": "clock_aligned",
                "clock_minutes": 2,
                "clock_seconds": 60,
                "auto_start": False,
            },
        )
        self.assertEqual(resp_clock.status_code, 200)
        w_clk = resp_clock.json()
        self.assertEqual(w_clk["interval_mode"], "clock_aligned")
        self.assertEqual(w_clk["clock_minutes"], 2)
        self.assertEqual(w_clk["clock_seconds"], 60)

        cards_resp = self.client.get("/acquisition/workers/cards")
        self.assertEqual(cards_resp.status_code, 200)
        self.assertIn("Múltiplos (min /2", cards_resp.text)

        self.client.delete(f"/acquisition/workers/{w_def['id']}")
        self.client.delete(f"/acquisition/workers/{w_clk['id']}")

    def test_form_submit_clock_aligned_30_min(self):
        """Valida envio via formulário HTML com interval_mode='clock_aligned', clock_minutes=30, clock_seconds=60."""
        form_data = {
            "camera_name": "CAM_FORM_30M",
            "direct_url": "http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_FORM_30M",
            "cvat_project_name": "Projeto_30m",
            "task_prefix": "30min",
            "capture_mode": "history",
            "start_date": "2026-11-19T14:24",
            "end_date": "2026-11-25T14:24",
            "interval_mode": "clock_aligned",
            "clock_minutes": "30",
            "clock_seconds": "60",
            "interval_seconds": "1800",
            "images_per_task": "144",
            "auto_remove": "on",
        }
        resp = self.client.post("/acquisition/workers", data=form_data)
        self.assertEqual(resp.status_code, 200)
        w = resp.json()
        w_id = w["id"]
        try:
            self.assertEqual(w["interval_mode"], "clock_aligned")
            self.assertEqual(w["clock_minutes"], 30)
            self.assertEqual(w["clock_seconds"], 60)
            worker = acquisition_manager.get_worker(w_id)
            self.assertIsNotNone(worker)
            worker.stop()
            self.assertEqual(
                datetime.fromtimestamp(worker.history_cursor),
                datetime(2026, 11, 19, 14, 30, 0),
            )
        finally:
            self.client.delete(f"/acquisition/workers/{w_id}")

    def test_playback_permission_error_stops_worker_with_error_status(self):
        """Valida que Code 5 do Digifort (sem permissão de playback) interrompe com status 'error' sem pular todo o histórico."""
        from app.core.acquisition_manager import ActiveWorker, parse_digifort_api_error

        xml_code5 = b'<?xml version="1.0" encoding="UTF-8" ?><Response><Code>5</Code><Message>You don\xc2\xb4t have enough rights to access the desired object</Message></Response>'
        self.assertEqual(parse_digifort_api_error(xml_code5), (5, "You don´t have enough rights to access the desired object"))

        cfg = AcquisitionWorkerConfig(
            id="worker_perm_err_test",
            camera_name="CAM_PERM_ERR_TEST",
            snapshot_url="rtsp://ax12813:ims@2024@10.247.72.5/Interface/Cameras/Media?Camera=CAM_PERM_ERR_TEST",
            capture_mode="history",
            start_date="2026-11-19T14:24",
            end_date="2026-11-25T14:24",
            interval_seconds=1800.0,
            auto_start=False,
        )
        worker = ActiveWorker(cfg, is_new=True)
        initial_cursor = worker.history_cursor
        try:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.headers = {"content-type": "text/xml; charset=UTF-8"}
            mock_resp.content = xml_code5

            with patch("app.core.acquisition_manager.httpx.Client") as mock_httpx:
                mock_httpx.return_value.__enter__.return_value.get.return_value = mock_resp
                worker._capture_frame()

            self.assertEqual(worker.status, "error")
            self.assertTrue(worker._stop_event.is_set())
            self.assertEqual(worker.history_cursor, initial_cursor)
            self.assertIn("Code 5", worker.last_status_message)
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_end_date_flushes_partial_final_batch_and_completes(self):
        """Valida que ao atingir end_date com menos imagens que images_per_task (ex: 180/200), envia o lote final e finaliza."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import ActiveWorker, atomic_save_image_bytes

        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(15, 25, 35)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        cfg = AcquisitionWorkerConfig(
            id="worker_partial_end_test",
            camera_name="CAM_PARTIAL_END_TEST",
            snapshot_url="http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_PARTIAL_END_TEST",
            cvat_project_id=17,
            cvat_project_name="PMPC15",
            task_prefix="Teste30",
            capture_mode="history",
            start_date="2026-11-26T03:00:00",
            end_date="2026-11-26T06:29:00",
            interval_seconds=3600.0,
            images_per_task=200,
            auto_remove=True,
            auto_start=True,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            # Simula 180 imagens já coletadas e cursor já ultrapassando end_date
            saved_files = []
            for idx in range(180):
                p = worker.camera_folder / f"2026-11-25_{idx // 60:02d}-{idx % 60:02d}-00.jpg"
                self.assertTrue(atomic_save_image_bytes(p, valid_jpeg))
                saved_files.append(str(p))

            worker.captured_count = 180
            worker.history_cursor = datetime(2026, 11, 26, 6, 31, 0).timestamp()

            mock_client = MagicMock()
            mock_task = MagicMock()
            mock_task.id = 777
            mock_client.tasks.create.return_value = mock_task

            with patch("app.core.acquisition_manager.make_client") as mock_make_client:
                mock_make_client.return_value.__enter__.return_value = mock_client
                worker._worker_loop()

            mock_task.upload_data.assert_called_once()
            uploaded = mock_task.upload_data.call_args.kwargs["resources"]
            self.assertEqual(len(uploaded), 180)
            self.assertEqual(uploaded, sorted(saved_files))
            self.assertEqual(worker.tasks_created, 1)
            self.assertEqual(worker.status, "completed")
            self.assertFalse(worker.config.auto_start)
            remaining_jpgs = list(worker.camera_folder.glob("*.jpg"))
            self.assertEqual(remaining_jpgs, [])
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_end_date_partial_flush_retries_without_rejected_image(self):
        """Valida que falha por imagem rejeitada pelo CVAT no lote final remove só a rejeitada e envia o restante."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import ActiveWorker, atomic_save_image_bytes

        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(20, 30, 40)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        cfg = AcquisitionWorkerConfig(
            id="worker_partial_retry_test",
            camera_name="CAM_PARTIAL_RETRY_TEST",
            snapshot_url="http://10.247.72.55:8601/Interface/Cameras/GetSnapshot?Camera=CAM_PARTIAL_RETRY_TEST",
            cvat_project_id=17,
            cvat_project_name="PMPC15",
            capture_mode="history",
            start_date="2026-11-26T03:00:00",
            end_date="2026-11-26T06:29:00",
            interval_seconds=3600.0,
            images_per_task=200,
            auto_remove=True,
            auto_start=True,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            f1 = worker.camera_folder / "2026-11-26_01-00-00.jpg"
            f2 = worker.camera_folder / "2026-11-26_02-00-00.jpg"
            f3 = worker.camera_folder / "2026-11-26_03-00-00.jpg"
            for f in (f1, f2, f3):
                self.assertTrue(atomic_save_image_bytes(f, valid_jpeg))

            worker.captured_count = 3
            worker.history_cursor = datetime(2026, 11, 26, 6, 31, 0).timestamp()

            mock_client = MagicMock()
            mock_task_bad = MagicMock()
            mock_task_bad.id = 101
            mock_task_bad.upload_data.side_effect = RuntimeError(
                "InvalidImageError: failed to parse image file '2026-11-26_02-00-00.jpg'"
            )
            mock_task_ok = MagicMock()
            mock_task_ok.id = 102
            mock_client.tasks.create.side_effect = [mock_task_bad, mock_task_ok]

            with patch("app.core.acquisition_manager.make_client") as mock_make_client:
                mock_make_client.return_value.__enter__.return_value = mock_client
                worker._worker_loop()

            mock_task_bad.remove.assert_called_once()
            mock_task_ok.upload_data.assert_called_once()
            uploaded = mock_task_ok.upload_data.call_args.kwargs["resources"]
            self.assertEqual(uploaded, [str(f1), str(f3)])
            self.assertEqual(worker.tasks_created, 1)
            self.assertEqual(worker.status, "completed")
            self.assertFalse(f1.exists())
            self.assertFalse(f2.exists())
            self.assertFalse(f3.exists())
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    def test_upload_resolves_project_organization_when_empty_in_config(self):
        """Valida que o envio resolve o organization_slug do projeto no CVAT mesmo com cvat_organization vazio."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import ActiveWorker, atomic_save_image_bytes

        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(10, 40, 20)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        cfg = AcquisitionWorkerConfig(
            id="worker_org_sync_test",
            camera_name="CAM_ORG_SYNC_TEST",
            cvat_project_id=17,
            cvat_project_name="PMPC15",
            cvat_organization="",
            images_per_task=2,
            auto_remove=True,
            auto_start=False,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            f1 = worker.camera_folder / "2026-11-26_01-00-00.jpg"
            f2 = worker.camera_folder / "2026-11-26_02-00-00.jpg"
            self.assertTrue(atomic_save_image_bytes(f1, valid_jpeg))
            self.assertTrue(atomic_save_image_bytes(f2, valid_jpeg))

            mock_client = MagicMock()
            mock_client.organization_slug = ""
            mock_proj = MagicMock()
            mock_proj.organization = 9
            mock_client.projects.retrieve.return_value = mock_proj

            mock_org = MagicMock()
            mock_org.id = 9
            mock_org.slug = "DesTec"
            mock_client.organizations.list.return_value = [mock_org]

            mock_task = MagicMock()
            mock_task.id = 555
            mock_client.tasks.create.return_value = mock_task

            with patch("app.core.acquisition_manager.make_client") as mock_make_client:
                mock_make_client.return_value.__enter__.return_value = mock_client
                ok = worker._check_and_upload_batch()

            self.assertTrue(ok)
            self.assertEqual(mock_client.organization_slug, "DesTec")
            mock_task.upload_data.assert_called_once()
            self.assertEqual(worker.tasks_created, 1)
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

    @patch("app.modules.acquisition.router.list_projects")
    def test_crop_roi_configuration_capture_and_ui(self, mock_projects):
        """Valida interface, criação via formulário, recorte ROI no worker e clamping de coordenadas."""
        import io
        from PIL import Image
        from app.core.acquisition_manager import ActiveWorker, atomic_save_image_bytes

        mock_projects.return_value = [{"id": 1, "name": "Projeto Crop"}]

        # 1. Wizard deve renderizar a etapa Tratamento (step-3-card) com recorte e modal entre Câmera e Lote
        resp_wizard = self.client.get("/acquisition/digifort")
        self.assertEqual(resp_wizard.status_code, 200)
        for token in (
            'id="step-3-card"',
            'Tratamento da Imagem',
            'id="step-4-card"',
            'id="step-5-card"',
            'id="crop_enabled"',
            'id="crop_width"',
            'id="crop_height"',
            'id="crop_x"',
            'id="crop_y"',
            'id="crop-registered-summary"',
            'id="btn-preview-treatment-result"',
            'id="treatment-result-box"',
            'id="treatment-result-canvas"',
            'id="cropPositionModal"',
            'id="modal_crop_width"',
            'id="modal_crop_height"',
            'id="modal_crop_x"',
            'id="modal_crop_y"',
        ):
            self.assertIn(token, resp_wizard.text)
        idx_step2 = resp_wizard.text.index('id="step-2-card"')
        idx_step3 = resp_wizard.text.index('id="step-3-card"')
        idx_crop = resp_wizard.text.index('id="crop-feature-card"')
        idx_btn_prev = resp_wizard.text.index('id="btn-preview-treatment-result"')
        idx_res_box = resp_wizard.text.index('id="treatment-result-box"')
        idx_step4 = resp_wizard.text.index('id="step-4-card"')
        idx_modal = resp_wizard.text.index('id="cropPositionModal"')
        idx_mw = resp_wizard.text.index('id="modal_crop_width"')
        self.assertTrue(idx_step2 < idx_step3 < idx_crop < idx_btn_prev < idx_res_box < idx_step4 < idx_modal < idx_mw)

        # 2. Cria imagem 1920x1080 com região azul distinta em (300..940, 100..740) sobre fundo vermelho
        src_img = Image.new("RGB", (1920, 1080), color=(220, 20, 20))
        blue_patch = Image.new("RGB", (640, 640), color=(20, 40, 230))
        src_img.paste(blue_patch, (300, 100))
        buf = io.BytesIO()
        src_img.save(buf, format="JPEG", quality=98)
        raw_jpeg = buf.getvalue()

        # 3. Worker com recorte 640x640 em (300, 100) captura e salva imagem já recortada
        cfg = AcquisitionWorkerConfig(
            id="worker_crop_roi_test",
            camera_name="CAM_CROP_ROI_TEST",
            source_type="digifort",
            digifort_host="127.0.0.1",
            digifort_port=8601,
            snapshot_url="http://127.0.0.1:8601/Interface/Cameras/GetSnapshot?Camera=CAM_CROP_ROI_TEST",
            capture_mode="live",
            auto_start=False,
            crop_enabled=True,
            crop_x=300,
            crop_y=100,
            crop_width=640,
            crop_height=640,
        )
        worker = ActiveWorker(cfg, is_new=True)
        try:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.headers = {"content-type": "image/jpeg"}
            mock_resp.content = raw_jpeg
            mock_client_inst = MagicMock()
            mock_client_inst.get.return_value = mock_resp

            with patch("app.core.acquisition_manager.httpx.Client") as mock_httpx:
                mock_httpx.return_value.__enter__.return_value = mock_client_inst
                ok, _ = worker._capture_frame()

            self.assertTrue(ok)
            saved_files = list(worker.camera_folder.glob("*.jpg"))
            self.assertEqual(len(saved_files), 1)
            with Image.open(saved_files[0]) as cropped:
                self.assertEqual(cropped.size, (640, 640))
                r, g, b = cropped.getpixel((320, 320))
                self.assertGreater(b, 180)
                self.assertLess(r, 80)

            # 4. Clamping quando X/Y excedem os limites da imagem
            clamped_path = worker.camera_folder / "clamped.jpg"
            self.assertTrue(
                atomic_save_image_bytes(clamped_path, raw_jpeg, crop_box=(1800, 900, 640, 640))
            )
            with Image.open(clamped_path) as clamped_img:
                self.assertEqual(clamped_img.size, (640, 640))
        finally:
            if worker.camera_folder.is_dir():
                shutil.rmtree(worker.camera_folder, ignore_errors=True)

        # 5. Criação via formulário HTML persiste ROI e exibe nos cards
        created_id = None
        try:
            with patch("app.core.acquisition_manager.ActiveWorker.start"):
                resp_create = self.client.post(
                    "/acquisition/workers",
                    data={
                        "camera_name": "CAM_CROP_FORM_TEST",
                        "direct_url": "http://10.0.0.50:8601/Interface/Cameras/GetSnapshot?Camera=CAM_CROP_FORM_TEST",
                        "capture_mode": "live",
                        "interval_seconds": "10",
                        "images_per_task": "100",
                        "crop_enabled": "on",
                        "crop_width": "640",
                        "crop_height": "640",
                        "crop_x": "320",
                        "crop_y": "180",
                    },
                )
            self.assertEqual(resp_create.status_code, 200)
            w_created = resp_create.json()
            created_id = w_created["id"]
            self.assertTrue(w_created["crop_enabled"])
            self.assertEqual(w_created["crop_x"], 320)
            self.assertEqual(w_created["crop_y"], 180)
            self.assertEqual(w_created["crop_width"], 640)
            self.assertEqual(w_created["crop_height"], 640)

            resp_cards = self.client.get("/acquisition/workers/cards")
            self.assertEqual(resp_cards.status_code, 200)
            self.assertIn("640x640px (X=320, Y=180)", resp_cards.text)
        finally:
            if created_id:
                self.client.delete(f"/acquisition/workers/{created_id}")
            if locals().get("w_created") and w_created.get("saved_config_id"):
                self.client.delete(f"/acquisition/saved-configs/{w_created['saved_config_id']}")

    @patch("app.modules.acquisition.router.list_projects")
    def test_saved_acquisition_configs_lifecycle_and_wizard_hydration(self, mock_projects):
        """Valida salvamento, atualização, listagem, recarregamento no wizard (por config_id/worker_id) e exclusão de perfis completos."""
        mock_projects.return_value = [{"id": 12, "name": "Projeto_Salvo", "organization": "DesTec"}]
        cfg_id = None
        worker_id = None
        worker_cfg_id = None
        try:
            # 1. Salvar configuração completa (Etapas 1 a 4)
            resp_save = self.client.post(
                "/acquisition/saved-configs",
                json={
                    "profile_name": "Perfil Teste Completo",
                    "project_mode": "existing",
                    "cvat_project_id": 12,
                    "cvat_project_name": "Projeto_Salvo",
                    "cvat_organization": "DesTec",
                    "task_prefix": "CAM_PERF",
                    "camera_name": "CAM_PERFIL_TEST",
                    "direct_url": "rtsp://user:pass@10.0.0.99/Interface/Cameras/Media?Camera=CAM_PERFIL_TEST",
                    "crop_enabled": True,
                    "crop_x": 150,
                    "crop_y": 90,
                    "crop_width": 640,
                    "crop_height": 640,
                    "capture_mode": "history",
                    "start_date": "2026-11-20T08:00",
                    "end_date": "2026-11-20T12:00",
                    "interval_mode": "clock_aligned",
                    "clock_minutes": 15,
                    "clock_seconds": 60,
                    "interval_seconds": 900,
                    "images_per_task": 200,
                    "auto_remove": True,
                    "ptz_mode": "presets",
                    "selected_presets": [1, 3],
                },
            )
            self.assertEqual(resp_save.status_code, 200)
            saved_data = resp_save.json()
            self.assertTrue(saved_data["success"])
            cfg = saved_data["config"]
            cfg_id = cfg["id"]
            self.assertEqual(cfg["profile_name"], "Perfil Teste Completo")
            self.assertEqual(cfg["cvat_project_id"], 12)
            self.assertTrue(cfg["crop_enabled"])
            self.assertEqual(cfg["crop_x"], 150)
            self.assertEqual(cfg["interval_mode"], "clock_aligned")
            self.assertEqual(cfg["selected_presets"], [1, 3])

            # 2. Alterar a configuração salva mantendo o mesmo ID
            resp_update = self.client.post(
                "/acquisition/saved-configs",
                json={
                    "id": cfg_id,
                    "profile_name": "Perfil Teste Editado",
                    "project_mode": "existing",
                    "cvat_project_id": 12,
                    "cvat_project_name": "Projeto_Salvo",
                    "cvat_organization": "DesTec",
                    "task_prefix": "CAM_PERF_V2",
                    "camera_name": "CAM_PERFIL_TEST",
                    "direct_url": "rtsp://user:pass@10.0.0.99/Interface/Cameras/Media?Camera=CAM_PERFIL_TEST",
                    "crop_enabled": True,
                    "crop_x": 320,
                    "crop_y": 120,
                    "crop_width": 800,
                    "crop_height": 600,
                    "capture_mode": "history",
                    "start_date": "2026-11-21T08:00",
                    "end_date": "2026-11-21T14:00",
                    "interval_mode": "fixed",
                    "interval_seconds": 120,
                    "images_per_task": 150,
                    "auto_remove": False,
                    "ptz_mode": "any",
                    "selected_presets": [],
                },
            )
            self.assertEqual(resp_update.status_code, 200)
            updated_cfg = resp_update.json()["config"]
            self.assertEqual(updated_cfg["id"], cfg_id)
            self.assertEqual(updated_cfg["profile_name"], "Perfil Teste Editado")
            self.assertEqual(updated_cfg["crop_width"], 800)
            self.assertEqual(updated_cfg["crop_x"], 320)
            self.assertEqual(updated_cfg["task_prefix"], "CAM_PERF_V2")

            # Listagem não deve duplicar ID
            resp_list = self.client.get("/acquisition/saved-configs")
            self.assertEqual(resp_list.status_code, 200)
            matches = [c for c in resp_list.json()["configs"] if c["id"] == cfg_id]
            self.assertEqual(len(matches), 1)

            # 3. Wizard com ?config_id= injeta a configuração completa no HTML
            resp_wiz_cfg = self.client.get(f"/acquisition/digifort?config_id={cfg_id}")
            self.assertEqual(resp_wiz_cfg.status_code, 200)
            self.assertIn('id="saved-configs-bar"', resp_wiz_cfg.text)
            self.assertIn('id="saved_configs_select"', resp_wiz_cfg.text)
            self.assertIn("Perfil Teste Editado", resp_wiz_cfg.text)
            self.assertIn("CAM_PERF_V2", resp_wiz_cfg.text)

            # 4. Criar worker a partir dela salva/atualiza automaticamente e card exibe Reutilizar/Alterar
            with patch("app.core.acquisition_manager.ActiveWorker.start"):
                resp_worker = self.client.post(
                    "/acquisition/workers",
                    json={
                        "saved_config_id": cfg_id,
                        "saved_config_name": "Perfil Teste Editado",
                        "camera_name": "CAM_PERFIL_TEST",
                        "direct_url": "rtsp://user:pass@10.0.0.99/Interface/Cameras/Media?Camera=CAM_PERFIL_TEST",
                        "cvat_project_id": 12,
                        "cvat_project_name": "Projeto_Salvo",
                        "task_prefix": "CAM_PERF_V2",
                        "capture_mode": "history",
                        "start_date": "2026-11-21T08:00",
                        "end_date": "2026-11-21T14:00",
                        "interval_seconds": 120,
                        "images_per_task": 150,
                        "crop_enabled": True,
                        "crop_x": 320,
                        "crop_y": 120,
                        "crop_width": 800,
                        "crop_height": 600,
                        "auto_start": False,
                    },
                )
            self.assertEqual(resp_worker.status_code, 200)
            w_data = resp_worker.json()
            worker_id = w_data["id"]
            worker_cfg_id = w_data.get("saved_config_id")
            self.assertEqual(worker_cfg_id, cfg_id)

            resp_cards = self.client.get("/acquisition/workers/cards")
            self.assertEqual(resp_cards.status_code, 200)
            self.assertIn(f'/acquisition/digifort?worker_id={worker_id}', resp_cards.text)

            resp_wiz_worker = self.client.get(f"/acquisition/digifort?worker_id={worker_id}")
            self.assertEqual(resp_wiz_worker.status_code, 200)
            self.assertIn("CAM_PERF_V2", resp_wiz_worker.text)

            # 5. Excluir configuração salva remove corretamente
            resp_del = self.client.delete(f"/acquisition/saved-configs/{cfg_id}")
            self.assertEqual(resp_del.status_code, 200)
            cfg_id = None
            resp_list_after = self.client.get("/acquisition/saved-configs")
            ids_after = [c["id"] for c in resp_list_after.json()["configs"]]
            self.assertNotIn(worker_cfg_id, ids_after)
        finally:
            if worker_id:
                self.client.delete(f"/acquisition/workers/{worker_id}")
            if cfg_id:
                self.client.delete(f"/acquisition/saved-configs/{cfg_id}")

    def test_history_worker_logs_failed_attempts_and_persists_in_checkpoint(self):
        """Valida que tentativas sem gravação (Code 10200) aparecem nos logs do worker e persistem no checkpoint."""
        import tempfile
        import shutil
        from pathlib import Path
        from unittest.mock import MagicMock
        from app.core.acquisition_manager import AcquisitionWorkerConfig, ActiveWorker, CAMERAS_DATA_DIR

        cam_name = "CAM_LOG_FAIL_TEST"
        cam_dir = CAMERAS_DATA_DIR / cam_name
        try:
            cfg = AcquisitionWorkerConfig(
                id="worker_log_fail_test",
                camera_name=cam_name,
                source_type="rtsp",
                digifort_host="10.247.72.55",
                digifort_port=8601,
                snapshot_url="rtsp://user:pass@10.247.72.55/Interface/Cameras/Media?Camera=CAM_LOG_FAIL_TEST",
                use_rtsp=True,
                capture_mode="history",
                start_date="2026-11-02T02:15",
                end_date="2026-11-02T02:16",
                interval_seconds=60.0,
                auto_start=False,
            )
            worker = ActiveWorker(cfg, is_new=True)

            fake_resp = MagicMock()
            fake_resp.headers = {"content-type": "text/xml; charset=UTF-8"}
            fake_resp.content = (
                b'<?xml version="1.0" encoding="UTF-8" ?>'
                b"<Response><Code>10200</Code><Message>Image not found for the specified date and time</Message></Response>"
            )
            fake_resp.raise_for_status = MagicMock()

            fake_client = MagicMock()
            fake_client.__enter__ = MagicMock(return_value=fake_client)
            fake_client.__exit__ = MagicMock(return_value=False)
            fake_client.get.return_value = fake_resp

            with patch("app.core.acquisition_manager.httpx.Client", return_value=fake_client):
                ok, is_hist = worker._capture_frame()
                self.assertTrue(ok)
                self.assertTrue(is_hist)

            logs_text = "\n".join(worker.logs)
            self.assertIn("02/11/2026 02:15:00", logs_text)
            self.assertIn("Code 10200", logs_text)
            self.assertIn(cam_name, logs_text)

            worker._history_finished = True
            worker._finalize_history_collection()
            self.assertIn("Concluído sem imagens", worker.last_status_message)
            self.assertIn("sem salvar imagens", "\n".join(worker.logs))

            # Garante que os logs são restaurados após reiniciar o worker a partir do .history.json
            reloaded = ActiveWorker(cfg, is_new=False)
            self.assertTrue(any("Code 10200" in line for line in reloaded.logs))
        finally:
            if cam_dir.exists():
                shutil.rmtree(cam_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
