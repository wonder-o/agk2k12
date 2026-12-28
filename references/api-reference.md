# Aigokey 视频 API 参考

固定网关 `https://llm.aigokey.com`，请求使用 `Authorization: Bearer <API_KEY>`。创建请求使用 `Content-Type: application/json`。下表五款豆包 Seedance 模型只使用方舟 `POST /api/v3/contents/generations/tasks`，其他模型使用 `POST /v1/videos`。所有模型都传原始 `model` ID，不拼日期后缀，不切换供应商。可用权限取决于平台和 API key 分组。

## 使用 duration 的视频模型

未设置型号时默认使用下文的 Muse，采用单独的参数格式。

Seedance 使用下文的 `content` 数组。其他使用 `duration` 的模型通过 `prompt`、`images`（别名 `image_urls`）、`videos`、`audios` 等字段传入提示词和素材。下表模型均在顶层传入 `model` 和适用的 `resolution`、`duration`（整数秒）、`ratio`。`--seconds` / `--duration` 均写入 `duration`。分辨率输入不区分大小写，客户端按表中拼写提交。除特别说明外不主动发送可选参数，使用平台默认值。

| `model` | `resolution` | 秒数 | 图片 / 视频 / 音频上限 |
| --- | --- | --- | --- |
| `doubao-seedance-2-0` | 480p、720p、1080p、4k | 4–15 或 -1 | 9 / 3 / 3 |
| `doubao-seedance-2-0-fast`、`doubao-seedance-2-0-mini` | 480p、720p | 4–15 或 -1 | 9 / 3 / 3 |
| `doubao-seedance-2-5` | 480p、720p、1080p、4k | 4–30 或 -1 | 30 / 10 / 10 |
| `doubao-seedance-2-5-flash` | 480p、720p | 4–30 或 -1 | 10 / 5 / 5 |
| `magi-2` | 1080p | 4–30，默认 5 | 10 / 5 / 5 |
| `wan3.0-video`、`wan3.0-video-prime` | 480P、720P、1080P | 正整数，默认 5 | 文档未指定 |
| `kling-4.0` | 720p、1080p、4k | 3–15 | 图片上限未指定；不传视频或音频 |
| `happywan`、`happywan-prime` | 480P、720P、1080P | 2–45 或 -1，默认 -1 | 50 / 10 / 10 |
| `MiniMax-H3` | 720p、1080p、2K、4k | 4–15 | 9 / 3 / 3 |
| `MiniMax-H3-Max` | 540p、720p、1080p、2K、4k | 4–15 | 9 / 3 / 3 |

`-1` 为智能时长。常规画幅为 `16:9`、`9:16`、`1:1`、`4:3`、`3:4`、`21:9`。豆包、HappyWan、MiniMax 还支持 `adaptive`；WAN 不支持 `21:9`，Kling 只支持前三种。

### 素材及角色

- 使用服务端可下载的公网 HTTP(S) URL，Magi 仅限 HTTPS。`--image-url`、`--video-url`、`--audio-url` 可重复；复杂数组可用 `--images-json`、`--videos-json`、`--audios-json` 或 `--body-file`。本地路径须先上传。Seedance 还支持下文所列的素材 ID 和 Data URL。客户端不下载参考素材检查可访问性或时长。
- `images` 的元素可以是 URL 或 `{"url":"https://example.com/a.png","role":"reference_image"}`，可用 `type` 代替 `role`。`--first-frame`、`--last-frame`、`--reference-image` 显式生成 `first_frame`、`last_frame`、`reference_image` 对象。需要一两张参考图而非首尾帧时，优先使用 `--reference-image`。
- 普通 URL 单图默认为首帧。豆包、WAN、MiniMax、Kling 的双图按首尾帧处理；Magi 与 HappyWan 双图默认参考图。三张及以上按参考图处理，Kling 多图能力需实测。豆包和 HappyWan 有视频、音频或非 `auto` 任务时单图也按参考图处理。
- `videos` 和 `audios` 分别对应 `reference_video`、`reference_audio`。豆包、WAN、MiniMax、HappyWan 不允许首尾帧与参考素材混用。豆包 2.0、WAN、MiniMax 不允许只用音频作参考。
- 布尔开关为 `--字段名` / `--no-字段名`，将下划线改成短横线，如 `--generate-audio` / `--no-generate-audio`。其余字段也用短横线，如 `--return-last-frame`、`--output-format mov`。`--body-file`、`--extra-json`、CLI 参数按此顺序覆盖；同一 JSON 中不要同时传字段名与别名。

