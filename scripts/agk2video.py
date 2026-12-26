#!/usr/bin/env python3
"""Aigokey video API client (standard library only)."""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import json
import mimetypes
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from agk2config import BASE_URL as SHARED_BASE_URL
from agk2config import config_path as shared_config_path
from agk2config import get_api_key as shared_get_api_key
from agk2config import load_config as shared_load_config
from agk2config import save_config as shared_save_config

BASE_URL = SHARED_BASE_URL
VIDEO_PATH = "/v1/videos"
IMAGE_UPLOAD_PATH = "/v1/uploads/images"
AUDIO_UPLOAD_PATH = "/v1/media/uploads"
TERMINAL_STATUSES = {"completed", "failed", "cancelled", "expired"}
KEY_ENV_NAMES = ("AGK2K12_API_KEY",)
MUSE_DURATIONS = {
    "muse-video": 10,
    **{f"muse-video-{seconds}s": seconds for seconds in (20, 30, 40, 50, 60)},
}
DEFAULT_MODEL = "muse-video"
STANDARD_RATIOS = {"16:9", "9:16", "1:1", "4:3", "3:4"}
WIDE_RATIOS = STANDARD_RATIOS | {"21:9"}
MUSE_ALIASES = {
    "aspect_ratio": ("ratio", "size"),
    "camera_motion": ("motion",),
    "first_frame": ("image", "input_reference"),
    "last_frame": ("last_frame_url",),
    "images": ("reference_images",),
}
MUSE_FIELDS = {
    "model", "prompt", "seconds", "aspect_ratio", "camera_motion",
    "first_frame", "last_frame", "images", "video_url",
}


class VideoSpec(NamedTuple):
    family: str
    resolutions: tuple[str, ...]
    ratios: set[str]
    duration: tuple[int, Optional[int]]
    limits: tuple[Optional[int], Optional[int], Optional[int]]  # images, videos, audios


ADAPTIVE_RATIOS = WIDE_RATIOS | {"adaptive"}
SD_FULL = ("480p", "720p", "1080p", "4k")
SD20 = VideoSpec("sd20", SD_FULL, ADAPTIVE_RATIOS, (4, 15), (9, 3, 3))
SD25 = VideoSpec("sd25", SD_FULL, ADAPTIVE_RATIOS, (4, 30), (30, 10, 10))
WAN = VideoSpec("wan", ("480P", "720P", "1080P"), STANDARD_RATIOS, (1, None), (None, None, None))
HAPPY = VideoSpec("happy", WAN.resolutions, ADAPTIVE_RATIOS, (2, 45), (50, 10, 10))
H3 = VideoSpec("h3", ("720p", "1080p", "2K", "4k"), ADAPTIVE_RATIOS, (4, 15), (9, 3, 3))
VIDEO_SPECS = {
    "doubao-seedance-2-0": SD20,
    "doubao-seedance-2-0-fast": SD20._replace(resolutions=SD_FULL[:2]),
    "doubao-seedance-2-0-mini": SD20._replace(resolutions=SD_FULL[:2]),
    "doubao-seedance-2-5": SD25,
    # Flash only has a separate resolution row. Otherwise follow the 2.5 family.
    "doubao-seedance-2-5-flash": SD25._replace(resolutions=SD_FULL[:2]),
    "magi-2": VideoSpec("magi", ("1080p",), WIDE_RATIOS, (4, 30), (10, 5, 5)),
    "wan3.0-video": WAN,
    "wan3.0-video-prime": WAN,
    "kling-4.0": VideoSpec("kling", ("720p", "1080p", "4k"), {"16:9", "9:16", "1:1"}, (3, 15), (None, 0, 0)),
    "happywan": HAPPY,
    "happywan-prime": HAPPY,
    "MiniMax-H3": H3,
    "MiniMax-H3-Max": H3._replace(resolutions=("540p",) + H3.resolutions),
}
SUPPORTED_MODELS = tuple(MUSE_DURATIONS) + tuple(VIDEO_SPECS)
VIDEO_FIELDS = {"model", "prompt", "duration", "resolution", "ratio", "images"}
REFERENCES = {"videos", "audios"}
SD_FIELDS = REFERENCES | {"generate_audio", "watermark", "return_last_frame", "web_search",
                          "camera_fixed", "seed", "omni_reference_task_type", "output_format"}
FAMILY_FIELDS = {
    "sd20": SD_FIELDS,
    "sd25": SD_FIELDS | {"draft", "draft_task_id"},
    "magi": REFERENCES | {"generate_audio", "enhance_prompt", "seed"},
    "wan": REFERENCES | {"files", "links"},
    "kling": {"negative_prompt", "camera_control", "generate_audio"},
    "happy": REFERENCES | {"reference_task_type", "generate_audio", "output_format",
                           "return_last_frame", "watermark", "seed"},
    "h3": REFERENCES | {"watermark", "callback_url"},
}
BOOL_FIELDS = ("generate_audio", "watermark", "return_last_frame", "camera_fixed",
               "web_search", "draft", "enhance_prompt")
