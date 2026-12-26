#!/usr/bin/env python3
"""OpenAI-compatible Responses API client for agk2k12."""
from __future__ import annotations
import argparse, base64, getpass, json, mimetypes, os, sys
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from agk2config import BASE_URL as GATEWAY_BASE_URL
from agk2config import config_path as shared_config_path
from agk2config import get_api_key as shared_get_api_key
from agk2config import load_config as shared_load_config
from agk2config import save_config as shared_save_config

BASE_URL = GATEWAY_BASE_URL
DEFAULT_MODEL = "gpt-6.3-astra"
SUPPORTED_MODELS = ("gpt-6.3-astra", "gpt-6.2-sol")
MAX_ATTEMPTS = 5
PLAN_INSTRUCTIONS = (
    "根据用户原文和所附参考，分别写出交给图片模型和视频模型的提示词。"
    "忠实保留用户指定的表达、参考分工和创作意图，按用户授权的范围发挥。"
    "返回一个 JSON 对象，image_prompt 和 video_prompt 分别为两段非空字符串。"
)

class ClientError(Exception): pass

def config_path(): return shared_config_path("AGK2LLM_CONFIG")
def load_config():
    try: return shared_load_config("AGK2LLM_CONFIG")
    except ValueError as exc: raise ClientError(str(exc)) from exc

def save_config(data):
    try: return shared_save_config(data, "AGK2LLM_CONFIG")
    except (OSError, ValueError) as exc: raise ClientError(f"无法保存配置: {exc}") from exc

def effective_model():
    config=load_config()
    value=str(config.get("llm_model") or (config.get("model") if os.environ.get("AGK2LLM_CONFIG") else "") or "")
    return value if value in SUPPORTED_MODELS else DEFAULT_MODEL

def api_key(required=True):
    try: return shared_get_api_key(load_config(), required=required)
    except ValueError as exc: raise ClientError(str(exc)) from exc

def get_base_url():
    if os.environ.get("AGK2LLM_BASE_URL"):
        raise ClientError("API base URL 已固定为 https://llm.aigokey.com，不能覆盖")
    configured = str(load_config().get("base_url") or "").rstrip("/")
    if configured and configured != BASE_URL:
        raise ClientError("API base URL 已固定为 https://llm.aigokey.com，不能覆盖")
    return BASE_URL + "/v1"

def image_data_url(filename):
    path=Path(filename).expanduser().resolve()
    if path.is_symlink() or not path.is_file(): raise ClientError("图片不存在或不是普通文件: "+filename)
    mime=mimetypes.guess_type(path.name)[0]
    if mime not in {"image/png","image/jpeg","image/webp","image/gif"}: raise ClientError("不支持的图片格式: "+path.name)
    if path.stat().st_size>50*1024*1024: raise ClientError("图片超过 50 MB")
    return "data:"+mime+";base64,"+base64.b64encode(path.read_bytes()).decode("ascii")

def make_payload(args):
    prompt=args.prompt or ""
    if args.prompt_file:
        try: prompt=Path(args.prompt_file).expanduser().read_text(encoding="utf-8-sig")
        except OSError as exc: raise ClientError("无法读取提示词文件: "+str(exc)) from exc
    if args.stdin: prompt=(prompt+"\n"+sys.stdin.read()).strip()
    if not prompt.strip(): raise ClientError("请提供 --prompt、--prompt-file 或 --stdin")
    content=[{"type":"input_text","text":prompt}]
    for filename in args.image: content.append({"type":"input_image","image_url":image_data_url(filename),"detail":"high"})
    for url in args.image_url:
        if urlsplit(url).scheme not in {"http","https"}: raise ClientError("--image-url 需要 HTTP(S) URL")
        content.append({"type":"input_image","image_url":url,"detail":"high"})
    data={"model":args.model or effective_model(),"input":[{"role":"user","content":content}]}
    system=args.system
    if system is None and args.command == "plan":
        system = PLAN_INSTRUCTIONS if args.json else "按用户要求规划图片和视频创作。"
    if system: data["instructions"]=system
    if args.json: data["text"]={"format":{"type":"json_object"}}
    if args.max_output_tokens: data["max_output_tokens"]=args.max_output_tokens
    return data

def response_text(data):
    if not isinstance(data,dict): raise ClientError("Responses API 返回内容不是 JSON 对象")
    if data.get("error"): raise ClientError("Responses API 错误: "+json.dumps(data["error"],ensure_ascii=False))
    if data.get("status")=="incomplete": raise ClientError("Responses API 输出未完成: "+str(data.get("incomplete_details")))
    if data.get("status") in ("failed", "cancelled", "queued", "in_progress"):
        raise ClientError(f"Responses API 请求未成功，状态为 {data['status']}")
    direct=data.get("output_text")
    if isinstance(direct,str) and direct.strip(): return direct
    parts=[]
    output = data.get("output")
    if not isinstance(output, list):
        raise ClientError("Responses API 没有返回有效的 output 列表")
    for item in output:
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            continue
        for block in item["content"]:
            if isinstance(block,dict) and block.get("type")=="output_text" and isinstance(block.get("text"),str): parts.append(block["text"])
            elif isinstance(block,dict) and block.get("type")=="refusal": parts.append("模型拒绝执行: "+str(block.get("refusal","")))
    text = "\n".join(parts).strip()
    if not text:
        raise ClientError("Responses API 没有返回可显示的文本")
    return text