### 豆包 Seedance

五款模型共用项目的 Aigokey API Key。客户端把 `--prompt`、`--first-frame`、`--last-frame`、`--reference-image`、`--video-url`、`--audio-url` 转成 `content` 元素。也可用 `--body-file` 直接提交下面的原生 JSON。原生 `content` 与提示词、素材、样片 ID 快捷参数互斥。分辨率、时长、比例和布尔选项放在请求顶层。

```json
{
  "model": "doubao-seedance-2-5",
  "content": [
    {"type": "text", "text": "延续原镜头，帆船驶入远处的海湾。"},
    {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}, "role": "reference_video"}
  ],
  "omni_reference_task_type": "extend",
  "ratio": "adaptive", "duration": 8, "output_format": "mov"
}
```

- 图片、视频、音频支持公网 URL 或 `asset://<ID>`。图片和音频还可用带 MIME 类型的 Base64 Data URL。图片小于 30 MB，音频不超过 15 MB，请求体不超过 64 MB。传素材时可省略提示词。
- 首帧用 `first_frame`，尾帧 `last_frame` 必须搭配首帧。全模态参考使用 `reference_image`、`reference_video`、`reference_audio`，不能与首尾帧混用。
- 两个系列都支持 `--generate-audio`、`--watermark`、`--return-last-frame`、`--callback-url`、`--execution-expires-after`（3600–259200 秒）和 `--safety-identifier`。
- 2.0 系列支持 `--priority 0` 至 `--priority 9` 和 `--web-search`，后者发送 `"tools":[{"type":"web_search"}]`。参考音频需要搭配参考图或视频。
- 2.5 系列可仅参考音频，支持 `--service-tier default|flex`。用 `--reference-task-type` 设置 `omni_reference_task_type`，可选 `auto`、`reference`、`edit`、`extend`。首帧、首尾帧、编辑和延长均要求 `ratio=adaptive`。编辑和延长需要参考视频，编辑另需 `duration=-1`。客户端自动补齐这些场景要求的比例和时长。
- 只有 `doubao-seedance-2-5` 标准版支持 `--output-format mov` 和 `--draft`。样片固定 480p。转正片可用 `--draft-task-id <ID> --resolution 1080p`，仅以 `{"type":"draft_task","draft_task":{"id":"<ID>"}}` 作为输入，产生新的生成任务。

### Magi、WAN、Kling

- **Magi**：`prompt` 最多 15000 字符，视频和音频各自总长不超过 30 秒。支持 `generate_audio`、`enhance_prompt`、`seed`（-1 或 0–4294967295），不要传 `watermark`，即使为 `false`。
- **WAN**：支持 `files`（`--file-url`，角色 `file`）及 `links`（`--link-url`，角色 `link`），它们不能与首尾帧混用，也不能代替参考图或视频与音频搭配。`size` 为 `resolution` 别名。
- **Kling**：`prompt` 最多 2000 字符，支持 `negative_prompt`、`generate_audio`、`camera_control` 对象（如 `{"zoom":1}`），图片可用 `middle_frame`。附件分辨率表写 `kling4.0`，样例写 `kling-v3-omni`；客户端按指定 ID `kling-4.0` 提交，不自动改名。参考图角色 `refer_image` 和 `reference_image` 均可原样传入，实际支持需平台确认。视频参考被标注为 v3-omni 独有，不向 4.0 发送。

### HappyWan 与 MiniMax

