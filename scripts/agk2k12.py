#!/usr/bin/env python3
"""Shared configuration and prompt-to-image-to-video execution."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import getpass
from io import StringIO
import json
from pathlib import Path
import sys

import agk2img
import agk2llm
import agk2video
from agk2config import BASE_URL, config_path, get_api_key, load_config, save_config

PREVIEW_URL = "https://example.invalid/image.png"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="agk2k12 · 提示词规划、图片与视频生成")
    parser.add_argument("--version", action="version", version="%(prog)s 0.4.0")
    sub = parser.add_subparsers(dest="command", required=True)
    configure = sub.add_parser("configure", help="设置一次供 LLM、图片和视频客户端共用的 API key")
    keys = configure.add_mutually_exclusive_group()
    keys.add_argument("--api-key", help="直接提供 API key，建议使用 --prompt-key 隐藏输入")
    keys.add_argument("--prompt-key", action="store_true", help="隐藏输入 API key")
    configure.add_argument("--clear", action="store_true", help="清除共享 API key")
    sub.add_parser("doctor", help="查看共享 API key 和固定网关状态")
    run = sub.add_parser("run", help="规划提示词，生成或编辑图片，再用结果生成视频")
    prompts = run.add_mutually_exclusive_group(required=True)
    prompts.add_argument("--prompt")
    prompts.add_argument("--prompt-file")
    run.add_argument("--image", action="append", default=[], help="本地图片，可重复，按顺序用于规划和编辑")
    run.add_argument("--out-dir", required=True, type=Path)
    run.add_argument("--llm-model", choices=agk2llm.SUPPORTED_MODELS)
    run.add_argument("--image-model", choices=agk2img.SUPPORTED_MODELS)
    run.add_argument("--video-model", choices=agk2video.SUPPORTED_MODELS)
    run.add_argument("--image-prompt", help="直接指定图片提示词，优先于规划结果")
    run.add_argument("--video-prompt", help="直接指定视频提示词，优先于规划结果")
    run.add_argument("--size", help="图片尺寸")
    run.add_argument("--quality", help="图片质量")
    run.add_argument("--duration", "--seconds", type=int)
    run.add_argument("--ratio")
    run.add_argument("--resolution")
    run.add_argument("--camera-motion")
    run.add_argument("--video-role", choices=("first_frame", "reference_image", "last_frame"),
                     default="first_frame", help="生成图在视频中的用途")
    run.add_argument("--dry-run", action="store_true", help="仅在本地预览，后续生成步骤用占位值")
    return parser


def planning_request(args, video):
    source = [f"--prompt-file={args.prompt_file}"] if args.prompt_file else [f"--prompt={args.prompt or ''}"]
    options = ["plan", "--json", *source, *(f"--image={path}" for path in args.image)]
    if args.llm_model:
        options.append(f"--model={args.llm_model}")
    request = agk2llm.make_payload(agk2llm.parser().parse_args(options))
    settings = {
        "image_model": args.image_model, "image_size": args.size, "image_quality": args.quality,
        "video_model": video["model"], "video_role": args.video_role,
        "duration": video.get("seconds", video.get("duration")),
        "ratio": video.get("aspect_ratio", video.get("ratio")), "resolution": args.resolution,
        "camera_motion": args.camera_motion, "image_prompt": args.image_prompt,
        "video_prompt": args.video_prompt,
    }
    request["input"][0]["content"].append({
        "type": "input_text",
        "text": "本次调用参数与已指定的提示词（如有）\n" + json.dumps(
            {k: v for k, v in settings.items() if v is not None}, ensure_ascii=False),
    })
    return request


def image_options(args, prompt):
    options = ["edit" if args.image else "generate", f"--prompt={prompt}",
               f"--out={args.out_dir / 'image.png'}", *(f"--image={path}" for path in args.image)]
    for key, value in (("model", args.image_model), ("size", args.size), ("quality", args.quality)):
        if value is not None:
            options.append(f"--{key}={value}")
    return options


def video_request(args, prompt, url):
    role = "--" + args.video_role.replace("_", "-")
    options = ["create", f"--prompt={prompt}", role, url, "--download", str(args.out_dir / "video.mp4")]
    for key, value in (("model", args.video_model), ("duration", args.duration), ("ratio", args.ratio),
                       ("resolution", args.resolution), ("camera-motion", args.camera_motion)):
        if value is not None:
            options.append(f"--{key}={value}")
    parsed = agk2video.build_parser().parse_args(options)
    return parsed, agk2video.build_create_payload(parsed)


def upload_url(response):
    if isinstance(response, dict):
        for key in ("url", "file_url", "data", "result"):
            url = upload_url(response.get(key))
            if url:
                return url
    elif isinstance(response, list) and response:
        return upload_url(response[0])
    elif agk2video.is_http_url(response):
        return response
    return None


def generate_video(args, prompt):
    uploaded = agk2video.multipart_request("image", str(args.out_dir / "image.png"))
    url = upload_url(uploaded)
    if not url:
        raise ValueError("上传结果没有可用图片 URL，已保留生成图，尚未提交视频。")
    options, body = video_request(args, prompt, url)
    result = agk2video.request("POST", agk2video.VIDEO_PATH, payload=body, timeout=options.timeout)
    task_id = agk2video.task_id_from(result)
    status = str(result.get("status", "")).lower() if isinstance(result, dict) else ""
    if task_id:
        print(f"视频任务 {task_id}", file=sys.stderr, flush=True)
        agk2video.emit({"task_id": task_id, "model": body["model"]},
                       output=str(args.out_dir / "video-task.json"))
    if status not in agk2video.TERMINAL_STATUSES:
        if not task_id:
            raise ValueError("视频创建响应缺少任务 ID，提交结果未知，请核对后再操作。")
        result = agk2video.wait_for_task(task_id, options.poll_interval, options.wait_timeout, options.timeout)
    if str(result.get("status")).lower() != "completed":
        raise ValueError(f"视频任务 {result.get('status')} {agk2video.extract_error_message(result)}")
    if not task_id and not result.get("data"):
        raise ValueError("视频响应缺少下载链接和任务 ID。")
    saved = agk2video.finish_task(result, task_id or "", options)
    return {"task_id": task_id, "video": saved["downloaded_video"], "model": body["model"]}


def resolve_prompts(args, result):
    try:
        plan = json.loads(result["text"])
    except json.JSONDecodeError as exc:
        raise ValueError("规划未返回有效 JSON，尚未提交图片和视频。") from exc
    if not isinstance(plan, dict):
        raise ValueError("规划结果需为 JSON 对象")
    prompts = {}
    for key in ("image_prompt", "video_prompt"):
        value = getattr(args, key) or plan.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"规划结果缺少有效的 {key}")
        prompts[key] = value
    prompts["image_prompt"] = agk2img.clean_prompt_text(prompts["image_prompt"])
    return prompts


def make_plan(args, request):
    path = args.out_dir / "plan.json"
    record = {"prompt": request["input"][0]["content"][0]["text"],
              "llm_model": request["model"], "image_model": args.image_model,
              "video_model": args.video_model, "video_role": args.video_role}
    # Reserve the destination across concurrent runs before submitting a paid request.
    with path.open("x", encoding="utf-8") as stream:
        json.dump({**record, "status": "planning"}, stream, ensure_ascii=False, indent=2)
    try:
        record.update(resolve_prompts(args, agk2llm.call_responses(request, 180)))
    except (ValueError, agk2llm.ClientError) as exc:
        record["status"] = "plan_unavailable"
        agk2img.atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2))
        raise ValueError(f"{exc} 未提交媒体生成请求。") from exc
    record["status"] = "planned"
    agk2img.atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2))
    return record


def run_pipeline(args):
    out = args.out_dir = args.out_dir.expanduser().resolve()
    args.image = [str(Path(name).expanduser().resolve()) for name in args.image]
    for value in (args.image_prompt, args.video_prompt):
        if value is not None and not value.strip():
            raise ValueError("指定的提示词不能为空")
    # Validate both downstream requests locally before any paid call.
    _, video = video_request(args, args.video_prompt or "{video_prompt}", PREVIEW_URL)
    args.video_model = video["model"]
    args.image_model = args.image_model or agk2img.configured_model()
    request = planning_request(args, video)
    preview = StringIO()
    with redirect_stdout(preview):
        if agk2img.main([*image_options(args, args.image_prompt or "{image_prompt}"), "--dry-run"]):
            raise ValueError("图片参数无效")
    if args.dry_run:
        for part in request["input"][0]["content"]:
            if part["type"] == "input_image":
                part["image_url"] = "<local image>"
        return {"dry_run": True, "llm": request, "image": json.loads(preview.getvalue()), "video": video}

    for name in ("plan.json", "image.png", "image.manifest.json", "video-task.json", "video.mp4"):
        if (out / name).exists():
            raise ValueError(f"{out / name} 已存在，请使用新输出目录或续查原任务。")
    get_api_key()
    out.mkdir(parents=True, exist_ok=True)
    prompts = make_plan(args, request)
    video_request(args, prompts["video_prompt"], PREVIEW_URL)
    with redirect_stdout(sys.stderr):
        code = agk2img.main([*image_options(args, prompts["image_prompt"]),
                             f"--manifest={out / 'image.manifest.json'}"])
    if code or not (out / "image.png").is_file():
        raise ValueError("图片未生成，尚未提交视频。")
    return {"plan": str(out / "plan.json"), "image": str(out / "image.png"),
            **generate_video(args, prompts["video_prompt"])}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            print(json.dumps(run_pipeline(args), ensure_ascii=False, indent=2))
            return 0
        if args.command == "configure":
            if args.clear:
                data = load_config()
                data.pop("api_key", None)
                path = save_config(data)
                print(json.dumps({"configured": False, "config_file": str(path), "base_url": BASE_URL}, ensure_ascii=False))
                return 0
            if args.api_key is not None:
                value = args.api_key.strip()
            elif args.prompt_key:
                value = getpass.getpass("Aigokey API key: ").strip()
            else:
                raise ValueError("请指定 --prompt-key、--api-key 或 --clear")
            if not value:
                raise ValueError("API key 不能为空")
            data = load_config()
            data["api_key"] = value
            path = save_config(data)
            print(json.dumps({"configured": True, "config_file": str(path), "base_url": BASE_URL}, ensure_ascii=False))
            return 0
        configured = bool(get_api_key(required=False))
        print(json.dumps({
            "api_key_configured": configured,
            "base_url": BASE_URL,
            "config_file": str(config_path()),
            "api_request_sent": False,
        }, ensure_ascii=False))
        return 0 if configured else 1
    except (ValueError, OSError, agk2llm.ClientError, agk2img.CliError, agk2video.ClientError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
