#!/usr/bin/env python3
"""agk2img: independent OpenAI-compatible image API CLI.

This script intentionally keeps a small standard-library-only surface so it can
run inside agent workspaces without package installation.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError, as_completed
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import getpass
import hashlib
import glob
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib import error, request
import uuid
from urllib.parse import quote
from xml.etree import ElementTree

from agk2config import BASE_URL as SHARED_BASE_URL
from agk2config import config_path as shared_config_path
from agk2config import get_api_key as shared_get_api_key
from agk2config import load_config as shared_load_config
from agk2config import save_config as shared_save_config


APP_NAME = "agk2img"
VERSION = "0.10.0"
BASE_URL = SHARED_BASE_URL
ENV_API_KEY = "AGK2K12_API_KEY"
SUPPORTED_MODELS = (
    "gpt-image-flash",
    "gpt-image-pro",
    "gpt-image-ultra",
    "gpt-image-2",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.6-flare",
    "gpt-image-2.6-sunburst",
)
GPT_IMAGE_26_MODELS = frozenset({"gpt-image-2.6-flare", "gpt-image-2.6-sunburst"})
IMAGE_26_FIELDS = ("complexity", "frame_count", "frame_duration_ms")
DEFAULT_MODEL = "gpt-image-flash"
DEFAULT_SIZE = "auto"
DEFAULT_QUALITY = "medium"
DEFAULT_FORMAT = "png"
DEFAULT_OUTPUT = "output/imagegen/output.png"
DEFAULT_TIMEOUT = 300
DEFAULT_REQUEST_RETRIES = 0
DEFAULT_DOWNLOAD_RETRIES = 2
DEFAULT_PROGRESS_INTERVAL = 30
DEFAULT_ASYNC_POLL_INTERVAL = 3.0
DEFAULT_ASYNC_MAX_WAIT = 1800
ASYNC_PENDING_STATES = frozenset({
    "queued", "queueing", "pending", "submitted", "preparing", "in_progress",
    "processing", "running",
})
ASYNC_SUCCESS_STATES = frozenset({"completed", "complete", "succeeded", "success", "ready", "done"})
ASYNC_FAILURE_STATES = frozenset({"failed", "failure", "error", "cancelled", "canceled", "expired", "rejected"})
# Kept as an import-compatible alias for callers of older versions.
DEFAULT_RETRIES = DEFAULT_REQUEST_RETRIES
PARENT_TIMEOUT_MARGIN = 60
MAX_N = 10


class CliError(Exception):
    pass


class ApiError(CliError):
    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class ImageTaskFailed(CliError):
    pass


class NoTaskRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward the gateway bearer token to another location.


def state_dir() -> Path:
    return Path.home() / ".agk2img"


def config_path() -> Path:
    return shared_config_path("AGK2IMG_CONFIG")


def read_json(path: Path, fallback: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True))
    if os.name != "nt":
        path.chmod(0o600)


def write_manifest(path: Optional[str], entries: List[Dict[str, Any]], announce: bool = True) -> None:
    if not path:
        return
    target = Path(path)
    atomic_write_text(target, json.dumps(entries, indent=2, sort_keys=True))
    if announce:
        print(f"Wrote manifest {target}")


def log_progress(message: str) -> None:
    print(f"[{utc_now()}] {message}", file=sys.stderr, flush=True)


def retry_backoff_seconds(retries: int) -> int:
    return sum(min(2 ** index, 8) for index in range(max(0, retries)))


def recommended_parent_timeout_seconds(timeout: int, retries: int) -> int:
    return timeout * (max(0, retries) + 1) + retry_backoff_seconds(retries) + PARENT_TIMEOUT_MARGIN


def load_config() -> Dict[str, Any]:
    try:
        return shared_load_config("AGK2IMG_CONFIG")
    except ValueError as exc:
        raise CliError(str(exc)) from exc


def save_config(config: Dict[str, Any]) -> None:
    try:
        shared_save_config(config, "AGK2IMG_CONFIG")
    except (OSError, ValueError) as exc:
        raise CliError(f"无法保存配置: {exc}") from exc


def remove_config() -> None:
    config = load_config()
    config.pop("api_key", None)
    save_config(config)


def normalize_model(value: Any) -> str:
    model = str(value or "").strip()
    if model not in SUPPORTED_MODELS:
        supported = ", ".join(SUPPORTED_MODELS)
        raise CliError(f"Unsupported model: {model or '<empty>'}. Choose one of: {supported}.")
    return model


def configured_model(config: Optional[Dict[str, Any]] = None) -> str:
    settings = config if config is not None else load_config()
    saved_model = settings.get("image_model") or (settings.get("model") if os.environ.get("AGK2IMG_CONFIG") else None)
    return saved_model if saved_model in SUPPORTED_MODELS else DEFAULT_MODEL


def selected_model(args: argparse.Namespace) -> str:
    requested = getattr(args, "model", None)
    return normalize_model(requested) if requested else configured_model()


def uses_async_images(model: Optional[str], requested: bool = True) -> bool:
    return bool(requested)


def model_endpoint(model: str, operation: str) -> str:
    return "images/generations" if operation == "generate" else "images/edits"


def manifest_endpoint(endpoint: str) -> str:
    return f"/v1/{endpoint.lstrip('/')}"


def runtime_state() -> Dict[str, Any]:
    config = load_config()
    try:
        api_key = shared_get_api_key(config, required=False)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    return {
        "base_url": BASE_URL,
        "api_key": api_key,
        "base_url_source": "fixed",
        "api_key_source": "env" if os.getenv(ENV_API_KEY) else ("config" if config.get("api_key") else None),
        "model": configured_model(config),
        "model_source": "config" if (config.get("image_model") in SUPPORTED_MODELS or config.get("model") in SUPPORTED_MODELS) else "default",
        "supported_models": list(SUPPORTED_MODELS),
        "configured": bool(api_key),
        "config_path": str(config_path()),
    }


def redact_key(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    if len(value) <= 8:
        return "<set>"
    return f"{value[:3]}...{value[-4:]}"


def public_state() -> Dict[str, Any]:
    state = runtime_state()
    state["client_version"] = VERSION
    state["default_request_retries"] = DEFAULT_REQUEST_RETRIES
    state["default_download_retries"] = DEFAULT_DOWNLOAD_RETRIES
    state["api_key"] = "<set>" if state["api_key"] else None
    state["api_key_preview"] = redact_key(runtime_state().get("api_key"))
    return state


def normalize_base_url(value: str) -> str:
    base = value.strip().rstrip("/")
    if not base:
        raise CliError("Base URL cannot be empty.")
    return base if base.endswith("/v1") else f"{base}/v1"


def endpoint_url(state: Dict[str, Any], endpoint: str) -> str:
    return f"{normalize_base_url(BASE_URL)}/{endpoint.lstrip('/')}"


def require_config() -> Dict[str, Any]:
    state = runtime_state()
    if not state.get("api_key"):
        raise CliError(
            f"{APP_NAME} needs an API key. Set {ENV_API_KEY} "
            "or run `python scripts/agk2k12.py configure --prompt-key`."
        )
    return state


def clean_prompt_text(value: str) -> str:
    return value.lstrip("\ufeff").strip()


def apply_preset(args: argparse.Namespace) -> None:
    preset = getattr(args, "preset", None)
    if not preset or preset == "standard":
        return
    if preset == "draft":
        if getattr(args, "quality", None) == DEFAULT_QUALITY:
            args.quality = "low"
        # Keep the provider's automatic framing choice. Forcing a square here
        # discards an aspect-ratio request that was expressed in the prompt.
        if getattr(args, "timeout", None) == DEFAULT_TIMEOUT:
            args.timeout = 180
        return
    if preset == "final":
        if getattr(args, "quality", None) == DEFAULT_QUALITY:
            args.quality = "high"
        if getattr(args, "timeout", None) == DEFAULT_TIMEOUT:
            args.timeout = 600
        return
    raise CliError(f"Unsupported preset: {preset}")


def read_prompt(prompt: Optional[str], prompt_file: Optional[str], prompt_stdin: bool = False) -> str:
    sources = sum(1 for value in (prompt, prompt_file, prompt_stdin) if value)
    if sources > 1:
        raise CliError("Use only one of --prompt, --prompt-file, or --prompt-stdin.")
    if prompt_file:
        if prompt_file == "-":
            value = clean_prompt_text(sys.stdin.read())
        else:
            path = Path(prompt_file)
            if not path.exists():
                raise CliError(f"Prompt file not found: {path}")
            value = clean_prompt_text(path.read_text(encoding="utf-8"))
    elif prompt_stdin:
        value = clean_prompt_text(sys.stdin.read())
    else:
        value = clean_prompt_text(prompt or "")
    if not value:
        raise CliError("Missing prompt. Use --prompt, --prompt-file, or --prompt-stdin.")
    return value


def normalize_format(value: Optional[str]) -> str:
    fmt = (value or DEFAULT_FORMAT).lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in {"png", "jpeg", "webp", "gif", "svg"}:
        raise CliError("--output-format must be png, jpeg, jpg, webp, gif, or svg.")
    return fmt


def bounded_integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    # JSONL must not silently truncate floats or treat booleans as integers.
    if isinstance(value, bool) or not re.fullmatch(r"[+-]?\d+", str(value)):
        raise CliError(f"{name} must be an integer between {minimum} and {maximum}.")
    number = int(value)
    if not minimum <= number <= maximum:
        raise CliError(f"{name} must be between {minimum} and {maximum}.")
    return number


def validate_image_request(
    payload: Dict[str, Any], operation: str, images: Iterable[Path] = (),
    mask: Optional[Path] = None, markup: Optional[Path] = None,
    resize_to: Optional[str] = None,
) -> None:
    """Validate new capabilities before reserving outputs or submitting a POST."""
    fmt = payload["output_format"]
    is_26 = payload["model"] in GPT_IMAGE_26_MODELS
    advanced = fmt in {"gif", "svg"} or markup is not None or any(
        payload.get(key) is not None for key in IMAGE_26_FIELDS
    )
    if advanced and not is_26:
        raise CliError("GIF/SVG output, --complexity, frame controls, and --markup require a GPT Image 2.6 model in this CLI.")
    if markup and mask:
        raise CliError("--markup and --mask cannot be combined.")
    if markup and operation == "generate":
        raise CliError("--markup requires edit/img2img/variation with an input image.")
    if payload.get("complexity") is not None and payload["complexity"] not in ("low", "medium", "high"):
        raise CliError("--complexity must be low, medium, or high.")
    if is_26:
        if payload.get("quality") not in ("auto", "low", "medium", "high", "xhigh", "max"):
            raise CliError("GPT Image 2.6 --quality must be auto, low, medium, high, xhigh, or max.")
        if payload.get("input_fidelity") is not None:
            raise CliError("input_fidelity is not documented for GPT Image 2.6; omit it and use the original references, quality, complexity, and preservation instructions.")
        if any(path.suffix.lower() == ".svg" for path in images):
            raise CliError("SVG is an output format, not a supported image-edit input. Supply PNG, JPEG, or WebP references.")
    if fmt != "gif" and any(payload.get(key) is not None for key in ("frame_count", "frame_duration_ms")):
        raise CliError("--frame-count and --frame-duration-ms require --output-format gif.")
    if fmt in {"gif", "svg"}:
        if payload.get("output_compression") is not None:
            raise CliError("GIF/SVG output does not support --output-compression.")
        if resize_to:
            raise CliError("--resize-to is not supported for GIF/SVG; set --size on the API request instead.")
    if fmt == "svg":
        if operation != "generate":
            raise CliError("SVG output is only supported by generate, not image edits.")
        if payload["n"] != 1:
            raise CliError("SVG output requires --n 1.")
    if fmt == "gif":
        if mask:
            raise CliError("GIF output does not support --mask.")
        for key, minimum, maximum in (("frame_count", 2, 16), ("frame_duration_ms", 20, 2000)):
            if payload.get(key) is not None:
                payload[key] = bounded_integer(payload[key], "--" + key.replace("_", "-"), minimum, maximum)
        if payload["size"] != "auto":
            width, height = parse_dimensions(payload["size"])
            if width % 16 or height % 16:
                raise CliError("GIF --size dimensions must be multiples of 16; use auto for provider-selected sizing.")


def validate_markup_inputs(images: List[Path], markup: Optional[Path]) -> None:
    """Check actual PNG transparency and oriented sizes, only for markup edits."""
    if markup is None:
        return
    if not images:
        raise CliError("--markup requires at least one input image.")
    for path in (images[0], markup):
        if not path.is_file():
            raise CliError(f"Image/markup file not found: {path}")
        if path.stat().st_size > 50 * 1024 * 1024:
            raise CliError(f"Image/markup file exceeds 50 MB: {path}")
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise CliError("Markup validation requires Pillow. Install it with `python -m pip install Pillow`.") from exc
    try:
        with Image.open(images[0]) as original, Image.open(markup) as overlay:
            if original.format not in {"PNG", "JPEG", "WEBP"}:
                raise CliError("The first image for --markup must be PNG, JPEG, or WebP.")
            if overlay.format != "PNG":
                raise CliError("--markup must be a transparent PNG overlay, not a flattened image.")
            for image in (original, overlay):
                if image.width * image.height > 16_777_216:
                    raise CliError("The first image and --markup must each contain at most 16,777,216 pixels.")
            # EXIF rotations can swap width and height without changing the file header.
            original_size = original.size
            if original.getexif().get(274) in {5, 6, 7, 8}:
                original_size = original_size[::-1]
            oriented = ImageOps.exif_transpose(overlay)
            if oriented.size != original_size:
                raise CliError("--markup dimensions must match the first image after orientation.")
            if oriented.convert("RGBA").getchannel("A").getextrema()[0] == 255:
                raise CliError("--markup must contain transparent pixels; do not flatten annotations onto the original image.")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise CliError(f"Cannot validate markup images: {exc}") from exc


def image_request_metadata(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {key: payload[key] for key in (
        "output_format", "background", "output_compression", *IMAGE_26_FIELDS,
    ) if payload.get(key) is not None}


def parse_count(value: Any) -> int:
    try:
        count = int(value)
    except Exception as exc:
        raise CliError("--n must be an integer.") from exc
    if count < 1 or count > MAX_N:
        raise CliError(f"--n must be between 1 and {MAX_N}.")
    return count


def parse_dimensions(value: str, flag_name: str = "size") -> Tuple[int, int]:
    if not isinstance(value, str):
        raise CliError(f"{flag_name} must use WIDTHxHEIGHT with positive integers.")
    normalized = value.lower().replace(" ", "")
    try:
        width_text, height_text = normalized.split("x", 1)
        width = int(width_text)
        height = int(height_text)
    except (TypeError, ValueError) as exc:
        raise CliError(f"{flag_name} must use WIDTHxHEIGHT with positive integers.") from exc
    if width < 1 or height < 1:
        raise CliError(f"{flag_name} must use WIDTHxHEIGHT with positive integers.")
    return width, height


def output_paths(out: str, out_dir: Optional[str], output_format: str, count: int) -> List[Path]:
    ext = f".{output_format}"
    if out_dir:
        base = Path(out_dir)
        base.mkdir(parents=True, exist_ok=True)
        return [base / f"image_{index}{ext}" for index in range(1, count + 1)]

    target = Path(out or DEFAULT_OUTPUT)
    if str(target) == str(Path(DEFAULT_OUTPUT)) and output_format in {"gif", "svg"}:
        target = target.with_suffix(ext)
    if (output_format in {"gif", "svg"} or target.suffix.lower() in {".gif", ".svg"}) \
            and target.suffix and target.suffix.lower() != ext:
        raise CliError(f"Output suffix {target.suffix} does not match --output-format {output_format}; use {ext}.")
    if target.suffix == "":
        target = target.with_suffix(ext)
    if count == 1:
        return [target]
    return [target.with_name(f"{target.stem}-{index}{target.suffix}") for index in range(1, count + 1)]


def ensure_targets_available(targets: Iterable[Path], force: bool) -> None:
    if force:
        return
    existing = [path for path in targets if path.exists()]
    if existing:
        rendered = ", ".join(str(path) for path in existing)
        raise CliError(f"Output already exists; no API request was made: {rendered}. Use --force to overwrite.")


def preflight_outputs(targets: List[Path], force: bool, skip_existing: bool) -> bool:
    existing = [path for path in targets if path.exists()]
    if not existing or force:
        return False
    if skip_existing and len(existing) == len(targets):
        print("Skipping API request because all outputs already exist: " + ", ".join(str(path) for path in targets))
        return True
    rendered = ", ".join(str(path) for path in existing)
    hint = "Use --force to overwrite"
    if skip_existing:
        hint += "; partial output sets cannot be skipped safely"
    else:
        hint += " or --skip-existing to skip a complete output set"
    raise CliError(f"Output already exists; no API request was made: {rendered}. {hint}.")


def effective_request_retries(args: argparse.Namespace) -> int:
    if getattr(args, "api_retries", None) is not None:
        return int(args.api_retries)
    if getattr(args, "retries", None) is not None:
        return int(args.retries)
    return DEFAULT_REQUEST_RETRIES


def effective_download_retries(args: argparse.Namespace) -> int:
    if getattr(args, "download_retries", None) is not None:
        return int(args.download_retries)
    if getattr(args, "retries", None) is not None:
        return int(args.retries)
    return DEFAULT_DOWNLOAD_RETRIES


def progress_interval(args: argparse.Namespace) -> int:
    return max(0, int(getattr(args, "progress_interval", DEFAULT_PROGRESS_INTERVAL)))


def lock_path_for_target(target: Path) -> Path:
    return target.with_name(f".{target.name}.agk2img.lock")


def read_lock_metadata(target: Path) -> Optional[Dict[str, Any]]:
    lock_path = lock_path_for_target(target)
    try:
        parsed = json.loads(lock_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return parsed if isinstance(parsed, dict) else None


class OutputReservation:
    """Reserve output paths before a non-idempotent image request."""

    def __init__(
        self,
        targets: Iterable[Path],
        lease_seconds: int,
        request_key: str,
        recover_stale: bool = False,
    ) -> None:
        self.targets = sorted({path.resolve() for path in targets}, key=str)
        self.lease_seconds = lease_seconds
        self.request_key = request_key
        self.recover_stale = recover_stale
        self.lock_paths: List[Path] = []
        self.completed = False

    def __enter__(self) -> "OutputReservation":
        started = datetime.now(timezone.utc)
        expires = started + timedelta(seconds=self.lease_seconds)
        metadata = {
            "app": APP_NAME,
            "client_version": VERSION,
            "status": "in_progress",
            "pid": os.getpid(),
            "request_key": self.request_key,
            "outputs": [str(path) for path in self.targets],
            "started_at": started.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "lease_expires_at": expires.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        try:
            for target in self.targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                lock_path = lock_path_for_target(target)
                self._clear_recoverable_lock(lock_path)
                try:
                    descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError as exc:
                    current = read_lock_metadata(target) or {}
                    expires_at = current.get("lease_expires_at", "unknown")
                    raise CliError(
                        f"Generation is already reserved for {target}; no API request was made. "
                        f"Lease expires at {expires_at}. Run `status --out \"{target}\"` before retrying."
                    ) from exc
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(metadata, handle, indent=2, sort_keys=True)
                    handle.flush()
                self.lock_paths.append(lock_path)
        except Exception:
            self._remove_locks()
            raise
        return self

    def _clear_recoverable_lock(self, lock_path: Path) -> None:
        if not lock_path.exists():
            return
        if not self.recover_stale:
            return
        try:
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if isinstance(payload, dict) and payload.get("task_id"):
            raise CliError(f"An accepted async task owns this output. Use wait --task-id {payload['task_id']}; do not submit again.")
        expires_at = parse_utc(payload.get("lease_expires_at")) if isinstance(payload, dict) else None
        if expires_at is None or expires_at > datetime.now(timezone.utc):
            return
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass

    def mark_complete(self) -> None:
        self.completed = True

    def record_task(self, task_id: str) -> None:
        for lock_path in self.lock_paths:
            payload = read_json(lock_path, {})
            payload["task_id"] = task_id
            atomic_write_text(lock_path, json.dumps(payload, indent=2, sort_keys=True))

    def _mark_uncertain(self, error_message: str) -> None:
        for lock_path in self.lock_paths:
            try:
                payload = json.loads(lock_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    payload = {}
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                continue
            payload["status"] = "uncertain"
            payload["last_error"] = error_message
            payload["updated_at"] = utc_now()
            atomic_write_text(lock_path, json.dumps(payload, indent=2, sort_keys=True))

    def _remove_locks(self) -> None:
        for lock_path in reversed(self.lock_paths):
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
        self.lock_paths.clear()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        if self.completed:
            self._remove_locks()
        elif exc is not None:
            self._mark_uncertain(str(exc))
        return False


def request_json(
    url: str,
    api_key: str,
    payload: Dict[str, Any],
    timeout: int,
    retries: int = DEFAULT_REQUEST_RETRIES,
    idempotency_key: Optional[str] = None,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    progress: int = 0,
    label: str = "image generation API",
) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    return request_with_retries(req, timeout, retries, attempts_log, progress, label)


def encode_multipart(
    fields: Dict[str, Any], files: List[Tuple[str, Path]], mask: Optional[Path],
    markup: Optional[Path] = None,
) -> Tuple[bytes, str]:
    boundary = f"----agk2img-{secrets.token_hex(16)}"
    chunks: List[bytes] = []

    def add_line(value: str) -> None:
        chunks.append(value.encode("utf-8") + b"\r\n")

    for key, value in fields.items():
        if value is None:
            continue
        add_line(f"--{boundary}")
        add_line(f'Content-Disposition: form-data; name="{key}"')
        add_line("")
        add_line(str(value))

    if mask and markup:
        raise CliError("--markup and --mask cannot be combined.")
    uploads = list(files)
    if mask:
        uploads.append(("mask", mask))
    if markup:
        uploads.append(("markup", markup))
    for field_name, path in uploads:
        if not path.exists():
            raise CliError(f"Image file not found: {path}")
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        add_line(f"--{boundary}")
        add_line(f'Content-Disposition: form-data; name="{field_name}"; filename="{path.name}"')
        add_line(f"Content-Type: {content_type}")
        add_line("")
        chunks.append(path.read_bytes())
        chunks.append(b"\r\n")

    add_line(f"--{boundary}--")
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def request_multipart(
    url: str,
    api_key: str,
    payload: Dict[str, Any],
    images: Iterable[Path],
    mask: Optional[Path],
    timeout: int,
    retries: int = DEFAULT_REQUEST_RETRIES,
    idempotency_key: Optional[str] = None,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    progress: int = 0,
    label: str = "image edit API",
    markup: Optional[Path] = None,
) -> Dict[str, Any]:
    body, content_type = encode_multipart(payload, [("image", image) for image in images], mask, markup)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": content_type,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    return request_with_retries(req, timeout, retries, attempts_log, progress, label)


def request_get_json(
    url: str,
    api_key: str,
    timeout: int,
    retries: int = 1,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    label: str = "image task status API",
) -> Dict[str, Any]:
    """GET a task status using the same auth key as the submit request."""
    req = request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    return request_with_retries(req, timeout, retries, attempts_log, 0, label)


def request_with_retries(
    req: request.Request,
    timeout: int,
    retries: int,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    progress: int = 0,
    label: str = "image API",
) -> Dict[str, Any]:
    attempts = max(0, retries) + 1
    last_error: Optional[CliError] = None
    for attempt in range(1, attempts + 1):
        attempt_started = time.perf_counter()
        attempt_entry: Dict[str, Any] = {"attempt": attempt, "started_at": utc_now()}
        try:
            parsed, phases = decode_response_with_progress(req, timeout, progress, label)
            attempt_entry.update(phases)
            attempt_entry["status"] = "ok"
            return parsed
        except CliError as exc:
            last_error = exc
            attempt_entry["status"] = "error"
            attempt_entry["error"] = str(exc)
            if attempt >= attempts or not is_retryable_error(str(exc)):
                raise
            wait = min(2 ** (attempt - 1), 8)
            attempt_entry["retry_delay_seconds"] = wait
            log_progress(f"Request failed; retrying in {wait}s ({attempt}/{attempts}): {exc}")
            time.sleep(wait)
        finally:
            attempt_entry["total_seconds"] = round(time.perf_counter() - attempt_started, 3)
            if attempts_log is not None:
                attempts_log.append(attempt_entry)
    assert last_error is not None
    raise last_error


def is_retryable_error(message: str) -> bool:
    retry_markers = (
        "HTTP 408",
        "HTTP 409",
        "HTTP 425",
        "HTTP 429",
        "HTTP 500",
        "HTTP 502",
        "HTTP 503",
        "HTTP 504",
        "timed out",
        "Temporary failure",
        "Connection reset",
        "Remote end closed",
    )
    return any(marker in message for marker in retry_markers)


def decode_response(req: request.Request, timeout: int) -> Tuple[Dict[str, Any], Dict[str, float]]:
    opened_at = time.perf_counter()
    try:
        open_request = (request.build_opener(NoTaskRedirect).open
                        if req.has_header("Authorization") else request.urlopen)
        with open_request(req, timeout=timeout) as response:
            headers_seconds = time.perf_counter() - opened_at
            read_started = time.perf_counter()
            raw_bytes = response.read()
            read_seconds = time.perf_counter() - read_started
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise ApiError(f"API request failed: HTTP {exc.code}: {detail}", exc.code,
                       exc.code in {408, 429, 500, 502, 503, 504}) from exc
    except error.URLError as exc:
        raise ApiError(f"API request failed: {exc}", retryable=True) from exc
    except (TimeoutError, ConnectionError, OSError, HTTPException) as exc:
        raise ApiError(f"API request failed: {exc}", retryable=True) from exc

    decode_started = time.perf_counter()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CliError("API returned a non-UTF-8 response.") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError(f"API returned non-JSON response: {raw[:500]}") from exc
    if not isinstance(parsed, dict):
        raise CliError("API returned unexpected JSON shape.")
    return parsed, {
        "response_headers_seconds": round(headers_seconds, 3),
        "response_read_seconds": round(read_seconds, 3),
        "json_decode_seconds": round(time.perf_counter() - decode_started, 3),
        "response_bytes": len(raw_bytes),
    }


def decode_response_with_progress(
    req: request.Request,
    timeout: int,
    progress: int,
    label: str,
) -> Tuple[Dict[str, Any], Dict[str, float]]:
    if progress <= 0:
        return decode_response(req, timeout)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(decode_response, req, timeout)
        while True:
            try:
                return future.result(timeout=progress)
            except FutureTimeoutError:
                elapsed = time.perf_counter() - started
                log_progress(f"Still waiting for {label} ({elapsed:.0f}s elapsed).")


def decode_base64_image(value: str) -> Optional[bytes]:
    if value.startswith("data:image/") and "," in value:
        value = value.split(",", 1)[1]
    normalized = value.strip()
    if normalized.startswith(("http://", "https://")):
        return None
    normalized = "".join(normalized.split())
    if not normalized:
        return None
    try:
        return base64.b64decode(normalized, validate=True)
    except Exception:
        return None


def extract_image_payload(item: Dict[str, Any]) -> Tuple[Optional[bytes], Optional[str]]:
    for key in ("b64_json", "base64", "image"):
        value = item.get(key)
        if isinstance(value, str):
            decoded = decode_base64_image(value)
            if decoded:
                return decoded, None
            if value.startswith(("http://", "https://")):
                return None, value

    for key in ("url", "image_url"):
        value = item.get(key)
        if isinstance(value, str):
            if value.startswith("data:image/"):
                decoded = decode_base64_image(value)
                if decoded:
                    return decoded, None
            return None, value
        if isinstance(value, dict):
            nested_bytes, nested_url = extract_image_payload(value)
            if nested_bytes or nested_url:
                return nested_bytes, nested_url

    for key in ("output", "result"):
        value = item.get(key)
        if isinstance(value, dict):
            nested_bytes, nested_url = extract_image_payload(value)
            if nested_bytes or nested_url:
                return nested_bytes, nested_url

    for key in ("content", "text"):
        value = item.get(key)
        if isinstance(value, str):
            match = re.search(r"data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)", value)
            if match:
                decoded = decode_base64_image(match.group(2))
                if decoded:
                    return decoded, None
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, dict):
                    nested_bytes, nested_url = extract_image_payload(part)
                    if nested_bytes or nested_url:
                        return nested_bytes, nested_url

    for key in ("images", "parts"):
        value = item.get(key)
        if isinstance(value, list):
            for part in value:
                if isinstance(part, dict):
                    nested_bytes, nested_url = extract_image_payload(part)
                    if nested_bytes or nested_url:
                        return nested_bytes, nested_url

    return None, None


def response_image_items(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return image items from a standard Images API response."""
    data = result.get("data")
    return data if isinstance(data, list) else []


