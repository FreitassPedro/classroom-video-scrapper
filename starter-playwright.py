import os
from pathlib import Path
from playwright.sync_api import sync_playwright
import time

EXTENSION_PATH = Path(__file__).resolve().parent
URLS_FILE = Path(r"C:\Users\jogui\desktop\Classroom-Downloader\urls_classroom.txt")
DOWNLOADS_DIR = Path.home() / "Downloads"
CDP_URL = "http://127.0.0.1:9222"
DEVTOOLS_ACTIVE_PORT = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Google"
    / "Chrome"
    / "User Data"
    / "DevToolsActivePort"
)

# Se você carregou a extensão manualmente em chrome://extensions, confira o ID lá
# caso o script não consiga detectar automaticamente pelo service worker.
FALLBACK_EXTENSION_ID = "bapodmdpkofjkoahkoahlmolheoobdcb"

CAPTURE_TIMEOUT_SEC = 45
RELOAD_IF_NO_CAPTURE_SEC = 20
DOWNLOAD_TIMEOUT_SEC = 5400  # 90 minutos por vídeo
MAX_CONCURRENT_DOWNLOADS = 3


def resolve_cdp_endpoint() -> str:
    """Resolve the WebSocket URL from Chrome's DevToolsActivePort when available."""
    if DEVTOOLS_ACTIVE_PORT.is_file():
        lines = [
            line.strip()
            for line in DEVTOOLS_ACTIVE_PORT.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/"):
            return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    return CDP_URL


TARGET_EXTENSION_NAME = "Drive Private Video Downloader"


def get_extension_id(context) -> str:
    for w in context.service_workers:
        if not w.url.startswith("chrome-extension://"):
            continue
        try:
            name = w.evaluate("() => chrome.runtime.getManifest()?.name || ''")
        except Exception:
            name = ""
        if name == TARGET_EXTENSION_NAME:
            return w.url.split("/")[2]
    return FALLBACK_EXTENSION_ID


def unique_target_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def send_extension_message(popup_page, message: dict):
    return popup_page.evaluate(
        """(msg) => new Promise((resolve) => {
            chrome.runtime.sendMessage(msg, (resp) => resolve(resp || null));
        })""",
        message,
    )


def main():
    if not URLS_FILE.exists():
        raise FileNotFoundError(f"Arquivo de URLs não encontrado: {URLS_FILE}")

    with URLS_FILE.open("r", encoding="utf-8") as f:
        urls = [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]

    if not urls:
        print("Nenhuma URL encontrada no arquivo.")
        return

    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

    endpoint = resolve_cdp_endpoint()

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            print(f"Não foi possível conectar ao Chrome normal em {endpoint}.")
            print("Antes de rodar este script:")
            print("  1. Abra o Google Chrome normal.")
            print(f"  2. Acesse chrome://extensions, ative 'Modo do desenvolvedor', clique em 'Carregar sem compactação' e selecione: {EXTENSION_PATH}")
            print("  3. Acesse chrome://inspect/#remote-debugging e ative a depuração remota (porta 9222).")
            print(f"Detalhe técnico: {exc}")
            return

        if not browser.contexts:
            print("Nenhum contexto encontrado no Chrome conectado.")
            browser.close()
            return

        context = browser.contexts[0]
        extension_id = get_extension_id(context)

        popup_page = context.new_page()
        try:
            popup_page.goto(
                f"chrome-extension://{extension_id}/popup.html",
                wait_until="domcontentloaded",
                timeout=15000,
            )
        except Exception as exc:
            print(f"Não foi possível abrir o popup da extensão (ID: {extension_id}).")
            print("Verifique em chrome://extensions se a extensão está carregada e atualize FALLBACK_EXTENSION_ID no script se o ID for diferente.")
            print(f"Detalhe técnico: {exc}")
            popup_page.close()
            browser.close()
            return

        print(f"Conectado ao Chrome normal. Extensão: {extension_id}")

        # Ativa a extensão e o modo auto-download na background.js
        popup_page.evaluate(
            """async () => {
                const send = (msg) => new Promise((resolve) => {
                    chrome.runtime.sendMessage(msg, (resp) => resolve(resp || null));
                });
                await send({ type: 'setEnabled', enabled: true, tabId: 0 });
                await send({ type: 'setAutoDownload', enabled: true });
            }"""
        )

        send_extension_message(popup_page, {"type": "clearHistory"})

        num_slots = min(MAX_CONCURRENT_DOWNLOADS, len(urls))
        slots = []
        for slot_idx in range(num_slots):
            slot_page = context.new_page()
            slot = {
                "idx": slot_idx + 1,
                "page": slot_page,
                "state": "idle",  # idle | capturing | downloading
                "url_idx": None,
                "url": None,
                "start_wait": 0.0,
                "reloaded": False,
                "rid": None,
                "dl_start": 0.0,
                "percent": 0,
                "status": None,
                "saved": False,
                "save_error": None,
            }

            def make_download_handler(s):
                def _on_download(download):
                    try:
                        target = unique_target_path(DOWNLOADS_DIR, download.suggested_filename)
                        download.save_as(str(target))
                        print(f"\n[Slot {s['idx']}] [Salvo] {target}", flush=True)
                    except Exception as exc:
                        s["save_error"] = str(exc)
                        print(f"\n[Slot {s['idx']}] [Erro ao salvar] {exc}", flush=True)
                    finally:
                        s["saved"] = True

                return _on_download

            slot_page.on("download", make_download_handler(slot))
            slot_page.on("dialog", lambda dialog: dialog.accept())
            slots.append(slot)

        # Abre o Drive no Slot 1 antes para garantir login
        slots[0]["page"].goto(
            "https://drive.google.com/",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        if "accounts.google.com" in slots[0]["page"].url:
            print("Faça login na sua conta Google na janela do Chrome para continuar...", flush=True)
            slots[0]["page"].wait_for_url(
                lambda u: "drive.google.com" in u and "accounts.google.com" not in u,
                timeout=0,
            )
            slots[0]["page"].wait_for_load_state("load")

        next_url_idx = 0
        assigned_rids = set()
        last_status_line = ""

        def reset_slot(s):
            s["state"] = "idle"
            s["url_idx"] = None
            s["url"] = None
            s["rid"] = None
            s["percent"] = 0
            s["status"] = None
            s["saved"] = False
            s["save_error"] = None
            s["reloaded"] = False

        def log_event(msg: str):
            nonlocal last_status_line
            if last_status_line:
                print(flush=True)
                last_status_line = ""
            print(msg, flush=True)

        try:
            while next_url_idx < len(urls) or any(s["state"] != "idle" for s in slots):
                # 1. Inicia captura em no máximo 1 slot por vez para evitar ambiguidade de requestId
                capturing_now = any(s["state"] == "capturing" for s in slots)
                if not capturing_now and next_url_idx < len(urls):
                    idle_slot = next((s for s in slots if s["state"] == "idle"), None)
                    if idle_slot is not None:
                        u_idx = next_url_idx
                        u = urls[u_idx]
                        next_url_idx += 1

                        idle_slot["state"] = "capturing"
                        idle_slot["url_idx"] = u_idx
                        idle_slot["url"] = u
                        idle_slot["start_wait"] = time.time()
                        idle_slot["reloaded"] = False
                        idle_slot["rid"] = None
                        idle_slot["saved"] = False
                        idle_slot["save_error"] = None
                        idle_slot["percent"] = 0
                        idle_slot["status"] = "capturing"

                        log_event(f"[Slot {idle_slot['idx']}] [{u_idx + 1}/{len(urls)}] {u}")
                        idle_slot["page"].goto(u, wait_until="domcontentloaded", timeout=60000)

                        if "accounts.google.com" in idle_slot["page"].url:
                            log_event(f"[Slot {idle_slot['idx']}] Sessão expirada. Faça login no Chrome para continuar...")
                            idle_slot["page"].wait_for_url(
                                lambda url_now: "drive.google.com" in url_now and "accounts.google.com" not in url_now,
                                timeout=0,
                            )
                            idle_slot["page"].wait_for_load_state("load")

                # 2. Consulta estado atual da extensão
                prog_resp = send_extension_message(popup_page, {"type": "getProgress"}) or {}
                progress_map = prog_resp.get("progress") or {}
                req_resp = send_extension_message(popup_page, {"type": "getRequests"}) or {}
                requests_map = req_resp.get("requests") or {}

                # 3. Atualiza slots em captura e em download
                for s in slots:
                    if s["state"] == "capturing":
                        new_prog_rid = next(
                            (rid for rid in progress_map.keys() if rid not in assigned_rids),
                            None,
                        )
                        if new_prog_rid:
                            assigned_rids.add(new_prog_rid)
                            s["rid"] = new_prog_rid
                            s["state"] = "downloading"
                            s["dl_start"] = time.time()
                            continue

                        ready_rid = next(
                            (
                                rid
                                for rid, req in requests_map.items()
                                if rid not in assigned_rids
                                and req.get("lastItagUrl")
                                and req.get("videoTitle")
                            ),
                            None,
                        )
                        if ready_rid:
                            send_extension_message(
                                popup_page, {"type": "startDownload", "requestId": ready_rid}
                            )
                            assigned_rids.add(ready_rid)
                            s["rid"] = ready_rid
                            s["state"] = "downloading"
                            s["dl_start"] = time.time()
                            continue

                        elapsed = time.time() - s["start_wait"]
                        if not s["reloaded"] and elapsed >= RELOAD_IF_NO_CAPTURE_SEC:
                            s["reloaded"] = True
                            log_event(f"[Slot {s['idx']}] Stream ainda não capturado; recarregando página...")
                            s["page"].reload(wait_until="domcontentloaded", timeout=60000)
                        elif elapsed >= CAPTURE_TIMEOUT_SEC:
                            log_event(f"[Slot {s['idx']}] [Aviso] Nenhum stream capturado nesta URL; pulando.")
                            reset_slot(s)

                    elif s["state"] == "downloading":
                        info = progress_map.get(s["rid"]) or {}
                        status = info.get("status")
                        percent = info.get("percent", s["percent"])
                        s["status"] = status or "downloading"
                        s["percent"] = percent

                        if status in ("completed", "error", "cancelled"):
                            if status == "completed":
                                save_wait = time.time()
                                while not s["saved"] and (time.time() - save_wait) < 5:
                                    s["page"].wait_for_timeout(200)
                                log_event(f"[Slot {s['idx']}] [{s['url_idx'] + 1}/{len(urls)}] Concluído (100%).")
                            elif status == "error":
                                log_event(f"[Slot {s['idx']}] [Erro no download] {info.get('error')}")
                            elif status == "cancelled":
                                log_event(f"[Slot {s['idx']}] [Download cancelado]")
                            reset_slot(s)
                        elif (time.time() - s["dl_start"]) >= DOWNLOAD_TIMEOUT_SEC:
                            log_event(f"[Slot {s['idx']}] [Aviso] Tempo limite de download atingido; avançando.")
                            reset_slot(s)

                # 4. Atualiza barra de progresso no console
                active_parts = []
                for s in slots:
                    if s["state"] == "capturing":
                        active_parts.append(f"#{s['idx']} ({s['url_idx'] + 1}/{len(urls)}): capturando")
                    elif s["state"] == "downloading":
                        active_parts.append(f"#{s['idx']} ({s['url_idx'] + 1}/{len(urls)}): {s['percent']}%")
                if active_parts:
                    status_line = "  |  ".join(active_parts)
                    if status_line != last_status_line:
                        pad = " " * max(0, len(last_status_line) - len(status_line))
                        print(f"\r{status_line}{pad}", end="", flush=True)
                        last_status_line = status_line

                popup_page.wait_for_timeout(1000)

            if last_status_line:
                print(flush=True)
        finally:
            for s in slots:
                try:
                    s["page"].close()
                except Exception:
                    pass
            try:
                popup_page.close()
            except Exception:
                pass
            browser.close()


if __name__ == "__main__":
    main()
