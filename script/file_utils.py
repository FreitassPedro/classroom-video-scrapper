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