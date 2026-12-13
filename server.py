import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import io
import json
import os
import platform
import re
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
import urllib3
from PIL import Image, ImageChops, ImageGrab, ImageStat

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "game_coach.db"
HTML_PATH = BASE_DIR / "index.html"
DEFAULT_PORT = int(os.environ.get("PORT", "8765"))

GAME_PRESETS = {
    "general": {
        "name": "通用游戏助手",
        "prompt": "你是实时游戏战术助手。分析当前游戏画面中的状态、风险、资源或目标节点，给出简短、可直接执行的中文战术建议（40字以内）。",
    },
    "moba": {
        "name": "MOBA / 英雄联盟",
        "prompt": "你是英雄联盟战术教练。重点观察血量/蓝量、小地图兵线与野区动向、技能冷却和团战站位，给出简短中文指令（40字以内）。",
    },
    "fps": {
        "name": "FPS / CS2 战术射击",
        "prompt": "你是 CS2 战术观察员。关注血量护甲、经济与弹药、炸弹/点位信息、掩体与补枪时机，给出极简中文提醒（35字以内）。",
    },
    "rpg": {
        "name": "动作 / 开放世界 RPG",
        "prompt": "你是动作 RPG 攻略助手。关注 Boss 阶段、体力/血瓶、任务指引、装备状态与环境线索，给出清晰中文提示（45字以内）。",
    },
}

DEFAULT_SETTINGS = {
    "provider_mode": "demo",  # demo | ollama | openai
    "api_base_url": "http://127.0.0.1:11434/v1",
    "api_key": "",
    "model": "qwen2.5vl:7b",
    "game_preset": "general",
    "custom_prompt": "",
    "capture_interval": 5,
    "tts_enabled": True,
    "tts_rate": 1.15,
    "auto_memory": False,
    "inject_match_stats": True,
}

# In-memory state for demo frame diff & latest CS2 official GSI telemetry push.
_LAST_DEMO_FRAME = None
_CS2_GSI_STATE: dict = {"received_at": 0.0, "summary": None}


