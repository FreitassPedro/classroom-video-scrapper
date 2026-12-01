import argparse
from dataclasses import dataclass, field, fields, replace
import json
from pathlib import Path
import sys
from typing import Any, Optional, get_args, get_origin, get_type_hints

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent


def _default_config_path() -> Path:
    for candidate in (
        BASE_DIR / "config.json",
        PROJECT_ROOT / "config.json",
        Path.cwd() / "config.json",
    ):
        if candidate.is_file():
            return candidate
    return PROJECT_ROOT / "config.json"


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
    path = Path(raw).expanduser()
    return (path if path.is_absolute() else base_dir / path).resolve()


def _coerce_value(target_type: Any, raw_value: Any, base_dir: Path) -> Any:
    origin = get_origin(target_type)
    args = get_args(target_type)

    if origin is not None and type(None) in args:
        if raw_value in (None, ""):
            return None
        inner_type = next(t for t in args if t is not type(None))
        return _coerce_value(inner_type, raw_value, base_dir)

    if origin is tuple and args and args[0] is Path:
        return tuple(resolve_path(item, base_dir) for item in raw_value)

    if target_type is Path:
        return resolve_path(raw_value, base_dir)
    if target_type is int:
        return int(raw_value)
    if target_type is str:
        return str(raw_value).strip()

    return raw_value


@dataclass(frozen=True)
class Config:
    extension_dir: Path = Path("Classroom-extesion")
    urls_file: Path = Path("urls_classroom.txt")
    downloads_dir: Path = Path("downloads")
    cdp_url: str = "http://127.0.0.1:9222"
    devtools_port_candidates: tuple[Path, ...] = field(default_factory=default_devtools_candidates)
    target_extension_name: str = "Drive Private Video Downloader"
    extension_id: Optional[str] = None
    max_concurrent_downloads: int = 3
    capture_timeout_sec: int = 45
    reload_if_no_capture_sec: int = 20
    download_timeout_sec: int = 5400
    page_goto_timeout_ms: int = 60000
    poll_interval_ms: int = 1000

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_dir: Path) -> "Config":
        type_hints = get_type_hints(cls)
        parsed_fields: dict[str, Any] = {}

        for f in fields(cls):
            field_type = type_hints[f.name]
            if f.name in data and data[f.name] not in (None, []):
                parsed_fields[f.name] = _coerce_value(field_type, data[f.name], base_dir)
            elif field_type is Path:
                parsed_fields[f.name] = resolve_path(f.default, base_dir)

        return cls(**parsed_fields)


def _extract_config_path() -> Path:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path, default=_default_config_path())
    args, _ = pre.parse_known_args()
    return args.config.expanduser().resolve()


def _build_cli_parser(defaults: Config, cfg_path: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download automatizado de vídeos do Drive/Classroom.")
    parser.add_argument("--config", type=Path, default=cfg_path)
    parser.add_argument("-u", "--urls", dest="urls_file", type=Path, help=f"Padrão: {defaults.urls_file.name}")
    parser.add_argument("-o", "--output", dest="downloads_dir", type=Path, help=f"Padrão: {defaults.downloads_dir.name}")
    parser.add_argument("-c", "--concurrency", dest="max_concurrent_downloads", type=int, choices=[1, 2, 3], help=f"Padrão: {defaults.max_concurrent_downloads}")
    parser.add_argument("--cdp-url", dest="cdp_url", help=f"Padrão: {defaults.cdp_url}")
    parser.add_argument("--extension-id", dest="extension_id", help="ID manual da extensão")
    return parser


def load_config() -> Config:
    cfg_path = _extract_config_path()
    if not cfg_path.exists():
        raise FileNotFoundError(f"Arquivo de configuração não encontrado: {cfg_path}")

    raw_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    base_cfg = Config.from_dict(raw_data, base_dir=cfg_path.parent)

    cli_args = vars(_build_cli_parser(base_cfg, cfg_path).parse_args())
    cli_args.pop("config", None)

    overrides = {
        key: (resolve_path(val, Path.cwd()) if isinstance(val, Path) else val)
        for key, val in cli_args.items()
        if val is not None
    }
    return replace(base_cfg, **overrides)