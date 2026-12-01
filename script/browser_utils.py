from typing import Any, Optional
from playwright.sync_api import BrowserContext, Page
from config import Config


def resolve_cdp_endpoint(cfg: Config) -> str:
    for candidate in cfg.devtools_port_candidates:
        if candidate.is_file():
            lines = [l.strip() for l in candidate.read_text(encoding="utf-8").splitlines() if l.strip()]
            if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/"):
                return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    return cfg.cdp_url


def find_extension_id(context: BrowserContext, cfg: Config) -> Optional[str]:
    if cfg.extension_id:
        return cfg.extension_id
    for worker in context.service_workers:
        if worker.url.startswith("chrome-extension://"):
            try:
                if worker.evaluate("() => chrome.runtime.getManifest()?.name || ''") == cfg.target_extension_name:
                    return worker.url.split("/")[2]
            except Exception:
                pass
    return None


def ext_msg(popup: Page, msg: dict) -> Any:
    return popup.evaluate(
        "(m) => new Promise((r) => chrome.runtime.sendMessage(m, (res) => r(res || null)))",
        msg,
    )


def open_tracked_page(context: BrowserContext, popup: Page) -> tuple[Page, Optional[int]]:
    """Abre uma nova aba e retorna a instância Page junto com seu tabId interno do Chrome."""
    before_ids = set(popup.evaluate("async () => (await chrome.tabs.query({})).map(t => t.id)"))
    page = context.new_page()
    after_ids = set(popup.evaluate("async () => (await chrome.tabs.query({})).map(t => t.id)"))
    diff = after_ids - before_ids
    return page, next(iter(diff), None)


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
    slot.update(
        page=None,
        tab_id=None,
        state="idle",
        url_idx=None,
        rid=None,
        reloaded=False,
        saved=False,
        skipped=False,
    )