@contextmanager
def get_db(db_path: Path = DB_PATH):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path = DB_PATH) -> None:
    with get_db(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'tactic',
                content TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'chat',
                content TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'info',
                headline TEXT NOT NULL DEFAULT '',
                window_title TEXT NOT NULL DEFAULT '',
                has_image INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL DEFAULT 'wegame',
                game TEXT NOT NULL DEFAULT 'LOL',
                hero_or_map TEXT NOT NULL,
                result TEXT NOT NULL DEFAULT 'win',
                kills INTEGER NOT NULL DEFAULT 0,
                deaths INTEGER NOT NULL DEFAULT 0,
                assists INTEGER NOT NULL DEFAULT 0,
                rating REAL NOT NULL DEFAULT 0.0,
                duration_min INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                played_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS training_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                focus TEXT NOT NULL DEFAULT 'all',
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                diagnosis_json TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'heuristic',
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS training_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id INTEGER NOT NULL,
                day_label TEXT NOT NULL DEFAULT 'Day 1',
                category TEXT NOT NULL DEFAULT '基本功',
                title TEXT NOT NULL,
                target_metric TEXT NOT NULL DEFAULT '',
                duration_min INTEGER NOT NULL DEFAULT 15,
                reason TEXT NOT NULL DEFAULT '',
                completed INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            """
        )
        for key, val in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, json.dumps(val, ensure_ascii=False)),
            )


def load_settings(db_path: Path = DB_PATH) -> dict:
    result = dict(DEFAULT_SETTINGS)
    with get_db(db_path) as conn:
        for row in conn.execute("SELECT key, value FROM settings"):
            try:
                result[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                result[row["key"]] = row["value"]
    return result


def save_settings(updates: dict, db_path: Path = DB_PATH) -> dict:
    allowed = set(DEFAULT_SETTINGS.keys())
    with get_db(db_path) as conn:
        for k, v in updates.items():
            if k in allowed:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
    return load_settings(db_path)


def list_windows() -> list[dict]:
    """Enumerate visible top-level desktop windows on Windows."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    windows: list[dict] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w < 120 or h < 80:
            return True
        windows.append(
            {
                "hwnd": int(hwnd),
                "title": title,
                "rect": [rect.left, rect.top, rect.right, rect.bottom],
                "width": w,
                "height": h,
            }
        )
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    return windows[:40]


def _get_window_info(hwnd: int) -> tuple[str, tuple[int, int, int, int] | None]:
    if sys.platform != "win32" or not hwnd:
        return "全屏桌面", None
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return "全屏桌面", None
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(max(length + 1, 1))
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value.strip() or "未知窗口"
    rect = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w >= 100 and h >= 60:
            return title, (rect.left, rect.top, rect.right, rect.bottom)
    return title, None


def capture_screen(hwnd: int | None = None, max_width: int = 1280) -> dict:
    title = "全屏桌面"
    bbox = None
    if hwnd:
        title, bbox = _get_window_info(hwnd)
    elif sys.platform == "win32":
        fg = ctypes.windll.user32.GetForegroundWindow()
        fg_title, _ = _get_window_info(int(fg))
        if fg_title:
            title = f"全屏（当前焦点：{fg_title}）"

    # shortcut: ImageGrab uses GDI desktop capture; exclusive-fullscreen DirectX games need borderless window mode or browser getDisplayMedia.
    img = ImageGrab.grab(bbox=bbox, all_screens=bool(bbox))
    if img.mode != "RGB":
        img = img.convert("RGB")
    orig_w, orig_h = img.size
    if orig_w > max_width:
        scale = max_width / float(orig_w)
        img = img.resize((max_width, max(1, int(orig_h * scale))), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=78, optimize=True)
    b64 = base64.b64encode(out.getvalue()).decode("ascii")
    return {
        "image_base64": b64,
        "width": img.size[0],
        "height": img.size[1],
        "source_width": orig_w,
        "source_height": orig_h,
        "window_title": title,
        "captured_at": time.time(),
    }


def _decode_image(image_base64: str) -> Image.Image | None:
    if not image_base64:
        return None
    raw = image_base64.split(",", 1)[-1]
    try:
        return Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")
    except Exception:
        return None


# ---------------- Official Game Telemetry (WeGame/LOL & 5E/CS2) ----------------

def fetch_lol_live_data(timeout: float = 1.5) -> dict:
    """Query Riot/League official local Live Client Data API (active during a match launched via WeGame)."""
    url = "https://127.0.0.1:2999/liveclientdata/allgamedata"
    try:
        resp = requests.get(url, timeout=timeout, verify=False)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return {
            "connected": False,
            "source": "lol_live_client_api",
            "reason": "未检测到正在进行的英雄联盟对局（进入对局后 127.0.0.1:2999 会自动开启）",
            "summary": None,
        }

    active = data.get("activePlayer") or {}
    game_data = data.get("gameData") or {}
    players = data.get("allPlayers") or []
    summoner = active.get("summonerName") or active.get("riotIdGameName") or ""

    me = None
    for p in players:
        if p.get("summonerName") == summoner or p.get("riotIdGameName") == summoner:
            me = p
            break
    if me is None and players:
        me = players[0]

    scores = (me or {}).get("scores") or {}
    stats = active.get("championStats") or {}
    game_time = float(game_data.get("gameTime") or 0.0)
    kills = int(scores.get("kills", 0))
    deaths = int(scores.get("deaths", 0))
    assists = int(scores.get("assists", 0))
    cs = int(scores.get("creepScore", 0))
    items = [it.get("displayName", "") for it in ((me or {}).get("items") or []) if it.get("displayName")]

    summary = {
        "player": summoner or (me or {}).get("summonerName", "未知召唤师"),
        "champion": (me or {}).get("championName", "未知英雄"),
        "level": int(active.get("level", 1)),
        "gold": round(float(active.get("currentGold", 0))),
        "hp": round(float(stats.get("currentHealth", 0))),
        "max_hp": round(float(stats.get("maxHealth", 0))),
        "kills": kills,
        "deaths": deaths,
        "assists": assists,
        "cs": cs,
        "cs_per_min": round(cs / max(game_time / 60.0, 1.0), 1),
        "game_time_sec": int(game_time),
        "game_mode": game_data.get("gameMode", "CLASSIC"),
        "items": items[:6],
    }
    return {"connected": True, "source": "lol_live_client_api", "summary": summary}


def ingest_cs2_gsi(payload: dict) -> dict:
    """Ingest Valve CS2 official Game State Integration (works for Steam and 5EPlay matches)."""
    map_info = payload.get("map") or {}
    player = payload.get("player") or {}
    p_state = player.get("state") or {}
    m_stats = player.get("match_stats") or {}
    round_info = payload.get("round") or {}

    ct_score = int((map_info.get("team_ct") or {}).get("score", 0))
    t_score = int((map_info.get("team_t") or {}).get("score", 0))
    weapons = player.get("weapons") or {}
    active_weapon = ""
    ammo_clip = 0
    for w in weapons.values():
        if isinstance(w, dict) and w.get("state") == "active":
            active_weapon = str(w.get("name", "")).replace("weapon_", "")
            ammo_clip = int(w.get("ammo_clip", 0))
            break

    summary = {
        "player": player.get("name", "CS2 玩家"),
        "team": player.get("team", ""),
        "map": str(map_info.get("name", "lobby")).replace("de_", "").capitalize() or "Lobby",
        "phase": map_info.get("phase", "menu"),
        "round": int(map_info.get("round", 0)),
        "score_ct": ct_score,
        "score_t": t_score,
        "round_phase": round_info.get("phase", ""),
        "bomb": round_info.get("bomb", ""),
        "hp": int(p_state.get("health", 0)),
        "armor": int(p_state.get("armor", 0)),
        "money": int(p_state.get("money", 0)),
        "weapon": active_weapon,
        "ammo": ammo_clip,
        "kills": int(m_stats.get("kills", 0)),
        "deaths": int(m_stats.get("deaths", 0)),
        "assists": int(m_stats.get("assists", 0)),
        "mvps": int(m_stats.get("mvps", 0)),
    }
    _CS2_GSI_STATE["received_at"] = time.time()
    _CS2_GSI_STATE["summary"] = summary
    return summary


def get_cs2_live_status() -> dict:
    age = time.time() - float(_CS2_GSI_STATE.get("received_at") or 0.0)
    connected = bool(_CS2_GSI_STATE.get("summary")) and age <= 20.0
    return {
        "connected": connected,
        "source": "cs2_official_gsi",
        "age_sec": round(age, 1) if _CS2_GSI_STATE.get("received_at") else None,
        "summary": _CS2_GSI_STATE.get("summary"),
        "reason": "" if connected else "尚未收到 CS2 官方 GSI 推送（将配置文件放入 csgo/cfg 目录并进入对局后自动连接）",
    }


def build_cs2_gsi_cfg(port: int) -> str:
    return f'''"GameCoach CS2 Official GSI"
{{
  "uri" "http://127.0.0.1:{port}/api/gsi/cs2"
  "timeout" "5.0"
  "buffer" "0.1"
  "throttle" "0.5"
  "heartbeat" "10.0"
  "data"
  {{
    "provider"            "1"
    "map"                 "1"
    "round"               "1"
    "player_id"           "1"
    "player_state"        "1"
    "player_weapons"      "1"
    "player_match_stats"  "1"
  }}
}}
'''


# ---------------- Match History & Stats (WeGame / 5E) ----------------

def normalize_match_record(raw: dict) -> dict:
    platform_val = str(raw.get("platform", "wegame")).strip().lower()
    if platform_val not in ("wegame", "5e", "lol_live", "cs2_gsi", "other"):
        platform_val = "other"
    default_game = "CS2" if platform_val in ("5e", "cs2_gsi") else "LOL"
    game = str(raw.get("game") or default_game).strip()[:24]
    hero_or_map = str(raw.get("hero_or_map") or raw.get("hero") or raw.get("map") or "未知").strip()[:40]
    result = str(raw.get("result", "win")).strip().lower()
    if result in ("胜", "胜利", "w", "victory"):
        result = "win"
    elif result in ("负", "失败", "l", "defeat"):
        result = "loss"
    elif result not in ("win", "loss", "draw"):
        result = "win"

    def _int(v):
        try:
            return max(0, int(float(v)))
        except (TypeError, ValueError):
            return 0

    def _float(v):
        try:
            return round(max(0.0, float(v)), 2)
        except (TypeError, ValueError):
            return 0.0

    played_at = raw.get("played_at")
    try:
        played_ts = float(played_at) if played_at else time.time()
    except (TypeError, ValueError):
        played_ts = time.time()

    return {
        "platform": platform_val,
        "game": game,
        "hero_or_map": hero_or_map,
        "result": result,
        "kills": _int(raw.get("kills", 0)),
        "deaths": _int(raw.get("deaths", 0)),
        "assists": _int(raw.get("assists", 0)),
        "rating": _float(raw.get("rating", 0.0)),
        "duration_min": _int(raw.get("duration_min", 0)),
        "notes": str(raw.get("notes", "")).strip()[:200],
        "played_at": played_ts,
    }


def query_matches(db_path: Path = DB_PATH, platform_filter: str = "all") -> dict:
    with get_db(db_path) as conn:
        if platform_filter == "wegame":
            rows = conn.execute(
                "SELECT * FROM matches WHERE platform IN ('wegame', 'lol_live') ORDER BY played_at DESC, id DESC LIMIT 60"
            ).fetchall()
        elif platform_filter == "5e":
            rows = conn.execute(
                "SELECT * FROM matches WHERE platform IN ('5e', 'cs2_gsi') ORDER BY played_at DESC, id DESC LIMIT 60"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM matches ORDER BY played_at DESC, id DESC LIMIT 60"
            ).fetchall()
    items = [dict(r) for r in rows]
    total = len(items)
    wins = sum(1 for m in items if m["result"] == "win")
    losses = sum(1 for m in items if m["result"] == "loss")
    win_rate = round((wins / total) * 100.0, 1) if total else 0.0
    total_k = sum(m["kills"] for m in items)
    total_d = sum(m["deaths"] for m in items)
    total_a = sum(m["assists"] for m in items)
    avg_kda = round((total_k + total_a) / max(1, total_d), 2) if total else 0.0
    avg_deaths = round(total_d / total, 1) if total else 0.0
    rated = [m["rating"] for m in items if m["rating"] > 0]
    avg_rating = round(sum(rated) / len(rated), 2) if rated else 0.0

    # Chronological last 12 matches for the trend chart.
    trend = []
    for m in reversed(items[:12]):
        kda = round((m["kills"] + m["assists"]) / max(1, m["deaths"]), 2)
        trend.append(
            {
                "id": m["id"],
                "label": m["hero_or_map"][:8],
                "platform": m["platform"],
                "result": m["result"],
                "kda": kda,
                "rating": m["rating"] if m["rating"] > 0 else kda,
            }
        )

    return {
        "matches": items,
        "stats": {
            "total": total,
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "avg_kda": avg_kda,
            "avg_deaths": avg_deaths,
            "avg_rating": avg_rating,
            "trend": trend,
        },
    }


def build_match_context_text(db_path: Path = DB_PATH) -> str:
    """Build compact recent stats + active live telemetry context for AI prompt injection."""
    parts = []
    cs2 = get_cs2_live_status()
    if cs2["connected"] and cs2["summary"]:
        s = cs2["summary"]
        parts.append(
            f"[CS2官方实时数据] 地图:{s['map']} 比分 CT {s['score_ct']}:{s['score_t']} T "
            f"HP:{s['hp']} 护甲:{s['armor']} 经济:${s['money']} 武器:{s['weapon']}({s['ammo']}) "
            f"战绩:{s['kills']}/{s['deaths']}/{s['assists']}"
        )

    summary_all = query_matches(db_path, "all")["stats"]
    if summary_all["total"] > 0:
        parts.append(
            f"[近期导入战绩] 共{summary_all['total']}场 胜率{summary_all['win_rate']}% "
            f"场均KDA {summary_all['avg_kda']} 场均死亡{summary_all['avg_deaths']} 均评分{summary_all['avg_rating']}"
        )
    return "\n".join(parts)


def seed_demo_matches(db_path: Path = DB_PATH) -> int:
    now = time.time()
    samples = [
        {"platform": "wegame", "game": "LOL", "hero_or_map": "盲僧", "result": "win", "kills": 9, "deaths": 3, "assists": 11, "rating": 11.4, "duration_min": 29, "notes": "前期控双蟹节奏顺，中期先锋推进快", "played_at": now - 86400 * 5},
        {"platform": "5e", "game": "CS2", "hero_or_map": "Mirage", "result": "loss", "kills": 17, "deaths": 19, "assists": 4, "rating": 0.96, "duration_min": 38, "notes": "中路干拉次数偏多，残局道具留存不足", "played_at": now - 86400 * 4},
        {"platform": "wegame", "game": "LOL", "hero_or_map": "阿狸", "result": "win", "kills": 8, "deaths": 2, "assists": 9, "rating": 10.8, "duration_min": 26, "notes": "游走下路建立线权，团战站位稳健", "played_at": now - 86400 * 3},
        {"platform": "5e", "game": "CS2", "hero_or_map": "Inferno", "result": "win", "kills": 24, "deaths": 14, "assists": 6, "rating": 1.32, "duration_min": 35, "notes": "香蕉道反清配合好，首杀率高", "played_at": now - 86400 * 2.5},
        {"platform": "wegame", "game": "LOL", "hero_or_map": "金克丝", "result": "loss", "kills": 6, "deaths": 7, "assists": 5, "rating": 7.4, "duration_min": 34, "notes": "河道缺视野被开，大龙团走位靠前", "played_at": now - 86400 * 2},
        {"platform": "5e", "game": "CS2", "hero_or_map": "Ancient", "result": "win", "kills": 21, "deaths": 15, "assists": 5, "rating": 1.18, "duration_min": 33, "notes": "黑屋防守稳，保枪决策合理", "played_at": now - 86400 * 1.2},
        {"platform": "wegame", "game": "LOL", "hero_or_map": "盲僧", "result": "win", "kills": 11, "deaths": 4, "assists": 13, "rating": 12.1, "duration_min": 31, "notes": "控下水龙魂，绕后踢回敌方C位", "played_at": now - 3600 * 12},
        {"platform": "5e", "game": "CS2", "hero_or_map": "Mirage", "result": "win", "kills": 26, "deaths": 13, "assists": 7, "rating": 1.41, "duration_min": 31, "notes": "A1默认控制到位，补枪效率提升", "played_at": now - 3600 * 4},
    ]
    with get_db(db_path) as conn:
        for s in samples:
            conn.execute(
                "INSERT INTO matches(platform, game, hero_or_map, result, kills, deaths, assists, rating, duration_min, notes, played_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    s["platform"], s["game"], s["hero_or_map"], s["result"],
                    s["kills"], s["deaths"], s["assists"], s["rating"],
                    s["duration_min"], s["notes"], s["played_at"],
                ),
            )
    return len(samples)


