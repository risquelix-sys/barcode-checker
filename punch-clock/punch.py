#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上下班自動打卡工具

在本資料夾開命令列執行（Windows 也可以直接雙擊同資料夾的 .bat）：

  python punch.py init            第一次使用：建立 config.yaml
  python punch.py set-password    把密碼存進 Windows 認證管理員（不必寫在設定檔）
  python punch.py pick            開啟人事系統，點哪裡就顯示該位置在設定檔的寫法
  python punch.py run --test      測試模式：跑完整流程，但標記 skip_in_test 的步驟（例如最後的「確定」）不執行
  python punch.py run             立即打卡一次
  python punch.py next            列出接下來的排程
  python punch.py daemon          常駐，依 config.yaml 的排程自動打卡

所有選項都寫在 config.yaml，裡面有逐行說明。
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    print("缺少 pyyaml 套件，請先執行：python -m pip install -r requirements.txt")
    sys.exit(1)

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
SHOT_DIR = LOG_DIR / "screenshots"
STATE_FILE = LOG_DIR / "state.json"
KEYRING_SERVICE = "punch-clock"
DAEMON_LOCK_PORT = 47231  # 防止同時開兩個排程視窗重複打卡
WEEKDAY_ZH = "一二三四五六日"

log = logging.getLogger("punch")


# ───────────────────────── 共用小工具 ─────────────────────────

class ConfigError(Exception):
    """設定檔寫錯。訊息直接顯示給使用者看。"""