MEDIA_ROLES = {"videos": "reference_video", "audios": "reference_audio", "files": "file", "links": "link"}


class ClientError(Exception):
    """An expected configuration, input, or API error."""


class APIError(ClientError):
    def __init__(self, status_code: int, message: str, body: Any = None):
        self.status_code = status_code
        self.body = body
        super().__init__(f"HTTP {status_code}: {message}")


def config_path() -> Path:
    return shared_config_path("AGK2VIDEO_CONFIG")


def load_config() -> Dict[str, Any]:
    try:
        return shared_load_config("AGK2VIDEO_CONFIG")
    except ValueError as exc:
        raise ClientError(str(exc)) from exc


def save_config(data: Dict[str, Any]) -> Path:
    try:
        return shared_save_config(data, "AGK2VIDEO_CONFIG")
    except (OSError, ValueError) as exc:
        raise ClientError(f"无法保存配置: {exc}") from exc


def configured_model() -> Optional[str]:
    data = load_config()
    value = str(data.get("video_model") or (data.get("current_model") if os.environ.get("AGK2VIDEO_CONFIG") else "") or "").strip()
    # Do not send a model saved by the pre-v1 client or an unknown model to the
    # new /v1/videos API.
    return value if value in SUPPORTED_MODELS else None


def effective_model() -> str:
    return configured_model() or DEFAULT_MODEL


def auto_select_muse_model(model: str, duration: Optional[int]) -> str:
    """Select a fixed Muse duration only when the active model is muse-video."""
    if model != "muse-video" or duration is None or duration <= MUSE_DURATIONS["muse-video"]:
        return model
    for seconds in (20, 30, 40, 50, 60):
        if duration <= seconds:
            return f"muse-video-{seconds}s"
    return model


def api_key(required: bool = True) -> Optional[str]:
    try:
        return shared_get_api_key(load_config(), required=required)
    except ValueError as exc:
        raise ClientError(str(exc)) from exc


def parse_json(raw: str, label: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ClientError(f"{label} 不是有效 JSON: {exc}") from exc


def read_json_file(path: str, expected: Optional[type] = None) -> Any:
    try:
        value = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError as exc:
        raise ClientError(f"无法读取 JSON 文件 {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ClientError(f"JSON 文件格式错误 {path}: {exc}") from exc
    if expected is not None and not isinstance(value, expected):
        raise ClientError(f"{path} 顶层必须是 {expected.__name__}")
    return value


def pretty_json(value: Any, pretty: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2 if pretty else None,
                      separators=None if pretty else (",", ":"))


def emit(value: Any, pretty: bool = False, output: Optional[str] = None) -> None:
    text = pretty_json(value, pretty)
    if output:
        path = Path(output).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


def parse_response(raw: bytes) -> Any:
    if not raw:
        return {}
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text}


def extract_error_message(value: Any) -> str:
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, dict):
            for key in ("message", "msg", "detail", "code"):
                if error.get(key):
                    return str(error[key])
        elif error:
            return str(error)
        for key in ("message", "msg", "detail"):
            if value.get(key):
                return str(value[key])
    return ""


def api_url(path: str) -> str:
    return urljoin(BASE_URL.rstrip("/") + "/", path.lstrip("/"))


def checked_task_id(task_id: str) -> str:
    value = task_id.strip()
    if not value or any(ch in value for ch in "/\\?#"):
        raise ClientError("task ID 不能为空，且不能包含路径或查询字符")
    return value


def task_path(task_id: str, content: bool = False) -> str:
    return f"{VIDEO_PATH}/{checked_task_id(task_id)}" + ("/content" if content else "")