# ---------------- Data-Driven Skill Training Planner ----------------

MISTAKE_PATTERNS = [
    ("视野", "视野与防 Gank 意识", "每 60 秒主动核对小地图与真眼覆盖，河道无视野不深压兵线", "单局控制守卫 >= 3 个且河道被抓 <= 1 次", 15),
    ("干拉", "预瞄与清点纪律", "进入中路/包点前先用闪光或小身位信息位探测，杜绝无道具干拉对枪", "前 30 秒无信息白给次数降至 0", 20),
    ("道具", "战术道具与残局留存", "针对薄弱地图复习 6 套必会进攻烟/反清闪，保留至少 1 颗关键道具进残局", "单局有效闪光/道具伤害提升 25%", 20),
    ("控龙", "中立资源节奏规划", "小龙/先锋刷新前 45 秒提前推进线权并落位视野，与队友同步状态", "资源团提前 30 秒落位率 >= 80%", 15),
    ("补刀", "对线发育与补刀基本功", "自定义训练营无装备练习 10 分钟补刀，专注小兵残血节奏与回城兵线管理", "10 分钟补刀 >= 75，分均补刀 >= 7.0", 15),
    ("站位", "团战站位与拉扯训练", "团战开打前明确敌方关键开团技能，保持输出极限距离与侧翼掩体", "团战首死率降低至 20% 以下", 15),
    ("残局", "残局拆解与决策演练", "1vX 残局优先制造 1v1 孤立对枪或保枪止损，避免盲目追击", "1v1 残局胜率提升至 55%+", 20),
    ("保枪", "经济管理与保枪节奏", "劣势人数且无雷包控制时果断保枪，保证下一回合全起配齐道具", "团队强起断经济回合数 <= 1", 10),
]