- **HappyWan**：有图片、视频或音频时可以省略 `prompt`，建议明确描述。`--reference-task-type` 写入 `reference_task_type`，支持 `auto`、`reference`、`edit`、`extend`；编辑和延长与豆包有相同的比例和编辑时长要求，延长只能传视频素材。支持 `generate_audio`（别名 `audio`）、`size`（等价 `resolution`）、`output_format=mp4|mov`、`return_last_frame`、`watermark`、`seed`。
- **MiniMax**：所有请求必须显式传 `resolution` 和 `duration`。文生必须传固定比例；首尾帧由输入图决定比例，参考生默认 `adaptive`。参考视频单段约 2–15 秒，总长不超过 15 秒。支持 `watermark`（别名 `aigc_watermark`）、`callback_url`。

## Muse 模型

- `muse-video` 使用字符串 `seconds`（1–10，默认 `"10"`）；`muse-video-20s`、`muse-video-30s`、`muse-video-40s`、`muse-video-50s`、`muse-video-60s` 使用对应的固定时长字符串。使用 `aspect_ratio`（不含 21:9 和 adaptive），不传分辨率。可传 `camera_motion`、`first_frame`、`last_frame`、`images`（最多 4 张）、单个 `video_url`。帧图可用 HTTP(S) 或 Data URL，`images` 还可用 Base64。
- 当当前模型为 `muse-video` 且请求时长超过 10 秒时，客户端会按目标时长自动选择可覆盖它的固定时长型号。10–20 秒选择 `muse-video-20s`，超过 20–30 秒选择 `muse-video-30s`，超过 30–40 秒选择 `muse-video-40s`，超过 40–50 秒选择 `muse-video-50s`，超过 50–60 秒选择 `muse-video-60s`。当前模型是其他型号时不会触发这项切换。

## 上传、查询与下载

本地图片通过 `POST /v1/uploads/images` 上传，multipart 只需 `file` 字段，整个请求（含表单开销）不得超过 20 MiB。服务端按文件内容识别 PNG、JPEG、WebP、GIF，其他格式返回 415。成功响应包含 `url`、`filename`、`content_type`、`size`；后续创建请求使用响应的 `url`，不要依赖 URL 的域名、对象 Key 或查询参数结构。收到 503 表示用户参考图片上传存储不可用，应由管理员检查独立的存储配置。

本地音频仍使用旧的 `POST /v1/media/uploads`，multipart 字段为 `kind=audio` 和 `file`，单文件不超过 50 MiB。本地视频不支持上传。

默认每 5 秒查询一次。超时后使用原任务 ID 续查，不自动重新提交。下载直链时不携带 API Key。

### Seedance 任务

创建返回 `id`。用 `GET /api/v3/contents/generations/tasks/{id}` 查询。`queued` 和 `running` 继续等待，`succeeded` 后从 `content.video_url` 下载。缺少有效链接时直接报错，不访问 `/v1/videos`。视频和可选的 `content.last_frame_url` 链接有效 24 小时，2.5 产物最多下载 100 次。`failed`、`expired` 或 `cancelled` 时 CLI 保留原响应并返回非零退出码。

`get`、`wait` 和 `doctor --check --task-id` 优先按显式 `--model` 选择接口。省略时，`cgt-` 开头的 ID 走方舟，其他 ID 按当前配置的模型选择。可从流水线的 `video-task.json` 读取原模型和任务号。

```powershell
python -X utf8 scripts/agk2video.py create --model doubao-seedance-2-0-fast --prompt "纸鹤飞过湖面" --duration 6 --dry-run
python -X utf8 scripts/agk2video.py wait TASK_ID --model doubao-seedance-2-0-fast --download video.mp4
```

仅当用户要求取消排队任务或删除终态记录时，运行 `agk2video.py delete TASK_ID`。它发送 `DELETE /api/v3/contents/generations/tasks/{id}`。运行中无法取消，终态记录删除后无法再查询。

### 其他视频任务

用 `GET /v1/videos/{task_id}` 查询。`pending`、`queued`、`in_progress` 继续等待。`failed` 即使 HTTP 200 也算失败，保留原 JSON 和 `error`，CLI 返回非零。`completed` 后优先从 `data[0].url` 下载。缺少直链时兼容旧任务的 `GET /v1/videos/{task_id}/content`，仅向网关发送 Bearer 鉴权。
