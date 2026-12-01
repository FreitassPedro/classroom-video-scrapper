from dataclasses import dataclass
from pathlib import Path
import time
from typing import Optional
from playwright.sync_api import BrowserContext, Page
from browser_utils import ext_msg, open_tracked_page, wait_google_login
from config import Config
from file_utils import (
    is_already_downloaded,
    normalize_key,
    sanitize_filename,
    save_url_cache,
    unique_path,
)


@dataclass
class Slot:
    idx: int
    page: Optional[Page] = None
    tab_id: Optional[int] = None
    state: str = "idle"  # idle | capturing | downloading
    url_idx: Optional[int] = None
    rid: Optional[str] = None
    start_wait: float = 0.0
    dl_start: float = 0.0
    reloaded: bool = False
    saved: bool = False
    skipped: bool = False

    def close(self) -> None:
        if self.page is not None:
            try:
                self.page.close()
            except Exception:
                pass
        self.page = None
        self.tab_id = None
        self.state = "idle"
        self.url_idx = None
        self.rid = None
        self.reloaded = False
        self.saved = False
        self.skipped = False


class DownloadQueue:
    def __init__(
        self,
        context: BrowserContext,
        popup: Page,
        urls: list[str],
        cfg: Config,
        indexed_keys: set[str],
        url_cache: dict[str, str],
        cache_path: Path,
    ) -> None:
        self.context = context
        self.popup = popup
        self.urls = urls
        self.total = len(urls)
        self.cfg = cfg
        self.indexed_keys = indexed_keys
        self.url_cache = url_cache
        self.cache_path = cache_path

        num_slots = min(cfg.max_concurrent_downloads, self.total)
        self.slots = [Slot(idx=i + 1) for i in range(num_slots)]
        self.next_idx = 0
        self.assigned_rids: set[str] = set()
        self.last_status = ""

    def log(self, text: str) -> None:
        if self.last_status:
            print(flush=True)
            self.last_status = ""
        print(text, flush=True)

    def _render_status(self, parts: list[str]) -> None:
        if not parts:
            return
        line = "  |  ".join(parts)
        if line != self.last_status:
            padding = " " * max(0, len(self.last_status) - len(line))
            print(f"\r{line}{padding}", end="", flush=True)
            self.last_status = line

    def _bind_download_event(self, slot: Slot, target_url: str) -> None:
        def _on_download(download) -> None:
            try:
                fname = download.suggested_filename
                if is_already_downloaded(fname, self.indexed_keys):
                    slot.skipped = True
                    self.url_cache[target_url] = fname
                    save_url_cache(self.cache_path, self.url_cache)
                    download.cancel()
                    self.log(f"[Slot {slot.idx}] [Pulado] Já existe: {fname}")
                    return

                target = unique_path(self.cfg.downloads_dir, fname)
                download.save_as(str(target))
                self.indexed_keys.add(normalize_key(target.name))
                self.url_cache[target_url] = target.name
                save_url_cache(self.cache_path, self.url_cache)
                self.log(f"[Slot {slot.idx}] [Salvo] {target.name}")
            except Exception as exc:
                self.log(f"[Slot {slot.idx}] [Erro ao salvar] {exc}")
            finally:
                slot.saved = True

        slot.page.on("download", _on_download)
        slot.page.on("dialog", lambda d: d.accept())

    def _fill_idle_slots(self) -> None:
        while self.next_idx < self.total:
            idle = next((s for s in self.slots if s.state == "idle"), None)
            if not idle:
                break

            url = self.urls[self.next_idx]
            page, tab_id = open_tracked_page(self.context, self.popup)
            idle.page = page
            idle.tab_id = tab_id
            idle.state = "capturing"
            idle.url_idx = self.next_idx
            idle.start_wait = time.time()

            self._bind_download_event(idle, url)
            self.log(f"[Slot {idle.idx}] [{self.next_idx + 1}/{self.total}] {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=self.cfg.page_goto_timeout_ms)
            wait_google_login(page, f"[Slot {idle.idx}] ")
            self.next_idx += 1

    def _process_capturing(self, slot: Slot, requests_map: dict, status_parts: list[str]) -> None:
        ready_rid = next(
            (
                rid
                for rid, req in requests_map.items()
                if rid not in self.assigned_rids
                and req.get("lastItagUrl")
                and req.get("videoTitle")
                and (slot.tab_id is None or req.get("tabId") == slot.tab_id)
            ),
            None,
        )

        if ready_rid:
            self.assigned_rids.add(ready_rid)
            url = self.urls[slot.url_idx]
            expected_file = sanitize_filename(requests_map[ready_rid]["videoTitle"])

            if is_already_downloaded(expected_file, self.indexed_keys):
                self.url_cache[url] = expected_file
                save_url_cache(self.cache_path, self.url_cache)
                self.log(f"[Slot {slot.idx}] [Pulado] Já existe: {expected_file}")
                slot.close()
                return

            ext_msg(self.popup, {"type": "startDownload", "requestId": ready_rid})
            slot.state = "downloading"
            slot.rid = ready_rid
            slot.dl_start = time.time()
            return

        elapsed = time.time() - slot.start_wait
        if not slot.reloaded and elapsed >= self.cfg.reload_if_no_capture_sec:
            slot.reloaded = True
            self.log(f"[Slot {slot.idx}] Recarregando página para capturar stream...")
            slot.page.reload(wait_until="domcontentloaded", timeout=self.cfg.page_goto_timeout_ms)
        elif elapsed >= self.cfg.capture_timeout_sec:
            self.log(f"[Slot {slot.idx}] [Aviso] Timeout de captura; pulando.")
            slot.close()
        else:
            status_parts.append(f"#{slot.idx} ({slot.url_idx + 1}/{self.total}): capturando")

    def _process_downloading(self, slot: Slot, progress_map: dict, status_parts: list[str]) -> None:
        info = progress_map.get(slot.rid) or {}
        status = info.get("status")
        percent = info.get("percent", 0)

        if slot.skipped or status in ("completed", "error", "cancelled"):
            if status == "completed" and not slot.skipped:
                deadline = time.time() + 5
                while not slot.saved and time.time() < deadline:
                    slot.page.wait_for_timeout(200)
                if not slot.skipped:
                    self.log(f"[Slot {slot.idx}] [{slot.url_idx + 1}/{self.total}] Concluído (100%).")
            elif status == "error":
                self.log(f"[Slot {slot.idx}] [Erro] {info.get('error')}")
            slot.close()
        elif (time.time() - slot.dl_start) >= self.cfg.download_timeout_sec:
            self.log(f"[Slot {slot.idx}] [Aviso] Timeout de download; avançando.")
            slot.close()
        else:
            status_parts.append(f"#{slot.idx} ({slot.url_idx + 1}/{self.total}): {percent}%")

    def run(self) -> None:
        try:
            while self.next_idx < self.total or any(s.state != "idle" for s in self.slots):
                self._fill_idle_slots()

                progress_map = (ext_msg(self.popup, {"type": "getProgress"}) or {}).get("progress") or {}
                requests_map = (ext_msg(self.popup, {"type": "getRequests"}) or {}).get("requests") or {}
                status_parts: list[str] = []

                for slot in self.slots:
                    if slot.state == "capturing":
                        self._process_capturing(slot, requests_map, status_parts)
                    elif slot.state == "downloading":
                        self._process_downloading(slot, progress_map, status_parts)

                self._render_status(status_parts)
                self.popup.wait_for_timeout(self.cfg.poll_interval_ms)
        finally:
            if self.last_status:
                print(flush=True)
            for slot in self.slots:
                slot.close()