def diagnose_player_performance(db_path: Path = DB_PATH, focus: str = "all") -> dict:
    """Analyze existing SQLite matches and memories into quantitative skill dimensions & weaknesses."""
    data = query_matches(db_path, focus)
    matches = data["matches"]
    stats = data["stats"]
    with get_db(db_path) as conn:
        memories = [
            r["content"]
            for r in conn.execute("SELECT content FROM memories WHERE enabled=1 ORDER BY id DESC LIMIT 20")
        ]

    if not matches:
        return {
            "focus": focus,
            "sample_count": 0,
            "win_rate": 0.0,
            "avg_kda": 0.0,
            "avg_deaths": 0.0,
            "avg_rating": 0.0,
            "weakest_entity": None,
            "strongest_entity": None,
            "dimensions": [
                {"key": "survival", "name": "生存与防失误", "score": 50, "detail": "待采集对局样本"},
                {"key": "impact", "name": "击杀与参团效率", "score": 50, "detail": "待采集对局样本"},
                {"key": "consistency", "name": "胜率稳定性", "score": 50, "detail": "待采集对局样本"},
                {"key": "mastery", "name": "英雄/地图专精", "score": 50, "detail": "待采集对局样本"},
            ],
            "weaknesses": ["尚未积累战绩样本，建议先导入 3~5 场 WeGame/5E 战绩或载入示例战绩。"],
            "strengths": [],
            "keyword_hits": [],
            "memories_count": len(memories),
        }

    per_match_survival = []
    entity_buckets: dict[str, list[dict]] = {}
    for m in matches:
        is_cs = m["game"].upper() == "CS2" or m["platform"] in ("5e", "cs2_gsi")
        d = m["deaths"]
        s_score = max(20, min(98, int(100 - max(0, d - (11 if is_cs else 2)) * (5.5 if is_cs else 11))))
        per_match_survival.append(s_score)
        entity_buckets.setdefault(m["hero_or_map"], []).append(m)

    survival_score = round(sum(per_match_survival) / len(per_match_survival))
    impact_score = max(25, min(98, int(45 + stats["avg_kda"] * 12)))
    consistency_score = max(20, min(98, int(25 + stats["win_rate"] * 0.72)))

    entity_ranked = []
    for name, rows in entity_buckets.items():
        w_rate = sum(1 for r in rows if r["result"] == "win") / len(rows) * 100.0
        kda = sum(r["kills"] + r["assists"] for r in rows) / max(1, sum(r["deaths"] for r in rows))
        entity_ranked.append({"name": name, "count": len(rows), "win_rate": round(w_rate, 1), "kda": round(kda, 2), "score": w_rate * 0.55 + min(100, kda * 22) * 0.45})
    entity_ranked.sort(key=lambda x: x["score"])
    weakest = entity_ranked[0]
    strongest = entity_ranked[-1]
    mastery_score = max(30, min(96, int(weakest["score"] * 0.4 + strongest["score"] * 0.6)))

    corpus = "\n".join([m.get("notes", "") for m in matches] + memories)
    keyword_hits = [kw for kw, *_ in MISTAKE_PATTERNS if kw in corpus]

    weaknesses = []
    strengths = []
    if survival_score < 68:
        weaknesses.append(f"场均死亡偏高（{stats['avg_deaths']}），存在视野盲区冒进或无信息换血失误。")
    else:
        strengths.append(f"生存控制良好（生存评分 {survival_score}/100）。")
    if impact_score < 70:
        weaknesses.append(f"场均 KDA 仅 {stats['avg_kda']}，对拼/参团转化率有较大提升空间。")
    else:
        strengths.append(f"参团与击杀效率突出（场均 KDA {stats['avg_kda']}）。")
    if weakest["win_rate"] < 55 or weakest["kda"] < 2.2:
        weaknesses.append(f"薄弱项集中在「{weakest['name']}」（{weakest['count']} 场，胜率 {weakest['win_rate']}%，KDA {weakest['kda']}）。")
    if strongest["name"] != weakest["name"] and strongest["win_rate"] >= 60:
        strengths.append(f"优势点为「{strongest['name']}」（胜率 {strongest['win_rate']}%，KDA {strongest['kda']}）。")
    if keyword_hits:
        weaknesses.append(f"复盘备注与记忆中高频出现短板关键词：{'、'.join(keyword_hits[:4])}。")
    if not weaknesses:
        weaknesses.append("整体数据均衡，下一阶段重点放在极限细节与高强度对局稳定性。")

    return {
        "focus": focus,
        "sample_count": stats["total"],
        "win_rate": stats["win_rate"],
        "avg_kda": stats["avg_kda"],
        "avg_deaths": stats["avg_deaths"],
        "avg_rating": stats["avg_rating"],
        "weakest_entity": weakest,
        "strongest_entity": strongest,
        "dimensions": [
            {"key": "survival", "name": "生存与防失误", "score": survival_score, "detail": f"场均死亡 {stats['avg_deaths']}"},
            {"key": "impact", "name": "击杀与参团效率", "score": impact_score, "detail": f"场均 KDA {stats['avg_kda']}"},
            {"key": "consistency", "name": "胜率稳定性", "score": consistency_score, "detail": f"胜率 {stats['win_rate']}%"},
            {"key": "mastery", "name": "英雄/地图专精", "score": mastery_score, "detail": f"薄弱：{weakest['name']}"},
        ],
        "weaknesses": weaknesses,
        "strengths": strengths,
        "keyword_hits": keyword_hits,
        "memories_count": len(memories),
    }


def _build_heuristic_plan(diagnosis: dict, days: int = 7) -> dict:
    focus_label = {"all": "综合", "wegame": "WeGame · LOL", "5e": "5E · CS2"}.get(diagnosis["focus"], "综合")
    tasks = []

    if diagnosis["sample_count"] == 0:
        tasks = [
            {"day_label": "Day 1", "category": "基线建立", "title": "采集 3 场实战数据并记录每场 1 条死亡复盘", "target_metric": "至少入库 3 场战绩与复盘备注", "duration_min": 15, "reason": "当前无历史战绩样本，需先建立个人数据基线"},
            {"day_label": "Day 2", "category": "基本功热身", "title": "赛前 15 分钟瞄准/补刀固定热身流程", "target_metric": "热身命中率/10分钟补刀稳定达标", "duration_min": 15, "reason": "建立稳定手感，减少首局慢热"},
            {"day_label": "Day 3", "category": "信息与意识", "title": "开启实时战术台定时监控，重点核对小地图与经济提示", "target_metric": "每分钟扫小地图 >= 4 次", "duration_min": 20, "reason": "利用 GameCoach 语音播报养成周期性看图习惯"},
        ]
        return {
            "title": f"{focus_label}冷启动训练计划",
            "summary": "当前暂无战绩数据，先通过 3 项基础训练建立手感与样本基线；导入 WeGame/5E 战绩后可重新生成精准针对方案。",
            "tasks": tasks,
            "provider": "heuristic",
        }

    day_idx = 1
    for kw, cat, title, metric, mins in MISTAKE_PATTERNS:
        if kw in diagnosis["keyword_hits"] and len(tasks) < 3:
            tasks.append(
                {
                    "day_label": f"Day {day_idx}",
                    "category": cat,
                    "title": title,
                    "target_metric": metric,
                    "duration_min": mins,
                    "reason": f"你的战绩备注/记忆库中多次出现「{kw}」相关问题",
                }
            )
            day_idx += 1

    weak = diagnosis.get("weakest_entity")
    if weak:
        tasks.append(
            {
                "day_label": f"Day {min(day_idx, days)}",
                "category": "短板专精",
                "title": f"针对薄弱项「{weak['name']}」做 20 分钟定向打法与点位/连招复习",
                "target_metric": f"{weak['name']} 后续 3 场 KDA >= {round(max(2.5, weak['kda'] + 0.6), 1)}",
                "duration_min": 20,
                "reason": f"当前「{weak['name']}」胜率 {weak['win_rate']}% / KDA {weak['kda']}，拉低整体表现",
            }
        )
        day_idx += 1

    dims = sorted(diagnosis["dimensions"], key=lambda d: d["score"])
    lowest = dims[0]
    if lowest["key"] == "survival":
        tasks.append(
            {
                "day_label": f"Day {min(day_idx, days)}",
                "category": "生存与防失误",
                "title": "回看最近 2 场败局的每次阵亡前 15 秒，归类站位/信息/贪刀原因",
                "target_metric": f"场均死亡从 {diagnosis['avg_deaths']} 降至 {round(diagnosis['avg_deaths'] * 0.8, 1)} 以内",
                "duration_min": 20,
                "reason": f"生存维度得分最低（{lowest['score']}/100），降低非必要阵亡收益最大",
            }
        )
    else:
        tasks.append(
            {
                "day_label": f"Day {min(day_idx, days)}",
                "category": "实战转化",
                "title": "开局前设定单一战术微目标，对局中开启 GameCoach 语音提醒执行",
                "target_metric": f"场均 KDA 提升至 {round(diagnosis['avg_kda'] + 0.4, 2)} 以上",
                "duration_min": 25,
                "reason": f"「{lowest['name']}」当前为最弱维度（{lowest['score']}/100），需通过刻意练习强化",
            }
        )
    day_idx += 1

    tasks.append(
        {
            "day_label": f"Day {min(day_idx, days)}",
            "category": "周期验收",
            "title": "完成 3 场排位实战后导入新战绩，对比胜率与 KDA 曲线变化",
            "target_metric": f"综合胜率稳步向 {min(75.0, round(diagnosis['win_rate'] + 8.0, 1))}% 迈进",
            "duration_min": 15,
            "reason": "用量化数据闭环检验本周期训练效果并迭代下一轮计划",
        }
    )

    return {
        "title": f"{focus_label} {days} 天定向提分训练计划",
        "summary": (
            f"基于 {diagnosis['sample_count']} 场历史战绩（胜率 {diagnosis['win_rate']}%，场均 KDA {diagnosis['avg_kda']}）"
            f"与 {diagnosis['memories_count']} 条个人记忆生成，重点补齐「{lowest['name']}」"
            + (f"与「{weak['name']}」短板。" if weak else "短板。")
        ),
        "tasks": tasks,
        "provider": "heuristic",
    }