def request(method: str, path: str, payload: Any = None, timeout: float = 60.0,
            headers: Optional[Dict[str, str]] = None) -> Any:
    key = api_key(required=True)
    request_headers = {"Authorization": f"Bearer {key}", "Accept": "application/json",
                       "User-Agent": "agk2video/2.0"}
    if headers:
        request_headers.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    req = Request(api_url(path), data=body, headers=request_headers, method=method.upper())
    try:
        with urlopen(req, timeout=timeout) as response:
            return parse_response(response.read())
    except HTTPError as exc:
        body_value = parse_response(exc.read())
        raise APIError(exc.code, extract_error_message(body_value) or str(exc.reason or "请求失败"), body_value) from exc
    except URLError as exc:
        raise ClientError(f"无法连接 Aigokey 网关: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ClientError("请求超时") from exc


def request_bytes(path: str, timeout: float = 300.0) -> bytes:
    # Signed result URLs are public. Only authenticate the legacy gateway route,
    # and never forward that key to a redirected download host.
    direct = is_http_url(path)
    if not direct and not path.startswith(VIDEO_PATH + "/"):
        raise ClientError("下载地址必须是 HTTP(S) URL 或视频任务路径")
    req = Request(path if direct else api_url(path), headers={"User-Agent": "agk2video/2.0"})
    if not direct:
        req.add_unredirected_header("Authorization", f"Bearer {api_key(required=True)}")
    try:
        with urlopen(req, timeout=timeout) as response:
            return response.read()
    except HTTPError as exc:
        body_value = parse_response(exc.read())
        raise APIError(exc.code, extract_error_message(body_value) or str(exc.reason or "下载失败"), body_value) from exc
    except (URLError, TimeoutError) as exc:
        raise ClientError(f"下载产物失败：{exc}") from exc


def multipart_request(kind: str, file_path: str, timeout: float = 300.0) -> Any:
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise ClientError(f"找不到本地素材：{path}")
    if kind not in ("image", "audio"):
        raise ClientError(f"不支持的上传素材类型：{kind}")
    if kind == "audio" and path.stat().st_size > 50 * 1024 * 1024:
        raise ClientError("单个音频素材不能超过 50 MiB")
    boundary = "----agk2video-" + os.urandom(12).hex()
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    filename = path.name.replace("\r", "").replace("\n", "").replace('"', "")
    data = path.read_bytes()
    parts = []
    if kind == "audio":
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"kind\"\r\n\r\n"
            f"audio\r\n".encode()
        )
    parts.extend([
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
         f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    body = b"".join(parts)
    if kind == "image" and len(body) > 20 * 1024 * 1024:
        raise ClientError("图片上传请求（含 multipart 表单开销）不能超过 20 MiB")
    key = api_key(required=True)
    upload_path = IMAGE_UPLOAD_PATH if kind == "image" else AUDIO_UPLOAD_PATH
    req = Request(api_url(upload_path), data=body, method="POST", headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "agk2video/2.0",
    })
    try:
        with urlopen(req, timeout=timeout) as response:
            return parse_response(response.read())
    except HTTPError as exc:
        body_value = parse_response(exc.read())
        raise APIError(exc.code, extract_error_message(body_value) or str(exc.reason or "上传失败"), body_value) from exc
    except (URLError, TimeoutError) as exc:
        raise ClientError(f"上传素材失败：{exc}") from exc


def normalize_muse_aliases(payload: Dict[str, Any]) -> None:
    for canonical, aliases in MUSE_ALIASES.items():
        present = [field for field in (canonical,) + aliases if field in payload]
        if len(present) > 1:
            raise ClientError(f"Muse 同一参数只填写一种名称，存在冲突：{', '.join(present)}")
        if present and present[0] != canonical:
            payload[canonical] = payload.pop(present[0])


def is_http_url(value: Any) -> bool:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def is_base64(value: str) -> bool:
    try:
        return bool(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error):
        return False


def is_muse_image(value: Any, allow_base64: bool = False) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if is_http_url(value):
        return True
    if value.startswith("data:image/"):
        header, separator, data = value.partition(",")
        return bool(separator and data) and (is_base64(data) if ";base64" in header else True)
    return allow_base64 and is_base64(value)


def validate_muse_payload(payload: Dict[str, Any]) -> None:
    unsupported = set(payload) - MUSE_FIELDS
    if unsupported:
        raise ClientError(f"Muse 不支持这些字段：{', '.join(sorted(unsupported))}；使用 aspect_ratio/images，固定原生 720p 级，不传 resolution")
    model = payload["model"]
    if "seconds" in payload:
        seconds = payload["seconds"]
        allowed = {str(value) for value in range(1, 11)} if model == "muse-video" else {str(MUSE_DURATIONS[model])}
        if not isinstance(seconds, str) or seconds not in allowed:
            duration = "1 到 10" if model == "muse-video" else str(MUSE_DURATIONS[model])
            raise ClientError(f"{model} 的 seconds 必须是 {duration} 的 JSON 字符串")
    if "aspect_ratio" in payload and (not isinstance(payload["aspect_ratio"], str) or
                                      payload["aspect_ratio"] not in STANDARD_RATIOS):
        raise ClientError("Muse 的 aspect_ratio 必须是 16:9、9:16、1:1、4:3 或 3:4")
    if "camera_motion" in payload:
        motion = payload["camera_motion"]
        if not isinstance(motion, str) or not motion.strip():
            raise ClientError("camera_motion 必须是非空字符串")
    for field in ("first_frame", "last_frame"):
        if field in payload and not is_muse_image(payload[field]):
            raise ClientError(f"{field} 必须是图片 HTTP(S) URL 或 Data URL")
    if "images" in payload:
        images = payload["images"]
        if not isinstance(images, list) or len(images) > 4 or any(
                not is_muse_image(image, allow_base64=True) for image in images):
            raise ClientError("Muse 的 images 最多包含 4 张图片，使用 HTTP(S) URL、Data URL 或 Base64")
    if "video_url" in payload and not is_http_url(payload["video_url"]):
        raise ClientError("video_url 必须是服务端可下载的公网 MP4 HTTP(S) URL")


def normalize_video_aliases(payload: Dict[str, Any], family: str) -> None:
    aliases = {"image_urls": "images"}
    if family in ("wan", "happy"):
        aliases["size"] = "resolution"
    if family == "happy":
        aliases["audio"] = "generate_audio"
    if family == "h3":
        aliases["aigc_watermark"] = "watermark"
    for alias, field in aliases.items():
        if alias in payload:
            if field in payload:
                raise ClientError(f"{field} 与 {alias} 只能填写一个")
            payload[field] = payload.pop(alias)


def default_image_roles(payload: Dict[str, Any], family: str, count: int) -> list[str]:
    if family == "happy" and (payload.get("videos") or payload.get("audios") or
                              payload.get("reference_task_type", "auto") != "auto"):
        return ["reference_image"] * count
    if count == 1:
        return ["first_frame"]
    if count == 2 and family not in ("magi", "happy"):
        return ["first_frame", "last_frame"]
    return ["reference_image"] * count


def validate_video_media(payload: Dict[str, Any], spec: VideoSpec) -> set[str]:
    roles = set()
    limits = dict(zip(("images", "videos", "audios"), spec.limits))
    image_roles = {"first_frame", "last_frame", "reference_image"}
    if spec.family == "kling":
        image_roles.update(("middle_frame", "refer_image"))
    for field in ("images", *MEDIA_ROLES):
        if field not in payload:
            continue
        items = payload[field]
        if not isinstance(items, list):
            raise ClientError(f"{field} 必须是 JSON 数组")
        limit = limits.get(field)
        if limit is not None and len(items) > limit:
            raise ClientError(f"{payload['model']} 的 {field} 最多允许 {limit} 项")
        if field == "images":
            defaults = default_image_roles(payload, spec.family, len(items))
            allowed = image_roles
        else:
            defaults = [MEDIA_ROLES[field]] * len(items)
            allowed = {MEDIA_ROLES[field]}
        for index, item in enumerate(items):
            label = f"{field}[{index}]"
            url, role = item, defaults[index]
            if isinstance(item, dict):
                if set(item) - {"url", "role", "type"} or ("role" in item and "type" in item):
                    raise ClientError(f"{label} 仅支持 url 和 role（或 type）")
                url = item.get("url")
                role = item.get("role", item.get("type", role))
            if not is_http_url(url):
                raise ClientError(f"{label} 需要公网 HTTP(S) URL")
            if spec.family == "magi" and urlsplit(url).scheme != "https":
                raise ClientError(f"magi-2 的 {label} 需要 HTTPS 直链")
            if not isinstance(role, str) or role not in allowed:
                raise ClientError(f"{label} 不支持 role={role}")
            if role in ("first_frame", "last_frame") and role in roles:
                raise ClientError(f"{role} 只能提供一张图片")
            roles.add(role)
            if isinstance(item, dict) or (spec.family in ("sd20", "sd25") and field != "images"):
                items[index] = {"url": url, "role": role}
    return roles


def validate_video_payload(payload: Dict[str, Any], spec: VideoSpec) -> None:
    model, family = payload["model"], spec.family
    normalize_video_aliases(payload, family)
    unsupported = set(payload) - VIDEO_FIELDS - FAMILY_FIELDS[family]
    if unsupported:
        raise ClientError(f"{model} 不支持这些字段：{', '.join(sorted(unsupported))}")
    for key in BOOL_FIELDS:
        if key in payload and not isinstance(payload[key], bool):
            raise ClientError(f"{key} 必须是 JSON 布尔值")
    if "resolution" in payload:
        resolutions = {r.lower(): r for r in spec.resolutions}
        resolution = str(payload["resolution"]).lower()
        if resolution not in resolutions:
            raise ClientError(f"{model} 的 resolution 可选 {', '.join(spec.resolutions)}")
        payload["resolution"] = resolutions[resolution]
    if "ratio" in payload:
        ratio = payload["ratio"]
        if not isinstance(ratio, str) or ratio not in spec.ratios:
            raise ClientError(f"{model} 不支持 ratio={ratio}")
    if "duration" in payload:
        duration = payload["duration"]
        low, high = spec.duration
        auto = family in ("sd20", "sd25", "happy")
        if type(duration) is not int or not ((auto and duration == -1) or
                                             (duration >= low and (high is None or duration <= high))):
            bounds = f"{low}–{high}" if high else f"至少 {low}"
            raise ClientError(f"{model} 的 duration 必须是 {bounds} 的整数秒" + (" 或 -1" if auto else ""))
    if "seed" in payload:
        seed = payload["seed"]
        if type(seed) is not int or (family == "magi" and not -1 <= seed <= 4294967295):
            raise ClientError("seed 必须是整数，magi-2 范围为 -1 到 4294967295")
    if "callback_url" in payload and not is_http_url(payload["callback_url"]):
        raise ClientError("callback_url 必须是 HTTP(S) URL")
    if "negative_prompt" in payload and not isinstance(payload["negative_prompt"], str):
        raise ClientError("negative_prompt 必须是字符串")
    if "camera_control" in payload and not isinstance(payload["camera_control"], dict):
        raise ClientError("camera_control 必须是 JSON 对象")
    formats = ("mp4",) if family == "sd20" else ("mp4", "mov")
    if payload.get("output_format", "mp4") not in formats:
        raise ClientError(f"{model} 的 output_format 可选 {', '.join(formats)}")

    roles = validate_video_media(payload, spec)
    prompt = payload.get("prompt")
    optional = "draft_task_id" in payload or (family == "happy" and roles)
    if not optional or "prompt" in payload:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ClientError("请求需要非空 prompt")
        limit = {"kling": 2000, "magi": 15000}.get(family)
        if limit and len(prompt) > limit:
            raise ClientError(f"{model} 的 prompt 不能超过 {limit} 个字符")
    if payload.get("draft") and payload.setdefault("resolution", "480p") != "480p":
        raise ClientError("样片仅支持 resolution=480p")
    if "draft_task_id" in payload:
        draft_id = payload["draft_task_id"]
        if not isinstance(draft_id, str) or not draft_id.strip() or "resolution" not in payload or payload.get("draft"):
            raise ClientError("样片转正片需要有效的 draft_task_id 和目标 resolution，不能同时开启 draft")

    frames = roles & {"first_frame", "last_frame"}
    if family in ("wan", "h3", "happy") and frames and roles - frames:
        raise ClientError(f"{model} 的首尾帧与参考素材互斥，参考图请使用 --reference-image")
    if family in ("sd20", "wan", "h3") and "reference_audio" in roles:
        if not (payload.get("images") or payload.get("videos")):
            raise ClientError(f"{model} 的参考音频必须搭配图片或视频")
    if family == "h3":
        if "duration" not in payload or "resolution" not in payload:
            raise ClientError("MiniMax 需要显式指定 resolution 和 duration")
        if not roles and payload.get("ratio", "adaptive") == "adaptive":
            raise ClientError("MiniMax 文生视频需要非 adaptive 的 ratio")
    mode = payload.get("reference_task_type", payload.get("omni_reference_task_type", "auto"))
    modes = ("auto", "edit", "extend", "reference") if family == "happy" else ("auto", "edit", "extend")
    if mode not in modes or (family == "sd20" and mode != "auto"):
        raise ClientError(f"{model} 不支持任务类型 {mode}")
    if mode in ("edit", "extend"):
        if "reference_video" not in roles:
            raise ClientError(f"{mode} 需要参考视频 videos")
        if mode == "extend" and family == "happy" and roles != {"reference_video"}:
            raise ClientError("HappyWan 延长只允许传入 videos 素材")
        if mode == "edit" and payload.setdefault("duration", -1) != -1:
            raise ClientError("视频编辑需要 duration=-1")
    if mode in ("edit", "extend") or (frames and family in ("sd25", "h3")):
        if payload.setdefault("ratio", "adaptive") != "adaptive":
            raise ClientError(f"{model} 当前场景需要 ratio=adaptive")


def validate_payload(payload: Dict[str, Any]) -> None:
    model = str(payload.get("model") or "")
    if model not in SUPPORTED_MODELS:
        raise ClientError(f"model 必须是以下型号之一：{', '.join(SUPPORTED_MODELS)}")
    if model in VIDEO_SPECS:
        validate_video_payload(payload, VIDEO_SPECS[model])
        return
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ClientError("请求需要非空 prompt")
    validate_muse_payload(payload)


def validate_model_name(model: str) -> str:
    value = model.strip()
    if value not in SUPPORTED_MODELS:
        raise ClientError(f"model 必须是以下型号之一：{', '.join(SUPPORTED_MODELS)}")
    return value


def build_create_payload(args: argparse.Namespace) -> Dict[str, Any]:
    payload = read_json_file(args.body_file, dict) if args.body_file else {}
    if args.extra_json:
        extra = parse_json(args.extra_json, "--extra-json")
        if not isinstance(extra, dict):
            raise ClientError("--extra-json 顶层必须是 JSON 对象")
        payload.update(extra)
    for key, value in (("model", args.model), ("prompt", args.prompt)):
        if value is not None:
            payload[key] = value
    if "model" not in payload:
        payload["model"] = effective_model()
    model = payload["model"]
    if not isinstance(model, str) or model not in SUPPORTED_MODELS:
        raise ClientError(f"model 必须是以下型号之一：{', '.join(SUPPORTED_MODELS)}")
    requested_duration = args.seconds
    if requested_duration is None and model == "muse-video":
        existing_seconds = payload.get("seconds")
        if existing_seconds is not None:
            try:
                requested_duration = int(existing_seconds)
            except (TypeError, ValueError):
                requested_duration = None
    selected_model = auto_select_muse_model(model, requested_duration)
    if selected_model != model:
        payload["model"] = selected_model
        model = selected_model
        payload["seconds"] = str(MUSE_DURATIONS[model])
    muse = model in MUSE_DURATIONS
    spec = VIDEO_SPECS.get(model)
    if muse:
        normalize_muse_aliases(payload)
    else:
        normalize_video_aliases(payload, spec.family)

    if args.seconds is not None:
        if muse:
            target_seconds = MUSE_DURATIONS[model] if model != "muse-video" else args.seconds
            payload["seconds"] = str(target_seconds)
        else:
            payload["duration"] = args.seconds
    if args.ratio is not None:
        payload["aspect_ratio" if muse else "ratio"] = args.ratio
    for key in ("resolution", "camera_motion", "seed", "output_format", "draft_task_id",
                "negative_prompt", "callback_url", *BOOL_FIELDS):
        value = getattr(args, key)
        if value is not None:
            payload[key] = value
    if args.camera_control is not None:
        payload["camera_control"] = parse_json(args.camera_control, "--camera-control")
    if args.reference_task_type is not None:
        field = "omni_reference_task_type" if spec and spec.family in ("sd20", "sd25") else "reference_task_type"
        payload[field] = args.reference_task_type

    images = args.image_url
    if args.image_urls_json is not None:
        images = parse_json(args.image_urls_json, "--images-json")
    elif muse:
        urls = (item["url"] if isinstance(item, dict) else item for item in images)
        images = [url.strip() for url in urls if url.strip()]
    if spec and (args.first_frame is not None or args.last_frame is not None):
        if not isinstance(images, list):
            raise ClientError("--images-json 必须是 JSON 数组")
        frames = [{"url": getattr(args, role), "role": role} for role in ("first_frame", "last_frame")
                  if getattr(args, role) is not None]
        images = frames + images
    elif muse:
        for key in ("first_frame", "last_frame"):
            if getattr(args, key) is not None:
                payload[key] = getattr(args, key)
    if images or args.image_urls_json is not None:
        payload["images"] = images
    if args.audio_url or args.audio_urls_json is not None:
        audios = args.audio_url
        if args.audio_urls_json is not None:
            audios = parse_json(args.audio_urls_json, "--audios-json")
        payload["audios"] = audios
    if muse and args.video_url:
        if len(args.video_url) != 1:
            raise ClientError("Muse 只接受一个 video_url")
        payload["video_url"] = args.video_url[0]
    elif args.video_url:
        payload["videos"] = args.video_url
    if args.video_urls_json is not None:
        payload["videos"] = parse_json(args.video_urls_json, "--videos-json")
    if args.file_url:
        payload["files"] = args.file_url
    if args.link_url:
        payload["links"] = args.link_url
    if muse:
        payload.setdefault("seconds", str(MUSE_DURATIONS[model]))
    validate_payload(payload)
    return payload


def task_id_from(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for key in ("id", "task_id"):
            if value.get(key):
                return str(value[key])
    return None


def wait_for_task(task_id: str, poll_interval: float, wait_timeout: float,
                  request_timeout: float) -> Dict[str, Any]:
    if poll_interval < 0 or wait_timeout < 0:
        raise ClientError("轮询间隔和等待超时不能为负数")
    deadline = time.monotonic() + wait_timeout
    while True:
        result = request("GET", task_path(task_id), timeout=request_timeout)
        if not isinstance(result, dict):
            raise ClientError("任务查询返回的 JSON 不是对象")
        status = str(result.get("status") or "").lower()
        print(f"task {task_id}: {status or 'unknown'} ({result.get('progress', 0)}%)", file=sys.stderr)
        if status in TERMINAL_STATUSES:
            return result
        if time.monotonic() >= deadline:
            raise ClientError(f"任务 {task_id} 在 {wait_timeout:g} 秒内未完成")
        time.sleep(poll_interval)


def finish_task(result: Dict[str, Any], task_id: str, args: argparse.Namespace) -> Dict[str, Any]:
    if not isinstance(result, dict):
        raise ClientError("任务查询返回的 JSON 不是对象")
    status = str(result.get("status") or "").lower()
    if not args.download or status in TERMINAL_STATUSES - {"completed"}:
        return result
    if status != "completed":
        raise ClientError(f"任务未完成，当前状态为 {status}")
    path = Path(args.download).expanduser()
    if path.exists() and not args.overwrite:
        raise ClientError(f"输出文件已存在：{path}，如需覆盖请传 --overwrite")
    data = result.get("data")
    url = data[0].get("url") if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if url is not None and not is_http_url(url):
        raise ClientError("任务返回的 data[0].url 必须是 HTTP(S) URL")
    source = url or task_path(task_id, content=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(request_bytes(source, timeout=args.timeout))
    result["downloaded_video"] = str(path)
    return result


def cmd_configure(args: argparse.Namespace) -> Any:
    data = load_config()
    if args.api_key is not None:
        value = args.api_key.strip()
        if not value:
            raise ClientError("API key 不能为空")
    elif args.update_key:
        value = ""
    else:
        value = api_key(required=False) or ""
    if not value and (args.update_key or args.model is None):
        if not sys.stdin.isatty() and not sys.stderr.isatty():
            raise ClientError("非交互环境请设置 AGK2K12_API_KEY，或运行 agk2k12.py configure")
        value = getpass.getpass("Aigokey API key: ").strip()
        if not value:
            raise ClientError("API key 不能为空")
    if value:
        data["api_key"] = value
    if args.model is not None:
        data["video_model"] = validate_model_name(args.model)
    if args.model is None and data.get("video_model") not in SUPPORTED_MODELS:
        data["video_model"] = DEFAULT_MODEL
    data.setdefault("video_model", DEFAULT_MODEL)
    path = save_config(data)
    return {"configured": bool(api_key(required=False)), "config_file": str(path), "base_url": BASE_URL,
            "current_model": data["video_model"]}


def cmd_model(args: argparse.Namespace) -> Any:
    data = load_config()
    if args.action == "show":
        return {"supported_models": list(SUPPORTED_MODELS), "default_model": DEFAULT_MODEL,
                "current_model": configured_model(), "effective_model": effective_model(),
                "config_file": str(config_path())}
    if args.action == "set":
        if not args.value or not args.value.strip():
            raise ClientError("model set 需要提供模型 ID")
        data["video_model"] = validate_model_name(args.value)
        save_config(data)
        return {"current_model": data["video_model"], "effective_model": data["video_model"],
                "config_file": str(config_path())}
    data.pop("video_model", None)
    save_config(data)
    return {"current_model": None, "effective_model": DEFAULT_MODEL, "config_file": str(config_path())}


def cmd_doctor(args: argparse.Namespace) -> Any:
    configured = bool(api_key(required=False))
    result = {"base_url": BASE_URL, "video_endpoint": api_url(VIDEO_PATH),
              "api_key_configured": configured, "config_file": str(config_path()),
              "effective_model": effective_model()}
    if args.check:
        if not configured:
            raise ClientError("doctor --check 需要先配置 API key")
        if args.task_id:
            result["check"] = "ok"
            result["response"] = request("GET", task_path(args.task_id), timeout=args.timeout)
        else:
            result["check"] = "skipped"
            result["reason"] = "文档未提供任务列表或健康检查接口；可用 --task-id 查询已知任务验证鉴权"
    return result


def cmd_create(args: argparse.Namespace) -> Any:
    payload = build_create_payload(args)
    if args.dry_run:
        return {"method": "POST", "url": api_url(VIDEO_PATH), "body": payload}
    created = request("POST", VIDEO_PATH, payload=payload, timeout=args.timeout)
    task_id = task_id_from(created)
    if not (args.wait or args.download):
        return created
    if isinstance(created, dict) and str(created.get("status")).lower() in TERMINAL_STATUSES:
        return finish_task(created, task_id or "", args)
    if not task_id:
        raise ClientError("创建响应没有返回 id 或 task_id，无法轮询")
    result = wait_for_task(task_id, args.poll_interval, args.wait_timeout, args.timeout)
    return finish_task(result, task_id, args)


def cmd_get(args: argparse.Namespace) -> Any:
    result = request("GET", task_path(args.task_id), timeout=args.timeout)
    return finish_task(result, args.task_id, args)


def cmd_wait(args: argparse.Namespace) -> Any:
    result = wait_for_task(args.task_id, args.poll_interval, args.wait_timeout, args.timeout)
    return finish_task(result, args.task_id, args)


def cmd_upload(args: argparse.Namespace) -> Any:
    return multipart_request(args.kind, args.file, timeout=args.timeout)


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--timeout", type=float, default=60.0, help="单次 HTTP 请求超时秒数")
    parser.add_argument("--pretty", action="store_true", help="美化 JSON 输出")
    parser.add_argument("--output", help="将 JSON 响应写入文件")


def add_wait_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--wait", action="store_true", help="创建后轮询到终态")
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--wait-timeout", type=float, default=30 * 60)
    parser.add_argument("--download", help="完成后下载视频到此路径")
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已有下载文件")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="agk2video · Aigokey 多模型视频任务客户端")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("configure", help="保存或复用本机共享 API key 和工作模型")
    keys = p.add_mutually_exclusive_group()
    keys.add_argument("--api-key", help="保存 API key；手动配置推荐使用隐藏输入")
    keys.add_argument("--update-key", action="store_true", help="使用隐藏输入更新 API key")
    p.add_argument("--model", help="设置共享工作模型")
    add_common(p)
    p = sub.add_parser("model", help="查看、设置或清除工作模型")
    p.add_argument("action", choices=("show", "set", "clear"), nargs="?", default="show")
    p.add_argument("value", nargs="?")
    add_common(p)
    p = sub.add_parser("doctor", help="检查本地配置；可查询已知任务验证鉴权")
    p.add_argument("--check", action="store_true")
    p.add_argument("--task-id")
    add_common(p)
    p = sub.add_parser("create", help="创建视频任务，使用 model 查看支持的型号")
    p.add_argument("--model", help=f"模型 ID，默认 {DEFAULT_MODEL}")
    p.add_argument("--prompt", "--text", dest="prompt")
    p.add_argument("--seconds", "--duration", dest="seconds", type=int,
                   help="秒数；Muse 自动序列化为字符串，长视频型号须匹配目标时长")
    p.add_argument("--resolution", help="按模型设置分辨率，MiniMax 必填，Muse 不传")
    p.add_argument("--ratio", "--aspect-ratio", dest="ratio", help="画幅；按模型发送 ratio 或 aspect_ratio")
    p.add_argument("--image-url", action="append", default=[], help="可重复，按模型和数量推断角色")
    p.add_argument("--reference-image", dest="image_url", action="append",
                   type=lambda url: {"url": url, "role": "reference_image"}, help="显式参考图，可重复")
    p.add_argument("--audio-url", "--reference-audio", action="append", default=[])
    p.add_argument("--image-urls-json", "--images-json", help="图片 URL 或带角色对象的 JSON 数组")
    p.add_argument("--audio-urls-json", "--audios-json")
    p.add_argument("--video-urls-json", "--videos-json")
    p.add_argument("--camera-motion", "--motion", help="Muse 镜头运动，如 zoom_in")
    p.add_argument("--first-frame", "--image", "--input-reference", help="首帧图片 URL，Muse 也支持 Data URL")
    p.add_argument("--last-frame", "--last-frame-url", help="尾帧图片 URL，Muse 也支持 Data URL")
    p.add_argument("--video-url", "--reference-video", action="append", help="参考视频 URL，可重复，Muse 续写仅一个")
    p.add_argument("--file-url", action="append", help="WAN 参考文件 URL，可重复")
    p.add_argument("--link-url", action="append", help="WAN 参考网页 URL，可重复")
    p.add_argument("--reference-task-type", "--omni-reference-task-type", choices=("auto", "reference", "edit", "extend"))
    p.add_argument("--output-format", choices=("mp4", "mov"))
    p.add_argument("--seed", type=int)
    p.add_argument("--draft-task-id", help="Seedance 2.5 样片转正片，需指定目标分辨率")
    p.add_argument("--negative-prompt", help="Kling 负向提示词")
    p.add_argument("--camera-control", "--camera-control-json", help="Kling 镜头控制 JSON 对象")
    p.add_argument("--callback-url", help="MiniMax 任务状态回调 URL")
    for field in BOOL_FIELDS:
        p.add_argument("--" + field.replace("_", "-"), action=argparse.BooleanOptionalAction)
    p.add_argument("--body-file", help="完整请求 JSON 对象")
    p.add_argument("--extra-json", help="合并到请求顶层的 JSON 对象")
    p.add_argument("--dry-run", action="store_true")
    add_wait_options(p)
    add_common(p)
    p = sub.add_parser("get", help="查询单个任务")
    p.add_argument("task_id")
    p.add_argument("--download")
    p.add_argument("--overwrite", action="store_true")
    add_common(p)
    p = sub.add_parser("wait", help="轮询任务直到终态")
    p.add_argument("task_id")
    p.add_argument("--poll-interval", type=float, default=5.0)
    p.add_argument("--wait-timeout", type=float, default=30 * 60)
    p.add_argument("--download")
    p.add_argument("--overwrite", action="store_true")
    add_common(p)
    p = sub.add_parser("upload", help="上传本地参考图或音频")
    p.add_argument("kind", choices=("image", "audio"))
    p.add_argument("file")
    add_common(p)
    return parser


def dispatch(args: argparse.Namespace) -> Any:
    commands = {"configure": cmd_configure, "model": cmd_model, "doctor": cmd_doctor,
                "create": cmd_create, "get": cmd_get, "wait": cmd_wait, "upload": cmd_upload}
    try:
        return commands[args.command](args)
    except KeyError as exc:
        raise ClientError(f"不支持的命令：{args.command}") from exc


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = dispatch(args)
        emit(result, getattr(args, "pretty", False), getattr(args, "output", None))
        if args.command in ("create", "get", "wait") and isinstance(result, dict):
            if str(result.get("status")).lower() in TERMINAL_STATUSES - {"completed"}:
                return 1
        return 0
    except APIError as exc:
        error = {"error": str(exc), "status_code": exc.status_code, "body": exc.body}
        print(pretty_json(error, getattr(args, "pretty", False)), file=sys.stderr)
        return 1
    except ClientError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
