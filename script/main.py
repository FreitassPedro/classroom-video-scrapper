import time
from playwright.sync_api import BrowserContext, sync_playwright
from browser_utils import (
    close_slot,
    ext_msg,
    find_extension_id,
    open_tracked_page,
    resolve_cdp_endpoint,
    wait_google_login,
)
from config import load_config
from file_utils import (
    index_downloaded_files,
    is_already_downloaded,
    load_url_cache,
    load_urls,
    normalize_key,
    sanitize_filename,
    save_url_cache,
    unique_path,
)


def main() -> None:
    cfg = load_config()
    all_urls = load_urls(cfg.urls_file)
    if not all_urls:
        print("Nenhuma URL encontrada.")
        return

    cfg.downloads_dir.mkdir(parents=True, exist_ok=True)
    indexed_keys = index_downloaded_files(cfg.downloads_dir)
    cache_path = cfg.downloads_dir / ".downloaded_urls.json"
    url_cache = load_url_cache(cache_path, indexed_keys)

    urls = [u for u in all_urls if u not in url_cache]
    skipped_from_cache = len(all_urls) - len(urls)
    if skipped_from_cache > 0:
        print(f"[Cache] {skipped_from_cache} URL(s) já baixada(s) pulada(s) instantaneamente.", flush=True)

    if not urls:
        print("Todos os vídeos da lista já foram baixados.")
        return

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(resolve_cdp_endpoint(cfg))
        context: BrowserContext = browser.contexts[0]

        ext_id = find_extension_id(context, cfg)
        if not ext_id:
            print(f"Extensão '{cfg.target_extension_name}' não encontrada. Carregue-a em {cfg.extension_dir}.")
            browser.close()
            return

        popup = context.new_page()
        popup.goto(f"chrome-extension://{ext_id}/popup.html", wait_until="domcontentloaded", timeout=15000)
        ext_msg(popup, {"type": "setEnabled", "enabled": True, "tabId": 0})
        ext_msg(popup, {"type": "setAutoDownload", "enabled": False})
        ext_msg(popup, {"type": "clearHistory"})

        login_page = context.new_page()
        try:
            login_page.goto("https://drive.google.com/", wait_until="domcontentloaded", timeout=cfg.page_goto_timeout_ms)
            wait_google_login(login_page)
        finally:
            login_page.close()

        slots = [
            {
                "idx": i + 1,
                "page": None,
                "tab_id": None,
                "state": "idle",
                "url_idx": None,
                "rid": None,
                "start_wait": 0.0,
                "dl_start": 0.0,
                "reloaded": False,
                "saved": False,
                "skipped": False,
            }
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
                # Preenche todos os slots ociosos simultaneamente (captura paralela)
                while next_idx < len(urls):
                    idle = next((s for s in slots if s["state"] == "idle"), None)
                    if not idle:
                        break

                    current_url = urls[next_idx]
                    page, tab_id = open_tracked_page(context, popup)

                    def make_dl_handler(s: dict, target_url: str):
                        def _on_download(download) -> None:
                            try:
                                fname = download.suggested_filename
                                if is_already_downloaded(fname, indexed_keys):
                                    s["skipped"] = True
                                    url_cache[target_url] = fname
                                    save_url_cache(cache_path, url_cache)
                                    download.cancel()
                                    log(f"[Slot {s['idx']}] [Pulado] Já existe: {fname}")
                                    return
                                target = unique_path(cfg.downloads_dir, fname)
                                download.save_as(str(target))
                                indexed_keys.add(normalize_key(target.name))
                                url_cache[target_url] = target.name
                                save_url_cache(cache_path, url_cache)
                                log(f"[Slot {s['idx']}] [Salvo] {target.name}")
                            except Exception as exc:
                                log(f"[Slot {s['idx']}] [Erro ao salvar] {exc}")
                            finally:
                                s["saved"] = True
                        return _on_download

                    page.on("download", make_dl_handler(idle, current_url))
                    page.on("dialog", lambda d: d.accept())
                    idle.update(
                        page=page,
                        tab_id=tab_id,
                        state="capturing",
                        url_idx=next_idx,
                        start_wait=time.time(),
                        reloaded=False,
                        saved=False,
                        skipped=False,
                    )
                    log(f"[Slot {idle['idx']}] [{next_idx + 1}/{len(urls)}] {current_url}")
                    page.goto(current_url, wait_until="domcontentloaded", timeout=cfg.page_goto_timeout_ms)
                    wait_google_login(page, f"[Slot {idle['idx']}] ")
                    next_idx += 1

                progress_map = (ext_msg(popup, {"type": "getProgress"}) or {}).get("progress") or {}
                requests_map = (ext_msg(popup, {"type": "getRequests"}) or {}).get("requests") or {}
                status_parts = []

                for s in slots:
                    if s["state"] == "capturing":
                        ready_rid = next(
                            (
                                r
                                for r, req in requests_map.items()
                                if r not in assigned_rids
                                and req.get("lastItagUrl")
                                and req.get("videoTitle")
                                and (s["tab_id"] is None or req.get("tabId") == s["tab_id"])
                            ),
                            None,
                        )
                        if ready_rid:
                            assigned_rids.add(ready_rid)
                            current_url = urls[s["url_idx"]]
                            expected_file = sanitize_filename(requests_map[ready_rid]["videoTitle"])

                            if is_already_downloaded(expected_file, indexed_keys):
                                url_cache[current_url] = expected_file
                                save_url_cache(cache_path, url_cache)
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