def _build_llm_plan(settings: dict, diagnosis: dict, db_path: Path, days: int = 7) -> dict | None:
    """Ask configured OpenAI-compatible LLM/Ollama to generate a structured JSON training plan."""
    base_url = settings["api_base_url"].rstrip("/")
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    matches = query_matches(db_path, diagnosis["focus"])["matches"][:10]
    with get_db(db_path) as conn:
        memories = [r["content"] for r in conn.execute("SELECT content FROM memories WHERE enabled=1 ORDER BY id DESC LIMIT 12")]

    prompt = (
        f"你是专业电竞教练。请严格根据以下玩家真实战绩诊断与复盘备注，制定一份 {days} 天可落地执行的训练计划。\n"
        f"量化诊断：{json.dumps(diagnosis, ensure_ascii=False)}\n"
        f"近期对局：{json.dumps([{k: m[k] for k in ('platform','hero_or_map','result','kills','deaths','assists','rating','notes')} for m in matches], ensure_ascii=False)}\n"
        f"玩家个人记忆：{json.dumps(memories, ensure_ascii=False)}\n"
        '请严格只输出一个 JSON 对象，不要附加解释：'
        '{"title":"计划标题","summary":"2句以内核心诊断与训练主线","tasks":[{"day_label":"Day 1","category":"分类","title":"具体训练动作","target_metric":"可量化验收指标","duration_min":20,"reason":"引用玩家真实数据或备注的原因"}]}'
    )
    headers = {"Content-Type": "application/json"}
    if settings.get("api_key"):
        headers["Authorization"] = f"Bearer {settings['api_key']}"
    resp = requests.post(
        endpoint,
        headers=headers,
        json={
            "model": settings["model"],
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.35,
            "max_tokens": 900,
        },
        timeout=45,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    m = re.search(r"\{.*\}", str(content), re.DOTALL)
    if not m:
        return None
    data = json.loads(m.group(0))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list) or not data["tasks"]:
        return None
    data["provider"] = settings["provider_mode"]
    return data


def generate_training_plan(db_path: Path = DB_PATH, focus: str = "all", days: int = 7) -> dict:
    focus = focus if focus in ("all", "wegame", "5e") else "all"
    days = max(3, min(14, int(days or 7)))
    diagnosis = diagnose_player_performance(db_path, focus)
    settings = load_settings(db_path)

    plan_data = None
    if settings.get("provider_mode") != "demo":
        try:
            plan_data = _build_llm_plan(settings, diagnosis, db_path, days)
        except Exception:
            plan_data = None
    if plan_data is None:
        plan_data = _build_heuristic_plan(diagnosis, days)

    now = time.time()
    with get_db(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO training_plans(focus, title, summary, diagnosis_json, provider, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                focus,
                str(plan_data.get("title", "定向训练计划"))[:60],
                str(plan_data.get("summary", ""))[:400],
                json.dumps(diagnosis, ensure_ascii=False),
                str(plan_data.get("provider", "heuristic"))[:24],
                now,
            ),
        )
        plan_id = cur.lastrowid
        for idx, t in enumerate(plan_data["tasks"][:10], start=1):
            conn.execute(
                "INSERT INTO training_tasks(plan_id, day_label, category, title, target_metric, duration_min, reason, completed, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    plan_id,
                    str(t.get("day_label", f"Day {idx}"))[:16],
                    str(t.get("category", "基本功"))[:24],
                    str(t.get("title", "专项练习"))[:120],
                    str(t.get("target_metric", ""))[:100],
                    max(5, min(180, int(t.get("duration_min", 15) or 15))),
                    str(t.get("reason", ""))[:200],
                    now + idx * 0.001,
                ),
            )
    return get_training_overview(db_path, focus)


def get_training_overview(db_path: Path = DB_PATH, focus: str = "all") -> dict:
    diagnosis = diagnose_player_performance(db_path, focus)
    with get_db(db_path) as conn:
        plan_row = conn.execute(
            "SELECT id, focus, title, summary, diagnosis_json, provider, created_at "
            "FROM training_plans ORDER BY id DESC LIMIT 1"
        ).fetchone()
        plan = dict(plan_row) if plan_row else None
        tasks = []
        if plan:
            tasks = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, plan_id, day_label, category, title, target_metric, duration_min, reason, completed, created_at "
                    "FROM training_tasks WHERE plan_id=? ORDER BY id ASC",
                    (plan["id"],),
                )
            ]
    done = sum(1 for t in tasks if t["completed"])
    total = len(tasks)
    return {
        "diagnosis": diagnosis,
        "plan": plan,
        "tasks": tasks,
        "progress": {
            "done": done,
            "total": total,
            "percent": round((done / total) * 100.0, 1) if total else 0.0,
        },
    }


# ---------------- Frame & VLM Analysis ----------------

def analyze_demo_frame(
    image_base64: str,
    user_prompt: str,
    preset_key: str,
    memories: list[str],
    window_title: str,
    match_context: str = "",
) -> dict:
    """Offline heuristic analyzer so the full UI/HUD/TTS loop works before connecting a VLM."""
    global _LAST_DEMO_FRAME
    preset = GAME_PRESETS.get(preset_key, GAME_PRESETS["general"])
    img = _decode_image(image_base64)
    if img is None:
        advice = "当前未附带画面。请先开启实时采集或上传截图，或在设置中接入 Ollama / 云端视觉模型。"
        if user_prompt:
            advice = f"（离线演示模式）收到问题“{user_prompt[:30]}”。接入视觉模型后可结合画面与战绩实时回答。"
        if match_context:
            advice += f" 已加载：{match_context.splitlines()[0]}"
        return {
            "headline": "离线演示模式",
            "advice": advice,
            "priority": "info",
            "event_type": "status",
            "hud_box": None,
            "provider": "demo",
        }

    w, h = img.size
    small = img.resize((160, 90))
    stat = ImageStat.Stat(small)
    r_mean, g_mean, b_mean = stat.mean
    luma = 0.299 * r_mean + 0.587 * g_mean + 0.114 * b_mean

    change_score = 0.0
    if _LAST_DEMO_FRAME is not None and _LAST_DEMO_FRAME.size == small.size:
        diff = ImageChops.difference(_LAST_DEMO_FRAME, small)
        change_score = sum(ImageStat.Stat(diff).mean) / 3.0
    _LAST_DEMO_FRAME = small

    hud_crop = small.crop((0, int(90 * 0.72), int(160 * 0.45), 90))
    hr, hg, hb = ImageStat.Stat(hud_crop).mean
    red_dominance = hr - max(hg, hb)

    if red_dominance > 28:
        priority = "high"
        event_type = "warning"
        headline = "检测到高饱和红区提示"
        advice = f"[{preset['name']}] 左下角 HUD 红色占比偏高，注意核对血量、受击状态或危险警告。"
        hud_box = {"x": 0.03, "y": 0.72, "w": 0.36, "h": 0.24, "label": "状态区关注"}
    elif change_score > 22:
        priority = "medium"
        event_type = "phase_change"
        headline = "画面剧烈切换 / 交战阶段"
        advice = f"[{preset['name']}] 帧变化度 {change_score:.1f}，疑似进入转场或高强度交战，优先确认站位与冷却。"
        hud_box = {"x": 0.28, "y": 0.22, "w": 0.44, "h": 0.48, "label": "中央交战区"}
    elif luma < 52:
        priority = "info"
        event_type = "environment"
        headline = "暗场环境观察"
        advice = f"[{preset['name']}] 当前画面偏暗（亮度 {luma:.0f}），留意角落视野盲区与关键交互提示。"
        hud_box = {"x": 0.35, "y": 0.3, "w": 0.3, "h": 0.35, "label": "视野中心"}
    else:
        priority = "info"
        event_type = "tactic"
        headline = "局势稳定 · 离线画面已采样"
        advice = (
            f"[{preset['name']}] 已采样 {w}x{h}（{window_title or '实时画面'}，亮度 {luma:.0f}）。"
            "当前为离线启发式演示，配置 Ollama 或云端视觉模型即可输出真实 AI 战术解读。"
        )
        hud_box = {"x": 0.72, "y": 0.68, "w": 0.24, "h": 0.26, "label": "小地图/状态"}

    if user_prompt:
        advice = f"针对“{user_prompt[:32]}”：{advice}"
    extras = []
    if memories:
        extras.append(f"{len(memories)} 条记忆")
    if match_context:
        extras.append("近期战绩上下文")
    if extras:
        advice += f"（已注入{'与'.join(extras)}）"

    return {
        "headline": headline,
        "advice": advice,
        "priority": priority,
        "event_type": event_type,
        "hud_box": hud_box,
        "provider": "demo",
    }


