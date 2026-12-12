import base64
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests
from PIL import Image

import server


class GameCoachServerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        server.init_db(self.db_path)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.db_path))
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()

    def _make_image_b64(self, color=(200, 30, 30)):
        img = Image.new("RGB", (320, 180), color)
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def test_html_and_health(self):
        r_html = requests.get(f"{self.base}/", timeout=5)
        self.assertEqual(r_html.status_code, 200)
        self.assertIn("GameCoach", r_html.text)

        r_health = requests.get(f"{self.base}/api/health", timeout=5)
        self.assertEqual(r_health.status_code, 200)
        self.assertTrue(r_health.json()["ok"])

    def test_settings_and_memory_crud(self):
        r = requests.post(
            f"{self.base}/api/settings",
            json={"game_preset": "moba", "capture_interval": 10},
            timeout=5,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["game_preset"], "moba")
        self.assertEqual(r.json()["capture_interval"], 10)

        m = requests.post(
            f"{self.base}/api/memories",
            json={"category": "tactic", "content": "10分钟提醒控先锋"},
            timeout=5,
        )
        self.assertEqual(m.status_code, 201)
        mem_id = m.json()["id"]

        p = requests.patch(f"{self.base}/api/memories/{mem_id}", json={"enabled": False}, timeout=5)
        self.assertEqual(p.status_code, 200)
        self.assertEqual(p.json()["enabled"], 0)

        d = requests.delete(f"{self.base}/api/memories/{mem_id}", timeout=5)
        self.assertEqual(d.status_code, 200)
        listed = requests.get(f"{self.base}/api/memories", timeout=5).json()["memories"]
        self.assertEqual(listed, [])

    def test_demo_analysis_and_history(self):
        b64 = self._make_image_b64(color=(210, 25, 25))
        res = requests.post(
            f"{self.base}/api/analyze",
            json={"mode": "tactical", "image_base64": b64, "window_title": "DemoGame"},
            timeout=5,
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["priority"], "high")
        self.assertIsNotNone(body["hud_box"])

        hist = requests.get(f"{self.base}/api/history", timeout=5).json()["messages"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["mode"], "tactical")

        requests.delete(f"{self.base}/api/history", timeout=5)
        hist2 = requests.get(f"{self.base}/api/history", timeout=5).json()["messages"]
        self.assertEqual(hist2, [])

    def test_parse_vlm_payload(self):
        fenced = '```json\n{"headline":"低血量警告","advice":"立刻后撤喝药","priority":"high","hud_box":{"x":0.1,"y":0.8,"w":0.2,"h":0.15,"label":"HP"}}\n```'
        parsed = server.parse_vlm_payload(fenced)
        self.assertEqual(parsed["priority"], "high")
        self.assertEqual(parsed["headline"], "低血量警告")
        self.assertEqual(parsed["hud_box"]["label"], "HP")

        fallback = server.parse_vlm_payload("注意小地图上方打野动向")
        self.assertEqual(fallback["priority"], "info")
        self.assertIn("小地图", fallback["advice"])

    def test_openai_vlm_proxy_mocked(self):
        requests.post(
            f"{self.base}/api/settings",
            json={
                "provider_mode": "openai",
                "api_base_url": "https://example.invalid/v1",
                "api_key": "sk-test",
                "model": "qwen-vl-max",
            },
            timeout=5,
        )

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "headline": "控龙时机",
                                        "advice": "敌方打野在上路露头，立刻集结控小龙。",
                                        "priority": "medium",
                                        "event_type": "objective",
                                        "hud_box": {"x": 0.75, "y": 0.72, "w": 0.22, "h": 0.24, "label": "小地图"},
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }

        real_post = requests.post

        def selective_post(url, *args, **kwargs):
            if url.startswith("https://example.invalid"):
                return FakeResp()
            return real_post(url, *args, **kwargs)

        with patch("server.requests.post", side_effect=selective_post):
            res = real_post(
                f"{self.base}/api/analyze",
                json={"mode": "tactical", "image_base64": self._make_image_b64((60, 80, 100))},
                timeout=5,
            )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["headline"], "控龙时机")
        self.assertEqual(data["priority"], "medium")

    def test_capture_and_windows_endpoint(self):
        win_res = requests.get(f"{self.base}/api/windows", timeout=5)
        self.assertEqual(win_res.status_code, 200)
        self.assertIn("windows", win_res.json())

        fake_screen = Image.new("RGB", (1920, 1080), (40, 60, 90))
        with patch("server.ImageGrab.grab", return_value=fake_screen):
            cap_res = requests.get(f"{self.base}/api/capture", timeout=10)
        self.assertEqual(cap_res.status_code, 200)
        cap = cap_res.json()
        self.assertTrue(len(cap["image_base64"]) > 100)
        self.assertEqual(cap["width"], 1280)
        self.assertEqual(cap["source_width"], 1920)

    def test_cs2_gsi_and_cfg(self):
        cfg = requests.get(f"{self.base}/api/platforms/cs2/cfg", timeout=5)
        self.assertEqual(cfg.status_code, 200)
        self.assertIn(f"http://127.0.0.1:{self.port}/api/gsi/cs2", cfg.text)

        gsi_payload = {
            "map": {"name": "de_inferno", "phase": "live", "round": 14, "team_ct": {"score": 8}, "team_t": {"score": 6}},
            "round": {"phase": "live"},
            "player": {
                "name": "Tester",
                "team": "CT",
                "state": {"health": 82, "armor": 100, "money": 3800},
                "weapons": {"w0": {"name": "weapon_ak47", "state": "active", "ammo_clip": 24}},
                "match_stats": {"kills": 18, "deaths": 10, "assists": 4, "mvps": 3},
            },
        }
        r = requests.post(f"{self.base}/api/gsi/cs2", json=gsi_payload, timeout=5)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["summary"]["map"], "Inferno")

        live = requests.get(f"{self.base}/api/platforms/cs2/live", timeout=5).json()
        self.assertTrue(live["connected"])
        self.assertEqual(live["summary"]["kills"], 18)

        saved = requests.post(f"{self.base}/api/platforms/cs2/save-live", json={}, timeout=5)
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.json()["platform"], "5e")

    def test_matches_filter_and_lol_live_mocked(self):
        seeded = requests.post(f"{self.base}/api/matches/seed-demo", json={}, timeout=5)
        self.assertEqual(seeded.status_code, 201)
        self.assertEqual(seeded.json()["inserted"], 8)

        all_m = requests.get(f"{self.base}/api/matches?platform=all", timeout=5).json()
        self.assertEqual(all_m["stats"]["total"], 8)
        self.assertEqual(len(all_m["stats"]["trend"]), 8)

        wegame_m = requests.get(f"{self.base}/api/matches?platform=wegame", timeout=5).json()
        fivee_m = requests.get(f"{self.base}/api/matches?platform=5e", timeout=5).json()
        self.assertEqual(wegame_m["stats"]["total"], 4)
        self.assertEqual(fivee_m["stats"]["total"], 4)

        real_get = requests.get

        class FakeLolResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "activePlayer": {"summonerName": "TestPlayer", "level": 11, "currentGold": 1450, "championStats": {"currentHealth": 1200, "maxHealth": 1500}},
                    "gameData": {"gameTime": 900.0, "gameMode": "CLASSIC"},
                    "allPlayers": [{"summonerName": "TestPlayer", "championName": "LeeSin", "scores": {"kills": 6, "deaths": 1, "assists": 7, "creepScore": 112}, "items": [{"displayName": "星蚀"}]}],
                }

        def selective_get(url, *args, **kwargs):
            if "127.0.0.1:2999" in url:
                return FakeLolResp()
            return real_get(url, *args, **kwargs)

        with patch("server.requests.get", side_effect=selective_get):
            lol_res = real_get(f"{self.base}/api/platforms/lol/live", timeout=5).json()
            self.assertTrue(lol_res["connected"])
            self.assertEqual(lol_res["summary"]["champion"], "LeeSin")

            save_res = requests.post(f"{self.base}/api/platforms/lol/save-live", json={"result": "win"}, timeout=5)
            self.assertEqual(save_res.status_code, 201)

        # Demo analyze should note injected match context
        ana = requests.post(
            f"{self.base}/api/analyze",
            json={"mode": "tactical", "image_base64": self._make_image_b64((80, 90, 100))},
            timeout=5,
        ).json()
        self.assertIn("近期战绩上下文", ana["advice"])

    def test_training_planner_lifecycle(self):
        # Cold-start overview
        empty = requests.get(f"{self.base}/api/training", timeout=5).json()
        self.assertEqual(empty["diagnosis"]["sample_count"], 0)

        # Seed matches and a memory, then generate data-driven plan
        requests.post(f"{self.base}/api/matches/seed-demo", json={}, timeout=5)
        requests.post(f"{self.base}/api/memories", json={"category": "tactic", "content": "经常河道缺视野被抓"}, timeout=5)

        gen = requests.post(f"{self.base}/api/training/generate", json={"focus": "all", "days": 7}, timeout=5)
        self.assertEqual(gen.status_code, 201)
        payload = gen.json()
        self.assertEqual(payload["diagnosis"]["sample_count"], 8)
        self.assertGreaterEqual(len(payload["tasks"]), 4)
        self.assertIn("视野", payload["diagnosis"]["keyword_hits"])

        # Toggle first task completed
        tid = payload["tasks"][0]["id"]
        p = requests.patch(f"{self.base}/api/training/tasks/{tid}", json={"completed": True}, timeout=5)
        self.assertEqual(p.status_code, 200)
        self.assertEqual(p.json()["completed"], 1)

        # Add custom task and verify progress updated
        add = requests.post(f"{self.base}/api/training/tasks", json={"category": "控枪", "title": "死斗15分钟急停爆头", "duration_min": 15}, timeout=5)
        self.assertEqual(add.status_code, 201)
        custom_id = add.json()["id"]

        ov = requests.get(f"{self.base}/api/training", timeout=5).json()
        self.assertEqual(ov["progress"]["done"], 1)
        self.assertGreater(ov["progress"]["percent"], 0)

        # Delete custom task
        dl = requests.delete(f"{self.base}/api/training/tasks/{custom_id}", timeout=5)
        self.assertEqual(dl.status_code, 200)


if __name__ == "__main__":
    unittest.main()
