from playwright.sync_api import sync_playwright
from browser_utils import (
    ensure_drive_session,
    find_extension_id,
    resolve_cdp_endpoint,
    setup_extension,
)
from config import load_config
from downloader import DownloadQueue
from file_utils import index_downloaded_files, load_url_cache, load_urls


def main():
    # 1. Carrega configurações e URLs
    cfg = load_config()
    all_urls = load_urls(cfg.urls_file)
    if not all_urls:
        print("Nenhuma URL encontrada.")
        return

    # 2. Filtra vídeos já baixados pelo índice e cache
    cfg.downloads_dir.mkdir(parents=True, exist_ok=True)
    indexed_keys = index_downloaded_files(cfg.downloads_dir)
    cache_path = cfg.downloads_dir / ".downloaded_urls.json"
    url_cache = load_url_cache(cache_path, indexed_keys)

    pending_urls = [url for url in all_urls if url not in url_cache]
    if not pending_urls:
        print("Todos os vídeos da lista já foram baixados.")
        return

    # 3. Conecta ao Chrome e prepara a extensão
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(resolve_cdp_endpoint(cfg))
        context = browser.contexts[0]

        ext_id = find_extension_id(context, cfg)
        if not ext_id:
            print(f"Extensão '{cfg.target_extension_name}' não encontrada em {cfg.extension_dir}.")
            browser.close()
            return

        popup = setup_extension(context, ext_id)
        try:
            ensure_drive_session(context, cfg.page_goto_timeout_ms)

            # 4. Executa a fila de downloads
            queue = DownloadQueue(context, popup, pending_urls, cfg, indexed_keys, url_cache, cache_path)
            queue.run()
        finally:
            popup.close()
            browser.close()


if __name__ == "__main__":
    main()