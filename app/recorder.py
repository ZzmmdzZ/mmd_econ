import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from playwright.async_api import async_playwright

RECORDINGS_ROOT = Path(os.getenv("RECORDINGS_DIR", "/app/recordings"))
SESSIONS_META_FILE = RECORDINGS_ROOT / "sessions.json"

VIDEO_WIDTH = int(os.getenv("VIDEO_WIDTH", "1280"))
VIDEO_HEIGHT = int(os.getenv("VIDEO_HEIGHT", "720"))
VIDEO_FPS = int(os.getenv("VIDEO_FPS", "15"))
DEFAULT_SEGMENT_SECONDS = int(os.getenv("DEFAULT_SEGMENT_SECONDS", "3600"))


@dataclass
class ActiveRuntime:
    display_num: int
    sink_name: str
    sink_module_id: Optional[str] = None
    xvfb_proc: Optional[subprocess.Popen] = None
    ffmpeg_proc: Optional[subprocess.Popen] = None
    playwright_obj: Optional[object] = None
    browser: Optional[object] = None
    page: Optional[object] = None
    monitor_task: Optional[asyncio.Task] = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)


class SkyroomRecorderManager:
    def __init__(self) -> None:
        RECORDINGS_ROOT.mkdir(parents=True, exist_ok=True)
        self.sessions: Dict[str, dict] = self._load_metadata()
        self.runtimes: Dict[str, ActiveRuntime] = {}
        self._lock = asyncio.Lock()
        self._next_display = 99

        # اگر کانتینر وسط ضبط ری‌استارت شده باشد، وضعیت جلسات نیمه‌کاره را اصلاح می‌کنیم
        changed = False
        for s in self.sessions.values():
            if s.get("status") in ("starting", "recording", "stopping"):
                s["status"] = "stopped"
                s["stopped_at"] = s.get("stopped_at") or datetime.now().isoformat()
                s["status_message"] = "متوقف شده (ری‌استارت سرور)"
                changed = True
        if changed:
            self._save_metadata()

    def _load_metadata(self) -> Dict[str, dict]:
        if SESSIONS_META_FILE.exists():
            try:
                return json.loads(SESSIONS_META_FILE.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_metadata(self) -> None:
        tmp = SESSIONS_META_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.sessions, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(SESSIONS_META_FILE)

    def _allocate_display(self) -> int:
        used = {rt.display_num for rt in self.runtimes.values()}
        d = self._next_display
        while d in used or Path(f"/tmp/.X{d}-lock").exists():
            d += 1
            if d > 250:
                d = 99
        self._next_display = d + 1 if d < 250 else 99
        return d

    def _create_pulse_sink(self, sink_name: str) -> Optional[str]:
        res = subprocess.run(
            [
                "pactl",
                "load-module",
                "module-null-sink",
                f"sink_name={sink_name}",
                f"sink_properties=device.description={sink_name}",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return res.stdout.strip()
        return None

    def _remove_pulse_sink(self, module_id: Optional[str]) -> None:
        if not module_id:
            return
        subprocess.run(
            ["pactl", "unload-module", str(module_id)],
            capture_output=True,
            text=True,
        )

    def _remux_mkv_to_mp4(self, mkv_path: Path) -> Optional[Path]:
        """تبدیل سریع و بدون افت کیفیت MKV به MP4 (فقط کپی استریم)."""
        if not mkv_path.exists() or mkv_path.stat().st_size < 1024:
            return None
        mp4_path = mkv_path.with_suffix(".mp4")
        tmp_mp4 = mkv_path.with_suffix(".tmp.mp4")
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(mkv_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and tmp_mp4.exists() and tmp_mp4.stat().st_size > 0:
            tmp_mp4.replace(mp4_path)
            try:
                mkv_path.unlink()
            except OSError:
                pass
            return mp4_path
        if tmp_mp4.exists():
            try:
                tmp_mp4.unlink()
            except OSError:
                pass
        return None

    def _list_session_files(self, session_id: str, is_active: bool) -> List[dict]:
        session_dir = RECORDINGS_ROOT / session_id
        if not session_dir.exists():
            return []

        video_files = sorted(
            [
                p
                for p in session_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".mp4", ".mkv") and not p.name.endswith(".tmp.mp4")
            ],
            key=lambda p: p.name,
        )

        # اگر ضبط فعال است، آخرین فایل mkv هنوز در حال نوشتن است
        last_mkv = None
        if is_active:
            mkvs = [p for p in video_files if p.suffix.lower() == ".mkv"]
            if mkvs:
                last_mkv = mkvs[-1].name

        result = []
        for idx, f in enumerate(video_files, start=1):
            stat = f.stat()
            in_progress = is_active and (f.name == last_mkv)
            result.append(
                {
                    "part_number": idx,
                    "filename": f.name,
                    "size_bytes": stat.st_size,
                    "size_mb": round(stat.st_size / (1024 * 1024), 2),
                    "in_progress": in_progress,
                    "download_url": f"/api/files/{session_id}/{f.name}",
                }
            )
        return result

    def get_sessions(self) -> List[dict]:
        items = []
        for sid, meta in self.sessions.items():
            is_active = sid in self.runtimes and meta.get("status") in ("starting", "recording")
            entry = dict(meta)
            entry["files"] = self._list_session_files(sid, is_active=is_active)
            entry["has_preview"] = (RECORDINGS_ROOT / sid / "preview.jpg").exists()
            items.append(entry)
        items.sort(key=lambda x: x.get("started_at", ""), reverse=True)
        return items

    async def start_session(
        self,
        url: str,
        title: str = "",
        guest_name: str = "مهمان",
        segment_minutes: int = 60,
    ) -> dict:
        url = url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            url = "https://" + url

        segment_seconds = max(60, int(segment_minutes) * 60)
        session_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        session_dir = RECORDINGS_ROOT / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        async with self._lock:
            display_num = self._allocate_display()
            sink_name = f"skyroom_{session_id}"
            rt = ActiveRuntime(display_num=display_num, sink_name=sink_name)
            self.runtimes[session_id] = rt

            meta = {
                "id": session_id,
                "title": title.strip() or f"کلاس اسکایروم ({datetime.now().strftime('%H:%M')})",
                "url": url,
                "guest_name": guest_name.strip() or "مهمان",
                "segment_minutes": int(segment_minutes),
                "status": "starting",
                "status_message": "در حال راه‌اندازی مرورگر و ورود به اتاق...",
                "started_at": datetime.now().isoformat(),
                "stopped_at": None,
                "error": None,
            }
            self.sessions[session_id] = meta
            self._save_metadata()

        # اجرای عملیات ورود و ضبط در پس‌زمینه تا پاسخ API سریع برگردد
        rt.monitor_task = asyncio.create_task(
            self._run_session(session_id, rt, url, meta["guest_name"], segment_seconds, session_dir)
        )
        return meta

    async def _join_skyroom_as_guest(self, page, url: str, guest_name: str, session_dir: Path) -> None:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)

        # عکس اولیه از صفحه ورود
        try:
            await page.screenshot(path=str(session_dir / "preview.jpg"), type="jpeg", quality=65)
        except Exception:
            pass

        # 1) تلاش برای کلیک روی دکمه ورود میهمان
        guest_btn_selectors = [
            'button:has-text("میهمان")',
            'button:has-text("مهمان")',
            'button:has-text("Guest")',
            '#btn_guest',
            'a:has-text("میهمان")',
            'a:has-text("مهمان")',
            '.btn-guest',
        ]
        for sel in guest_btn_selectors:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=1500):
                    await loc.click()
                    await page.wait_for_timeout(1500)
                    break
            except Exception:
                continue

        # 2) اگر پنجره/فیلد وارد کردن نام مستعار مهمان باز شد، آن را پر کن
        name_input_selectors = [
            'input[placeholder*="نام"]',
            'input[placeholder*="Name"]',
            'input[name="nickname"]',
            'input[name="name"]',
            '.dlg-nickname input',
            'input[type="text"]:visible',
        ]
        for sel in name_input_selectors:
            try:
                inp = page.locator(sel).first
                if await inp.is_visible(timeout=1200):
                    await inp.fill(guest_name)
                    await page.wait_for_timeout(400)
                    # کلیک روی دکمه تایید/ورود یا زدن Enter
                    confirm_selectors = [
                        'button:has-text("ورود")',
                        'button:has-text("ادامه")',
                        'button:has-text("تایید")',
                        'button:has-text("Enter")',
                        'button:has-text("Join")',
                        'button[type="submit"]',
                    ]
                    clicked = False
                    for csel in confirm_selectors:
                        try:
                            cbtn = page.locator(csel).first
                            if await cbtn.is_visible(timeout=800):
                                await cbtn.click()
                                clicked = True
                                break
                        except Exception:
                            continue
                    if not clicked:
                        await inp.press("Enter")
                    await page.wait_for_timeout(2000)
                    break
            except Exception:
                continue

        # 3) یک کلیک خنثی برای اطمینان از فعال شدن صدای مرورگر
        try:
            await page.mouse.click(VIDEO_WIDTH // 2, VIDEO_HEIGHT // 2)
        except Exception:
            pass

    async def _run_session(
        self,
        session_id: str,
        rt: ActiveRuntime,
        url: str,
        guest_name: str,
        segment_seconds: int,
        session_dir: Path,
    ) -> None:
        meta = self.sessions[session_id]
        try:
            # 1) راه‌اندازی مانیتور مجازی Xvfb
            rt.xvfb_proc = subprocess.Popen(
                [
                    "Xvfb",
                    f":{rt.display_num}",
                    "-screen",
                    "0",
                    f"{VIDEO_WIDTH}x{VIDEO_HEIGHT}x24",
                    "-ac",
                    "+extension",
                    "RANDR",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await asyncio.sleep(1.0)

            # 2) ساخت کارت صدای مجازی اختصاصی برای این جلسه
            rt.sink_module_id = self._create_pulse_sink(rt.sink_name)

            # 3) باز کردن کروم با Playwright روی دیسپلی و صدای مجازی
            browser_env = dict(os.environ)
            browser_env["DISPLAY"] = f":{rt.display_num}"
            browser_env["PULSE_SINK"] = rt.sink_name

            rt.playwright_obj = await async_playwright().start()
            rt.browser = await rt.playwright_obj.chromium.launch(
                headless=False,
                env=browser_env,
                ignore_default_args=["--enable-automation"],
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--autoplay-policy=no-user-gesture-required",
                    f"--window-size={VIDEO_WIDTH},{VIDEO_HEIGHT}",
                    "--window-position=0,0",
                    "--kiosk",
                    "--disable-infobars",
                    "--use-fake-ui-for-media-stream",
                ],
            )
            context = await rt.browser.new_context(
                viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                locale="fa-IR",
            )
            rt.page = await context.new_page()

            meta["status_message"] = "در حال ورود به کلاس اسکایروم..."
            self._save_metadata()

            await self._join_skyroom_as_guest(rt.page, url, guest_name, session_dir)

            if rt.stop_event.is_set():
                return

            # 4) شروع ضبط پارت‌بندی‌شده با FFmpeg
            ffmpeg_log = open(session_dir / "ffmpeg.log", "w", encoding="utf-8")
            ffmpeg_cmd = [
                "ffmpeg",
                "-y",
                "-thread_queue_size",
                "512",
                "-f",
                "x11grab",
                "-draw_mouse",
                "0",
                "-framerate",
                str(VIDEO_FPS),
                "-video_size",
                f"{VIDEO_WIDTH}x{VIDEO_HEIGHT}",
                "-i",
                f":{rt.display_num}.0",
                "-thread_queue_size",
                "512",
                "-f",
                "pulse",
                "-i",
                f"{rt.sink_name}.monitor",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-ac",
                "1",
                "-ar",
                "44100",
                "-f",
                "segment",
                "-segment_time",
                str(segment_seconds),
                "-reset_timestamps",
                "1",
                "-segment_start_number",
                "1",
                str(session_dir / "part_%03d.mkv"),
            ]
            rt.ffmpeg_proc = subprocess.Popen(
                ffmpeg_cmd,
                stdout=ffmpeg_log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
            )

            meta["status"] = "recording"
            meta["status_message"] = "در حال ضبط کلاس"
            self._save_metadata()

            # 5) حلقه مانیتورینگ: گرفتن پیش‌نمایش زنده + تبدیل پارت‌های ۱ ساعته تکمیل‌شده به MP4
            remuxed_set = set()
            while not rt.stop_event.is_set():
                # اگر FFmpeg غیرمنتظره متوقف شد
                if rt.ffmpeg_proc.poll() is not None:
                    meta["error"] = "پروسس ضبط FFmpeg متوقف شد."
                    break

                # گرفتن اسکرین‌شات زنده برای پنل وب
                try:
                    await rt.page.screenshot(
                        path=str(session_dir / "preview.jpg"),
                        type="jpeg",
                        quality=60,
                        timeout=5000,
                    )
                except Exception:
                    pass

                # پارت‌های MKV قبلی (غیر از آخرین پارت که در حال ضبط است) را به MP4 تبدیل کن
                mkvs = sorted(session_dir.glob("part_*.mkv"))
                if len(mkvs) > 1:
                    for finished_mkv in mkvs[:-1]:
                        if finished_mkv.name not in remuxed_set:
                            await asyncio.to_thread(self._remux_mkv_to_mp4, finished_mkv)
                            remuxed_set.add(finished_mkv.name)

                try:
                    await asyncio.wait_for(rt.stop_event.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    pass

        except Exception as exc:
            meta["status"] = "error"
            meta["error"] = str(exc)
            meta["status_message"] = f"خطا: {exc}"
            self._save_metadata()
        finally:
            await self._cleanup_runtime(session_id, rt, session_dir)

    async def _cleanup_runtime(
        self, session_id: str, rt: ActiveRuntime, session_dir: Path
    ) -> None:
        meta = self.sessions.get(session_id)

        # 1) توقف نرم FFmpeg با SIGINT تا پارت جاری سالم ذخیره شود
        if rt.ffmpeg_proc and rt.ffmpeg_proc.poll() is None:
            try:
                rt.ffmpeg_proc.send_signal(signal.SIGINT)
                await asyncio.to_thread(rt.ffmpeg_proc.wait, 15)
            except Exception:
                try:
                    rt.ffmpeg_proc.terminate()
                    await asyncio.to_thread(rt.ffmpeg_proc.wait, 5)
                except Exception:
                    rt.ffmpeg_proc.kill()

        # 2) خروج از اتاق با بستن مرورگر
        try:
            if rt.browser:
                await rt.browser.close()
        except Exception:
            pass
        try:
            if rt.playwright_obj:
                await rt.playwright_obj.stop()
        except Exception:
            pass

        # 3) بستن Xvfb و پاک کردن کارت صدای مجازی
        if rt.xvfb_proc and rt.xvfb_proc.poll() is None:
            try:
                rt.xvfb_proc.terminate()
                rt.xvfb_proc.wait(timeout=5)
            except Exception:
                rt.xvfb_proc.kill()

        self._remove_pulse_sink(rt.sink_module_id)

        # 4) تبدیل تمام پارت‌های MKV باقی‌مانده به MP4 قابل پخش در همه دستگاه‌ها
        for mkv in sorted(session_dir.glob("part_*.mkv")):
            await asyncio.to_thread(self._remux_mkv_to_mp4, mkv)

        async with self._lock:
            self.runtimes.pop(session_id, None)
            if meta:
                if meta.get("status") != "error":
                    meta["status"] = "stopped"
                    meta["status_message"] = "ضبط پایان یافت و از اتاق خارج شد"
                meta["stopped_at"] = datetime.now().isoformat()
                self._save_metadata()

    async def stop_session(self, session_id: str) -> dict:
        if session_id not in self.sessions:
            raise KeyError("جلسه پیدا نشد")

        rt = self.runtimes.get(session_id)
        if rt:
            self.sessions[session_id]["status"] = "stopping"
            self.sessions[session_id]["status_message"] = "در حال ذخیره نهایی پارت آخر و خروج از اتاق..."
            self._save_metadata()
            rt.stop_event.set()
            if rt.monitor_task:
                try:
                    await asyncio.wait_for(rt.monitor_task, timeout=30.0)
                except asyncio.TimeoutError:
                    pass
        return self.sessions[session_id]

    async def delete_session(self, session_id: str) -> None:
        if session_id in self.runtimes:
            await self.stop_session(session_id)
        async with self._lock:
            self.sessions.pop(session_id, None)
            self._save_metadata()
        session_dir = RECORDINGS_ROOT / session_id
        if session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)