def _request_once(request, timeout):
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except HTTPError as exc:
        with exc:
            detail = exc.read(4000).decode("utf-8", "replace")
        raise ClientError(f"Responses API HTTP {exc.code}: {detail}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ClientError("Responses API 返回的不是有效 JSON") from exc
    return data, response_text(data)

def call_responses(payload, timeout):
    request = Request(
        get_base_url() + "/responses",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Authorization": "Bearer " + api_key(), "Content-Type": "application/json", "Accept": "application/json"},
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            data, text = _request_once(request, timeout)
            return {"model": payload["model"], "text": text, "usage": data.get("usage"), "response_id": data.get("id")}
        except (ClientError, OSError, HTTPException) as exc:
            if attempt == MAX_ATTEMPTS:
                raise ClientError(f"模型请求连续 {attempt} 次失败。最后错误: {exc}") from exc
            print(f"第 {attempt} 次模型请求失败，立即重试（{attempt + 1}/{MAX_ATTEMPTS}）", file=sys.stderr)

def parser():
    p=argparse.ArgumentParser(description="agk2llm · OpenAI-compatible Responses API client"); sub=p.add_subparsers(dest="command",required=True)
    q=sub.add_parser("configure"); keys=q.add_mutually_exclusive_group(); keys.add_argument("--prompt-key",action="store_true"); keys.add_argument("--api-key"); q.add_argument("--model",choices=SUPPORTED_MODELS); q.add_argument("--base-url")
    sub.add_parser("doctor")
    q=sub.add_parser("model"); q.add_argument("action",choices=("show","set"),nargs="?",default="show"); q.add_argument("value",nargs="?",choices=SUPPORTED_MODELS)
    for command in ("ask","analyze","plan","review"):
        q=sub.add_parser(command); q.add_argument("--prompt"); q.add_argument("--prompt-file"); q.add_argument("--stdin",action="store_true"); q.add_argument("--system"); q.add_argument("--image",action="append",default=[]); q.add_argument("--image-url",action="append",default=[]); q.add_argument("--model",choices=SUPPORTED_MODELS); q.add_argument("--json",action="store_true"); q.add_argument("--max-output-tokens",type=int); q.add_argument("--timeout",type=int,default=180); q.add_argument("--output"); q.add_argument("--dry-run",action="store_true")
    return p

def main(argv=None):
    args=parser().parse_args(argv)
    try:
        if args.command=="configure":
            data=load_config()
            if args.api_key is not None: data["api_key"]=args.api_key.strip()
            elif args.prompt_key:
                data["api_key"]=getpass.getpass("agk2llm API key: ").strip()
                if not data["api_key"]: raise ClientError("API key 不能为空")
            if args.model: data["llm_model"]=args.model
            if args.base_url: raise ClientError("API base URL 已固定为 https://llm.aigokey.com，不能覆盖")
            if not any((args.api_key is not None,args.prompt_key,args.model)): raise ClientError("请指定 --prompt-key、--api-key 或 --model")
            path = save_config(data)
            print(json.dumps({"configured":bool(shared_get_api_key(data, required=False)),"model":effective_model(),"config_file":str(path)},ensure_ascii=False)); return 0
        if args.command=="doctor": print(json.dumps({"api_key_configured":bool(api_key(False)),"model":effective_model(),"base_url":get_base_url(),"endpoint":get_base_url()+"/responses","config_file":str(config_path()),"api_request_sent":False},ensure_ascii=False)); return 0
        if args.command=="model":
            data=load_config()
            if args.action=="set":
                if not args.value: raise ClientError("model set 需要模型 ID")
                data["llm_model"]=args.value
                save_config(data)
            print(json.dumps({"model":effective_model(),"supported_models":list(SUPPORTED_MODELS)},ensure_ascii=False)); return 0
        if args.timeout<1: raise ClientError("--timeout 必须大于 0")
        if args.max_output_tokens is not None and args.max_output_tokens<1: raise ClientError("--max-output-tokens 必须大于 0")
        payload=make_payload(args)
        if args.dry_run:
            print(json.dumps({"method":"POST","url":get_base_url()+"/responses","body":payload},ensure_ascii=False,indent=2)); return 0
        result=call_responses(payload,args.timeout)
        if args.output:
            target=Path(args.output).expanduser()
            if target.exists(): raise ClientError("输出文件已存在，不覆盖: "+str(target))
            target.parent.mkdir(parents=True,exist_ok=True); target.write_text(result["text"]+"\n",encoding="utf-8")
        print(json.dumps(result,ensure_ascii=False,indent=2)); return 0
    except ClientError as exc: print(str(exc),file=sys.stderr); return 1

if __name__=="__main__": raise SystemExit(main())
