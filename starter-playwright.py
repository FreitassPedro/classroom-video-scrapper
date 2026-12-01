import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_FILE = BASE_DIR / "config.json"


# ==============================================================================
# CONFIGURAÇÕES PADRÃO E CARREGAMENTO VIA JSON
# ==============================================================================
def default_devtools_port_candidates() -> tuple[Path, ...]:
    """Retorna os caminhos possíveis do arquivo DevToolsActivePort por sistema operacional."""
    home = Path.home()
    if sys.platform == "win32":
        local_app_data = home / "AppData" / "Local"
        return (local_app_data / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",)
    if sys.platform == "darwin":
        return (
            home / "Library" / "Application Support" / "Google" / "Chrome" / "DevToolsActivePort",
        )
    return (
        home / ".config" / "google-chrome" / "DevToolsActivePort",
        home / ".config" / "chromium" / "DevToolsActivePort",
    )

def resolve_config_path(raw_path: str | Path, base_dir: Path = BASE_DIR) -> Path:
    """Resolve caminhos relativos a partir de base_dir e expande '~'."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()

@dataclass(frozen=True)
class Config:
    # Arquivos e pastas
    extension_dir: Path = BASE_DIR / "Classroom-extesion"
    urls_file: Path = BASE_DIR / "urls_classroom.txt"
    downloads_dir: Path = BASE_DIR / "downloads"

    # Conexão com o Google Chrome normal (chrome://inspect/#remote-debugging)
    cdp_url: str = "http://127.0.0.1:9222"
    devtools_port_candidates: tuple[Path, ...] = field(
        default_factory=default_devtools_port_candidates
    )

    # Identificação da extensão (detectada automaticamente pelo nome no manifest.json)
    target_extension_name: str = "Drive Private Video Downloader"
    extension_id: Optional[str] = None

    # Concorrência e timeouts
    max_concurrent_downloads: int = 3
    capture_timeout_sec: int = 45
    reload_if_no_capture_sec: int = 20
    download_timeout_sec: int = 5400  # 90 minutos por vídeo
    page_goto_timeout_ms: int = 60000
    poll_interval_ms: int = 1000

    @classmethod
    def from_json_file(cls, config_path: Path) -> "Config":
        """Constrói uma instância de Config mesclando valores padrão com o arquivo JSON."""
        defaults = cls()
        if not config_path.exists():
            raise FileNotFoundError(f"Arquivo de configuração não encontrado: {config_path}")

        with config_path.open("r", encoding="utf-8") as f:
            data: dict[str, Any] = json.load(f)

        if not isinstance(data, dict):
            raise ValueError(f"O conteúdo de {config_path} deve ser um objeto JSON válido.")

        base_dir = config_path.parent

        raw_candidates = data.get("devtools_port_candidates")
        if raw_candidates:
            candidates = tuple(resolve_config_path(p, base_dir) for p in raw_candidates)
        else:
            candidates = defaults.devtools_port_candidates

        raw_ext_id = data.get("extension_id", defaults.extension_id)
        extension_id = str(raw_ext_id).strip() if raw_ext_id else None

        return cls(
            extension_dir=resolve_config_path(
                data.get("extension_dir", defaults.extension_dir), base_dir
            ),
            urls_file=resolve_config_path(
                data.get("urls_file", defaults.urls_file), base_dir
            ),
            downloads_dir=resolve_config_path(
                data.get("downloads_dir", defaults.downloads_dir), base_dir
            ),
            cdp_url=str(data.get("cdp_url", defaults.cdp_url)),
            devtools_port_candidates=candidates,
            target_extension_name=str(
                data.get("target_extension_name", defaults.target_extension_name)
            ),
            extension_id=extension_id,
            max_concurrent_downloads=int(
                data.get("max_concurrent_downloads", defaults.max_concurrent_downloads)
            ),
            capture_timeout_sec=int(
                data.get("capture_timeout_sec", defaults.capture_timeout_sec)
            ),
            reload_if_no_capture_sec=int(
                data.get("reload_if_no_capture_sec", defaults.reload_if_no_capture_sec)
            ),
            download_timeout_sec=int(
                data.get("download_timeout_sec", defaults.download_timeout_sec)
            ),
            page_goto_timeout_ms=int(
                data.get("page_goto_timeout_ms", defaults.page_goto_timeout_ms)
            ),
            poll_interval_ms=int(
                data.get("poll_interval_ms", defaults.poll_interval_ms)
            ),
        )

def parse_args() -> Config:
    # Primeiro estágio: identifica o caminho do arquivo de configuração
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_FILE,
    )
    pre_args, _ = pre_parser.parse_known_args()
    config_path = pre_args.config.expanduser().resolve()

    base_config = Config.from_json_file(config_path)

    # Segundo estágio: permite sobrescrever parâmetros pontuais via linha de comando
    parser = argparse.ArgumentParser(
        description="Automatiza o download de vídeos do Google Drive/Classroom usando a extensão no Chrome."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=config_path,
        help=f"Caminho para o arquivo config.json (padrão: {DEFAULT_CONFIG_FILE.name})",
    )
    parser.add_argument(
        "-u",
        "--urls",
        type=Path,
        default=base_config.urls_file,
        help=f"Arquivo .txt com uma URL por linha (padrão: {base_config.urls_file.name})",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=base_config.downloads_dir,
        help=f"Pasta onde os vídeos serão salvos (padrão: {base_config.downloads_dir})",
    )
    parser.add_argument(
        "-c",
        "--concurrency",
        type=int,
        default=base_config.max_concurrent_downloads,
        choices=[1, 2, 3],
        help=f"Quantidade máxima de downloads simultâneos (1 a 3; padrão: {base_config.max_concurrent_downloads})",
    )
    parser.add_argument(
        "--cdp-url",
        default=base_config.cdp_url,
        help=f"URL HTTP de fallback do DevTools caso DevToolsActivePort não exista (padrão: {base_config.cdp_url})",
    )
    parser.add_argument(
        "--extension-id",
        default=base_config.extension_id,
        help="ID manual da extensão (opcional; normalmente detectado automaticamente)",
    )
    args = parser.parse_args()

    return Config(
        extension_dir=base_config.extension_dir,
        urls_file=args.urls.expanduser().resolve(),
        downloads_dir=args.output.expanduser().resolve(),
        cdp_url=args.cdp_url,
        devtools_port_candidates=base_config.devtools_port_candidates,
        target_extension_name=base_config.target_extension_name,
        extension_id=args.extension_id,
        max_concurrent_downloads=args.concurrency,
        capture_timeout_sec=base_config.capture_timeout_sec,
        reload_if_no_capture_sec=base_config.reload_if_no_capture_sec,
        download_timeout_sec=base_config.download_timeout_sec,
        page_goto_timeout_ms=base_config.page_goto_timeout_ms,
        poll_interval_ms=base_config.poll_interval_ms,
    )

# ==============================================================================
# ESTRUTURAS DE APOIO E LOG
# ==============================================================================
@dataclass
class DownloadSlot:
    """Representa uma aba do navegador dedicada a capturar e baixar um vídeo."""

    idx: int
    page: Optional[Page] = None
    state: str = "idle"  # idle | capturing | downloading
    url_idx: Optional[int] = None
    url: Optional[str] = None
    start_wait: float = 0.0
    reloaded: bool = False
    rid: Optional[str] = None
    dl_start: float = 0.0
    percent: int = 0
    completed_bytes: int = 0
    total_bytes: int = 0
    status: Optional[str] = None
    saved: bool = False
    save_error: Optional[str] = None

    def start_capture(self, url_idx: int, url: str) -> None:
        self.state = "capturing"
        self.url_idx = url_idx
        self.url = url
        self.start_wait = time.time()
        self.reloaded = False
        self.rid = None
        self.saved = False
        self.save_error = None
        self.percent = 0
        self.completed_bytes = 0
        self.total_bytes = 0
        self.status = "capturing"

    def start_download(self, request_id: str) -> None:
        self.rid = request_id
        self.state = "downloading"
        self.dl_start = time.time()

    def close_page(self) -> None:
        if self.page is None:
            return
        try:
            self.page.close()
        except Exception:
            pass
        self.page = None

    def reset(self) -> None:
        self.close_page()
        self.state = "idle"
        self.url_idx = None
        self.url = None
        self.rid = None
        self.percent = 0
        self.completed_bytes = 0
        self.total_bytes = 0
        self.status = None
        self.saved = False
        self.save_error = None
        self.reloaded = False


def format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


class ConsoleProgressLogger:
    """Gerencia logs de eventos e a linha única de progresso no terminal."""

    def __init__(self) -> None:
        self._last_status_line = ""

    def log(self, message: str) -> None:
        if self._last_status_line:
            print(flush=True)
            self._last_status_line = ""
        print(message, flush=True)

    def update_status(self, slots: list[DownloadSlot], total_urls: int) -> None:
        active_parts = []
        for slot in slots:
            if slot.url_idx is None:
                continue
            label = f"#{slot.idx} ({slot.url_idx + 1}/{total_urls})"
            if slot.state == "capturing":
                active_parts.append(f"{label}: capturando")
            elif slot.state == "downloading":
                if slot.total_bytes > 0:
                    size_info = f" ({format_mb(slot.completed_bytes)} / {format_mb(slot.total_bytes)})"
                elif slot.completed_bytes > 0:
                    size_info = f" ({format_mb(slot.completed_bytes)})"
                else:
                    size_info = ""
                active_parts.append(f"{label}: {slot.percent}%{size_info}")

        if not active_parts:
            return

        status_line = "  |  ".join(active_parts)
        if status_line != self._last_status_line:
            padding = " " * max(0, len(self._last_status_line) - len(status_line))
            print(f"\r{status_line}{padding}", end="", flush=True)
            self._last_status_line = status_line

    def finish(self) -> None:
        if self._last_status_line:
            print(flush=True)
            self._last_status_line = ""


# ==============================================================================
# UTILITÁRIOS DE ARQUIVOS, CONEXÃO E EXTENSÃO
# ==============================================================================
def load_urls(urls_file: Path) -> list[str]:
    if not urls_file.exists():
        raise FileNotFoundError(
            f"Arquivo de URLs não encontrado: {urls_file}\n"
            "Crie o arquivo (ou copie urls_classroom.example.txt) com uma URL do Drive por linha."
        )

    with urls_file.open("r", encoding="utf-8") as f:
        return [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]



def sanitize_video_filename(raw_title: str) -> str:
    """Replica a sanitização de nome de arquivo usada pelo background.js."""
    title = re.sub(r'[\\/:*?"<>|]', "_", raw_title or "video")
    title = re.sub(r"\s+", " ", title)
    title = re.sub(r"^[\s.]+|[\s.]+$", "", title)
    title = re.sub(r"\.mp4$", "", title, flags=re.IGNORECASE)
    if len(title) > 200:
        title = title[:200]
    return f"{title}.mp4"


def file_already_downloaded(downloads_dir: Path, filename: str) -> bool:
    target = downloads_dir / filename
    return target.is_file() and target.stat().st_size > 0


def unique_target_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate

    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def resolve_cdp_endpoint(config: Config) -> str:
    """Obtém a URL WebSocket do DevToolsActivePort (Chrome 136+) com fallback HTTP."""
    for candidate in config.devtools_port_candidates:
        if not candidate.is_file():
            continue
        lines = [
            line.strip()
            for line in candidate.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/"):
            return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    return config.cdp_url


def connect_to_chrome(playwright, config: Config) -> Optional[Browser]:
    endpoint = resolve_cdp_endpoint(config)
    try:
        return playwright.chromium.connect_over_cdp(endpoint)
    except Exception as exc:
        print(f"Não foi possível conectar ao Chrome normal em {endpoint}.")
        print("Antes de rodar este script:")
        print("  1. Abra o Google Chrome normal.")
        print(
            "  2. Acesse chrome://extensions, ative 'Modo do desenvolvedor', "
            f"clique em 'Carregar sem compactação' e selecione: {config.extension_dir}"
        )
        print("  3. Acesse chrome://inspect/#remote-debugging e ative a depuração remota (porta 9222).")
        print(f"Detalhe técnico: {exc}")
        return None


def find_extension_id(context: BrowserContext, config: Config) -> Optional[str]:
    if config.extension_id:
        return config.extension_id

    for worker in context.service_workers:
        if not worker.url.startswith("chrome-extension://"):
            continue
        try:
            name = worker.evaluate("() => chrome.runtime.getManifest()?.name || ''")
        except Exception:
            name = ""
        if name == config.target_extension_name:
            return worker.url.split("/")[2]
    return None


def open_extension_popup(context: BrowserContext, extension_id: str) -> Optional[Page]:
    popup_page = context.new_page()
    try:
        popup_page.goto(
            f"chrome-extension://{extension_id}/popup.html",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        return popup_page
    except Exception as exc:
        print(f"Não foi possível abrir o popup da extensão (ID: {extension_id}).")
        print(
            "Verifique em chrome://extensions se a extensão está carregada ou informe "
            "o ID manualmente via --extension-id."
        )
        print(f"Detalhe técnico: {exc}")
        popup_page.close()
        return None


def send_extension_message(popup_page: Page, message: dict):
    return popup_page.evaluate(
        """(msg) => new Promise((resolve) => {
            chrome.runtime.sendMessage(msg, (resp) => resolve(resp || null));
        })""",
        message,
    )


def configure_extension(popup_page: Page) -> None:
    send_extension_message(popup_page, {"type": "setEnabled", "enabled": True, "tabId": 0})
    # Mantém auto-download desativado para o script decidir se pula arquivos já existentes
    send_extension_message(popup_page, {"type": "setAutoDownload", "enabled": False})
    send_extension_message(popup_page, {"type": "clearHistory"})


def ensure_google_login(page: Page, logger: ConsoleProgressLogger, prefix: str = "") -> None:
    if "accounts.google.com" not in page.url:
        return
    label = f"{prefix} " if prefix else ""
    logger.log(f"{label}Faça login na sua conta Google na janela do Chrome para continuar...")
    page.wait_for_url(
        lambda u: "drive.google.com" in u and "accounts.google.com" not in u,
        timeout=0,
    )
    page.wait_for_load_state("load")


# ==============================================================================
# GERENCIAMENTO DOS SLOTS DE DOWNLOAD
# ==============================================================================
def create_slots(count: int) -> list[DownloadSlot]:
    return [DownloadSlot(idx=idx + 1) for idx in range(count)]


def open_slot_page(
    slot: DownloadSlot,
    context: BrowserContext,
    downloads_dir: Path,
    logger: ConsoleProgressLogger,
) -> Page:
    slot.close_page()
    page = context.new_page()

    def _on_download(download) -> None:
        try:
            if file_already_downloaded(downloads_dir, download.suggested_filename):
                download.cancel()
                logger.log(f"[Slot {slot.idx}] [Pulado] Já existe: {download.suggested_filename}")
                return
            target = unique_target_path(downloads_dir, download.suggested_filename)
            download.save_as(str(target))
            logger.log(f"[Slot {slot.idx}] [Salvo] {target}")
        except Exception as exc:
            slot.save_error = str(exc)
            logger.log(f"[Slot {slot.idx}] [Erro ao salvar] {exc}")
        finally:
            slot.saved = True

    page.on("download", _on_download)
    page.on("dialog", lambda dialog: dialog.accept())
    slot.page = page
    return page


def assign_next_url(
    slot: DownloadSlot,
    context: BrowserContext,
    url_idx: int,
    url: str,
    total_urls: int,
    config: Config,
    logger: ConsoleProgressLogger,
) -> None:
    page = open_slot_page(slot, context, config.downloads_dir, logger)
    slot.start_capture(url_idx, url)
    logger.log(f"[Slot {slot.idx}] [{url_idx + 1}/{total_urls}] {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=config.page_goto_timeout_ms)
    ensure_google_login(page, logger, prefix=f"[Slot {slot.idx}]")


def process_capturing_slot(
    slot: DownloadSlot,
    popup_page: Page,
    progress_map: dict,
    requests_map: dict,
    assigned_rids: set[str],
    config: Config,
    logger: ConsoleProgressLogger,
) -> None:
    # Verifica se o auto-download da extensão já iniciou
    new_prog_rid = next(
        (rid for rid in progress_map.keys() if rid not in assigned_rids),
        None,
    )
    if new_prog_rid:
        assigned_rids.add(new_prog_rid)
        slot.start_download(new_prog_rid)
        return

    # Caso contrário, verifica se o stream já foi capturado e dispara manualmente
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
        assigned_rids.add(ready_rid)
        video_title = requests_map[ready_rid].get("videoTitle", "")
        expected_filename = sanitize_video_filename(video_title)
        if file_already_downloaded(config.downloads_dir, expected_filename):
            logger.log(f"[Slot {slot.idx}] [Pulado] Arquivo já existe: {expected_filename}")
            slot.reset()
            return

        send_extension_message(popup_page, {"type": "startDownload", "requestId": ready_rid})
        slot.start_download(ready_rid)
        return

    elapsed = time.time() - slot.start_wait
    if not slot.reloaded and elapsed >= config.reload_if_no_capture_sec:
        slot.reloaded = True
        logger.log(f"[Slot {slot.idx}] Stream ainda não capturado; recarregando página...")
        slot.page.reload(wait_until="domcontentloaded", timeout=config.page_goto_timeout_ms)
    elif elapsed >= config.capture_timeout_sec:
        logger.log(f"[Slot {slot.idx}] [Aviso] Nenhum stream capturado nesta URL; pulando.")
        slot.reset()


def process_downloading_slot(
    slot: DownloadSlot,
    progress_map: dict,
    total_urls: int,
    config: Config,
    logger: ConsoleProgressLogger,
) -> None:
    info = progress_map.get(slot.rid) or {}
    status = info.get("status")
    slot.status = status or "downloading"
    slot.percent = info.get("percent", slot.percent)
    slot.completed_bytes = info.get("completed") or slot.completed_bytes
    slot.total_bytes = info.get("total") or slot.total_bytes

    if status in ("completed", "error", "cancelled"):
        if status == "completed":
            save_wait = time.time()
            while not slot.saved and (time.time() - save_wait) < 5:
                slot.page.wait_for_timeout(200)
            url_num = (slot.url_idx + 1) if slot.url_idx is not None else "?"
            total_info = f" - {format_mb(slot.total_bytes)}" if slot.total_bytes > 0 else ""
            logger.log(f"[Slot {slot.idx}] [{url_num}/{total_urls}] Concluído (100%{total_info}).")
        elif status == "error":
            logger.log(f"[Slot {slot.idx}] [Erro no download] {info.get('error')}")
        elif status == "cancelled":
            logger.log(f"[Slot {slot.idx}] [Download cancelado]")
        slot.reset()
    elif (time.time() - slot.dl_start) >= config.download_timeout_sec:
        logger.log(f"[Slot {slot.idx}] [Aviso] Tempo limite de download atingido; avançando.")
        slot.reset()


def run_download_queue(
    slots: list[DownloadSlot],
    context: BrowserContext,
    urls: list[str],
    popup_page: Page,
    config: Config,
    logger: ConsoleProgressLogger,
) -> None:
    # Garante login no Google Drive antes de iniciar os downloads paralelos
    login_page = context.new_page()
    try:
        login_page.goto(
            "https://drive.google.com/",
            wait_until="domcontentloaded",
            timeout=config.page_goto_timeout_ms,
        )
        ensure_google_login(login_page, logger)
    finally:
        try:
            login_page.close()
        except Exception:
            pass

    next_url_idx = 0
    assigned_rids: set[str] = set()

    while next_url_idx < len(urls) or any(s.state != "idle" for s in slots):
        # Inicia captura em no máximo 1 slot por vez para evitar ambiguidade de requestId
        capturing_now = any(s.state == "capturing" for s in slots)
        if not capturing_now and next_url_idx < len(urls):
            idle_slot = next((s for s in slots if s.state == "idle"), None)
            if idle_slot is not None:
                assign_next_url(
                    idle_slot, context, next_url_idx, urls[next_url_idx], len(urls), config, logger
                )
                next_url_idx += 1

        prog_resp = send_extension_message(popup_page, {"type": "getProgress"}) or {}
        progress_map = prog_resp.get("progress") or {}
        req_resp = send_extension_message(popup_page, {"type": "getRequests"}) or {}
        requests_map = req_resp.get("requests") or {}

        for slot in slots:
            if slot.state == "capturing":
                process_capturing_slot(
                    slot, popup_page, progress_map, requests_map, assigned_rids, config, logger
                )
            elif slot.state == "downloading":
                process_downloading_slot(slot, progress_map, len(urls), config, logger)

        logger.update_status(slots, len(urls))
        popup_page.wait_for_timeout(config.poll_interval_ms)

    logger.finish()


# ==============================================================================
# PONTO DE ENTRADA
# ==============================================================================
def main() -> None:
    config = parse_args()
    urls = load_urls(config.urls_file)
    if not urls:
        print("Nenhuma URL encontrada no arquivo.")
        return

    config.downloads_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = connect_to_chrome(playwright, config)
        if browser is None:
            return

        if not browser.contexts:
            print("Nenhum contexto encontrado no Chrome conectado.")
            browser.close()
            return

        context = browser.contexts[0]
        extension_id = find_extension_id(context, config)
        if extension_id is None:
            print(f"Extensão '{config.target_extension_name}' não encontrada no Chrome.")
            print(
                "Carregue a extensão em chrome://extensions ('Modo do desenvolvedor' -> "
                f"'Carregar sem compactação' -> {config.extension_dir}) ou passe --extension-id."
            )
            browser.close()
            return

        popup_page = open_extension_popup(context, extension_id)
        if popup_page is None:
            browser.close()
            return

        print(f"Conectado ao Chrome normal. Extensão: {extension_id}", flush=True)
        configure_extension(popup_page)

        logger = ConsoleProgressLogger()
        num_slots = min(config.max_concurrent_downloads, len(urls))
        slots = create_slots(num_slots)

        try:
            run_download_queue(slots, context, urls, popup_page, config, logger)
        finally:
            for slot in slots:
                slot.close_page()
            try:
                popup_page.close()
            except Exception:
                pass
            browser.close()


if __name__ == "__main__":
    main()