def parse_vlm_payload(text: str) -> dict:
    """Parse structured JSON from VLM output with safe plain-text fallback."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    candidate = fence.group(1) if fence else cleaned
    if not candidate.startswith("{"):
        brace = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        data = json.loads(candidate)
        if isinstance(data, dict) and data.get("advice"):
            priority = data.get("priority", "info")
            if priority not in ("high", "medium", "info"):
                priority = "info"
            hud_box = data.get("hud_box")
            if isinstance(hud_box, dict):
                try:
                    hud_box = {
                        "x": max(0.0, min(0.95, float(hud_box.get("x", 0.3)))),
                        "y": max(0.0, min(0.95, float(hud_box.get("y", 0.3)))),
                        "w": max(0.05, min(1.0, float(hud_box.get("w", 0.3)))),
                        "h": max(0.05, min(1.0, float(hud_box.get("h", 0.3)))),
                        "label": str(hud_box.get("label", "关注区"))[:20],
                    }
                except (TypeError, ValueError):
                    hud_box = None
            else:
                hud_box = None
            return {
                "headline": str(data.get("headline", "战术建议"))[:40],
                "advice": str(data["advice"]).strip(),
                "priority": priority,
                "event_type": str(data.get("event_type", "tactic"))[:24],
                "hud_box": hud_box,
                "memory_suggestion": str(data.get("memory_suggestion", "")).strip(),
            }
    except json.JSONDecodeError:
        pass
    first_line = cleaned.splitlines()[0][:28] if cleaned else "战术建议"
    return {
        "headline": first_line,
        "advice": cleaned or "模型未返回有效文本。",
        "priority": "info",
        "event_type": "tactic",
        "hud_box": None,
        "memory_suggestion": "",
    }


def call_openai_compatible_vlm(
    settings: dict,
    image_base64: str,
    user_prompt: str,
    preset_key: str,
    memories: list[str],
    history: list[dict],
    mode: str,
    match_context: str = "",
) -> dict:
    base_url = settings["api_base_url"].rstrip("/")
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    preset = GAME_PRESETS.get(preset_key, GAME_PRESETS["general"])
    system_parts = [settings.get("custom_prompt") or preset["prompt"]]
    if match_context:
        system_parts.append(f"当前平台实时遥测与历史战绩摘要：\n{match_context}")
    if memories:
        mem_lines = "\n".join(f"- {m}" for m in memories[:15])
        system_parts.append(f"以下是玩家已保存的个人习惯与对局记忆，请结合参考：\n{mem_lines}")
    if mode == "tactical":
        system_parts.append(
            '请严格输出一个 JSON 对象，不要附加多余解释，字段为：'
            '{"headline":"10字内简短标题","advice":"可直接执行的中文战术建议",'
            '"priority":"high|medium|info","event_type":"combat|resource|objective|tactic",'
            '"hud_box":{"x":0.1,"y":0.1,"w":0.3,"h":0.3,"label":"标注"} 或 null,'
            '"memory_suggestion":"可选，值得记住的玩家习惯，没有则留空"}'
        )

    messages = [{"role": "system", "content": "\n\n".join(system_parts)}]
    for h in history[-6:]:
        messages.append({"role": h["role"], "content": h["content"]})

    text_query = user_prompt.strip() or "请分析当前游戏画面并给出最关键的一条战术提示。"
    if image_base64:
        data_url = (
            image_base64
            if image_base64.startswith("data:")
            else f"data:image/jpeg;base64,{image_base64}"
        )
        user_content = [
            {"type": "text", "text": text_query},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        user_content = text_query
    messages.append({"role": "user", "content": user_content})

    headers = {"Content-Type": "application/json"}
    if settings.get("api_key"):
        headers["Authorization"] = f"Bearer {settings['api_key']}"

    payload = {
        "model": settings["model"],
        "messages": messages,
        "temperature": 0.35 if mode == "tactical" else 0.6,
        "max_tokens": 350 if mode == "tactical" else 600,
    }
    resp = requests.post(endpoint, headers=headers, json=payload, timeout=45)
    resp.raise_for_status()
    data = resp.json()
    content = data["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if mode == "tactical":
        parsed = parse_vlm_payload(str(content))
    else:
        parsed = {
            "headline": "AI 助手回复",
            "advice": str(content).strip(),
            "priority": "info",
            "event_type": "chat",
            "hud_box": None,
            "memory_suggestion": "",
        }
    parsed["provider"] = settings["provider_mode"]
    return parsed


def parse_match_screenshot_with_vlm(settings: dict, platform_name: str, image_base64: str) -> list[dict]:
    """Use configured VLM to extract match rows from a user-supplied WeGame or 5E screenshot."""
    base_url = settings["api_base_url"].rstrip("/")
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    data_url = (
        image_base64
        if image_base64.startswith("data:")
        else f"data:image/jpeg;base64,{image_base64}"
    )
    prompt = (
        f"这是一张用户自己上传的 {platform_name.upper()} 战绩页面截图。"
        '请识别其中的对局记录，严格输出 JSON 数组，每项格式为：'
        '[{"hero_or_map":"英雄名或地图名","result":"win或loss","kills":10,"deaths":5,"assists":8,"rating":1.15,"duration_min":30,"notes":"简短备注"}]。'
        "无法识别的数字填 0，不要输出多余说明。"
    )
    headers = {"Content-Type": "application/json"}
    if settings.get("api_key"):
        headers["Authorization"] = f"Bearer {settings['api_key']}"
    resp = requests.post(
        endpoint,
        headers=headers,
        json={
            "model": settings["model"],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "temperature": 0.1,
            "max_tokens": 700,
        },
        timeout=45,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    m = re.search(r"\[.*\]", str(content), re.DOTALL)
    if not m:
        return []
    arr = json.loads(m.group(0))
    if not isinstance(arr, list):
        return []
    game = "CS2" if platform_name == "5e" else "LOL"
    return [
        normalize_match_record({**row, "platform": platform_name, "game": game})
        for row in arr
        if isinstance(row, dict)
    ]


# ---------------- HTTP Request Handler ----------------

def make_handler(db_path: Path = DB_PATH):
    class GameCoachHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stdout.write(f"[GameCoach] {self.address_string()} - {fmt % args}\n")

        def _send_json(self, data: dict | list, status: int = 200):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > 15 * 1024 * 1024:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _normalize_path(self, raw_path: str) -> str:
            p = re.sub(r"^/s/[^/]+", "", raw_path)
            return p or "/"

        def do_GET(self):
            parsed = urlparse(self.path)
            path = self._normalize_path(parsed.path)
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                if not HTML_PATH.exists():
                    self._send_json({"error": "index.html not found"}, 404)
                    return
                body = HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "platform": platform.platform(),
                        "python": platform.python_version(),
                        "cpu_count": os.cpu_count(),
                        "port": self.server.server_address[1],
                        "presets": GAME_PRESETS,
                    }
                )
                return

            if path == "/api/settings":
                self._send_json(load_settings(db_path))
                return

            if path == "/api/windows":
                self._send_json({"windows": list_windows()})
                return

            if path == "/api/capture":
                hwnd = None
                if "hwnd" in qs:
                    try:
                        hwnd = int(qs["hwnd"][0])
                    except ValueError:
                        hwnd = None
                try:
                    self._send_json(capture_screen(hwnd=hwnd))
                except Exception as exc:
                    self._send_json({"error": f"截屏失败: {exc}"}, 500)
                return

            if path == "/api/platforms/lol/live":
                self._send_json(fetch_lol_live_data())
                return

            if path == "/api/platforms/cs2/live":
                self._send_json(get_cs2_live_status())
                return

            if path == "/api/platforms/cs2/cfg":
                cfg_text = build_cs2_gsi_cfg(self.server.server_address[1]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                if qs.get("download", ["0"])[0] == "1":
                    self.send_header(
                        "Content-Disposition",
                        'attachment; filename="gamestate_integration_gamecoach.cfg"',
                    )
                self.send_header("Content-Length", str(len(cfg_text)))
                self.end_headers()
                self.wfile.write(cfg_text)
                return

            if path == "/api/matches":
                pf = qs.get("platform", ["all"])[0]
                self._send_json(query_matches(db_path, pf))
                return

            if path == "/api/training":
                focus = qs.get("focus", ["all"])[0]
                self._send_json(get_training_overview(db_path, focus))
                return

            if path == "/api/memories":
                with get_db(db_path) as conn:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, category, content, enabled, created_at "
                            "FROM memories ORDER BY id DESC"
                        )
                    ]
                self._send_json({"memories": rows})
                return

            if path == "/api/history":
                with get_db(db_path) as conn:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, role, mode, content, priority, headline, window_title, has_image, created_at "
                            "FROM messages ORDER BY id DESC LIMIT 80"
                        )
                    ]
                rows.reverse()
                self._send_json({"messages": rows})
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self):
            path = self._normalize_path(urlparse(self.path).path)
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": f"请求体无效: {exc}"}, 400)
                return

            if path == "/api/gsi/cs2":
                summary = ingest_cs2_gsi(body)
                self._send_json({"ok": True, "summary": summary})
                return

            if path == "/api/platforms/lol/save-live":
                live = fetch_lol_live_data()
                if not live["connected"] or not live["summary"]:
                    self._send_json({"error": live["reason"]}, 400)
                    return
                s = live["summary"]
                rec = normalize_match_record(
                    {
                        "platform": "wegame",
                        "game": "LOL",
                        "hero_or_map": s["champion"],
                        "result": body.get("result", "win"),
                        "kills": s["kills"],
                        "deaths": s["deaths"],
                        "assists": s["assists"],
                        "rating": round((s["kills"] + s["assists"]) / max(1, s["deaths"]), 2),
                        "duration_min": max(1, s["game_time_sec"] // 60),
                        "notes": f"LOL 官方本地接口快照 · 补刀 {s['cs']} ({s['cs_per_min']}/分)",
                    }
                )
                with get_db(db_path) as conn:
                    cur = conn.execute(
                        "INSERT INTO matches(platform, game, hero_or_map, result, kills, deaths, assists, rating, duration_min, notes, played_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        tuple(rec[k] for k in ("platform", "game", "hero_or_map", "result", "kills", "deaths", "assists", "rating", "duration_min", "notes", "played_at")),
                    )
                    rec["id"] = cur.lastrowid
                self._send_json(rec, 201)
                return

            if path == "/api/platforms/cs2/save-live":
                live = get_cs2_live_status()
                if not live["summary"]:
                    self._send_json({"error": "当前尚无 CS2 官方 GSI 实时数据"}, 400)
                    return
                s = live["summary"]
                win_guess = "win" if (
                    (s["team"] == "CT" and s["score_ct"] >= s["score_t"])
                    or (s["team"] == "T" and s["score_t"] >= s["score_ct"])
                ) else "loss"
                rec = normalize_match_record(
                    {
                        "platform": "5e",
                        "game": "CS2",
                        "hero_or_map": s["map"],
                        "result": body.get("result", win_guess),
                        "kills": s["kills"],
                        "deaths": s["deaths"],
                        "assists": s["assists"],
                        "rating": round((s["kills"] + 0.5 * s["assists"]) / max(1, s["deaths"]), 2),
                        "duration_min": max(1, s["round"] * 2),
                        "notes": f"CS2 官方 GSI 快照 · 比分 {s['score_ct']}:{s['score_t']} · MVP {s['mvps']}",
                    }
                )
                with get_db(db_path) as conn:
                    cur = conn.execute(
                        "INSERT INTO matches(platform, game, hero_or_map, result, kills, deaths, assists, rating, duration_min, notes, played_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        tuple(rec[k] for k in ("platform", "game", "hero_or_map", "result", "kills", "deaths", "assists", "rating", "duration_min", "notes", "played_at")),
                    )
                    rec["id"] = cur.lastrowid
                self._send_json(rec, 201)
                return

            if path == "/api/matches/seed-demo":
                count = seed_demo_matches(db_path)
                self._send_json({"ok": True, "inserted": count}, 201)
                return

            if path == "/api/matches/parse-screenshot":
                settings = load_settings(db_path)
                platform_name = str(body.get("platform", "wegame")).lower()
                image_b64 = str(body.get("image_base64", "")).strip()
                if not image_b64:
                    self._send_json({"error": "请先选择一张 WeGame 或 5E 战绩截图"}, 400)
                    return
                if settings.get("provider_mode") == "demo":
                    self._send_json(
                        {
                            "error": "离线演示模式无法识别截图文字，请先在“模型与设置”配置本地 Ollama（如 qwen2.5vl）或云端视觉 API，或直接使用下方表单/JSON导入。"
                        },
                        400,
                    )
                    return
                try:
                    extracted = parse_match_screenshot_with_vlm(settings, platform_name, image_b64)
                except Exception as exc:
                    self._send_json({"error": f"截图识别失败：{exc}"}, 502)
                    return
                if not extracted:
                    self._send_json({"error": "未从截图中识别到有效战绩记录"}, 422)
                    return
                with get_db(db_path) as conn:
                    for rec in extracted:
                        conn.execute(
                            "INSERT INTO matches(platform, game, hero_or_map, result, kills, deaths, assists, rating, duration_min, notes, played_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            tuple(rec[k] for k in ("platform", "game", "hero_or_map", "result", "kills", "deaths", "assists", "rating", "duration_min", "notes", "played_at")),
                        )
                self._send_json({"ok": True, "inserted": len(extracted), "matches": extracted}, 201)
                return

            if path == "/api/matches":
                raw_list = body.get("matches") if isinstance(body.get("matches"), list) else [body]
                records = [normalize_match_record(r) for r in raw_list if isinstance(r, dict)]
                if not records:
                    self._send_json({"error": "没有有效的战绩数据"}, 400)
                    return
                inserted_ids = []
                with get_db(db_path) as conn:
                    for rec in records:
                        cur = conn.execute(
                            "INSERT INTO matches(platform, game, hero_or_map, result, kills, deaths, assists, rating, duration_min, notes, played_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            tuple(rec[k] for k in ("platform", "game", "hero_or_map", "result", "kills", "deaths", "assists", "rating", "duration_min", "notes", "played_at")),
                        )
                        inserted_ids.append(cur.lastrowid)
                self._send_json({"ok": True, "inserted": len(inserted_ids), "ids": inserted_ids}, 201)
                return

            if path == "/api/training/generate":
                focus = str(body.get("focus", "all")).lower()
                days = body.get("days", 7)
                self._send_json(generate_training_plan(db_path, focus=focus, days=days), 201)
                return

            if path == "/api/training/tasks":
                title = str(body.get("title", "")).strip()
                if not title:
                    self._send_json({"error": "训练项目名称不能为空"}, 400)
                    return
                with get_db(db_path) as conn:
                    plan_row = conn.execute("SELECT id FROM training_plans ORDER BY id DESC LIMIT 1").fetchone()
                    if not plan_row:
                        diag = diagnose_player_performance(db_path, "all")
                        cur_p = conn.execute(
                            "INSERT INTO training_plans(focus, title, summary, diagnosis_json, provider, created_at) VALUES ('all', '自定义训练计划', '手动创建的个人游戏技巧训练清单', ?, 'manual', ?)",
                            (json.dumps(diag, ensure_ascii=False), time.time()),
                        )
                        plan_id = cur_p.lastrowid
                    else:
                        plan_id = plan_row["id"]
                    cur = conn.execute(
                        "INSERT INTO training_tasks(plan_id, day_label, category, title, target_metric, duration_min, reason, completed, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                        (
                            plan_id,
                            str(body.get("day_label", "自定义"))[:16],
                            str(body.get("category", "专项练习"))[:24],
                            title[:120],
                            str(body.get("target_metric", ""))[:100],
                            max(5, min(180, int(body.get("duration_min", 15) or 15))),
                            str(body.get("reason", "玩家手动添加"))[:200],
                            time.time(),
                        ),
                    )
                    task_id = cur.lastrowid
                self._send_json({"ok": True, "id": task_id}, 201)
                return

            if path == "/api/settings":
                saved = save_settings(body, db_path)
                self._send_json(saved)
                return

            if path == "/api/memories":
                content = str(body.get("content", "")).strip()
                category = str(body.get("category", "tactic")).strip() or "tactic"
                if not content:
                    self._send_json({"error": "记忆内容不能为空"}, 400)
                    return
                now = time.time()
                with get_db(db_path) as conn:
                    cur = conn.execute(
                        "INSERT INTO memories(category, content, enabled, created_at) VALUES (?, ?, 1, ?)",
                        (category[:24], content[:300], now),
                    )
                    mem_id = cur.lastrowid
                self._send_json(
                    {"id": mem_id, "category": category[:24], "content": content[:300], "enabled": 1, "created_at": now},
                    201,
                )
                return

            if path == "/api/analyze":
                settings = load_settings(db_path)
                mode = body.get("mode", "tactical")
                if mode not in ("tactical", "chat"):
                    mode = "tactical"
                user_prompt = str(body.get("prompt", "")).strip()
                image_b64 = str(body.get("image_base64", "")).strip()
                window_title = str(body.get("window_title", "")).strip()
                preset_key = str(body.get("game_preset") or settings["game_preset"])
                include_memory = bool(body.get("include_memory", True))

                if not image_b64 and body.get("capture_backend"):
                    try:
                        cap = capture_screen(hwnd=body.get("hwnd"))
                        image_b64 = cap["image_base64"]
                        window_title = cap["window_title"]
                    except Exception as exc:
                        self._send_json({"error": f"后端截屏失败: {exc}"}, 500)
                        return

                memories: list[str] = []
                history: list[dict] = []
                with get_db(db_path) as conn:
                    if include_memory:
                        memories = [
                            r["content"]
                            for r in conn.execute(
                                "SELECT content FROM memories WHERE enabled=1 ORDER BY id DESC LIMIT 15"
                            )
                        ]
                    history = [
                        {"role": r["role"], "content": r["content"]}
                        for r in conn.execute(
                            "SELECT role, content FROM messages WHERE mode='chat' ORDER BY id DESC LIMIT 6"
                        )
                    ]
                    history.reverse()

                match_context = build_match_context_text(db_path) if settings.get("inject_match_stats", True) else ""
                provider_mode = settings.get("provider_mode", "demo")
                try:
                    if provider_mode == "demo":
                        result = analyze_demo_frame(
                            image_b64, user_prompt, preset_key, memories, window_title, match_context
                        )
                    else:
                        result = call_openai_compatible_vlm(
                            settings,
                            image_b64,
                            user_prompt,
                            preset_key,
                            memories,
                            history if mode == "chat" else [],
                            mode,
                            match_context,
                        )
                except requests.RequestException as exc:
                    self._send_json(
                        {"error": f"模型接口调用失败（请检查地址、模型名或 API Key）：{exc}"},
                        502,
                    )
                    return
                except Exception as exc:
                    self._send_json({"error": f"分析失败: {exc}"}, 500)
                    return

                now = time.time()
                with get_db(db_path) as conn:
                    if mode == "chat" and user_prompt:
                        conn.execute(
                            "INSERT INTO messages(role, mode, content, priority, headline, window_title, has_image, created_at) "
                            "VALUES ('user', 'chat', ?, 'info', '', ?, ?, ?)",
                            (user_prompt, window_title, int(bool(image_b64)), now),
                        )
                    conn.execute(
                        "INSERT INTO messages(role, mode, content, priority, headline, window_title, has_image, created_at) "
                        "VALUES ('assistant', ?, ?, ?, ?, ?, ?, ?)",
                        (
                            mode,
                            result["advice"],
                            result.get("priority", "info"),
                            result.get("headline", ""),
                            window_title,
                            int(bool(image_b64)),
                            now + 0.001,
                        ),
                    )
                    if settings.get("auto_memory") and result.get("memory_suggestion"):
                        conn.execute(
                            "INSERT INTO memories(category, content, enabled, created_at) VALUES ('auto', ?, 1, ?)",
                            (result["memory_suggestion"][:300], now),
                        )

                result["window_title"] = window_title
                result["created_at"] = now
                self._send_json(result)
                return

            self._send_json({"error": "Not found"}, 404)

        def do_PATCH(self):
            path = self._normalize_path(urlparse(self.path).path)
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": f"请求体无效: {exc}"}, 400)
                return

            mt = re.fullmatch(r"/api/training/tasks/(\d+)", path)
            if mt:
                task_id = int(mt.group(1))
                completed = 1 if body.get("completed", True) else 0
                with get_db(db_path) as conn:
                    cur = conn.execute("UPDATE training_tasks SET completed=? WHERE id=?", (completed, task_id))
                    if cur.rowcount == 0:
                        self._send_json({"error": "Task not found"}, 404)
                        return
                self._send_json({"id": task_id, "completed": completed})
                return

            m = re.fullmatch(r"/api/memories/(\d+)", path)
            if not m:
                self._send_json({"error": "Not found"}, 404)
                return
            mem_id = int(m.group(1))
            enabled = 1 if body.get("enabled", True) else 0
            with get_db(db_path) as conn:
                cur = conn.execute("UPDATE memories SET enabled=? WHERE id=?", (enabled, mem_id))
                if cur.rowcount == 0:
                    self._send_json({"error": "Memory not found"}, 404)
                    return
            self._send_json({"id": mem_id, "enabled": enabled})

        def do_DELETE(self):
            path = self._normalize_path(urlparse(self.path).path)
            if path == "/api/history":
                with get_db(db_path) as conn:
                    conn.execute("DELETE FROM messages")
                self._send_json({"ok": True})
                return

            if path == "/api/matches":
                with get_db(db_path) as conn:
                    conn.execute("DELETE FROM matches")
                self._send_json({"ok": True})
                return

            m = re.fullmatch(r"/api/memories/(\d+)", path)
            if m:
                mem_id = int(m.group(1))
                with get_db(db_path) as conn:
                    conn.execute("DELETE FROM memories WHERE id=?", (mem_id,))
                self._send_json({"ok": True, "id": mem_id})
                return

            mm = re.fullmatch(r"/api/matches/(\d+)", path)
            if mm:
                match_id = int(mm.group(1))
                with get_db(db_path) as conn:
                    conn.execute("DELETE FROM matches WHERE id=?", (match_id,))
                self._send_json({"ok": True, "id": match_id})
                return

            mt = re.fullmatch(r"/api/training/tasks/(\d+)", path)
            if mt:
                task_id = int(mt.group(1))
                with get_db(db_path) as conn:
                    conn.execute("DELETE FROM training_tasks WHERE id=?", (task_id,))
                self._send_json({"ok": True, "id": task_id})
                return

            self._send_json({"error": "Not found"}, 404)

    return GameCoachHandler


def run_server(port: int = DEFAULT_PORT):
    init_db(DB_PATH)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(DB_PATH))
    print(f"GameCoach server running at http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