class StepError(Exception):
    """流程中某一步失敗。"""


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    fmt = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(
        LOG_DIR / "punch.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.handlers[:] = [fh, sh]
    log.setLevel(logging.INFO)


def read_text(path: Path) -> str:
    """讀設定檔：先試 UTF-8，記事本存成 ANSI（Big5）也能讀。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


REPLACE_KEYS = {"punch_buttons"}   # 這些設定整組取代預設值，不合併（按鈕改名時不會殘留預設的上班／下班）


def deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in REPLACE_KEYS:
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def notify(title: str, message: str, block: bool = False) -> None:
    """Windows 跳出置頂訊息框；其他系統只印在畫面上。"""
    if sys.platform != "win32":
        print(f"\n*** {title}：{message} ***\n")
        return

    def _box() -> None:
        try:
            import ctypes
            # MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x30 | 0x10000 | 0x40000)
        except Exception:
            pass

    if block:
        _box()
    else:
        threading.Thread(target=_box, daemon=True).start()


# ───────────────────────── 設定檔 ─────────────────────────

DEFAULTS: dict = {
    "url": "",
    "username": "",
    "password": "",
    "password2": "",
    "browser": {
        "channel": "msedge",
        "executable_path": "",
        "headless": False,
        "width": 1280,
        "height": 800,
        "slow_mo_ms": 150,
    },
    "timeout_sec": 30,
    "retries": 2,
    "retry_wait_sec": 60,
    "missed_grace_min": 10,
    "keep_open_sec": 3,
    "point_click_delay_sec": 1.0,
    "follow_new_window": True,
    "ignore_https_errors": True,
    "dialogs": {"auto_accept": True, "prompt_value": "{password}"},
    "notify": {"on_failure": True, "on_success": False, "on_missed": True},
    "punch_buttons": {"上班": 'text="上班"', "下班": 'text="下班"'},
    "flows": {},
    "schedules": [],
    "skip_dates": [],
    "extra_dates": [],
}

ACTIONS = ("goto", "fill", "type", "click", "dblclick", "press", "select", "check",
           "wait", "wait_for", "expect_text", "switch_window", "screenshot")


def default_config_path() -> Path:
    return BASE_DIR / "config.yaml"


def load_config(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"找不到設定檔 {path}\n請先執行：python punch.py init（或雙擊「安裝.bat」）")
    try:
        data = yaml.safe_load(read_text(path)) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"第 {mark.line + 1} 行附近" if mark else ""
        raise ConfigError(f"設定檔格式錯誤 {where}：{getattr(e, 'problem', e)}\n"
                          "常見原因：縮排沒對齊、冒號後面少了空格、引號沒成對。") from None
    if not isinstance(data, dict):
        raise ConfigError("設定檔內容不是「名稱: 值」的格式")
    cfg = deep_merge(DEFAULTS, data)
    cfg["_path"] = path
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    flows = cfg.get("flows")
    if not isinstance(flows, dict) or not flows:
        raise ConfigError("設定檔裡沒有 flows（打卡流程），請參考 config.example.yaml")
    for fname, steps in flows.items():
        if not isinstance(steps, list) or not steps:
            raise ConfigError(f"流程「{fname}」沒有任何步驟")
        for i, step in enumerate(steps, 1):
            step_action(step, f"流程「{fname}」第 {i} 步")
    if not isinstance(cfg.get("schedules"), list):
        raise ConfigError("schedules 必須是清單（每一筆前面加「- 」）")
    buttons = cfg.get("punch_buttons")
    if not isinstance(buttons, dict) or not buttons:
        raise ConfigError("punch_buttons 格式錯誤，請參考 config.example.yaml（上班、下班各一行）")
    for i, s in enumerate(cfg["schedules"], 1):
        if not isinstance(s, dict):
            raise ConfigError(f"排程第 {i} 筆格式錯誤")
        flow = s.get("flow") or first_flow(cfg)
        if flow not in flows:
            raise ConfigError(f"排程「{s.get('name') or i}」指定的流程「{flow}」不存在。"
                              f"目前有的流程：{', '.join(flows)}")
        if "time" not in s and "at" not in s:
            raise ConfigError(f"排程「{s.get('name') or i}」需要 time（每週固定）或 at（指定日期時間）")
        if flow_uses_punch(cfg, flow):
            pk = schedule_punch(s)
            if not pk:
                raise ConfigError(f"排程「{s.get('name') or i}」要按上班還是下班？"
                                  "請在這筆排程加一行 punch: 上班 或 punch: 下班")
            try:
                resolve_punch(cfg, pk)
            except ConfigError:
                raise ConfigError(f"排程「{s.get('name') or i}」的 punch: {pk} 不在 punch_buttons 裡"
                                  f"（目前有：{', '.join(buttons)}）") from None
    # 試著展開一個月的排程，順便檢查所有日期、時間、星期的寫法
    now = datetime.now()
    expand_jobs(cfg, now - timedelta(days=1), now + timedelta(days=31))


def first_flow(cfg: dict) -> str:
    return next(iter(cfg["flows"]))


PUNCH_TOKEN = "{punch_button}"
PUNCH_ALIASES = {"in": "上班", "on": "上班", "out": "下班", "off": "下班"}


def flow_uses_punch(cfg: dict, flow: str) -> bool:
    return PUNCH_TOKEN in json.dumps(cfg["flows"].get(flow, []), ensure_ascii=False, default=str)


def schedule_punch(s: dict) -> str | None:
    """排程要按上班還是下班：看 punch，沒寫就從名稱判斷。"""
    if s.get("punch"):
        return str(s["punch"]).strip()
    name = str(s.get("name") or "")
    for k in ("上班", "下班"):
        if k in name:
            return k
    return None


def resolve_punch(cfg: dict, value) -> str | None:
    """把 上班／下班／in／out／1／2 轉成 punch_buttons 裡的名稱。"""
    if value is None or str(value).strip() == "":
        return None
    v = str(value).strip()
    keys = list((cfg.get("punch_buttons") or {}).keys())
    if v in keys:
        return v
    alias = PUNCH_ALIASES.get(v.lower(), v)
    if alias in keys:
        return alias
    # 按鈕改了名字（例如「簽到」「簽退」）：上班＝第 1 個、下班＝第 2 個
    pos = {"上班": 0, "下班": 1}.get(alias)
    if pos is not None and len(keys) > pos:
        return keys[pos]
    if v.isdigit() and 1 <= int(v) <= len(keys):
        return keys[int(v) - 1]
    raise ConfigError(f"不認得「{v}」，可以用的有：{', '.join(keys)}")


def step_action(step, where: str) -> str:
    if not isinstance(step, dict):
        raise ConfigError(f"{where} 格式錯誤（每一步要寫成「- 動作: 內容」）")
    found = [k for k in step if k in ACTIONS]
    if len(found) != 1:
        raise ConfigError(f"{where} 需要剛好一個動作，可用的動作：{', '.join(ACTIONS)}")
    return found[0]


# ───────────────────────── 排程解析 ─────────────────────────

def parse_hhmm(v) -> dtime:
    if isinstance(v, int):
        # YAML 會把沒加引號的 17:05 當成 60 進位整數（=1025），這裡轉回來
        if v < 24 * 60:
            return dtime(v // 60, v % 60)
        return dtime(v // 3600, (v // 60) % 60, v % 60)
    s = str(v).strip().replace("：", ":")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        raise ConfigError(f"時間格式錯誤：{v}（請寫成 \"08:00\"）")
    try:
        return dtime(int(m[1]), int(m[2]), int(m[3] or 0))
    except ValueError:
        raise ConfigError(f"時間不合理：{v}") from None


def parse_date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    m = re.fullmatch(r"(\d{2,4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if not m:
        raise ConfigError(f"日期格式錯誤：{v}（請寫成 2026-12-25）")
    y = int(m[1])
    if y < 1000:  # 民國年，例如 115/12/25
        y += 1911
    try:
        return date(y, int(m[2]), int(m[3]))
    except ValueError:
        raise ConfigError(f"日期不存在：{v}") from None


def parse_datetime(v) -> datetime:
    if isinstance(v, datetime):
        return v
    s = str(v).strip().replace("T", " ")
    parts = s.split()
    if len(parts) != 2:
        raise ConfigError(f"日期時間格式錯誤：{v}（請寫成 \"2026-12-20 18:30\"）")
    return datetime.combine(parse_date(parts[0]), parse_hhmm(parts[1]))


_DAY_TOKENS = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
    "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "0": 6,
}


def parse_days(v) -> set[int]:
    """星期寫法：[一, 二, 三]、"一~五"、"平日"、"每天"、[1, 2, 3]（1=週一）都可以。"""
    if v is None:
        return {0, 1, 2, 3, 4}
    items = v if isinstance(v, list) else [v]
    days: set[int] = set()
    for item in items:
        if isinstance(item, int):
            if item not in range(0, 8):
                raise ConfigError(f"星期寫法錯誤：{item}（1=週一 … 7=週日）")
            days.add(6 if item in (0, 7) else item - 1)
            continue
        s = str(item).strip().lower()
        for w in ("星期", "禮拜", "週", "周"):
            s = s.replace(w, "")
        if s in ("每天", "每日", "全部", "all"):
            days |= set(range(7))
            continue
        if s in ("平日", "工作日"):
            days |= {0, 1, 2, 3, 4}
            continue
        if s in ("假日", "週末", "末"):
            days |= {5, 6}
            continue
        m = re.fullmatch(r"(\w+?)\s*[~\-至到]\s*(\w+)", s)
        if m and m[1][:3] in _DAY_TOKENS and m[2][:3] in _DAY_TOKENS:
            a, b = _DAY_TOKENS[m[1][:3]], _DAY_TOKENS[m[2][:3]]
            rng = range(a, b + 1) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
            days |= set(rng)
            continue
        tokens = re.split(r"[,\s、，]+", s) if re.search(r"[,\s、，]", s) else (
            [s] if s[:3] in _DAY_TOKENS and len(s) > 1 else list(s))
        for t in tokens:
            if not t:
                continue
            key = t[:3]
            if key not in _DAY_TOKENS:
                raise ConfigError(f"星期寫法看不懂：{item}")
            days.add(_DAY_TOKENS[key])
    return days


@dataclass
class Job:
    when: datetime
    name: str
    flow: str
    punch: str | None = None

    @property
    def key(self) -> str:
        return f"{self.when:%Y-%m-%d %H:%M}|{self.name}"

    def label(self) -> str:
        extra = f"（按{self.punch}）" if self.punch and self.punch not in self.name else ""
        return f"{self.when:%Y-%m-%d}（{WEEKDAY_ZH[self.when.weekday()]}）{self.when:%H:%M}  {self.name}{extra}"


def expand_jobs(cfg: dict, start: datetime, end: datetime) -> list[Job]:
    """列出 start～end 之間（含）所有要打卡的時間點。"""
    skip = {parse_date(d) for d in (cfg.get("skip_dates") or [])}
    extra = {parse_date(d) for d in (cfg.get("extra_dates") or [])}
    jobs: list[Job] = []
    for i, s in enumerate(cfg.get("schedules") or [], 1):
        if s.get("enabled") is False:
            continue
        name = str(s.get("name") or f"排程{i}")
        flow = s.get("flow") or first_flow(cfg)
        punch = schedule_punch(s)
        if punch:
            try:
                punch = resolve_punch(cfg, punch)  # in／out／1／2 → 上班／下班
            except ConfigError:
                pass
        if "at" in s:
            ats = s["at"] if isinstance(s["at"], list) else [s["at"]]
            for a in ats:
                t = parse_datetime(a)
                if start <= t <= end:
                    jobs.append(Job(t, name, flow, punch))
        if "time" in s:
            times = s["time"] if isinstance(s["time"], list) else [s["time"]]
            times = [parse_hhmm(t) for t in times]
            days = parse_days(s.get("days"))
            d = start.date()
            while d <= end.date():
                if d not in skip and (d.weekday() in days or d in extra):
                    for tm in times:
                        t = datetime.combine(d, tm)
                        if start <= t <= end:
                            jobs.append(Job(t, name, flow, punch))
                d += timedelta(days=1)
    jobs.sort(key=lambda j: j.when)
    return jobs


# ───────────────────────── 密碼 ─────────────────────────

def _keyring():
    try:
        import keyring  # noqa: WPS433
        return keyring
    except Exception:
        return None


def get_secret(cfg: dict, which: str) -> str:
    """密碼來源優先順序：環境變數 → Windows 認證管理員 → 設定檔。"""
    env = "PUNCH_PASSWORD" if which == "password" else "PUNCH_PASSWORD2"
    if os.environ.get(env):
        return os.environ[env]
    kr = _keyring()
    if kr and cfg.get("username"):
        account = str(cfg["username"]) + ("" if which == "password" else "#2")
        try:
            pw = kr.get_password(KEYRING_SERVICE, account)
            if pw:
                return pw
        except Exception:
            pass
    return str(cfg.get(which) or "")


# ───────────────────────── 瀏覽器操作 ─────────────────────────

CLICKABLE_JS = """el => {
  const t = el.tagName;
  if (t === 'BUTTON' || t === 'A' || t === 'SUMMARY' || t === 'LABEL') return true;
  if (t === 'INPUT') return ['button', 'submit', 'image', 'reset', 'checkbox', 'radio'].includes((el.type || '').toLowerCase());
  if (el.getAttribute('role') === 'button' || el.hasAttribute('onclick') || el.onclick) return true;
  return getComputedStyle(el).cursor === 'pointer';
}"""


def _is_clickable(el) -> bool:
    try:
        return bool(el.evaluate(CLICKABLE_JS))
    except Exception:
        return False


def resolve_url(url: str, cfg: dict) -> str:
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url) or url.startswith("about:"):
        return url
    # 不是網址就當成本機檔案（相對於設定檔所在資料夾），demo 用
    p = (Path(cfg["_path"]).parent / url).resolve()
    return p.as_uri()


def as_point(target):
    if isinstance(target, dict) and "x" in target and "y" in target:
        return float(target["x"]), float(target["y"])
    if isinstance(target, list) and len(target) == 2 and all(isinstance(n, (int, float)) for n in target):
        return float(target[0]), float(target[1])
    return None


def launch_browser(p, cfg: dict, headless: bool):
    b = cfg["browser"]
    opts = {"headless": headless, "slow_mo": b.get("slow_mo_ms") or 0}
    exe = os.environ.get("PUNCH_BROWSER_PATH") or b.get("executable_path")
    if exe:
        return p.chromium.launch(executable_path=exe, **opts)
    wanted = str(b.get("channel") or "msedge")
    order = [wanted] + [c for c in ("msedge", "chrome", "chromium") if c != wanted]
    errors = []
    for ch in order:
        try:
            br = p.chromium.launch(**opts) if ch == "chromium" else p.chromium.launch(channel=ch, **opts)
            if ch != wanted:
                log.info(f"（找不到 {wanted}，改用 {ch}）")
            return br
        except Exception as e:
            errors.append(f"  {ch}：{str(e).strip().splitlines()[0]}")
    raise RuntimeError("沒有可用的瀏覽器。請確認電腦有安裝 Microsoft Edge 或 Google Chrome。\n"
                       + "\n".join(errors))


class FlowRunner:
    def __init__(self, cfg: dict, context, variables: dict, test: bool):
        self.cfg = cfg
        self.ctx = context
        self.vars = variables
        self.test = test
        self.page = None
        self._own_tab = False
        context.on("page", self._on_new_page)
        self.page = context.new_page()

    # ── 視窗與對話框 ──
    def _on_new_page(self, page) -> None:
        page.on("dialog", self._on_dialog)
        if self._own_tab:
            return
        if self.page is not None and self.cfg.get("follow_new_window", True):
            log.info("    偵測到新視窗，之後的步驟改在新視窗執行")
            self.page = page

    def _on_dialog(self, dialog) -> None:
        msg = dialog.message.strip().replace("\n", " ")
        log.info(f"    網頁跳出對話框（{dialog.type}）：{msg}")
        d = self.cfg.get("dialogs") or {}
        try:
            if not d.get("auto_accept", True):
                dialog.dismiss()
            elif dialog.type == "prompt":
                dialog.accept(self.sub(str(d.get("prompt_value") or "")))
            else:
                dialog.accept()
        except Exception:
            pass

    def _current_page(self):
        if self.page is None or self.page.is_closed():
            alive = [p for p in self.ctx.pages if not p.is_closed()]
            if not alive:
                raise StepError("瀏覽器視窗都被關掉了")
            self.page = alive[-1]
        return self.page

    # ── 共用 ──
    def sub(self, s) -> str:
        return re.sub(r"\{(username|password2?|url|name|punch)\}",
                      lambda m: self.vars.get(m[1], ""), str(s))

    def scope(self, step):
        scope = self._current_page()
        frames = step.get("frame")
        if frames:
            for f in (frames if isinstance(frames, list) else [frames]):
                scope = scope.frame_locator(self.sub(f))
        return scope

    def locate(self, target, step, clickable=False):
        sel = self.sub(target)
        if step.get("frame"):
            loc = self.scope(step).locator(sel)
            first = loc.first
            first.wait_for(state="visible")
            if loc.count() > 1:
                log.info(f"    注意：「{target}」符合 {loc.count()} 個元素，使用第一個。若點錯請改用更精確的寫法")
            return first
        return self._find_in_frames(lambda fr: fr.locator(sel), str(target), clickable)

    def _find_in_frames(self, make, label: str, clickable: bool = False):
        """在主畫面和所有 frame 裡找第一個看得到的目標（舊系統常把欄位、按鈕放在 frame 裡）。
        要點擊時，同名的標題文字和按鈕並存（例如標題「登入」和按鈕「登入」），優先選按鈕。"""
        page = self._current_page()
        timeout = float(self.cfg["timeout_sec"])
        deadline = time.monotonic() + timeout
        while True:
            found = []
            for fr in page.frames:
                try:
                    loc = make(fr)
                    for k in range(min(loc.count(), 20)):
                        el = loc.nth(k)
                        if el.is_visible():
                            found.append(el)
                except Exception:
                    continue
            if found:
                if len(found) > 1 and clickable:
                    btns = [el for el in found if _is_clickable(el)]
                    if len(btns) == 1:
                        return btns[0]
                    if btns:
                        found = btns
                if len(found) > 1:
                    log.info(f"    注意：「{label}」符合 {len(found)} 個元素，使用第一個。若點錯請改用更精確的寫法")
                return found[0]
            if time.monotonic() > deadline:
                raise StepError(f"等了 {timeout:g} 秒還找不到「{label}」")
            page.wait_for_timeout(300)

    def screenshot(self, tag: str) -> Path | None:
        try:
            SHOT_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r'[\\/:*?"<>|\s]+', "_", tag)
            path = SHOT_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{safe}.png"
            self._current_page().screenshot(path=str(path), full_page=True)
            return path
        except Exception:
            return None

    # ── 執行流程 ──
    def run(self, steps: list) -> None:
        for i, step in enumerate(steps, 1):
            act = step_action(step, f"第 {i} 步")
            if isinstance(step.get(act), str) and step[act].strip() == PUNCH_TOKEN:
                which = self.vars.get("punch")
                buttons = self.cfg.get("punch_buttons") or {}
                if not which or which not in buttons:
                    raise StepError(f"第 {i} 步要按上班或下班，但這次沒有指定要按哪一個")
                note = step.get("note")
                step = dict(step)
                step[act] = buttons[which]
                step["note"] = f"{note}（{which}）" if note else f"按「{which}」"
            desc = describe(step, act)
            if self.test and step.get("skip_in_test"):
                log.info(f"  第 {i} 步：{desc}  →【測試模式，略過】")
                continue
            log.info(f"  第 {i} 步：{desc}")
            try:
                getattr(self, "do_" + act)(step[act], step)
            except Exception as e:
                reason = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
                if "Timeout" in type(e).__name__ or "Timeout" in reason:
                    reason = f"等了 {self.cfg['timeout_sec']} 秒還找不到或無法操作（{reason}）"
                if step.get("optional"):
                    log.info(f"    （選用步驟失敗，繼續）{reason}")
                    continue
                raise StepError(f"第 {i} 步「{desc}」失敗：{reason}") from None

    def _settle(self, page, ms: int = 5000) -> None:
        """等目前頁面載入、連線安靜下來（例如按登入後，等登入完成再開下一個網址）。"""
        for state, t in (("load", None), ("networkidle", ms)):
            try:
                page.wait_for_load_state(state, timeout=t)
            except Exception:
                pass

    def do_goto(self, url, step):
        target = resolve_url(self.sub(url), self.cfg)
        page = self._current_page()
        if page.url and not page.url.startswith("about:"):
            self._settle(page)
        if step.get("new_tab"):
            self._own_tab = True
            try:
                page = self.ctx.new_page()
            finally:
                self._own_tab = False
            self.page = page
            log.info("    （在新分頁開啟）")
        page.goto(target, wait_until="load")

    def _click_point(self, pt, double=False):
        """座標點擊沒辦法「等按鈕出現」，所以先等網頁載入、連線安靜下來，再多等一下。"""
        page = self._current_page()
        for state, ms in (("load", None), ("networkidle", 5000)):
            try:
                page.wait_for_load_state(state, timeout=ms)
            except Exception:
                pass
        delay = float(self.cfg.get("point_click_delay_sec") or 0)
        if delay > 0:
            page.wait_for_timeout(delay * 1000)
        if double:
            page.mouse.dblclick(*pt)
        else:
            page.mouse.click(*pt)

    def do_click(self, target, step):
        pt = as_point(target)
        if pt:
            self._click_point(pt)
        else:
            self.locate(target, step, clickable=True).click()

    def do_dblclick(self, target, step):
        pt = as_point(target)
        if pt:
            self._click_point(pt, double=True)
        else:
            self.locate(target, step, clickable=True).dblclick()

    def do_fill(self, target, step):
        value = self.sub(step.get("value", ""))
        pt = as_point(target)
        if pt:
            self._click_point(pt)
            kb = self._current_page().keyboard
            kb.press("Control+A")
            kb.type(value)
        else:
            self.locate(target, step).fill(value)

    def do_type(self, target, step):
        """逐字輸入（有些舊系統要真的「打字」才會觸發檢查）。"""
        value = self.sub(step.get("value", ""))
        pt = as_point(target)
        if pt:
            self._click_point(pt)
        else:
            loc = self.locate(target, step)
            loc.click()
            loc.fill("")
        self._current_page().keyboard.type(value, delay=60)

    def do_press(self, key, step):
        if step.get("on"):
            self.locate(step["on"], step).press(str(key))
        else:
            self._current_page().keyboard.press(str(key))

    def do_select(self, target, step):
        value = self.sub(step.get("value", ""))
        loc = self.locate(target, step)
        try:
            loc.select_option(label=value, timeout=3000)
        except Exception:
            loc.select_option(value=value)

    def do_check(self, target, step):
        self.locate(target, step).check()

    def do_wait(self, seconds, step):
        self._current_page().wait_for_timeout(float(seconds) * 1000)

    def do_wait_for(self, target, step):
        self.locate(target, step)

    def do_expect_text(self, text, step):
        t = self.sub(text)
        if step.get("frame"):
            self.scope(step).get_by_text(t).first.wait_for(state="visible")
        else:
            self._find_in_frames(lambda fr: fr.get_by_text(t), t)

    def do_switch_window(self, which, step):
        pages = [p for p in self.ctx.pages if not p.is_closed()]
        w = str(which).strip()
        if w in ("last", "最後", "最新"):
            self.page = pages[-1]
        elif w in ("first", "第一個", "主視窗"):
            self.page = pages[0]
        elif w.isdigit():
            self.page = pages[int(w) - 1]
        else:
            for p in pages:
                if w in (p.title() or ""):
                    self.page = p
                    break
            else:
                raise StepError(f"找不到標題含「{w}」的視窗")
        self.page.bring_to_front()

    def do_screenshot(self, name, step):
        path = self.screenshot(str(name))
        if path:
            log.info(f"    已截圖：{path}")


def describe(step: dict, act: str) -> str:
    """把一個步驟轉成可讀的中文說明（密碼只會顯示成 {password}，不會露出實際內容）。"""
    note = step.get("note")
    target = step[act]
    if as_point(target):
        pt = as_point(target)
        tgt = f"座標({pt[0]:g}, {pt[1]:g})"
    else:
        tgt = str(target)
    names = {"goto": "開啟", "fill": "輸入", "type": "逐字輸入", "click": "點擊", "dblclick": "雙擊",
             "press": "按鍵", "select": "下拉選單", "check": "勾選", "wait": "等待",
             "wait_for": "等待出現", "expect_text": "確認畫面有文字", "switch_window": "切換視窗",
             "screenshot": "截圖"}
    text = f"{names[act]} {tgt}"
    if act == "wait":
        text = f"等待 {target} 秒"
    if act in ("fill", "type", "select"):
        v = str(step.get("value", ""))
        text += f" ← {v if '{' in v or act == 'select' else '（已設定的文字）'}"
    if note:
        text = f"{note}：{text}"
    return text


def run_flow(cfg: dict, flow: str, label: str, test: bool = False, headless: bool | None = None,
             punch: str | None = None) -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.info("缺少 playwright 套件，請先執行：python -m pip install -r requirements.txt")
        return False

    steps = cfg["flows"][flow]
    variables = {
        "username": str(cfg.get("username") or ""),
        "password": get_secret(cfg, "password"),
        "url": str(cfg.get("url") or ""),
        "name": label,
        "punch": punch or "",
    }
    variables["password2"] = get_secret(cfg, "password2") or variables["password"]
    used = json.dumps(steps, ensure_ascii=False, default=str)
    if "{password" in used and not variables["password"]:
        raise ConfigError("尚未設定密碼：請執行「設定密碼.bat」（python punch.py set-password），"
                          "或在 config.yaml 的 password 填入。")
    if "{url}" in used and not variables["url"]:
        raise ConfigError("config.yaml 的 url（人事系統網址）還沒填。")
    if PUNCH_TOKEN in used and not punch:
        if not test:
            raise ConfigError("這次沒有指定要按上班還是下班。")
        variables["punch"] = next(iter(cfg["punch_buttons"]))  # 測試模式最後一步不會按，先選第一個

    if headless is None:
        headless = bool(cfg["browser"].get("headless"))
    b = cfg["browser"]
    which = f"，按「{variables['punch']}」" if PUNCH_TOKEN in used else ""
    log.info(f"▶ 開始：{label}（流程「{flow}」{which}{'，測試模式' if test else ''}）")
    with sync_playwright() as p:
        browser = launch_browser(p, cfg, headless)
        try:
            context = browser.new_context(
                viewport={"width": int(b["width"]), "height": int(b["height"])},
                ignore_https_errors=bool(cfg.get("ignore_https_errors", True)),
                locale="zh-TW",
            )
            context.set_default_timeout(float(cfg["timeout_sec"]) * 1000)
            runner = FlowRunner(cfg, context, variables, test)
            try:
                runner.run(steps)
            except Exception as e:
                shot = runner.screenshot(f"{label}_失敗")
                log.info(f"✖ 失敗：{e}")
                if shot:
                    log.info(f"  失敗畫面截圖：{shot}")
                if not headless:
                    runner._current_page().wait_for_timeout(3000)
                return False
            shot = runner.screenshot(f"{label}_{'測試' if test else '完成'}")
            log.info(f"✔ 完成：{label}" + (f"（截圖：{shot}）" if shot else ""))
            keep = float(cfg.get("keep_open_sec") or 0)
            if keep > 0 and not headless:
                runner._current_page().wait_for_timeout(keep * 1000)
            return True
        finally:
            try:
                browser.close()
            except Exception:
                pass


def run_with_retries(cfg: dict, flow: str, label: str, test: bool = False,
                     headless: bool | None = None, block_notify: bool = False,
                     punch: str | None = None) -> bool:
    tries = 1 + max(0, int(cfg.get("retries") or 0))
    for n in range(1, tries + 1):
        if n > 1:
            wait = int(cfg.get("retry_wait_sec") or 0)
            log.info(f"  {wait} 秒後重試（第 {n}/{tries} 次）…")
            time.sleep(wait)
        try:
            ok = run_flow(cfg, flow, label, test, headless, punch)
        except ConfigError as e:
            # 設定問題重試也沒用，直接結束
            log.info(f"✖ {e}")
            if not test and (cfg.get("notify") or {}).get("on_failure", True):
                notify("打卡失敗", f"{label} 沒有執行，請手動打卡！\n原因：{e}", block_notify)
            return False
        except Exception as e:
            log.info(f"✖ 執行時發生錯誤：{e}")
            ok = False
        if ok:
            if (cfg.get("notify") or {}).get("on_success") and not test:
                notify("打卡完成", f"{label} 已完成（{datetime.now():%H:%M}）", block_notify)
            return True
    if not test and (cfg.get("notify") or {}).get("on_failure", True):
        notify("打卡失敗", f"{label} 試了 {tries} 次都失敗，請手動打卡！\n"
                          f"詳細原因與截圖在 logs 資料夾。", block_notify)
    return False


# ───────────────────────── 常駐排程 ─────────────────────────

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    cutoff = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d")
    state = {k: v for k, v in state.items() if k[:10] >= cutoff}
    LOG_DIR.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def prune_screenshots(days: int = 60) -> None:
    if not SHOT_DIR.exists():
        return
    cutoff = time.time() - days * 86400
    for f in SHOT_DIR.glob("*.png"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except Exception:
            pass


def print_upcoming(cfg: dict, n: int = 5, days: int = 31) -> None:
    now = datetime.now()
    jobs = expand_jobs(cfg, now, now + timedelta(days=days))[:n]
    if not jobs:
        log.info(f"  （未來 {days} 天沒有排程）")
    for j in jobs:
        log.info(f"  • {j.label()}")


def cmd_daemon(cfg_path: Path) -> int:
    try:
        lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lock.bind(("127.0.0.1", DAEMON_LOCK_PORT))
    except OSError:
        log.info("排程已經在另一個視窗執行中，不必再開一次（避免重複打卡）。")
        return 1

    cfg = load_config(cfg_path)
    mtime = cfg_path.stat().st_mtime
    started = datetime.now()
    state = load_state()
    prune_screenshots()
    log.info("═══ 自動打卡排程已啟動（這個視窗請保持開著，可縮小；關掉就不會打卡）═══")
    log.info("接下來的排程：")
    print_upcoming(cfg)

    while True:
        # 設定檔有改就重新載入，不用重開
        try:
            m = cfg_path.stat().st_mtime
            if m != mtime:
                mtime = m
                cfg = load_config(cfg_path)
                log.info("設定檔已更新並重新載入。接下來的排程：")
                print_upcoming(cfg)
        except ConfigError as e:
            log.info(f"設定檔有錯，暫時沿用修改前的設定：{e}")
        except Exception as e:
            log.info(f"讀取設定檔失敗：{e}")

        now = datetime.now()
        grace = timedelta(minutes=max(1.0, float(cfg.get("missed_grace_min") or 0)))
        try:
            # 電腦睡眠、關機而錯過太久的排程：不補打，但提醒
            for job in expand_jobs(cfg, max(started, now - timedelta(days=2)), now - grace - timedelta(seconds=1)):
                if job.key not in state:
                    state[job.key] = {"status": "missed", "at": now.isoformat(timespec="seconds")}
                    save_state(state)
                    log.info(f"⚠ 錯過排程：{job.label()}（電腦可能在睡眠或關機），請確認是否需要手動打卡")
                    if (cfg.get("notify") or {}).get("on_missed", True):
                        notify("錯過打卡時間", f"{job.label()} 沒有執行（電腦可能在睡眠），請手動打卡！")

            due = [j for j in expand_jobs(cfg, now - grace, now) if j.key not in state]
            for job in due:
                state[job.key] = {"status": "running", "at": datetime.now().isoformat(timespec="seconds")}
                save_state(state)
                ok = run_with_retries(cfg, job.flow, job.name, punch=job.punch)
                state[job.key] = {"status": "ok" if ok else "failed",
                                  "at": datetime.now().isoformat(timespec="seconds")}
                save_state(state)
                prune_screenshots()
                upcoming = expand_jobs(cfg, datetime.now(), datetime.now() + timedelta(days=31))
                if upcoming:
                    log.info(f"下一次：{upcoming[0].label()}")
        except ConfigError as e:
            log.info(f"排程設定有錯：{e}")

        # 睡到下一個排程（最多 20 秒醒來檢查一次）
        upcoming = expand_jobs(cfg, datetime.now(), datetime.now() + timedelta(days=1))
        secs = 20.0
        if upcoming:
            secs = min(secs, max(0.5, (upcoming[0].when - datetime.now()).total_seconds()))
        time.sleep(secs)


# ───────────────────────── 找位置（pick） ─────────────────────────

PICK_JS = r"""
(() => {
  if (window.__punchPickInstalled) return;
  window.__punchPickInstalled = true;
  const esc = (s) => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const uniq = (sel, el) => { try { const n = document.querySelectorAll(sel); return n.length === 1 && n[0] === el; } catch (e) { return false; } };
  const cssPath = (el) => {
    const parts = [];
    while (el && el.nodeType === 1 && el !== document.documentElement) {
      if (el.id && uniq('#' + CSS.escape(el.id), el)) { parts.unshift('#' + CSS.escape(el.id)); break; }
      let part = el.tagName.toLowerCase();
      const sibs = el.parentElement ? Array.from(el.parentElement.children).filter(s => s.tagName === el.tagName) : [];
      if (sibs.length > 1) part += ':nth-of-type(' + (sibs.indexOf(el) + 1) + ')';
      parts.unshift(part);
      el = el.parentElement;
    }
    return parts.join(' > ');
  };
  const suggest = (el) => {
    const tag = el.tagName.toLowerCase();
    if (el.id && uniq('#' + CSS.escape(el.id), el)) return '#' + CSS.escape(el.id);
    const name = el.getAttribute('name');
    if (name) { const s = tag + '[name="' + esc(name) + '"]'; if (uniq(s, el)) return s; }
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && ['submit', 'button', 'reset'].includes(type) && el.value) {
      const s = 'input[value="' + esc(el.value) + '"]'; if (uniq(s, el)) return s;
    }
    const text = (el.innerText || '').trim();
    if (text && text.length <= 30 && !/\n/.test(text)) return 'text="' + esc(text) + '"';
    const title = el.getAttribute('title');
    if (title) { const s = tag + '[title="' + esc(title) + '"]'; if (uniq(s, el)) return s; }
    return cssPath(el);
  };
  const onPick = (e, rightClick) => {
    if (rightClick) e.preventDefault();
    let el = e.target;
    const c = el.closest && el.closest('button,a,input,select,textarea,label,[onclick],[role=button],[role=link]');
    if (c) el = c;
    let x = e.clientX, y = e.clientY, w = window, cross = false;
    const frames = [];
    try {
      while (w !== w.top) {
        const fe = w.frameElement;
        const r = fe.getBoundingClientRect();
        x += r.left; y += r.top;
        frames.unshift(fe.id ? '#' + CSS.escape(fe.id)
          : (fe.getAttribute('name') ? fe.tagName.toLowerCase() + '[name="' + esc(fe.getAttribute('name')) + '"]'
          : fe.tagName.toLowerCase()));
        w = w.parent;
      }
    } catch (err) { cross = true; }
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || 'text').toLowerCase();
    const isInput = (tag === 'input' && !['submit', 'button', 'reset', 'checkbox', 'radio', 'image', 'file'].includes(type)) || tag === 'textarea';
    const label = (el.innerText || el.value || el.getAttribute('placeholder') || '').trim().replace(/\s+/g, ' ').slice(0, 30);
    try {
      window.__punchPick({ x: Math.round(x), y: Math.round(y), selector: suggest(el), frames, cross,
                           isInput, isPassword: type === 'password', isSelect: tag === 'select', tag, label,
                           rightClick });
    } catch (err) {}
  };
  // 左鍵：記錄並照常點下去；右鍵：只記錄位置，不會真的按（用在最後的「確定」）
  document.addEventListener('click', (e) => onPick(e, false), true);
  document.addEventListener('contextmenu', (e) => onPick(e, true), true);
})();
"""


def yq(s: str) -> str:
    """YAML 單引號字串。"""
    return "'" + str(s).replace("'", "''") + "'"


def format_pick(n: int, info: dict) -> str:
    """把點擊位置轉成可以直接貼進 config.yaml 的寫法。"""
    act = "select" if info.get("isSelect") else ("fill" if info.get("isInput") else "click")
    value_line = "      value: " + ("'{password}'" if info.get("isPassword") else "'{username}'")
    how = "右鍵，只記錄未按下" if info.get("rightClick") else "點擊"
    lines = [f"── 第 {n} 次{how}：<{info.get('tag')}> {info.get('label') or ''}"]
    lines.append("   寫法 A（建議，畫面改版也比較不會跑掉）：")
    lines.append(f"    - {act}: {yq(info['selector'])}")
    fr = info.get("frames") or []
    if fr:
        lines.append("      frame: " + (yq(fr[0]) if len(fr) == 1 else "[" + ", ".join(yq(f) for f in fr) + "]"))
    if act == "fill":
        lines.append(value_line)
    if act == "select":
        lines.append("      value: '選項文字'")
    lines.append("   寫法 B（座標）：")
    lines.append(f"    - {'fill' if act == 'fill' else 'click'}: {{x: {info['x']}, y: {info['y']}}}")
    if act == "fill":
        lines.append(value_line)
    if info.get("cross"):
        lines.append("   （此位置在跨網域的 iframe 內，座標可能不準，建議用寫法 A 並加上 frame）")
    return "\n".join(lines)


def format_url(url: str) -> str:
    return "\n".join([
        f"── 換頁，目前網址：{url}",
        "   這一頁若是指定網址，寫法：",
        f"    - goto: {yq(url)}",
    ])


def cmd_pick(cfg: dict, url: str | None) -> int:
    from playwright.sync_api import sync_playwright

    target = url or str(cfg.get("url") or "")
    if not target:
        log.info("請先在 config.yaml 填 url，或執行：python punch.py pick --url 網址")
        return 1
    out_file = LOG_DIR / "pick.txt"
    LOG_DIR.mkdir(exist_ok=True)
    counter = {"n": 0}

    def emit(text: str) -> None:
        print(text, flush=True)
        with out_file.open("a", encoding="utf-8") as f:
            f.write(text + "\n")

    def on_pick(source, info):
        counter["n"] += 1
        emit(format_pick(counter["n"], info))

    last_url = {"u": ""}

    def on_nav(frame):
        """換頁時顯示目前網址，指定網址可以直接複製。"""
        try:
            if frame.parent_frame is not None:
                return
            url = frame.url
        except Exception:
            return
        if not url or url.startswith("about:") or url == last_url["u"]:
            return
        last_url["u"] = url
        emit(format_url(url))

    b = cfg["browser"]
    with out_file.open("a", encoding="utf-8") as f:
        f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S}  {target} =====\n")
    print("瀏覽器開啟後，照平常打卡的順序操作（登入、進入指定網址、輸入密碼…）。")
    print("每點一下，這裡會顯示那個位置在 config.yaml 的寫法；每換一頁，會顯示目前網址。")
    print("⚠ 最後的「上班」「下班」按鈕請用【滑鼠右鍵】點：只記錄位置，不會真的按下，避免多打一次卡。")
    print(f"全部紀錄也會存到 {out_file}")
    print("操作完把瀏覽器視窗關掉即可結束。\n")
    with sync_playwright() as p:
        browser = launch_browser(p, cfg, headless=False)
        context = browser.new_context(
            viewport={"width": int(b["width"]), "height": int(b["height"])},
            ignore_https_errors=bool(cfg.get("ignore_https_errors", True)),
            locale="zh-TW",
        )
        context.expose_binding("__punchPick", on_pick)
        context.add_init_script(PICK_JS)
        context.on("page", lambda pg: pg.on("framenavigated", on_nav))
        page = context.new_page()
        page.goto(resolve_url(target, cfg))
        try:
            while True:
                alive = [pg for pg in context.pages if not pg.is_closed()]
                if not alive:
                    break
                try:
                    alive[-1].wait_for_timeout(300)
                except Exception:
                    pass
        except KeyboardInterrupt:
            pass
        try:
            browser.close()
        except Exception:
            pass
    return 0


# ───────────────────────── 其他指令 ─────────────────────────

# ───────────────────────── 測試網址（check-urls） ─────────────────────────

PROBE_JS = """() => ({
  pwd: Array.from(document.querySelectorAll('input[type=password]')).filter(e => e.offsetParent !== null).length,
  java: document.querySelectorAll('applet, object[type*=java], embed[type*=java], object[classid*=java]').length,
  text: (document.body ? document.body.innerText : '').trim().replace(/\\s+/g, ' ').slice(0, 60)
})"""


def flow_urls(cfg: dict) -> list[str]:
    """流程裡 goto 的網址（人事系統首頁 {url} 除外）。"""
    urls: list[str] = []
    for steps in cfg["flows"].values():
        for st in steps:
            if isinstance(st, dict) and "goto" in st:
                u = str(st["goto"]).strip()
                if "{url}" not in u and u not in urls:
                    urls.append(u)
    return urls


def probe_url(page, url: str, cfg: dict, tag: str) -> dict:
    """開啟網址，記錄結果並截圖。"""
    info: dict = {"url": url}
    try:
        resp = page.goto(resolve_url(url, cfg), wait_until="load")
        info["status"] = resp.status if resp else None
    except Exception as e:
        msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        if "Download is starting" in msg:
            info["download"] = True
        else:
            info["error"] = msg
        return info
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    info["final"] = page.url
    try:
        info["title"] = page.title()
    except Exception:
        info["title"] = ""
    info.update(pwd=0, java=0, text="")
    for fr in page.frames:  # 舊系統常用 frame，每個 frame 都要看
        try:
            r = fr.evaluate(PROBE_JS)
        except Exception:
            continue
        info["pwd"] += r["pwd"]
        info["java"] += r["java"]
        if not info["text"] and r["text"]:
            info["text"] = r["text"]
    try:
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SHOT_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{tag}.png"
        page.screenshot(path=str(path), full_page=True)
        info["shot"] = str(path)
    except Exception:
        pass
    return info


def describe_probe(info: dict, logged_in: bool) -> str:
    if info.get("download"):
        return "✖ 開啟後會下載檔案（可能是 Java 程式），工具無法操作這種頁面"
    if info.get("error"):
        return f"✖ 打不開：{info['error']}"
    status = info.get("status")
    if status and status >= 400:
        return f"✖ 伺服器回應錯誤 {status}"
    head = ""
    if info.get("java"):
        head = "⚠ 頁面含 Java 元件，裡面的按鈕工具可能點不到。"
    if info.get("pwd"):
        if logged_in:
            return head + "⚠ 畫面上有密碼欄：可能被要求重新登入，也可能是頁面本身的確認密碼欄，請看截圖判斷"
        return head + "畫面上有密碼欄（應該是要求登入）"
    return head + ("✔ 成功開啟" if logged_in else "未登入也能直接開啟")


def cmd_check_urls(cfg: dict, urls: list[str], login_fn=None) -> int:
    """在「未登入」與「登入後」兩種情況下直接開啟網址，判斷能否用 goto。"""
    from playwright.sync_api import sync_playwright

    urls = urls or flow_urls(cfg)
    if not urls:
        print("沒有要測試的網址。請在 config.yaml 的流程裡用 - goto: '網址' 寫好指定網址，")
        print("或執行：python punch.py check-urls \"網址1\" \"網址2\"")
        return 1
    login_url = str(cfg.get("url") or "").strip() or urls[0]
    report: list[str] = []

    def out(line: str = "") -> None:
        print(line, flush=True)
        report.append(line)

    out(f"═══ 測試網址 {datetime.now():%Y-%m-%d %H:%M} ═══")
    for i, u in enumerate(urls, 1):
        out(f"網址 {i}：{u}")
    b = cfg["browser"]
    results: dict = {}
    with sync_playwright() as p:
        browser = launch_browser(p, cfg, headless=False)
        opts = dict(viewport={"width": int(b["width"]), "height": int(b["height"])},
                    ignore_https_errors=bool(cfg.get("ignore_https_errors", True)), locale="zh-TW")
        # 1. 未登入，直接開啟
        out("\n【1/2】未登入，直接開啟…")
        ctx = browser.new_context(**opts)
        ctx.set_default_timeout(float(cfg["timeout_sec"]) * 1000)
        page = ctx.new_page()
        for i, u in enumerate(urls, 1):
            results[("before", i)] = probe_url(page, u, cfg, f"測試網址{i}_未登入")
        ctx.close()
        # 2. 登入後開啟
        out("\n【2/2】請在開啟的瀏覽器登入人事系統…")
        ctx = browser.new_context(**opts)
        ctx.set_default_timeout(float(cfg["timeout_sec"]) * 1000)
        page = ctx.new_page()
        try:
            page.goto(resolve_url(login_url, cfg))
        except Exception as e:
            out(f"  開啟登入頁失敗：{str(e).splitlines()[0]}")
        if login_fn:
            login_fn(page)
        else:
            input("  登入完成、看到人事系統主畫面後，回到這個黑色視窗按 Enter 繼續…")
        for i, u in enumerate(urls, 1):
            results[("after", i)] = probe_url(page, u, cfg, f"測試網址{i}_登入後")
        ctx.close()
        browser.close()

    out("\n═══ 結果 ═══")
    verdicts = []
    for i, u in enumerate(urls, 1):
        before, after = results[("before", i)], results[("after", i)]
        out(f"\n網址 {i}" + (f"（{after.get('title')}）" if after.get("title") else ""))
        out(f"  未登入：{describe_probe(before, False)}")
        out(f"  登入後：{describe_probe(after, True)}")
        if after.get("final") and after["final"] != resolve_url(u, cfg):
            out(f"  （開啟後被轉到：{after['final']}）")
        if after.get("text"):
            out(f"  畫面文字開頭：{after['text']}")
        if after.get("shot"):
            out(f"  截圖：{after['shot']}")
        ok = not (after.get("download") or after.get("error") or after.get("pwd") or after.get("java")
                  or (after.get("status") or 0) >= 400)
        verdicts.append(ok)
    out("\n═══ 判斷 ═══")
    if all(verdicts):
        out("✔ 每個網址登入後都能直接開啟，可以用 - goto: 寫進流程。請再打開截圖確認畫面正確。")
    else:
        out("⚠ 有網址登入後無法直接開啟或需要確認（見上方 ⚠ / ✖），請看截圖；")
        out("  無法直接開啟的那一步，改用「找位置.bat」查出按鈕寫法，用 - click: 點進去。")
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / "check_urls.txt").open("a", encoding="utf-8") as f:
        f.write("\n".join(report) + "\n\n")
    print(f"\n結果也存在 {LOG_DIR / 'check_urls.txt'}")
    return 0 if all(verdicts) else 2


def cmd_init(cfg_path: Path) -> int:
    example = BASE_DIR / "config.example.yaml"
    if cfg_path.exists():
        print(f"設定檔已存在：{cfg_path}（不會覆蓋）")
    else:
        shutil.copyfile(example, cfg_path)
        print(f"已建立設定檔：{cfg_path}")
    print("\n接下來：")
    print("  1. 用記事本打開 config.yaml，填入人事系統網址 url 與帳號 username")
    print("  2. 雙擊「設定密碼.bat」把密碼存進 Windows 認證管理員")
    print("  3. 雙擊「找位置.bat」，照平常打卡的順序點一遍，把顯示的寫法貼進 config.yaml 的 flows")
    print("  4. 雙擊「測試打卡.bat」確認流程正確（不會按最後的確定）")
    print("  5. 在 config.yaml 設定 schedules，然後雙擊「啟動排程.bat」")
    return 0


def cmd_set_password(cfg: dict) -> int:
    import getpass

    kr = _keyring()
    if kr is None:
        print("沒有安裝 keyring 套件，無法存進認證管理員。請執行：python -m pip install keyring")
        print("或改在 config.yaml 的 password 直接填寫（較不安全）。")
        return 1
    user = str(cfg.get("username") or "").strip()
    if not user:
        print("請先在 config.yaml 填好 username（帳號），密碼會跟帳號綁在一起存。")
        return 1
    print(f"帳號：{user}")
    pw = getpass.getpass("請輸入密碼（輸入時畫面不會顯示，打完按 Enter）：")
    if not pw:
        print("沒有輸入，取消。")
        return 1
    if getpass.getpass("再輸入一次確認：") != pw:
        print("兩次輸入不一樣，請重新執行。")
        return 1
    try:
        kr.set_password(KEYRING_SERVICE, user, pw)
    except Exception as e:
        print(f"儲存失敗：{e}\n可改在 config.yaml 的 password 直接填寫。")
        return 1
    print("✔ 密碼已存進 Windows 認證管理員。")
    pw2 = getpass.getpass("打卡頁密碼欄要輸入的密碼若跟登入密碼「不同」，請輸入；相同的話直接按 Enter 跳過：")
    if pw2:
        if getpass.getpass("再輸入一次確認：") != pw2:
            print("兩次輸入不一樣，第二組密碼沒有儲存。")
            return 1
        kr.set_password(KEYRING_SERVICE, user + "#2", pw2)
        print("✔ 第二組密碼已儲存。請把 config.yaml 流程裡密碼欄那一步的 value 改成 '{password2}'。")
    return 0


def ask_punch(cfg: dict) -> str | None:
    keys = list(cfg["punch_buttons"])
    print("這次要按哪一個？")
    for i, k in enumerate(keys, 1):
        print(f"  {i}. {k}")
    try:
        ans = input("請輸入號碼後按 Enter：").strip()
    except EOFError:
        return None
    try:
        return resolve_punch(cfg, ans)
    except ConfigError as e:
        print(e)
        return None


def cmd_next(cfg: dict, days: int) -> int:
    now = datetime.now()
    jobs = expand_jobs(cfg, now, now + timedelta(days=days))
    print(f"未來 {days} 天共 {len(jobs)} 次打卡：")
    for j in jobs:
        print(f"  • {j.label()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    ap = argparse.ArgumentParser(prog="punch.py", description="上下班自動打卡工具")
    ap.add_argument("--config", default=str(default_config_path()), help="設定檔路徑（預設 config.yaml）")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init", help="建立 config.yaml")
    r = sub.add_parser("run", help="立即執行一次打卡")
    r.add_argument("--flow", help="要執行的流程名稱（預設第一個）")
    r.add_argument("--punch", help="按上班或下班：上班／下班，也可寫 in／out 或 1／2")
    r.add_argument("--name", default=None, help="這次執行的名稱（記錄用）")
    r.add_argument("--test", action="store_true", help="測試模式：skip_in_test 的步驟不執行")
    g = r.add_mutually_exclusive_group()
    g.add_argument("--headless", action="store_true", help="背景執行，不顯示瀏覽器")
    g.add_argument("--show", action="store_true", help="顯示瀏覽器")
    r.add_argument("--no-retry", action="store_true", help="失敗不重試")
    sub.add_parser("daemon", help="常駐，依排程自動打卡")
    n = sub.add_parser("next", help="列出接下來的排程")
    n.add_argument("--days", type=int, default=14)
    pk = sub.add_parser("pick", help="開啟網頁，點哪裡就顯示該位置的寫法")
    pk.add_argument("--url", help="要開啟的網址（預設 config.yaml 的 url）")
    sub.add_parser("set-password", help="把密碼存進 Windows 認證管理員")
    cu = sub.add_parser("check-urls", help="測試指定網址能否在登入後直接開啟")
    cu.add_argument("urls", nargs="*", help="要測試的網址（預設：流程裡 goto 的網址）")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).resolve()
    if args.cmd is None:
        ap.print_help()
        return 0
    if args.cmd == "init":
        return cmd_init(cfg_path)
    try:
        cfg = load_config(cfg_path)
        if args.cmd == "run":
            flow = args.flow or first_flow(cfg)
            if flow not in cfg["flows"]:
                log.info(f"沒有名為「{flow}」的流程。目前有：{', '.join(cfg['flows'])}")
                return 1
            if args.no_retry or args.test:
                cfg["retries"] = 0
            headless = True if args.headless else (False if args.show else None)
            punch = resolve_punch(cfg, args.punch)
            if punch is None and flow_uses_punch(cfg, flow) and not args.test:
                punch = ask_punch(cfg)
                if punch is None:
                    log.info("沒有選擇上班或下班，取消。")
                    return 1
            label = args.name or ("測試" if args.test else (f"{punch}打卡" if punch else "手動打卡"))
            ok = run_with_retries(cfg, flow, label, test=args.test, headless=headless,
                                  block_notify=True, punch=punch)
            return 0 if ok else 2
        if args.cmd == "daemon":
            return cmd_daemon(cfg_path)
        if args.cmd == "next":
            return cmd_next(cfg, args.days)
        if args.cmd == "pick":
            return cmd_pick(cfg, args.url)
        if args.cmd == "check-urls":
            return cmd_check_urls(cfg, args.urls)
        if args.cmd == "set-password":
            return cmd_set_password(cfg)
    except ConfigError as e:
        log.info(f"設定檔問題：{e}")
        return 1
    except KeyboardInterrupt:
        log.info("已停止。")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
