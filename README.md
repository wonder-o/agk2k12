# agk2k12

agk2k12 是面向中小学教师、教研员和学校工作人员的 **Agent Skill 和 Python 命令行工具**。你可以用自然语言备课、分析讲义、生成或修改课件插图，也可以把一张图做成课堂短片。文字、图片和视频共用一个 Aigokey API Key，生成的文件保存在本地。当前 CLI 版本为 `0.4.0`。

[教学案例](#教学案例) · [安装](#安装) · [配置](#配置) · [模型与参数](#模型与参数) · [命令行示例](#命令行示例) · [中断恢复](#中断恢复)

## 用自然语言开始

在已安装并配置好技能的 Codex 中，输入 `$agk2k12` 和你的任务。以小学科学课上的“风能吹动什么”为例，可以分两次说。

**第一步，先看图。**

```text
$agk2k12 给小学科学课画一张横版图。桌上并排放着一张薄纸和一块小木块，
左边有一台朝向它们的小风扇。纸平铺在桌面上，风扇还没转。只出一张无字图，等我确认。
```

**第二步，确认画面后再做短片。**

```text
$agk2k12 直接用刚才选定的图片作首帧，不重新画图。做一段 6 秒、16:9 的视频。
固定机位，风扇开始转动，纸角轻颤，木块保持静止。停在纸还没被吹走的时候，不加字幕。
```

试播时在第 4 秒暂停，问学生“哪些东西动了？你猜接下来会发生什么？”

换成自己的课题时，可以套用这段话。

> $agk2k12 请为【年级和学科】的【课题】准备【具体材料】。学生要学会【目标】。请依据【已有材料】，保留【指定内容】，缺失的信息标为待确认。按【格式和数量】输出，列出需要老师核对的地方。只完成【当前步骤】，等我审核。

> **提交前请注意**　实际调用会把提示词和相关素材发送至 Aigokey，可能产生费用。优先使用虚构或已获授权、已脱敏的材料。请先移除学生姓名、正脸、成绩、联系方式和能识别学校或家庭的信息。

## 教学案例

以下示例改编自《agk2k12 K12 教育工作场景使用手册》。复制一条发给助手即可。涉及附图时，请同时提供相应文件。

### 语文备课 · 让学生用动作描写解释心情

```text
$agk2k12 四年级语文，40 分钟。读这句话：“铃声响了，阿禾把纸条折了三次，又展开了。”
请设计导入、默读、同伴举证、独立改写和离堂题。每个环节写出用时、教师提问、
学生要交出的答案，以及学生卡住时可以怎样追问。只给文字。
```

**核对**　各环节合计 40 分钟。学生能否用同一个动作支持两种不同的心情解释？

### 看图说话 · 给故事留下悬念

```text
$agk2k12 为二年级看图说话生成一张横版插画。雨后的校门边，一把撑开的黄色小伞
倒在地上，旁边有一串渐远的湿脚印。视角贴近地面，轮廓清楚。不要画人、校名或文字。
```

**核对**　学生能看清伞和脚印吗？先问“你看见了什么”，再问“你猜发生了什么”。

### 数学读图 · 区分已知条件和视觉猜测

```text
$agk2k12 只分析我附的自绘几何题图和题干。分三栏列出题目明确给出的关系、
可以推导出的关系、仅凭外观看起来成立的关系。看不清的标记单独列出。
给一个画辅助线的建议并说明理由，先不写完整证明。
```

**核对**　逐项对照题干和标记，尤其检查平行、垂直和等长的依据。

### 课件改图 · 给题目留出位置

```text
$agk2k12 编辑我附的操场插画。保留看台、跑道的透视和横向构图，
把前景器材移到右下角，左半边留出连续的浅色空白。不加人物、校名或题目，另存一份。
```

**核对**　把图片放进实际课件试排。题干、数字和公式用课件软件单独输入。

### 班级工作 · 写一则图书交换日通知

```text
$agk2k12 请写一则 80 字以内的小学图书交换日通知。时间为周五午休，地点在图书角，
每人最多交换 2 本书，活动免费。说明学生需要带什么。缺少的信息另列为“待学校确认”，不要自行补充。
```

**核对**　发布前由负责人确认日期、地点、交换规则和通知渠道。

## 安装

需要 **Python 3.10 或更高版本**。下面是 PowerShell 示例，两种安装方式任选一种。

**在 Codex 中使用**时，将整个仓库克隆到个人技能目录，然后新开对话加载技能。

```powershell
git clone https://github.com/wonder-o/agk2k12.git "$HOME/.agents/skills/agk2k12"
Set-Location "$HOME/.agents/skills/agk2k12"
```

**只使用命令行**时，在普通工作目录克隆仓库即可。

```powershell
git clone https://github.com/wonder-o/agk2k12.git
Set-Location agk2k12
```

其他支持 [SKILL.md](SKILL.md) 且能运行本地 Python 脚本的助手，可按各自的安装方式加载整个目录。更新时在克隆目录执行 `git pull --ff-only`。下文命令均在仓库根目录运行，macOS 或 Linux 可将 `python` 换成 `python3`。

## 配置

在 [Aigokey 官网](https://www.aigokey.com) 创建 API Key。三个客户端共用固定网关 `https://llm.aigokey.com`，只需配置一次。

```powershell
python -X utf8 scripts/agk2k12.py configure --prompt-key
python -X utf8 scripts/agk2k12.py doctor
```

- `--prompt-key` 在终端隐藏输入，默认保存到 `~/.agk2k12/config.json`。请勿将密钥粘贴进聊天或提交到仓库。
- `doctor` 只检查本地配置。`api_key_configured` 为 `true` 表示已找到密钥，账户权限和余额仍需在平台确认。
- 也可设置环境变量 `AGK2K12_API_KEY`。客户端优先读取配置文件里的密钥。运行 `python -X utf8 scripts/agk2k12.py configure --clear` 可清除共享配置中保存的密钥。

## 模型与参数

| 环节 | 客户端 | 内置默认模型 | 在 `run` 中切换 |
| --- | --- | --- | --- |
| 文字问答、读图、规划提示词 | `agk2llm.py` | `gpt-6.2-sol` | `--llm-model` |
| 生成图片、编辑参考图 | `agk2img.py` | `gpt-image-flash` | `--image-model` |
| 生成并下载视频 | `agk2video.py` | `muse-video` | `--video-model` |

命令显式指定的模型优先，其次是本地保存的型号，最后使用内置默认值。运行 `python -X utf8 scripts/agk2k12.py run --help` 查看本版本接受的全部型号。实际可用范围和费用以账户权限及平台说明为准。

## 命令行示例

### 先在本地预演

下面的命令无需 API Key。它会打印规划、图片和视频三步的请求结构，尚未生成的提示词和上传地址用占位值表示。

```powershell
python -X utf8 scripts/agk2k12.py run --prompt "风扇开始转动，桌上纸角轻颤，木块静止。固定镜头，无字幕。" --video-model muse-video --duration 6 --ratio 16:9 --out-dir output/wind --dry-run
```

**去掉 `--dry-run` 会连续提交规划、图片和视频请求，直到下载视频。** 如果要先看图再决定，请使用下面的分步命令。即使提示词写了“等我确认”，`run` 也会继续执行。

| 想调整的内容 | 用法 |
| --- | --- |
| 输入材料 | `--prompt` 和 `--prompt-file` 二选一，提示词文件使用 UTF-8。可重复传入 `--image`，图片按顺序参与规划和编辑。无图时使用文生图 |
| 已定稿的提示词 | `--image-prompt` 和 `--video-prompt` 分别覆盖对应阶段的规划结果，仍会执行规划 |
| 图片与视频规格 | 图片用 `--size`、`--quality`，视频用 `--duration`、`--ratio`。请显式传参，脚本不会从提示词自动提取规格 |
| 生成图的用途 | `--video-role` 可选 `first_frame`（默认首帧）、`reference_image`（参考图）或 `last_frame`（尾帧），具体取决于视频模型 |

Muse 不传 `--resolution`。使用 `muse-video` 请求 11 至 60 秒时，客户端会向上选择能覆盖目标时长的固定型号，例如 12 秒会选用 20 秒型号。提交前请核对预演结果中的实际型号和时长。

豆包 Seedance 2.0（标准、Fast、Mini）和 2.5（标准、Flash）使用火山方舟任务接口，沿用共享的 Aigokey API Key。2.5 使用首帧时，省略 `--ratio` 或传 `adaptive`。可用 `python -X utf8 scripts/agk2video.py create --model doubao-seedance-2-5 --prompt "纸鹤飞过湖面" --duration 6 --dry-run` 在本地检查请求。

### 只执行需要的步骤

以下各行可以单独运行，**会调用远程服务**。读图和改图示例分别需要提前准备 `geometry.png` 和 `playground.png`。只想预演时，在相应命令末尾加 `--dry-run`。

```powershell
# 只写文字
python -X utf8 scripts/agk2llm.py ask --prompt "为四年级语文设计三道从动作推断心情的离堂题，附参考答案。" --output output/questions.md

# 只分析图片
python -X utf8 scripts/agk2llm.py analyze --image geometry.png --prompt "列出图中明确标注的几何关系，看不清的标记单列。"

# 只生成一张图片
python -X utf8 scripts/agk2img.py generate --prompt "雨后校门边，一把倒地的黄色小伞和一串渐远的湿脚印。横版，无人无字。" --out output/umbrella.png

# 编辑已有图片，保留原图
python -X utf8 scripts/agk2img.py edit --image playground.png --prompt "把器材移到右下角，左侧留白，保留跑道透视。" --out output/playground-edited.png
```

只想审阅两段提示词时，使用 `agk2llm.py plan --json`。已有审核通过的首帧时，直接用视频客户端上传图片、创建任务并下载，避免 `run --image` 再次编辑原图。完整命令见[分步调用说明](references/run.md)。批量制作一组插图可用 `agk2img.py batch`，任务格式见[批量任务说明](references/api-contract.md#batch-and-inspection)。

## 输出文件

每次新生成请指定一个未使用的 `--out-dir`。以上面的 `output/wind` 为例，完整运行成功后可在该目录查看以下文件。

| 文件 | 用途 |
| --- | --- |
| `plan.json` | 原始需求、模型和实际使用的图片与视频提示词 |
| `image.png`、`image.manifest.json` | 生成或编辑后的图片及图片任务记录 |
| `video-task.json` | 服务返回任务编号时保存，供断线后续查 |
| `video.mp4` | 下载完成的短片 |

## 中断恢复

本地等待超时后，远程任务可能仍在执行。将下面的编号换成原任务 ID，按需要选择对应命令。

```powershell
# 图片任务
python -X utf8 scripts/agk2img.py status --task-id IMAGE_TASK_ID
python -X utf8 scripts/agk2img.py wait --task-id IMAGE_TASK_ID

# 视频任务
python -X utf8 scripts/agk2video.py get VIDEO_TASK_ID
python -X utf8 scripts/agk2video.py wait VIDEO_TASK_ID --download output/wind/video.mp4
```

视频续查可加 `--model` 指定 `video-task.json` 中的原型号。省略时，`cgt-` 开头的任务号自动走方舟，其他任务号按当前模型选择接口。

如果没有收到任务编号，先查本地记录和平台任务状态。确认提交结果前请勿重复运行，以免再次计费。

## 教学使用与项目资料

老师应核对教材原文、答案、单位、公式和科学示意。生成的情境图和短片用于教学演示，不能当作真实课堂记录。使用学生作品或教材扫描页前请确认授权，对外发布的通知和活动材料由学校负责人审核。

[技能说明](SKILL.md) · [调用说明](references/run.md) · [图片接口](references/api-contract.md) · [视频型号与限制](references/api-reference.md) · [agk2img 组件许可](LICENSE-agk2img.txt)
