import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional
import unicodedata
from playwright.sync_api import BrowserContext, Page, sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi"}
MIN_VALID_BYTES = 10 * 1024  # 10 KB


@dataclass(frozen=True)
class Config:
    extension_dir: Path
    urls_file: Path
    downloads_dir: Path
    cdp_url: str
    devtools_port_candidates: tuple[Path, ...]
    target_extension_name: str
    extension_id: Optional[str]
    max_concurrent_downloads: int
    capture_timeout_sec: int
    reload_if_no_capture_sec: int
    download_timeout_sec: int
    page_goto_timeout_ms: int
    poll_interval_ms: int


def default_devtools_candidates() -> tuple[Path, ...]:
    home = Path.home()
    if sys.platform == "win32":
        return (home / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",)
    if sys.platform == "darwin":
        return (home / "Library" / "Application Support" / "Google" / "Chrome" / "DevToolsActivePort",)
    return (
        home / ".config" / "google-chrome" / "DevToolsActivePort",
        home / ".config" / "chromium" / "DevToolsActivePort",
    )


def resolve_path(raw: str | Path, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else base_dir / p).resolve()


def load_config() -> Config:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    pre_args, _ = pre.parse_known_args()
    cfg_path = pre_args.config.expanduser().resolve()

    if not cfg_path.exists():
        raise FileNotFoundError(f"Arquivo de configuração não encontrado: {cfg_path}")

    data: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
    base = cfg_path.parent
    raw_candidates = data.get("devtools_port_candidates") or []
    candidates = (
        tuple(resolve_path(p, base) for p in raw_candidates)
        if raw_candidates
        else default_devtools_candidates()
    )

    parser = argparse.ArgumentParser(description="Download automatizado de vídeos do Drive/Classroom.")
    parser.add_argument("--config", type=Path, default=cfg_path)
    parser.add_argument("-u", "--urls", type=Path, default=resolve_path(data.get("urls_file", "urls_classroom.txt"), base))
    parser.add_argument("-o", "--output", type=Path, default=resolve_path(data.get("downloads_dir", "downloads"), base))
    parser.add_argument("-c", "--concurrency", type=int, default=int(data.get("max_concurrent_downloads", 3)), choices=[1, 2, 3])
    parser.add_argument("--cdp-url", default=str(data.get("cdp_url", "http://127.0.0.1:9222")))
    parser.add_argument("--extension-id", default=data.get("extension_id") or None)
    args = parser.parse_args()

    return Config(
        extension_dir=resolve_path(data.get("extension_dir", "Classroom-extesion"), base),
        urls_file=args.urls.expanduser().resolve(),
        downloads_dir=args.output.expanduser().resolve(),
        cdp_url=args.cdp_url,
        devtools_port_candidates=candidates,
        target_extension_name=str(data.get("target_extension_name", "Drive Private Video Downloader")),
        extension_id=args.extension_id,
        max_concurrent_downloads=args.concurrency,
        capture_timeout_sec=int(data.get("capture_timeout_sec", 45)),
        reload_if_no_capture_sec=int(data.get("reload_if_no_capture_sec", 20)),
        download_timeout_sec=int(data.get("download_timeout_sec", 5400)),
        page_goto_timeout_ms=int(data.get("page_goto_timeout_ms", 60000)),
        poll_interval_ms=int(data.get("poll_interval_ms", 1000)),
    )


def normalize_key(filename: str) -> str:
    text = unicodedata.normalize("NFC", filename or "")
    stem = re.sub(r'[\\/:*?"<>|]', "_", Path(text).stem)
    return re.sub(r"\s+", " ", stem).strip(" .").casefold()


def sanitize_filename(raw_title: str) -> str:
    title = unicodedata.normalize("NFC", raw_title or "video")
    title = re.sub(r'[\\/:*?"<>|]', "_", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    title = re.sub(r"\.mp4$", "", title, flags=re.IGNORECASE).strip(" .")
    return f"{(title[:200].rstrip(' .') or 'video')}.mp4"


def already_downloaded(downloads_dir: Path, filename: str) -> bool:
    if not downloads_dir.is_dir():
        return False

    direct = downloads_dir / filename
    if direct.is_file() and direct.stat().st_size >= MIN_VALID_BYTES:
        return True

    expected = normalize_key(filename)
    if not expected:
        return False

    for entry in downloads_dir.rglob("*"):
        if not entry.is_file() or entry.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            if entry.stat().st_size >= MIN_VALID_BYTES and normalize_key(entry.name) == expected:
                return True
        except OSError:
            continue
    return False


def unique_path(directory: Path, filename: str) -> Path:
    target = directory / filename
    if not target.exists():
        return target
    counter = 1
    while (alt := directory / f"{target.stem} ({counter}){target.suffix}").exists():
        counter += 1
    return alt


def resolve_cdp_endpoint(cfg: Config) -> str:
    for candidate in cfg.devtools_port_candidates:
        if candidate.is_file():
            lines = [l.strip() for l in candidate.read_text(encoding="utf-8").splitlines() if l.strip()]
            if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/"):
                return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    return cfg.cdp_url


def ext_msg(popup: Page, msg: dict) -> Any:
    return popup.evaluate(
        "(m) => new Promise((r) => chrome.runtime.sendMessage(m, (res) => r(res || null)))",
        msg,
    )


def wait_google_login(page: Page, prefix: str = "") -> None:
    if "accounts.google.com" in page.url:
        print(f"{prefix}Faça login na conta Google no Chrome para continuar...", flush=True)
        page.wait_for_url(lambda u: "drive.google.com" in u and "accounts.google.com" not in u, timeout=0)
        page.wait_for_load_state("load")


def close_slot(slot: dict) -> None:
    if slot["page"] is not None:
        try:
            slot["page"].close()
        except Exception:
            pass
    slot.update(page=None, state="idle", url_idx=None, rid=None, reloaded=False, saved=False, skipped=False)


def main() -> None:
    cfg = load_config()
    if not cfg.urls_file.exists():
        raise FileNotFoundError(f"Arquivo de URLs não encontrado: {cfg.urls_file}")

    urls = [l.strip() for l in cfg.urls_file.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]
    if not urls:
        print("Nenhuma URL encontrada.")
        return

    cfg.downloads_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(resolve_cdp_endpoint(cfg))
        context: BrowserContext = browser.contexts[0]

        ext_id = cfg.extension_id
        if not ext_id:
            for worker in context.service_workers:
                if worker.url.startswith("chrome-extension://"):
                    try:
                        if worker.evaluate("() => chrome.runtime.getManifest()?.name || ''") == cfg.target_extension_name:
                            ext_id = worker.url.split("/")[2]
                            break
                    except Exception:
                        pass

        if not ext_id:
            print(f"Extensão '{cfg.target_extension_name}' não encontrada. Carregue-a em {cfg.extension_dir}.")
            browser.close()
            return

        popup = context.new_page()
        popup.goto(f"chrome-extension://{ext_id}/popup.html", wait_until="domcontentloaded", timeout=15000)
        ext_msg(popup, {"type": "setEnabled", "enabled": True, "tabId": 0})
        ext_msg(popup, {"type": "setAutoDownload", "enabled": False})
        ext_msg(popup, {"type": "clearHistory"})

        # Garante sessão autenticada no Drive
        login_page = context.new_page()
        try:
            login_page.goto("https://drive.google.com/", wait_until="domcontentloaded", timeout=cfg.page_goto_timeout_ms)
            wait_google_login(login_page)
        finally:
            login_page.close()

        slots = [
            {"idx": i + 1, "page": None, "state": "idle", "url_idx": None, "rid": None,
             "start_wait": 0.0, "dl_start": 0.0, "reloaded": False, "saved": False, "skipped": False}
            for i in range(min(cfg.max_concurrent_downloads, len(urls)))
        ]
        next_idx = 0
        assigned_rids: set[str] = set()
        last_status = ""

        def log(text: str) -> None:
            nonlocal last_status
            if last_status:
                print(flush=True)
                last_status = ""
            print(text, flush=True)

        try:
            while next_idx < len(urls) or any(s["state"] != "idle" for s in slots):
                # Abre no máximo 1 captura por ciclo para vincular o requestId sem ambiguidade
                if next_idx < len(urls) and not any(s["state"] == "capturing" for s in slots):
                    idle = next((s for s in slots if s["state"] == "idle"), None)
                    if idle:
                        page = context.new_page()

                        def make_dl_handler(s: dict):
                            def _on_download(download) -> None:
                                try:
                                    if already_downloaded(cfg.downloads_dir, download.suggested_filename):
                                        s["skipped"] = True
                                        download.cancel()
                                        log(f"[Slot {s['idx']}] [Pulado] Já existe: {download.suggested_filename}")
                                        return
                                    target = unique_path(cfg.downloads_dir, download.suggested_filename)
                                    download.save_as(str(target))
                                    log(f"[Slot {s['idx']}] [Salvo] {target.name}")
                                except Exception as exc:
                                    log(f"[Slot {s['idx']}] [Erro ao salvar] {exc}")
                                finally:
                                    s["saved"] = True
                            return _on_download

                        page.on("download", make_dl_handler(idle))
                        page.on("dialog", lambda d: d.accept())
                        idle.update(page=page, state="capturing", url_idx=next_idx, start_wait=time.time(), reloaded=False, saved=False, skipped=False)
                        log(f"[Slot {idle['idx']}] [{next_idx + 1}/{len(urls)}] {urls[next_idx]}")
                        page.goto(urls[next_idx], wait_until="domcontentloaded", timeout=cfg.page_goto_timeout_ms)
                        wait_google_login(page, f"[Slot {idle['idx']}] ")
                        next_idx += 1

                progress_map = (ext_msg(popup, {"type": "getProgress"}) or {}).get("progress") or {}
                requests_map = (ext_msg(popup, {"type": "getRequests"}) or {}).get("requests") or {}
                status_parts = []

                for s in slots:
                    if s["state"] == "capturing":
                        ready_rid = next(
                            (r for r, req in requests_map.items()
                             if r not in assigned_rids and req.get("lastItagUrl") and req.get("videoTitle")),
                            None,
                        )
                        if ready_rid:
                            assigned_rids.add(ready_rid)
                            expected_file = sanitize_filename(requests_map[ready_rid]["videoTitle"])
                            if already_downloaded(cfg.downloads_dir, expected_file):
                                log(f"[Slot {s['idx']}] [Pulado] Já existe: {expected_file}")
                                close_slot(s)
                                continue

                            ext_msg(popup, {"type": "startDownload", "requestId": ready_rid})
                            s.update(state="downloading", rid=ready_rid, dl_start=time.time())
                        else:
                            elapsed = time.time() - s["start_wait"]
                            if not s["reloaded"] and elapsed >= cfg.reload_if_no_capture_sec:
                                s["reloaded"] = True
                                log(f"[Slot {s['idx']}] Recarregando página para capturar stream...")
                                s["page"].reload(wait_until="domcontentloaded", timeout=cfg.page_goto_timeout_ms)
                            elif elapsed >= cfg.capture_timeout_sec:
                                log(f"[Slot {s['idx']}] [Aviso] Timeout de captura; pulando.")
                                close_slot(s)
                            else:
                                status_parts.append(f"#{s['idx']} ({s['url_idx'] + 1}/{len(urls)}): capturando")

                    elif s["state"] == "downloading":
                        info = progress_map.get(s["rid"]) or {}
                        st = info.get("status")
                        pct = info.get("percent", 0)

                        if s["skipped"] or st in ("completed", "error", "cancelled"):
                            if st == "completed" and not s["skipped"]:
                                wait_save = time.time()
                                while not s["saved"] and (time.time() - wait_save) < 5:
                                    s["page"].wait_for_timeout(200)
                                if not s["skipped"]:
                                    log(f"[Slot {s['idx']}] [{s['url_idx'] + 1}/{len(urls)}] Concluído (100%).")
                            elif st == "error":
                                log(f"[Slot {s['idx']}] [Erro] {info.get('error')}")
                            close_slot(s)
                        elif (time.time() - s["dl_start"]) >= cfg.download_timeout_sec:
                            log(f"[Slot {s['idx']}] [Aviso] Timeout de download; avançando.")
                            close_slot(s)
                        else:
                            status_parts.append(f"#{s['idx']} ({s['url_idx'] + 1}/{len(urls)}): {pct}%")

                if status_parts:
                    line = "  |  ".join(status_parts)
                    if line != last_status:
                        print(f"\r{line}{' ' * max(0, len(last_status) - len(line))}", end="", flush=True)
                        last_status = line

                popup.wait_for_timeout(cfg.poll_interval_ms)
        finally:
            if last_status:
                print(flush=True)
            for s in slots:
                close_slot(s)
            popup.close()
            browser.close()


if __name__ == "__main__":
    main()