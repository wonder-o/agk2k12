# 通用调用说明

以下命令使用 Python 3.10+。Agent 在用户工作区运行，把 `scripts/` 换成当前技能的脚本绝对路径。三个客户端共用 `~/.agk2k12/config.json` 或 `AGK2K12_API_KEY`。首次需要设置时，在终端运行 `python -X utf8 scripts/agk2k12.py configure --prompt-key`。用 `doctor` 查看本地配置状态。

## 完整链路

```powershell
python -X utf8 scripts/agk2k12.py run --prompt "一只纸鹤从水面起飞，镜头跟到云层上方" --out-dir output/crane --video-model muse-video --duration 8 --ratio 9:16 --dry-run
python -X utf8 scripts/agk2k12.py run --prompt-file brief.txt --image a.png --image b.png --out-dir output/scene --video-role reference_image --dry-run
```

预演仅组装请求。规划结果尚未产生时，后两步的提示词和上传地址为占位值。实际执行时去掉 `--dry-run`。命令行的 `run` 会连续执行到下载完成，提示词中的自然语言不会控制程序何时暂停，也不会自动变成 API 参数。

- 用 `--prompt` 或 UTF-8 的 `--prompt-file` 提供原始需求。传入的 `--image` 依次用于 LLM 规划和图片编辑。无图时调用文生图。需要分别指定不同步骤的素材时直接组合客户端。
- `--llm-model`、`--image-model`、`--video-model` 覆盖本次模型，省略则沿用已保存的设置。无设置时分别为 `gpt-6.2-sol`、`gpt-image-flash`、`muse-video`。
- 传 `--image-prompt` 或 `--video-prompt` 可直接指定该阶段的实际提示词。图片用 `--size`、`--quality`。视频用 `--duration`、`--ratio`、`--resolution` 和适用时的 `--camera-motion`。生成图的 `--video-role` 可选 `first_frame`（默认）、`reference_image` 或 `last_frame`。
- 先核对 [图片协议](api-contract.md) 和 [视频协议](api-reference.md) 中与所选型号相关的字段。Muse 不传分辨率，基础型号超过 10 秒会向上取到支持的固定时长，向用户说明实际秒数。部分型号的首尾帧要求自适应画幅。
- 五款豆包 Seedance 2.0 和 2.5 模型使用方舟任务接口。`run` 只生成一张图，选择 `first_frame` 或 `reference_image`。2.5 首帧模式省略 `--ratio` 或传 `adaptive`。需要同时提供首尾帧时，用 `agk2video.py create --first-frame URL1 --last-frame URL2` 并指定模型。
- 输出目录包含原文及实际提示词 `plan.json`、`image.png`、图片请求清单 `image.manifest.json` 和 `video.mp4`。有视频任务号时保存到 `video-task.json`。每次新生成使用未占用的文件名。

## 由 Agent 分步衔接

```powershell
python -X utf8 scripts/agk2llm.py plan --prompt-file brief.txt --json --output plan.json
python -X utf8 scripts/agk2img.py generate --prompt-file image.txt --out image.png --manifest image.manifest.json
python -X utf8 scripts/agk2img.py edit --image input.png --prompt-file image.txt --out edited.png --manifest edit.manifest.json
python -X utf8 scripts/agk2video.py upload image image.png
python -X utf8 scripts/agk2video.py create --first-frame "URL" --prompt "VIDEO_PROMPT" --output receipt.json
python -X utf8 scripts/agk2video.py wait TASK_ID --download video.mp4
```

按需求选用命令。规划使用 Responses API，`plan --json` 请求 `image_prompt` 和 `video_prompt` 两个字符串。将图片提示词写入 `image.txt`，文生图和编辑二选一。用实际的上传 URL、视频提示词和创建回执中的任务号替换示例值。只预演时跳过上传，使用示例 URL，给规划、图片、视频创建命令各加 `--dry-run`。

需要用户自定的规划结构时，可用 `agk2llm.py plan --system "用户指定的规划要求" --prompt-file brief.txt`。显式 `--system` 完整替换默认规划说明。`ask`、`analyze`、`review` 兼容命令按给定提示词工作，支持重复 `--image` 或 `--image-url`。

如果中断，图片用 `agk2img.py wait --task-id TASK_ID`，视频用 `agk2video.py wait TASK_ID --download video.mp4`。已生成图片可直接用于后续视频步骤。提交结果不明确时先核对任务记录，避免重复扣费。

续查 Seedance 时可按 `video-task.json` 中的 `model` 指定原型号，例如 `agk2video.py wait TASK_ID --model doubao-seedance-2-5 --download video.mp4`。客户端也可根据 `cgt-` 前缀识别方舟任务。
