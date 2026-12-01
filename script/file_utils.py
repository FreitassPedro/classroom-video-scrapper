import json
from pathlib import Path
import re
import unicodedata

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi"}
MIN_VALID_BYTES = 10 * 1024  # 10 KB


def load_urls(urls_file: Path) -> list[str]:
    if not urls_file.exists():
        raise FileNotFoundError(f"Arquivo de URLs não encontrado: {urls_file}")
    return [
        line.strip()
        for line in urls_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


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


def index_downloaded_files(downloads_dir: Path) -> set[str]:
    """Cria um índice em memória com as chaves normalizadas de todos os vídeos válidos."""
    keys: set[str] = set()
    if not downloads_dir.is_dir():
        return keys

    for entry in downloads_dir.rglob("*"):
        if not entry.is_file() or entry.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            if entry.stat().st_size >= MIN_VALID_BYTES:
                key = normalize_key(entry.name)
                if key:
                    keys.add(key)
        except OSError:
            continue
    return keys


def is_already_downloaded(filename: str, indexed_keys: set[str]) -> bool:
    key = normalize_key(filename)
    return bool(key) and key in indexed_keys


def load_url_cache(cache_path: Path, indexed_keys: set[str]) -> dict[str, str]:
    """Carrega o mapeamento {url: filename} validando se o arquivo continua no índice."""
    if not cache_path.is_file():
        return {}
    try:
        raw: dict[str, str] = json.loads(cache_path.read_text(encoding="utf-8"))
        return {
            url: fname
            for url, fname in raw.items()
            if is_already_downloaded(fname, indexed_keys)
        }
    except Exception:
        return {}


def save_url_cache(cache_path: Path, cache: dict[str, str]) -> None:
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def unique_path(directory: Path, filename: str) -> Path:
    target = directory / filename
    if not target.exists():
        return target
    counter = 1
    while (alt := directory / f"{target.stem} ({counter}){target.suffix}").exists():
        counter += 1
    return alt