def normalize_async_status(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value).strip().lower().replace("-", "_")


def async_task_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ("task_id", "id", "request_id", "job_id"):
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    for key in ("data", "task", "result"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = async_task_id(nested)
            if found:
                return found
    return None


def async_task_status(payload: Dict[str, Any]) -> Optional[str]:
    for key in ("status", "state"):
        value = normalize_async_status(payload.get(key))
        if value:
            return value
    for key in ("task", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = async_task_status(nested)
            if found:
                return found
    return None


def async_task_result(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    # A few compatible gateways return the final Images API body directly.
    if response_image_items(payload):
        return payload
    return None


def async_task_error(payload: Dict[str, Any]) -> str:
    error_value = payload.get("error")
    if isinstance(error_value, dict):
        message = error_value.get("message") or error_value.get("detail")
        if message:
            return str(message)
        return json.dumps(error_value, ensure_ascii=False)
    if error_value:
        return str(error_value)
    return "Image task failed without an error message."


def task_record_path(task_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
        raise CliError("Invalid image task ID.")
    return state_dir() / "tasks" / f"{task_id}.json"


def task_owner(state: Dict[str, Any]) -> Dict[str, str]:
    return {
        "base_url": normalize_base_url(state["base_url"]),
        "api_key_fingerprint": hashlib.sha256(state["api_key"].encode("utf-8")).hexdigest(),
    }


def save_task_record(metadata: Dict[str, Any]) -> None:
    write_json(task_record_path(metadata["task_id"]), metadata)


def record_download(metadata: Optional[Dict[str, Any]], target: Path) -> None:
    if metadata is not None:
        metadata.setdefault("saved_outputs", {})[str(target.resolve())] = hashlib.sha256(target.read_bytes()).hexdigest()
        save_task_record(metadata)


def load_task_record(task_id: str, state: Dict[str, Any]) -> Dict[str, Any]:
    metadata = read_json(task_record_path(task_id), {})
    if metadata:
        owner = task_owner(state)
        if any(metadata.get(key) != value for key, value in owner.items()):
            raise CliError("This task was submitted with a different API key or gateway; no query was sent.")
    return metadata


def poll_image_task(
    state: Dict[str, Any],
    task_id: str,
    timeout: int,
    poll_interval: float,
    max_wait: int,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    progress: int = DEFAULT_PROGRESS_INTERVAL,
    on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Poll sub2api's compact Redis-backed task until its object-storage URL is ready."""
    started = time.perf_counter()
    endpoint = f"images/tasks/{quote(task_id, safe='')}"
    last_status: Optional[str] = None
    last_report = -float("inf")
    while True:
        elapsed = time.perf_counter() - started
        if elapsed >= max_wait:
            raise CliError(f"Local wait limit {max_wait}s reached; task {task_id} may still be running. Resume with wait --task-id {task_id}; do not regenerate.")
        try:
            payload = request_get_json(
                endpoint_url(state, endpoint), state["api_key"],
                min(timeout, 30, max_wait - elapsed), retries=0,
                attempts_log=attempts_log, label=f"image task {task_id} status API",
            )
        except ApiError as exc:
            if not exc.retryable:
                raise CliError(f"Task {task_id} query failed: {exc}. Check the original key/task expiry; do not submit again.") from exc
            if progress > 0 and elapsed - last_report >= progress:
                log_progress(f"Task {task_id}: transient status-query error; retrying GET only.")
                last_report = elapsed
            time.sleep(min(poll_interval, max(0, max_wait - (time.perf_counter() - started))))
            continue
        status = async_task_status(payload)
        returned_id = async_task_id(payload)
        if returned_id is not None and returned_id != task_id:
            raise CliError("Task query returned a different task ID; no result was downloaded.")
        if on_update:
            on_update(payload)
        if status in ASYNC_SUCCESS_STATES:
            result = async_task_result(payload)
            if result is None:
                raise CliError(f"Image task {task_id} completed without an image result.")
            return result
        if status in ASYNC_FAILURE_STATES:
            raise ImageTaskFailed(f"Image task {task_id} failed: {async_task_error(payload)}")
        if status not in ASYNC_PENDING_STATES:
            raise CliError(f"Image task {task_id} returned unknown status {status!r}.")
        if progress > 0 and (status != last_status or elapsed - last_report >= progress):
            log_progress(f"Image task {task_id}: {status} ({elapsed:.0f}s elapsed).")
            last_status = status
            last_report = elapsed
        time.sleep(min(poll_interval, max(0, max_wait - (time.perf_counter() - started))))


def request_async_image(
    state: Dict[str, Any],
    operation_endpoint: str,
    payload: Dict[str, Any],
    images: Iterable[Path],
    mask: Optional[Path],
    args: argparse.Namespace,
    request_key: str,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
    on_submitted: Optional[Callable[[Dict[str, Any]], None]] = None,
    recovery_plan: Optional[Dict[str, Any]] = None,
    markup: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Submit exactly once, durably record the receipt, then use GET-only polling."""
    use_async = uses_async_images(payload["model"], getattr(args, "async_mode", True) is not False)
    if not use_async:
        return _request_sync_image(state, operation_endpoint, payload, images, mask, args, request_key, attempts_log, markup), None

    async_endpoint = f"{operation_endpoint}/async"
    try:
        if operation_endpoint.endswith("generations"):
            submit_payload = payload
            response = request_json(
                endpoint_url(state, async_endpoint), state["api_key"], submit_payload,
                args.timeout, 0, request_key, attempts_log, 0, "async image generation submit API",
            )
        else:
            response = request_multipart(
                endpoint_url(state, async_endpoint), state["api_key"], payload, images, mask,
                args.timeout, 0, request_key, attempts_log, 0, "async image edit submit API",
                markup=markup,
            )
    except CliError as exc:
        if isinstance(exc, ApiError) and exc.status in {404, 405, 501}:
            raise CliError(f"Async image endpoint unavailable: {exc}. Check Sub2API async image storage and key group; --sync is an explicit legacy option. No fallback POST was sent.") from exc
        raise

    task_id = async_task_id(response)
    if not task_id:
        # Some compatible gateways ignore /async and return a completed image body.
        if response_image_items(response):
            return response, None
        raise CliError("Async image submit response did not contain task_id; request outcome is uncertain.")
    metadata = {
        "task_id": task_id,
        "submit_endpoint": manifest_endpoint(async_endpoint),
        "poll_endpoint": manifest_endpoint(f"images/tasks/{quote(task_id, safe='')}"),
        "submitted_at": utc_now(),
        "status": async_task_status(response) or "processing",
        **task_owner(state),
        "request_key": request_key,
        "outputs": [str(Path(value).resolve()) for value in (recovery_plan or {}).get("outputs", [])],
        "resize_to": (recovery_plan or {}).get("resize_to"),
        "model": payload["model"],
        **image_request_metadata(payload),
        "download_status": "pending",
    }
    # Print the receipt even if the local journal fails, so it can be recovered.
    print(f"Accepted image task {task_id}; resume: wait --task-id {task_id}", flush=True)
    save_task_record(metadata)
    if on_submitted:
        on_submitted(metadata)

    def on_update(response: Dict[str, Any]) -> None:
        metadata["status"] = async_task_status(response)
        metadata["updated_at"] = utc_now()
        metadata["expires_at"] = response.get("expires_at")
        if metadata["status"] in ASYNC_FAILURE_STATES:
            metadata["error"] = async_task_error(response)
        save_task_record(metadata)

    result = poll_image_task(
        state, task_id, args.timeout, args.async_poll_interval, args.async_max_wait,
        attempts_log, progress_interval(args), on_update,
    )
    metadata["status"] = "completed"
    metadata["completed_at"] = utc_now()
    save_task_record(metadata)
    return result, metadata


def _request_sync_image(
    state: Dict[str, Any], operation_endpoint: str, payload: Dict[str, Any],
    images: Iterable[Path], mask: Optional[Path], args: argparse.Namespace,
    request_key: str, attempts_log: Optional[List[Dict[str, Any]]] = None,
    markup: Optional[Path] = None,
) -> Dict[str, Any]:
    if operation_endpoint.endswith("generations"):
        return request_json(
            endpoint_url(state, operation_endpoint), state["api_key"], payload,
            args.timeout, args.retries, request_key, attempts_log, progress_interval(args),
            "image generation API",
        )
    return request_multipart(
        endpoint_url(state, operation_endpoint), state["api_key"], payload, images, mask,
        args.timeout, args.retries, request_key, attempts_log, progress_interval(args), "image edit API",
        markup=markup,
    )


def image_bytes_from_item(
    item: Dict[str, Any],
    timeout: int,
    retries: int = DEFAULT_DOWNLOAD_RETRIES,
    attempts_log: Optional[List[Dict[str, Any]]] = None,
) -> bytes:
    image_bytes, image_url = extract_image_payload(item)
    if image_bytes:
        return image_bytes
    if not image_url:
        raise CliError("Image response item is missing a supported base64 or URL image field.")

    download_req = request.Request(
        str(image_url),
        headers={
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        },
    )
    attempts = max(0, retries) + 1
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            with request.urlopen(download_req, timeout=timeout) as response:
                content = response.read()
                if attempts_log is not None:
                    attempts_log.append({
                        "attempt": attempt,
                        "status": "ok",
                        "seconds": round(time.perf_counter() - started, 3),
                        "response_bytes": len(content),
                    })
                return content
        except error.HTTPError as exc:
            message = f"Image download failed: HTTP {exc.code}: {exc.reason}"
            if attempts_log is not None:
                attempts_log.append({
                    "attempt": attempt,
                    "status": "error",
                    "seconds": round(time.perf_counter() - started, 3),
                    "error": message,
                })
            if attempt >= attempts or not is_retryable_error(message):
                raise CliError(message) from exc
            wait = min(2 ** (attempt - 1), 8)
            log_progress(f"Download failed; retrying in {wait}s ({attempt}/{attempts}): {message}")
            time.sleep(wait)
        except (error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            message = f"Image download failed: {exc}"
            if attempts_log is not None:
                attempts_log.append({
                    "attempt": attempt,
                    "status": "error",
                    "seconds": round(time.perf_counter() - started, 3),
                    "error": message,
                })
            if attempt >= attempts or not is_retryable_error(message):
                raise CliError(message) from exc
            wait = min(2 ** (attempt - 1), 8)
            log_progress(f"Download failed; retrying in {wait}s ({attempt}/{attempts}): {exc}")
            time.sleep(wait)
    raise CliError("Image download failed.")


def write_outputs(
    result: Dict[str, Any],
    targets: List[Path],
    force: bool,
    timeout: int,
    download_retries: int = DEFAULT_DOWNLOAD_RETRIES,
    download_attempts: Optional[List[Dict[str, Any]]] = None,
    on_written: Optional[Callable[[Path], None]] = None,
    expected_format: Optional[str] = None,
) -> None:
    data = response_image_items(result)
    if not data:
        raise CliError("API response is missing image data.")
    if len(data) < len(targets):
        raise CliError(f"API returned {len(data)} image item(s), but {len(targets)} output(s) were requested.")
    for index, item in enumerate(data):
        if index >= len(targets):
            break
        if not isinstance(item, dict):
            raise CliError("API response data item must be an object.")
        target = targets[index]
        if target.exists() and not force:
            raise CliError(f"Output already exists: {target}. Use --force to overwrite.")
        target.parent.mkdir(parents=True, exist_ok=True)
        image_bytes = image_bytes_from_item(item, timeout, download_retries, download_attempts)
        # Gateways may accept new options but silently return their default PNG.
        # Do not report a mislabeled raster image as a GIF or vector output.
        if expected_format == "gif" and not image_bytes.startswith((b"GIF87a", b"GIF89a")):
            raise CliError("API returned non-GIF bytes for GIF output; check gateway support. The task was not resubmitted.")
        if expected_format == "svg" and svg_root(image_bytes) is None:
            raise CliError("API returned non-SVG bytes for SVG output; check gateway support. The task was not resubmitted.")
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        try:
            temporary.write_bytes(image_bytes)
            if target.exists() and not force:
                raise CliError(f"Output appeared while the request was running: {target}. Refusing to overwrite it.")
            os.replace(temporary, target)
            if on_written:
                on_written(target)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        print(f"Wrote {target}")


def resize_image_file(source: Path, target: Path, size: Tuple[int, int], force: bool = True) -> None:
    if target.exists() and not force and source.resolve() != target.resolve():
        raise CliError(f"Output already exists: {target}. Use --force to overwrite.")
    if source.suffix.lower() in {".gif", ".svg"} or read_image_info(source)["format"] in {"gif", "svg"}:
        raise CliError("GIF/SVG resizing is not supported by this static-image helper; original bytes were kept.")
    try:
        from PIL import Image
    except ImportError as exc:
        raise CliError(
            "Image resizing requires Pillow. Install it with `python -m pip install Pillow`, "
            "or omit --resize-to."
        ) from exc

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.stem}.{uuid.uuid4().hex}{target.suffix}")
    try:
        with Image.open(source) as image:
            if image.size == size and source.resolve() == target.resolve():
                print(f"Size already matches {source} ({size[0]}x{size[1]}); kept original bytes.")
                return
            resized = image.resize(size, Image.Resampling.LANCZOS)
            resized.save(temporary)
        if target.exists() and not force and source.resolve() != target.resolve():
            raise CliError(f"Output appeared while resizing: {target}. Refusing to overwrite it.")
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    print(f"Resized {source} -> {target} ({size[0]}x{size[1]})")


def resize_outputs(targets: List[Path], resize_to: Optional[str]) -> None:
    if not resize_to:
        return
    size = parse_dimensions(resize_to, "--resize-to")
    for target in targets:
        resize_image_file(target, target, size, force=True)


def shared_payload(args: argparse.Namespace, prompt: str) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": selected_model(args),
        "prompt": prompt,
        "n": parse_count(args.n),
        "size": args.size,
        "quality": args.quality,
        "output_format": normalize_format(args.output_format),
    }
    if args.background:
        payload["background"] = args.background
    if args.moderation:
        payload["moderation"] = args.moderation
    if args.output_compression is not None:
        payload["output_compression"] = int(args.output_compression)
    if args.response_format:
        payload["response_format"] = args.response_format
    for key in IMAGE_26_FIELDS:
        value = getattr(args, key, None)
        if value is not None:
            payload[key] = value
    return payload


def make_request_key(args: argparse.Namespace, suffix: Optional[str] = None) -> str:
    configured = getattr(args, "idempotency_key", None)
    if configured:
        return f"{configured}-{suffix}" if suffix else configured
    generated = f"agk2img-{uuid.uuid4().hex}"
    return f"{generated}-{suffix}" if suffix else generated


def request_policy(args: argparse.Namespace, request_key: str, model: Optional[str] = None) -> Dict[str, Any]:
    async_mode = uses_async_images(model, getattr(args, "async_mode", True) is not False)
    return {
        "idempotency_key": request_key,
        "request_timeout_seconds": args.timeout,
        "request_retries": (0 if async_mode else args.retries),
        "download_retries": args.download_retries,
        "recommended_parent_timeout_seconds": image_lease_seconds(args, model),
        "async_mode": async_mode,
        "async_poll_interval_seconds": getattr(args, "async_poll_interval", DEFAULT_ASYNC_POLL_INTERVAL),
        "async_max_wait_seconds": getattr(args, "async_max_wait", DEFAULT_ASYNC_MAX_WAIT),
    }


def image_lease_seconds(args: argparse.Namespace, model: Optional[str] = None) -> int:
    normal = recommended_parent_timeout_seconds(args.timeout, args.retries)
    if not uses_async_images(model, getattr(args, "async_mode", True) is not False):
        return normal
    return max(normal, int(getattr(args, "async_max_wait", DEFAULT_ASYNC_MAX_WAIT)) + args.timeout + PARENT_TIMEOUT_MARGIN)


def submission_endpoint(endpoint: str, args: argparse.Namespace, model: Optional[str] = None) -> str:
    requested = getattr(args, "async_mode", True) is not False
    return endpoint + "/async" if uses_async_images(model, requested) and endpoint.startswith("images/") else endpoint


def timing_payload(
    total_started: float,
    preflight_seconds: float,
    api_seconds: float,
    output_seconds: float,
    request_attempts: List[Dict[str, Any]],
    download_attempts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "preflight_seconds": round(preflight_seconds, 3),
        "api_seconds": round(api_seconds, 3),
        "output_seconds": round(output_seconds, 3),
        "total_seconds": round(time.perf_counter() - total_started, 3),
        "request_attempts": request_attempts,
    }
    if download_attempts:
        payload["download_attempts"] = download_attempts
    return payload


def emit_profile(args: argparse.Namespace, entry: Dict[str, Any]) -> None:
    if getattr(args, "profile", False):
        print(json.dumps({"status": entry.get("status"), "timing": entry.get("timing")}, sort_keys=True), file=sys.stderr)


def handle_configure(args: argparse.Namespace) -> int:
    if args.clear:
        remove_config()
        print(f"{APP_NAME} API key cleared from shared configuration: {config_path()}")
        return 0

    config = load_config()
    # Drop the obsolete setting from configurations created by older versions.
    config.pop("base_url", None)
    if args.api_key:
        config["api_key"] = args.api_key
    if args.prompt_key:
        config["api_key"] = getpass.getpass("Aigokey API key: ")
    if args.model:
        config["image_model"] = normalize_model(args.model)

    if not args.api_key and not args.prompt_key and not args.model:
        raise CliError("No changes requested. Use --api-key, --prompt-key, --model, or --clear.")

    save_config(config)
    print(f"{APP_NAME} configuration saved.")
    print(f"config_path={config_path()}")
    print(f"base_url={BASE_URL}")
    print(f"api_key={'<set>' if config.get('api_key') else '<missing>'}")
    print(f"model={config.get('image_model') or config.get('model') or DEFAULT_MODEL}")
    return 0


def handle_doctor(_: argparse.Namespace) -> int:
    print(json.dumps(public_state(), indent=2, sort_keys=True))
    return 0 if runtime_state().get("configured") else 1


def handle_generate(args: argparse.Namespace) -> int:
    total_started = time.perf_counter()
    apply_preset(args)
    prompt = read_prompt(args.prompt, args.prompt_file, args.prompt_stdin)
    payload = shared_payload(args, prompt)
    validate_image_request(payload, "generate", resize_to=args.resize_to)
    endpoint = model_endpoint(payload["model"], "generate")
    targets = output_paths(args.out, args.out_dir, payload["output_format"], payload["n"])
    request_key = make_request_key(args)
    entry: Dict[str, Any] = {
        "client_version": VERSION,
        "endpoint": manifest_endpoint(submission_endpoint(endpoint, args, payload["model"])),
        "images": [],
        "outputs": [str(path) for path in targets],
        "prompt": payload["prompt"],
        "size": payload["size"],
        "quality": payload["quality"],
        "model": payload["model"],
        **image_request_metadata(payload),
        "preset": args.preset or "standard",
        "status": "pending",
        "request": request_policy(args, request_key, payload["model"]),
    }
    request_payload = payload
    if args.resize_to:
        entry["resize_to"] = args.resize_to

    preview = {
        **entry,
        **request_payload,
    }
    if args.dry_run:
        print(json.dumps(preview, indent=2, sort_keys=True))
        entry["status"] = "dry-run"
        write_manifest(args.manifest, [entry])
        return 0

    if preflight_outputs(targets, args.force, args.skip_existing):
        entry["status"] = "skipped"
        write_manifest(args.manifest, [entry])
        return 0
    state = require_config()
    lease_seconds = image_lease_seconds(args, payload["model"])
    with OutputReservation(targets, lease_seconds, request_key, args.recover_stale) as reservation:
        ensure_targets_available(targets, args.force)
        entry["status"] = "in_progress"
        entry["started_at"] = utc_now()
        write_manifest(args.manifest, [entry])
        preflight_seconds = time.perf_counter() - total_started
        request_attempts: List[Dict[str, Any]] = []
        download_attempts: List[Dict[str, Any]] = []
        api_seconds = 0.0
        output_seconds = 0.0
        log_progress(
            f"Calling AGK image generation API (request timeout {args.timeout}s; "
            f"keep the parent alive for at least {lease_seconds}s)."
        )
        try:
            api_started = time.perf_counter()
            def on_submitted(async_metadata: Dict[str, Any]) -> None:
                entry["async_task"] = async_metadata
                reservation.record_task(async_metadata["task_id"])
                write_manifest(args.manifest, [entry])

            result, async_metadata = request_async_image(
                state, endpoint, payload, [], None, args, request_key,
                request_attempts, on_submitted, entry,
            )
            api_seconds = time.perf_counter() - api_started
            log_progress(f"Generation response completed in {api_seconds:.1f}s; writing outputs.")
            output_started = time.perf_counter()
            write_outputs(result, targets, args.force, args.timeout, args.download_retries, download_attempts,
                          lambda path: record_download(async_metadata, path), expected_format=payload["output_format"])
            resize_outputs(targets, args.resize_to)
            if async_metadata:
                for target in targets:
                    record_download(async_metadata, target)
                async_metadata["download_status"] = "saved"
                save_task_record(async_metadata)
            output_seconds = time.perf_counter() - output_started
            entry["status"] = "ok"
            if async_metadata:
                entry["async_task"] = async_metadata
            entry["completed_at"] = utc_now()
            entry["elapsed_seconds"] = round(api_seconds, 3)
            entry["timing"] = timing_payload(
                total_started,
                preflight_seconds,
                api_seconds,
                output_seconds,
                request_attempts,
                download_attempts,
            )
            write_manifest(args.manifest, [entry])
            reservation.mark_complete()
            emit_profile(args, entry)
        except Exception as exc:
            if api_seconds == 0.0:
                api_seconds = time.perf_counter() - api_started
            entry["status"] = "failed" if isinstance(exc, ImageTaskFailed) else "uncertain"
            if isinstance(exc, ImageTaskFailed):
                reservation.mark_complete()
            entry["error"] = str(exc)
            entry["updated_at"] = utc_now()
            entry["elapsed_seconds"] = round(api_seconds, 3)
            entry["timing"] = timing_payload(
                total_started,
                preflight_seconds,
                api_seconds,
                output_seconds,
                request_attempts,
                download_attempts,
            )
            write_manifest(args.manifest, [entry])
            emit_profile(args, entry)
            raise
    return 0


def handle_edit(args: argparse.Namespace) -> int:
    total_started = time.perf_counter()
    apply_preset(args)
    prompt = read_prompt(args.prompt, args.prompt_file, args.prompt_stdin)
    images = [Path(value) for value in args.image]
    if not images:
        raise CliError("edit requires at least one --image <path>.")
    payload = shared_payload(args, prompt)
    if args.input_fidelity:
        payload["input_fidelity"] = args.input_fidelity
    mask = Path(args.mask) if args.mask else None
    markup = Path(args.markup) if args.markup else None
    command = getattr(args, "command", "edit")
    validate_image_request(payload, command, images, mask, markup, args.resize_to)
    targets = output_paths(args.out, args.out_dir, payload["output_format"], payload["n"])
    endpoint = model_endpoint(payload["model"], command)
    request_key = make_request_key(args)
    entry: Dict[str, Any] = {
        "client_version": VERSION,
        "endpoint": manifest_endpoint(submission_endpoint(endpoint, args, payload["model"])),
        "command": command,
        "images": [str(path) for path in images],
        "mask": str(mask) if mask else None,
        "markup": str(markup) if markup else None,
        "outputs": [str(path) for path in targets],
        "prompt": payload["prompt"],
        "size": payload["size"],
        "quality": payload["quality"],
        "model": payload["model"],
        **image_request_metadata(payload),
        "preset": args.preset or "standard",
        "input_fidelity": payload.get("input_fidelity"),
        "status": "pending",
        "request": request_policy(args, request_key, payload["model"]),
    }
    if args.resize_to:
        entry["resize_to"] = args.resize_to

    # Resume before reading/encoding references: completed outputs need no inputs.
    if not args.dry_run and preflight_outputs(targets, args.force, args.skip_existing):
        entry["status"] = "skipped"
        write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])
        return 0
    validate_markup_inputs(images, markup)
    request_payload = payload
    preview = {
        **entry,
        **request_payload,
    }
    if args.dry_run:
        print(json.dumps({k: v for k, v in preview.items() if v is not None}, indent=2, sort_keys=True))
        entry["status"] = "dry-run"
        write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])
        return 0

    state = require_config()
    lease_seconds = image_lease_seconds(args, payload["model"])
    with OutputReservation(targets, lease_seconds, request_key, args.recover_stale) as reservation:
        ensure_targets_available(targets, args.force)
        entry["status"] = "in_progress"
        entry["started_at"] = utc_now()
        write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])
        preflight_seconds = time.perf_counter() - total_started
        request_attempts: List[Dict[str, Any]] = []
        download_attempts: List[Dict[str, Any]] = []
        api_seconds = 0.0
        output_seconds = 0.0
        log_progress(
            f"Calling AGK image edit API (request timeout {args.timeout}s; "
            f"keep the parent alive for at least {lease_seconds}s)."
        )
        try:
            api_started = time.perf_counter()

            def on_submitted(async_metadata: Dict[str, Any]) -> None:
                entry["async_task"] = async_metadata
                reservation.record_task(async_metadata["task_id"])
                write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])

            result, async_metadata = request_async_image(
                state, endpoint, payload, images, mask, args, request_key,
                request_attempts, on_submitted, entry, markup=markup,
            )
            api_seconds = time.perf_counter() - api_started
            log_progress(f"Edit response completed in {api_seconds:.1f}s; writing outputs.")
            output_started = time.perf_counter()
            write_outputs(result, targets, args.force, args.timeout, args.download_retries, download_attempts,
                          lambda path: record_download(async_metadata, path), expected_format=payload["output_format"])
            resize_outputs(targets, args.resize_to)
            if async_metadata:
                for target in targets:
                    record_download(async_metadata, target)
                async_metadata["download_status"] = "saved"
                save_task_record(async_metadata)
            output_seconds = time.perf_counter() - output_started
            entry["status"] = "ok"
            if async_metadata:
                entry["async_task"] = async_metadata
            entry["completed_at"] = utc_now()
            entry["elapsed_seconds"] = round(api_seconds, 3)
            entry["timing"] = timing_payload(
                total_started,
                preflight_seconds,
                api_seconds,
                output_seconds,
                request_attempts,
                download_attempts,
            )
            write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])
            reservation.mark_complete()
            emit_profile(args, entry)
        except Exception as exc:
            if api_seconds == 0.0:
                api_seconds = time.perf_counter() - api_started
            entry["status"] = "failed" if isinstance(exc, ImageTaskFailed) else "uncertain"
            if isinstance(exc, ImageTaskFailed):
                reservation.mark_complete()
            entry["error"] = str(exc)
            entry["updated_at"] = utc_now()
            entry["elapsed_seconds"] = round(api_seconds, 3)
            entry["timing"] = timing_payload(
                total_started,
                preflight_seconds,
                api_seconds,
                output_seconds,
                request_attempts,
                download_attempts,
            )
            write_manifest(args.manifest, [{k: v for k, v in entry.items() if v is not None}])
            emit_profile(args, entry)
            raise
    return 0


def read_batch_jobs(path: str) -> List[Dict[str, Any]]:
    input_path = Path(path)
    if not input_path.exists():
        raise CliError(f"Batch input not found: {input_path}")
    jobs: List[Dict[str, Any]] = []
    for line_number, raw in enumerate(input_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.lstrip("\ufeff").strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CliError(f"Invalid JSON on line {line_number}: {exc}") from exc
        if isinstance(item, str):
            item = {"prompt": item}
        if not isinstance(item, dict) or not item.get("prompt"):
            raise CliError(f"Batch line {line_number} must contain a prompt.")
        jobs.append(item)
    if not jobs:
        raise CliError("Batch input contains no jobs.")
    return jobs


def batch_prompt_prefix(args: argparse.Namespace) -> str:
    if not any((getattr(args, "prompt", None), getattr(args, "prompt_file", None), getattr(args, "prompt_stdin", False))):
        return ""
    return read_prompt(args.prompt, args.prompt_file, args.prompt_stdin)


def batch_operation(args: argparse.Namespace, job: Dict[str, Any]) -> str:
    raw = str(job.get("operation") or getattr(args, "batch_operation", "generate")).strip().lower()
    aliases = {
        "text2img": "generate",
        "text-to-image": "generate",
        "image-to-image": "img2img",
        "image2image": "img2img",
    }
    operation = aliases.get(raw, raw)
    if operation not in {"generate", "edit", "img2img", "variation"}:
        raise CliError(
            "Batch operation must be generate, edit, img2img, or variation "
            f"(received {raw!r})."
        )
    return operation


def scene_state_list(state: Dict[str, Any], key: str) -> List[str]:
    value = state.get(key, [])
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        raise CliError(f"scene_state.{key} must be a string or list of strings.")
    cleaned = [str(item).strip() for item in values if str(item).strip()]
    return cleaned


def apply_scene_state(prompt: str, job: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, List[str]]]]:
    raw_state = job.get("scene_state")
    if raw_state is None:
        return prompt, None
    if not isinstance(raw_state, dict):
        raise CliError("scene_state must be an object.")

    fields = (
        ("characters_present", "Characters present"),
        ("props_required", "Props required"),
        ("props_forbidden", "Props forbidden"),
        ("props_introduced", "Props introduced in this scene"),
        ("environment_changes", "Environment changes"),
        ("preserve", "Must remain unchanged"),
    )
    state = {key: scene_state_list(raw_state, key) for key, _ in fields}
    required = {value.casefold() for value in state["props_required"]}
    forbidden = {value.casefold() for value in state["props_forbidden"]}
    introduced = {value.casefold() for value in state["props_introduced"]}
    conflict = sorted((required | introduced) & forbidden)
    if conflict:
        raise CliError(
            "Scene state conflict: the following props are both required/introduced and forbidden: "
            + ", ".join(conflict)
        )

    lines = ["Scene state:"]
    for key, label in fields:
        if state[key]:
            lines.append(f"{label}: {', '.join(state[key])}")
    return prompt.rstrip() + "\n" + "\n".join(lines), state


def resolve_batch_input_path(value: Any, base_dir: Path) -> Path:
    path = Path(str(value))
    return path if path.is_absolute() else base_dir / path


def batch_images(args: argparse.Namespace, job: Dict[str, Any], base_dir: Path) -> List[Path]:
    if "images" in job or "image" in job:
        raw = job.get("images", job.get("image"))
        values = [raw] if isinstance(raw, str) else raw
        if not isinstance(values, list):
            raise CliError("Batch job images must be a path or list of paths.")
        return [resolve_batch_input_path(value, base_dir) for value in values]
    return [Path(value) for value in getattr(args, "image", [])]


def batch_mask(args: argparse.Namespace, job: Dict[str, Any], base_dir: Path) -> Optional[Path]:
    if "mask" in job:
        return resolve_batch_input_path(job["mask"], base_dir) if job["mask"] else None
    value = getattr(args, "mask", None)
    return Path(value) if value else None


def batch_markup(args: argparse.Namespace, job: Dict[str, Any], base_dir: Path) -> Optional[Path]:
    if "markup" in job:
        return resolve_batch_input_path(job["markup"], base_dir) if job["markup"] else None
    value = getattr(args, "markup", None)
    return Path(value) if value else None


def batch_output_path(out_dir: str, index: int, job: Dict[str, Any], output_format: str) -> Path:
    if job.get("out"):
        return Path(out_dir) / Path(str(job["out"])).name
    stem = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(job["prompt"])[:50]).strip("-")
    stem = stem or "image"
    return Path(out_dir) / f"{index:03d}-{stem}.{output_format}"


def build_batch_payload(args: argparse.Namespace, job: Dict[str, Any], prompt_prefix: str = "") -> Dict[str, Any]:
    prompt = str(job["prompt"]).strip()
    if prompt_prefix:
        prompt = prompt_prefix.rstrip() + "\n" + prompt
    prompt, _ = apply_scene_state(prompt, job)
    model_value = job.get("model") or selected_model(args)
    payload = {
        "model": normalize_model(model_value),
        "prompt": prompt,
        "n": parse_count(job.get("n", args.n)),
        "size": job.get("size", args.size),
        "quality": job.get("quality", args.quality),
        "output_format": normalize_format(job.get("output_format", args.output_format)),
    }
    for key in ("background", "moderation", "output_compression", "response_format", *IMAGE_26_FIELDS):
        value = job.get(key, getattr(args, key, None))
        if value is not None:
            payload[key] = value
    return payload


def batch_resize_to(args: argparse.Namespace, job: Dict[str, Any]) -> Optional[str]:
    value = job.get("resize_to", getattr(args, "resize_to", None))
    return str(value) if value else None


def batch_manifest_summary(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    running: List[int] = []
    api_seconds = 0.0
    wall_seconds = 0.0
    for entry in entries:
        status = str(entry.get("status", "unknown"))
        counts[status] = counts.get(status, 0) + 1
        if status == "in_progress" and isinstance(entry.get("job"), int):
            running.append(entry["job"])
        timing = entry.get("timing")
        if isinstance(timing, dict):
            api_seconds += float(timing.get("api_seconds") or 0.0)
        wall_seconds = max(wall_seconds, float(entry.get("batch_wall_seconds") or 0.0))
    summary = {
        "total": len(entries),
        "counts": counts,
        "running_jobs": sorted(running),
        "cumulative_api_seconds": round(api_seconds, 3),
    }
    if wall_seconds:
        summary["wall_seconds"] = round(wall_seconds, 3)
    return summary


def handle_batch(args: argparse.Namespace) -> int:
    apply_preset(args)
    if not args.out_dir:
        raise CliError(f"{args.command} requires --out-dir.")
    jobs = read_batch_jobs(args.input)
    prompt_prefix = batch_prompt_prefix(args)
    input_dir = Path(args.input).resolve().parent
    Path(args.out_dir).mkdir(parents=True, exist_ok=True)
    entries: List[Dict[str, Any]] = [
        {"client_version": VERSION, "job": index, "status": "queued"}
        for index in range(1, len(jobs) + 1)
    ]
    manifest_lock = threading.Lock()
    batch_started = time.perf_counter()

    def publish(index: int, entry: Dict[str, Any], report: bool = False) -> None:
        with manifest_lock:
            entries[index - 1] = {key: value for key, value in entry.items() if value is not None}
            write_manifest(args.manifest, entries, announce=False)
            summary = batch_manifest_summary(entries)
        if report:
            counts = summary["counts"]
            completed = sum(counts.get(name, 0) for name in ("ok", "skipped", "dry-run", "error", "failed", "uncertain"))
            running = summary["running_jobs"]
            running_text = ",".join(str(value) for value in running) if running else "none"
            log_progress(
                f"Batch progress: {completed}/{summary['total']} completed; "
                f"running={running_text}; queued={counts.get('queued', 0)}."
            )

    write_manifest(args.manifest, entries, announce=False)
    log_progress(f"Batch queued: {len(jobs)} jobs; concurrency={args.concurrency}.")

    def run_job(index: int, job: Dict[str, Any]) -> Dict[str, Any]:
        total_started = time.perf_counter()
        operation = batch_operation(args, job)
        payload = build_batch_payload(args, job, prompt_prefix)
        images = batch_images(args, job, input_dir)
        mask = batch_mask(args, job, input_dir)
        markup = batch_markup(args, job, input_dir)
        if operation != "generate" and not images:
            raise CliError(f"Batch job {index} ({operation}) requires at least one image.")
        if operation == "generate" and (images or mask or markup):
            raise CliError(f"Batch job {index} uses generate but also supplies image, mask, or markup inputs.")
        input_fidelity = job.get("input_fidelity", getattr(args, "input_fidelity", None))
        if operation != "generate" and input_fidelity:
            payload["input_fidelity"] = input_fidelity
        resize_to = batch_resize_to(args, job)
        validate_image_request(payload, operation, images, mask, markup, resize_to)
        endpoint = model_endpoint(payload["model"], operation)
        target = batch_output_path(args.out_dir, index, job, payload["output_format"])
        targets = output_paths(str(target), None, payload["output_format"], payload["n"])
        request_key = str(job.get("idempotency_key") or make_request_key(args, str(index)))
        entry: Dict[str, Any] = {
            "client_version": VERSION,
            "job": index,
            "scene_id": job.get("scene_id"),
            "command": operation,
            "endpoint": manifest_endpoint(submission_endpoint(endpoint, args, payload["model"])),
            "images": [str(path) for path in images],
            "mask": str(mask) if mask else None,
            "markup": str(markup) if markup else None,
            "prompt": payload["prompt"],
            "outputs": [str(p) for p in targets],
            "size": payload["size"],
            "quality": payload["quality"],
            "model": payload["model"],
            **image_request_metadata(payload),
            "preset": job.get("preset", args.preset or "standard"),
            "input_fidelity": payload.get("input_fidelity"),
            "scene_state": job.get("scene_state"),
            "revision": job.get("revision"),
            "parent_output": job.get("parent_output"),
            "revision_reason": job.get("revision_reason"),
            "status": "queued",
            "request": request_policy(args, request_key, payload["model"]),
        }
        if resize_to:
            entry["resize_to"] = resize_to
        publish(index, entry)

        if args.skip_existing and all(path.exists() for path in targets):
            entry["status"] = "skipped"
            entry["completed_at"] = utc_now()
            publish(index, entry, report=True)
            return entry

        validate_markup_inputs(images, markup)
        request_payload = payload
        preview = {
            **entry,
            **request_payload,
        }
        if args.dry_run:
            print(json.dumps({key: value for key, value in preview.items() if value is not None}, indent=2, sort_keys=True))
            entry["status"] = "dry-run"
            entry["completed_at"] = utc_now()
            publish(index, entry, report=True)
            return entry

        for image in images:
            if not image.exists():
                raise CliError(f"Image file not found: {image}")
        if mask and not mask.exists():
            raise CliError(f"Mask file not found: {mask}")
        state = require_config()
        ensure_targets_available(targets, args.force)
        lease_seconds = image_lease_seconds(args, payload["model"])
        with OutputReservation(targets, lease_seconds, request_key, args.recover_stale) as reservation:
            ensure_targets_available(targets, args.force)
            entry["status"] = "in_progress"
            entry["started_at"] = utc_now()
            publish(index, entry, report=True)
            preflight_seconds = time.perf_counter() - total_started
            request_attempts: List[Dict[str, Any]] = []
            download_attempts: List[Dict[str, Any]] = []
            log_progress(f"[{index}/{len(jobs)}] {operation} -> {target.name}")
            api_seconds = 0.0
            output_seconds = 0.0
            api_started = time.perf_counter()
            try:
                def on_submitted(async_metadata: Dict[str, Any]) -> None:
                    entry["async_task"] = async_metadata
                    reservation.record_task(async_metadata["task_id"])
                    publish(index, entry, report=True)

                result, async_metadata = request_async_image(
                    state, endpoint, payload, images, mask, args, request_key,
                    request_attempts, on_submitted, entry, markup=markup,
                )
                api_seconds = time.perf_counter() - api_started
                output_started = time.perf_counter()
                write_outputs(result, targets, args.force, args.timeout, args.download_retries, download_attempts,
                              lambda path: record_download(async_metadata, path), expected_format=payload["output_format"])
                resize_outputs(targets, resize_to)
                if async_metadata:
                    for target in targets:
                        record_download(async_metadata, target)
                    async_metadata["download_status"] = "saved"
                    save_task_record(async_metadata)
                output_seconds = time.perf_counter() - output_started
                entry["status"] = "ok"
                if async_metadata:
                    entry["async_task"] = async_metadata
                entry["completed_at"] = utc_now()
                entry["elapsed_seconds"] = round(api_seconds, 3)
                entry["timing"] = timing_payload(
                    total_started, preflight_seconds, api_seconds, output_seconds,
                    request_attempts, download_attempts,
                )
                reservation.mark_complete()
                publish(index, entry, report=True)
                emit_profile(args, entry)
            except Exception as exc:
                if api_seconds == 0.0:
                    api_seconds = time.perf_counter() - api_started
                entry["status"] = "failed" if isinstance(exc, ImageTaskFailed) else "uncertain"
                if isinstance(exc, ImageTaskFailed):
                    reservation.mark_complete()
                entry["error"] = str(exc)
                entry["updated_at"] = utc_now()
                entry["elapsed_seconds"] = round(api_seconds, 3)
                entry["timing"] = timing_payload(
                    total_started, preflight_seconds, api_seconds, output_seconds,
                    request_attempts, download_attempts,
                )
                publish(index, entry, report=True)
                emit_profile(args, entry)
                raise
        return entry

    errors: List[str] = []
    if args.concurrency <= 1 or args.dry_run:
        for index, job in enumerate(jobs, start=1):
            try:
                run_job(index, job)
            except Exception as exc:
                message = f"job {index}: {exc}"
                errors.append(message)
                if entries[index - 1].get("status") not in {"uncertain", "error", "failed"}:
                    failed = {**entries[index - 1], "status": "error", "error": str(exc), "updated_at": utc_now()}
                    publish(index, failed, report=True)
                if not args.keep_going:
                    break
    else:
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            future_map = {executor.submit(run_job, index, job): index for index, job in enumerate(jobs, start=1)}
            for future in as_completed(future_map):
                index = future_map[future]
                try:
                    future.result()
                except Exception as exc:
                    message = f"job {index}: {exc}"
                    errors.append(message)
                    if entries[index - 1].get("status") not in {"uncertain", "error", "failed"}:
                        failed = {**entries[index - 1], "status": "error", "error": str(exc), "updated_at": utc_now()}
                        publish(index, failed, report=True)
                    if not args.keep_going:
                        print(f"Error: {message}", file=sys.stderr)

    wall_seconds = round(time.perf_counter() - batch_started, 3)
    completed_at = utc_now()
    for entry in entries:
        entry["batch_wall_seconds"] = wall_seconds
        entry["batch_completed_at"] = completed_at
    write_manifest(args.manifest, entries)
    summary = batch_manifest_summary(entries)
    if args.profile:
        print(json.dumps({"batch": summary}, sort_keys=True), file=sys.stderr)
    if errors:
        for message in errors:
            print(f"Error: {message}", file=sys.stderr)
        return 1
    return 0


def expand_input_paths(patterns: List[str]) -> List[Path]:
    paths: List[Path] = []
    for pattern in patterns:
        matches = [Path(value) for value in glob.glob(pattern)]
        if matches:
            paths.extend(matches)
        else:
            paths.append(Path(pattern))
    return paths


def svg_root(data: bytes) -> Optional[ElementTree.Element]:
    # Static SVG output should have a real SVG root; never accept HTML/error XML.
    if not data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        return None
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.IGNORECASE):
        return None
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError):
        return None
    return root if root.tag in {"svg", "{http://www.w3.org/2000/svg}svg"} else None


def svg_dimension(value: Optional[str]) -> Optional[float]:
    if value and re.fullmatch(r"\s*\d+(?:\.\d+)?(?:px)?\s*", value):
        number = float(value.strip().removesuffix("px"))
        if math.isfinite(number) and number > 0:
            return int(number) if number.is_integer() else number
    return None


def read_image_info(path: Path) -> Dict[str, Any]:
    data = path.read_bytes()
    info: Dict[str, Any] = {
        "path": str(path),
        "bytes": len(data),
        "format": "unknown",
        "width": None,
        "height": None,
        "alpha": None,
        "valid": False,
    }
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 13:
        info["format"] = "gif"
        info["width"] = int.from_bytes(data[6:8], "little")
        info["height"] = int.from_bytes(data[8:10], "little")
        info["valid"] = info["width"] > 0 and info["height"] > 0
        return info
    root = svg_root(data)
    if root is not None:
        info["format"] = "svg"
        info["width"] = svg_dimension(root.get("width"))
        info["height"] = svg_dimension(root.get("height"))
        if info["width"] is None or info["height"] is None:
            try:
                view_box = [float(part) for part in re.split(r"[\s,]+", (root.get("viewBox") or "").strip())]
                if len(view_box) == 4 and all(math.isfinite(value) for value in view_box) and min(view_box[2:]) > 0:
                    info["width"] = info["width"] or view_box[2]
                    info["height"] = info["height"] or view_box[3]
            except ValueError:
                pass
        info["valid"] = True
        return info
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 33:
        info["format"] = "png"
        info["width"] = int.from_bytes(data[16:20], "big")
        info["height"] = int.from_bytes(data[20:24], "big")
        color_type = data[25]
        info["alpha"] = color_type in (4, 6)
        info["valid"] = True
        return info
    if data.startswith(b"\xff\xd8"):
        info["format"] = "jpeg"
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            index += 2
            if marker in (0xD8, 0xD9):
                continue
            if index + 2 > len(data):
                break
            segment_length = int.from_bytes(data[index:index + 2], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                info["height"] = int.from_bytes(data[index + 3:index + 5], "big")
                info["width"] = int.from_bytes(data[index + 5:index + 7], "big")
                info["alpha"] = False
                info["valid"] = True
                return info
            index += segment_length
        info["valid"] = True
        info["alpha"] = False
        return info
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        info["format"] = "webp"
        if data[12:16] == b"VP8X" and len(data) >= 30:
            flags = data[20]
            info["alpha"] = bool(flags & 0x10)
            info["width"] = int.from_bytes(data[24:27], "little") + 1
            info["height"] = int.from_bytes(data[27:30], "little") + 1
        elif data[12:16] == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            info["width"] = int.from_bytes(data[26:28], "little") & 0x3FFF
            info["height"] = int.from_bytes(data[28:30], "little") & 0x3FFF
            info["alpha"] = False
        elif data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            info["width"] = (bits & 0x3FFF) + 1
            info["height"] = ((bits >> 14) & 0x3FFF) + 1
            info["alpha"] = bool((bits >> 28) & 0x1)
        info["valid"] = True
        return info
    return info


def handle_inspect(args: argparse.Namespace) -> int:
    paths = expand_input_paths(args.paths)
    if not paths:
        raise CliError("inspect requires at least one path.")
    results: List[Dict[str, Any]] = []
    failed = False
    expected_width: Optional[int] = None
    expected_height: Optional[int] = None
    if args.expect_size:
        expected_width, expected_height = parse_dimensions(args.expect_size, "--expect-size")

    for path in paths:
        if not path.exists():
            results.append({"path": str(path), "valid": False, "error": "missing"})
            failed = True
            continue
        try:
            info = read_image_info(path)
        except Exception as exc:
            results.append({"path": str(path), "valid": False, "error": str(exc)})
            failed = True
            continue
        if not info["valid"]:
            failed = True
        if expected_width and (info.get("width") != expected_width or info.get("height") != expected_height):
            info["size_match"] = False
            failed = True
        elif expected_width:
            info["size_match"] = True
        if args.require_alpha and not info.get("alpha"):
            info["alpha_match"] = False
            failed = True
        elif args.require_alpha:
            info["alpha_match"] = True
        results.append(info)

    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        for item in results:
            if item.get("valid"):
                size = f"{item.get('width')}x{item.get('height')}" if item.get("width") else "unknown-size"
                alpha = "alpha" if item.get("alpha") else "no-alpha"
                print(f"{item['path']}: {item['format']} {size} {item['bytes']} bytes {alpha}")
            else:
                print(f"{item['path']}: invalid ({item.get('error', 'unsupported image')})")
    if failed and args.warn_only:
        print("Warning: inspection found mismatches, but --warn-only requested success exit.", file=sys.stderr)
        return 0
    return 1 if failed else 0


def handle_resize(args: argparse.Namespace) -> int:
    size = parse_dimensions(args.to, "--to")
    paths = expand_input_paths(args.paths)
    if not paths:
        raise CliError("resize requires at least one path.")
    for source in paths:
        if not source.exists():
            raise CliError(f"Image file not found: {source}")
        if args.out_dir:
            target = Path(args.out_dir) / source.name
        elif args.out:
            if len(paths) > 1:
                raise CliError("--out can only be used with one input path. Use --out-dir for multiple files.")
            target = Path(args.out)
        else:
            target = source.with_name(f"{source.stem}_{size[0]}x{size[1]}{source.suffix}")
        resize_image_file(source, target, size, force=args.force)
    return 0


def process_is_running(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True  # Unknown ownership is not permission to take over a writer.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID.
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def release_abandoned_task_outputs(targets: List[Path], task_id: str) -> None:
    abandoned = []
    for target in targets:
        lock = read_lock_metadata(target)
        if lock is None:
            if lock_path_for_target(target).exists():
                raise CliError(f"Unreadable output reservation: {target}")
            continue
        if lock.get("task_id") != task_id:
            raise CliError(f"Output reserved by another request: {target}")
        if process_is_running(lock.get("pid")):
            raise CliError(f"Task {task_id} still has a local writer (PID {lock.get('pid')}); wait for that process or choose a new --out.")
        abandoned.append((lock_path_for_target(target), lock))
    for path, expected in abandoned:
        if read_json(path, {}) != expected:
            raise CliError("Output reservation changed during recovery; no file was removed.")
        path.unlink()


def handle_wait(args: argparse.Namespace) -> int:
    """Recover an accepted task with GET requests only; never submit generation."""
    state = require_config()
    metadata = load_task_record(args.task_id, state)
    if not metadata and not args.out:
        raise CliError("No saved output plan for this task; supply --out for downloading its result.")
    output_format = normalize_format(args.output_format or metadata.get("output_format"))
    if args.output_format and metadata.get("output_format") and output_format != metadata["output_format"]:
        raise CliError("--output-format cannot convert an existing task; keep the original task's format.")
    if (args.resize_to or metadata.get("resize_to")) and output_format in {"gif", "svg"}:
        raise CliError("--resize-to is not supported for recovered GIF/SVG output.")
    if not args.out and metadata.get("download_status") == "saved":
        if metadata.get("outputs") and all(
            Path(p).exists() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == metadata.get("saved_outputs", {}).get(p)
            for p in metadata["outputs"]
        ) and not args.resize_to:
            print(json.dumps({"task_id": args.task_id, "status": "saved", "outputs": metadata["outputs"]}, indent=2))
            return 0
    if not metadata:
        metadata = {"task_id": args.task_id, **task_owner(state), "download_status": "pending"}

    def on_update(payload: Dict[str, Any]) -> None:
        metadata["status"] = async_task_status(payload)
        metadata["updated_at"] = utc_now()
        if metadata["status"] in ASYNC_FAILURE_STATES:
            metadata["error"] = async_task_error(payload)
        save_task_record(metadata)

    result = poll_image_task(state, args.task_id, args.timeout, args.async_poll_interval,
                             args.async_max_wait, on_update=on_update)
    targets = ([Path(value) for value in metadata.get("outputs", [])] if not args.out else
               output_paths(args.out, None, output_format, len(response_image_items(result))))
    if not targets:
        raise CliError("Task has no output targets; supply --out.")
    release_abandoned_task_outputs(targets, args.task_id)
    items = response_image_items(result)
    if len(items) < len(targets):
        raise CliError("Completed task returned fewer images than the saved output plan.")
    remaining_targets, remaining_items = [], []
    for target, item in zip(targets, items):
        if target.exists() and not args.force:
            expected = metadata.get("saved_outputs", {}).get(str(target.resolve()))
            if expected and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
                continue  # Reuse only bytes previously saved by this very task.
            raise CliError(f"Unrelated or modified output exists: {target}; choose --out or explicitly --force.")
        remaining_targets.append(target)
        remaining_items.append(item)
    with OutputReservation(targets, args.timeout * 3 + 60, f"download-{args.task_id}") as reservation:
        reservation.record_task(args.task_id)
        if remaining_targets:
            write_outputs({"data": remaining_items}, remaining_targets, args.force, args.timeout, args.download_retries,
                          on_written=lambda path: record_download(metadata, path), expected_format=output_format)
        resize_outputs(targets, args.resize_to or metadata.get("resize_to"))
        for target in targets:
            record_download(metadata, target)
        metadata["outputs"] = [str(path.resolve()) for path in targets]
        metadata["download_status"] = "saved"
        save_task_record(metadata)
        write_manifest(args.manifest or str(targets[0].with_suffix(".recovery.manifest.json")), [
            {"client_version": VERSION, "status": "ok", "async_task": metadata, "outputs": metadata["outputs"]},
        ])
        reservation.mark_complete()
    return 0


def handle_status(args: argparse.Namespace) -> int:
    if args.task_id:
        state = require_config()
        load_task_record(args.task_id, state)
        if args.wait:
            result = poll_image_task(
                state, args.task_id, args.timeout, args.async_poll_interval,
                args.async_max_wait,
            )
            print(json.dumps({"task_id": args.task_id, "status": "completed", "result": result}, ensure_ascii=False, indent=2))
        else:
            endpoint = f"images/tasks/{quote(args.task_id, safe='')}"
            payload = request_get_json(endpoint_url(state, endpoint), state["api_key"], args.timeout, retries=1)
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if not args.out:
        raise CliError("status requires --out or --task-id.")
    now = datetime.now(timezone.utc)
    results: List[Dict[str, Any]] = []
    for raw_path in args.out:
        target = Path(raw_path).resolve()
        lock_path = lock_path_for_target(target)
        metadata = read_lock_metadata(target)
        expires_at = parse_utc(metadata.get("lease_expires_at")) if metadata else None
        lock_exists = lock_path.exists()
        state = "none"
        if lock_exists:
            state = "stale" if expires_at is not None and expires_at <= now else "reserved"
        result: Dict[str, Any] = {
            "output": str(target),
            "output_exists": target.exists(),
            "lock": str(lock_path),
            "lock_exists": lock_exists,
            "reservation_state": state,
        }
        if metadata:
            result["reservation"] = metadata
        results.append(result)

    payload: Dict[str, Any] = {"client_version": VERSION, "outputs": results}
    if args.manifest:
        manifest_path = Path(args.manifest).resolve()
        manifest_data = read_json(manifest_path, {}) if manifest_path.exists() else None
        payload["manifest"] = {
            "path": str(manifest_path),
            "exists": manifest_path.exists(),
            "data": manifest_data,
        }
        if isinstance(manifest_data, list):
            payload["manifest"]["summary"] = batch_manifest_summary(manifest_data)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def add_shared_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--model",
        choices=SUPPORTED_MODELS,
        default=None,
        help=f"Image model (default: configured value or {DEFAULT_MODEL})",
    )
    parser.add_argument("--preset", choices=("draft", "standard", "final"))
    parser.add_argument("--prompt")
    parser.add_argument("--prompt-file")
    parser.add_argument("--prompt-stdin", action="store_true")
    parser.add_argument("--n", default=1)
    parser.add_argument("--size", default=DEFAULT_SIZE)
    parser.add_argument("--quality", default=DEFAULT_QUALITY)
    parser.add_argument("--complexity", choices=("low", "medium", "high"), help="GPT Image 2.6 planning effort; omitted uses the model default")
    parser.add_argument("--frame-count", type=int, help="GIF frames, 2-16 (provider default: 9)")
    parser.add_argument("--frame-duration-ms", type=int, help="GIF delay per frame, 20-2000 ms (provider default: 200)")
    parser.add_argument("--background")
    parser.add_argument("--output-format", default=DEFAULT_FORMAT, help="png, jpeg, webp; GPT Image 2.6 also supports gif and svg")
    parser.add_argument("--response-format", choices=("b64_json", "url"))
    parser.add_argument("--output-compression", type=int)
    parser.add_argument("--moderation")
    parser.add_argument("--out", default=DEFAULT_OUTPUT)
    parser.add_argument("--out-dir")
    parser.add_argument("--manifest")
    parser.add_argument("--resize-to", help="Resize outputs to WIDTHxHEIGHT after writing them. Requires Pillow.")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip the API call when every target output already exists",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--profile", action="store_true", help="Print structured stage timing after the request")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="Per-request socket timeout in seconds")
    parser.add_argument(
        "--retries",
        type=int,
        default=None,
        help="Compatibility retry count used for POST and downloads unless a specific flag is set",
    )
    parser.add_argument(
        "--api-retries",
        type=int,
        default=None,
        help="Retry non-idempotent image POST requests (default: 0)",
    )
    parser.add_argument(
        "--download-retries",
        type=int,
        default=None,
        help="Retry safe image URL downloads (default: 2)",
    )
    parser.add_argument(
        "--progress-interval",
        type=int,
        default=DEFAULT_PROGRESS_INTERVAL,
        help="Print a heartbeat every N seconds during long API calls; use 0 to disable",
    )
    parser.add_argument("--idempotency-key", help="Idempotency key sent to providers that support it")
    parser.add_argument(
        "--async", dest="async_mode", action="store_true", default=True,
        help="Use Sub2API async image routes (default for Images API); errors never fall back to synchronous POST",
    )
    parser.add_argument(
        "--sync", dest="async_mode", action="store_false",
        help="Disable asynchronous task submission and use the legacy synchronous endpoint",
    )
    parser.add_argument(
        "--async-poll-interval", type=float, default=DEFAULT_ASYNC_POLL_INTERVAL,
        help="Seconds between asynchronous image task status queries",
    )
    parser.add_argument(
        "--async-max-wait", type=int, default=DEFAULT_ASYNC_MAX_WAIT,
        help="Maximum seconds to wait for an asynchronous image task",
    )
    parser.add_argument(
        "--recover-stale",
        action="store_true",
        help="Replace an existing reservation only after status/process checks",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate or edit images through an AGK/OpenAI-compatible image API.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser("configure", help="Save or clear the shared API key and image model")
    configure.add_argument("--api-key")
    configure.add_argument("--prompt-key", action="store_true")
    configure.add_argument("--model", choices=SUPPORTED_MODELS, help="Persist the default image model")
    configure.add_argument("--clear", action="store_true")
    configure.set_defaults(func=handle_configure)

    doctor = subparsers.add_parser("doctor", help="Show redacted configuration status")
    doctor.set_defaults(func=handle_doctor)

    generate = subparsers.add_parser("generate", help="Generate image(s) from text")
    add_shared_args(generate)
    generate.set_defaults(func=handle_generate, command="generate")

    edit = subparsers.add_parser("edit", help="Edit image(s) with a prompt")
    add_shared_args(edit)
    edit.add_argument("--image", action="append", default=[])
    edit.add_argument("--mask")
    edit.add_argument("--markup", help="GPT Image 2.6 transparent PNG annotation overlay matching the first image; requires Pillow")
    edit.add_argument("--input-fidelity")
    edit.set_defaults(func=handle_edit, command="edit")

    for alias in ("img2img", "variation"):
        alias_parser = subparsers.add_parser(alias, help=f"Alias for edit ({alias})")
        add_shared_args(alias_parser)
        alias_parser.add_argument("--image", action="append", default=[])
        alias_parser.add_argument("--mask")
        alias_parser.add_argument("--markup", help="Transparent PNG annotation overlay for GPT Image 2.6 edits")
        alias_parser.add_argument("--input-fidelity")
        alias_parser.set_defaults(func=handle_edit, command=alias)

    batch_commands = (
        ("generate-batch", "Generate from JSONL jobs", "generate"),
        ("batch", "Run mixed generation or reference-image JSONL jobs", "generate"),
        ("img2img-batch", "Run reference-image JSONL jobs", "img2img"),
        ("edit-batch", "Run image edit JSONL jobs", "edit"),
    )
    for name, help_text, default_operation in batch_commands:
        batch = subparsers.add_parser(name, help=help_text)
        add_shared_args(batch)
        batch.add_argument("--input", required=True)
        batch.add_argument("--concurrency", type=int, default=1)
        batch.add_argument("--keep-going", action="store_true")
        batch.add_argument("--image", action="append", default=[])
        batch.add_argument("--mask")
        batch.add_argument("--markup", help="Shared transparent PNG annotation overlay; JSONL markup overrides it")
        batch.add_argument("--input-fidelity")
        batch.set_defaults(func=handle_batch, batch_operation=default_operation)

    inspect = subparsers.add_parser("inspect", help="Inspect generated image files")
    inspect.add_argument("paths", nargs="+")
    inspect.add_argument("--expect-size")
    inspect.add_argument("--require-alpha", action="store_true")
    inspect.add_argument("--warn-only", action="store_true")
    inspect.add_argument("--json", action="store_true")
    inspect.set_defaults(func=handle_inspect)

    resize = subparsers.add_parser("resize", help="Resize existing image files. Requires Pillow.")
    resize.add_argument("paths", nargs="+")
    resize.add_argument("--to", required=True, help="Target size as WIDTHxHEIGHT")
    resize.add_argument("--out")
    resize.add_argument("--out-dir")
    resize.add_argument("--force", action="store_true")
    resize.set_defaults(func=handle_resize)

    status = subparsers.add_parser("status", help="Inspect output reservations or query an async image task")
    status.add_argument("--out", action="append")
    status.add_argument("--task-id", help="Query a sub2api asynchronous image task")
    status.add_argument("--manifest")
    status.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    status.add_argument("--async-poll-interval", type=float, default=DEFAULT_ASYNC_POLL_INTERVAL)
    status.add_argument("--async-max-wait", type=int, default=DEFAULT_ASYNC_MAX_WAIT)
    status.add_argument("--wait", action="store_true", help="Keep polling the task until it completes")
    status.set_defaults(func=handle_status)

    wait = subparsers.add_parser("wait", help="Resume an accepted async task and download its results without resubmitting")
    wait.add_argument("--task-id", required=True)
    wait.add_argument("--out", help="Optional new output path; otherwise use the saved task output plan")
    wait.add_argument("--output-format", help="Original task format; defaults to the saved format or png")
    wait.add_argument("--force", action="store_true")
    wait.add_argument("--resize-to")
    wait.add_argument("--manifest", help="Recovery manifest destination")
    wait.add_argument("--timeout", type=int, default=60)
    wait.add_argument("--download-retries", type=int, default=DEFAULT_DOWNLOAD_RETRIES)
    wait.add_argument("--async-poll-interval", type=float, default=DEFAULT_ASYNC_POLL_INTERVAL)
    wait.add_argument("--async-max-wait", type=int, default=DEFAULT_ASYNC_MAX_WAIT)
    wait.set_defaults(func=handle_wait)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "timeout", DEFAULT_TIMEOUT) < 1:
            raise CliError("--timeout must be at least 1 second.")
        for name in ("retries", "api_retries", "download_retries"):
            value = getattr(args, name, None)
            if value is not None and value < 0:
                raise CliError(f"--{name.replace('_', '-')} must be zero or greater.")
        if getattr(args, "progress_interval", DEFAULT_PROGRESS_INTERVAL) < 0:
            raise CliError("--progress-interval must be zero or greater.")
        if not math.isfinite(getattr(args, "async_poll_interval", DEFAULT_ASYNC_POLL_INTERVAL)) or getattr(args, "async_poll_interval", DEFAULT_ASYNC_POLL_INTERVAL) <= 0:
            raise CliError("--async-poll-interval must be greater than zero.")
        if getattr(args, "async_max_wait", DEFAULT_ASYNC_MAX_WAIT) < 1:
            raise CliError("--async-max-wait must be greater than zero.")
        if getattr(args, "concurrency", 1) < 1:
            raise CliError("--concurrency must be at least 1.")
        if getattr(args, "output_compression", None) is not None:
            if args.output_compression < 0 or args.output_compression > 100:
                raise CliError("--output-compression must be between 0 and 100.")
        if hasattr(args, "retries"):
            request_retries = effective_request_retries(args)
            download_retries = effective_download_retries(args)
            args.retries = request_retries
            args.download_retries = download_retries
        return int(args.func(args))
    except CliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
