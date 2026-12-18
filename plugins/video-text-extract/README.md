# 视频文本提取

`video-text-extract` 0.3.0 在 Windows 上提取视频旁白和画面里的中文字幕。旁白交给 Whisper，硬字幕交给 PP-OCRv5。两条流程默认都经过本地 Qwen 27B 纠错和独立的 GPT-6 Luna 终审。

如果视频靠地图和字幕讲解、音轨只有歌曲，直接选 **画面 OCR**。需要检索地名、日期和部队番号时再打开地图标注。

| 想提取的内容 | 输入 | 交付文件 |
| --- | --- | --- |
| 旁白、课程、访谈 | 可播放的网页、媒体直链、HLS 或 DASH | TXT |
| 画面中的中文硬字幕 | 本地视频、公开 B 站视频页 | TXT、SRT、JSON |
| 硬字幕和地图标注 | 同上，加 `--map-labels` | 上述三份文件和离线 HTML 索引 |

## 在 Codex 里使用

从 `jiusi-agent-plugins` 市场安装 `video-text-extract`，按下方说明准备本地依赖，然后直接提出任务。

```text
$video-text-extract 提取 https://www.bilibili.com/video/BV1wqUGzjE9s/ 的中文字幕和引语卡，
识别地图地名、部队及日期，完成双轮复核，导出字幕和可离线搜索的索引。
```

只想在本地生成未复核的 OCR 初稿时，明确说“仅本地 OCR，跳过 Qwen 和 Luna”，或在命令行加 `--ocr-only`。语音与画面都需要时分别运行，分开保存，避免歌词混入字幕。

## 两轮复核怎么工作

```mermaid
flowchart TD
    A[音频] --> B[Whisper large-v3 转写与覆盖检查]
    C[视频帧] --> D[PP-OCRv5 识别与跨帧去重]
    D --> E[字幕和地图标注分别编号，截取原帧证据]
    E --> F[本地 Qwen 27B 提出最小修改]
    B --> F
    F --> G[Codex 调用独立 Luna 终审]
    G --> H[主代理检查并提交 finish]
    H --> I[校验并发布，清理临时文件]
    D -->|仅 --ocr-only| J[直接输出 OCR 初稿]
```

1. **本地纠错**。Qwen 读取文字，按批提出替换。OCR 按编号回填，拒绝错行、缺行和改动受保护数字或否定词的建议。时间、坐标与原始识别分数保持不变。
2. **独立终审**。Codex 创建一个 `gpt-6-luna / max` 子代理。OCR 逐条比对原文、本地稿和带编号的原帧裁图。无法确认时保留原文并标记待核对。语音复核只读文字，不能代替核听音频。
3. **提交和校验**。主代理核对后提交。脚本复查任务及条目编号、两份文本哈希、复核状态和提交文件哈希。改动过的 OCR 行必须声明已核对原帧。这些检查能发现漏项或错版，不能证明语义完全准确。

默认复核会把待审文本和必要的 OCR 裁图提供给 Codex 子代理。请确认这些内容适合云端处理。不要向子代理提供原视频、登录文件或 API 密钥。离线 HTML 内嵌标注局部图，分享前请检查。

## 安装与配置

当前配置验证于 Windows x64、AMD Radeon RX 7900 XTX。OCR 使用 DirectML，Whisper 和 llama.cpp 使用 Vulkan0。GPU 阶段使用独占锁，模型按顺序运行。

| 功能 | 需要准备 |
| --- | --- |
| 本地视频 OCR | Python 3.13 x64，运行下方安装脚本 |
| B 站网页 OCR | 另需 Node.js 22+、cat-catch 及其 Playwright Chromium |
| 默认双轮复核 | Vulkan 版 llama-server、Qwen3.8-27B Q4_K_M 权重、支持指定 Luna 模型的 Codex 子代理 |
| 语音转写 | Python 3.11+、Node.js 22+、cat-catch、FFmpeg、FFprobe、Vulkan 版 whisper-cli、完整 large-v3 权重及双轮复核依赖 |

下面的 PowerShell 示例从 **插件根目录** `plugins/video-text-extract` 执行。安装脚本只准备 OCR 的隔离环境、官方 ONNX 模型和字典，校验固定版本的 SHA-256。已有环境也可重新运行以补齐检测模型。

```powershell
$scripts = (Resolve-Path '.\skills\video-text-extract\scripts').Path
$py = "$HOME\Documents\video-text-extract\runtime\ocr\Scripts\python.exe"
python -X utf8 "$scripts\setup_ocr.py"
```

原生工具默认放在 `%USERPROFILE%\Documents\codes`，可用 `VIDEO_TEXT_EXTRACT_CODES` 调整。若工具分散在不同目录，在任务根目录的 `runtime.json` 中分别指定 `whisper`、`whisper_model`、`llama`、`llama_model` 的绝对路径。详见[本地运行配置和显存要求](skills/video-text-extract/references/runtime.md)。

## 命令行示例

**快速验证本地 OCR**。这条命令无需启动 Qwen 或 Codex 子代理。

```powershell
& $py -X utf8 "$scripts\video_ocr.py" 'D:\Videos\示例.mp4' --ocr-only
```

**完整复核**。以下两条命令按内容选一条。命令行只启动 worker，运行到 `review_ready` 会等待 Codex。需要自动接续终审时，使用上方的 Codex 技能入口。

```powershell
# 地图类视频，包含底部引语卡
& $py -X utf8 "$scripts\video_ocr.py" 'https://www.bilibili.com/video/BV1wqUGzjE9s/' --cards --map-labels --title '把朝鲜拼好给你｜9分钟看完抗美援朝战争'

# 有口述讲解的视频，替换为实际网址
python -X utf8 "$scripts\video_extract.py" run 'https://example.com/lecture.mp4' --language zh
```

| 参数 | 用法 |
| --- | --- |
| `--fps 4` | 默认每秒采样 4 次。短暂字幕可增加采样频率 |
| `--band 0.84 0.895` | 指定字幕行上下边界，相对于画面高度。默认适配底部居中浅色单行中文 |
| `--cards` | 识别底部浅色双语引语卡中的中文及署名 |
| `--map-labels --map-interval 0.5` | 每半秒检测地图标注和左上红白日期卡，另建索引，不写进字幕正文 |
| `--title`、`--output-dir` | 指定已核实标题和输出目录，已有同名文件不会覆盖 |
| `--glossary`、`--review-timeout` | 给本地模型的术语提示和终审等待秒数，默认 3600 秒。标注多时适当延长 |

### 等待、提交和取消

保留原 worker。从 `started` 或 `review_ready` 事件复制 `job_dir`。在另一个终端初始化同一个 `$scripts`，按需执行以下命令。语音和 OCR 共用控制入口。

```powershell
$job = '替换为 job_dir 的绝对路径'
python -X utf8 "$scripts\video_extract.py" status --job-dir "$job"

# 仅当 Luna 已完成 review.json 且主代理核对通过后提交
python -X utf8 "$scripts\video_extract.py" finish --job-dir "$job"

# 若决定放弃，改用 cancel 并等待原 worker 退出
# python -X utf8 "$scripts\video_extract.py" cancel --job-dir "$job"
```

`review_accepted` 仅说明提交成功。完整任务以原 worker 的 `complete` 和正常退出为准。OCR 的 `ocr_complete` 列出全部文件，`--ocr-only` 到此即结束。缺少指定子代理时取消完整任务。异常退出后可用 `video_extract.py recover` 清理无活动锁且带插件标记的任务。

## 如何查看结果

任务根目录默认为 `%USERPROFILE%\Documents\video-text-extract`，可用 `VIDEO_TEXT_EXTRACT_HOME` 调整。默认在 `outputs` 下新建任务目录。输出文件系统需支持硬链接。任务结束后清理临时媒体、裁图和模型日志，保留用户输入文件。

| 文件 | 内容 |
| --- | --- |
| TXT | UTF-8 正文。OCR 每条字幕一行，保留视频顺序 |
| SRT | 带起止时间的字幕，可加载到播放器 |
| JSON | `cues` 为字幕，`map.labels` 为地图记录。复核版用 `ocr_text`、`local_text`、`text` 分别保存原稿、本地稿和终稿。用 `review_pipeline` 查看模型与模式 |
| HTML | 开启地图标注时生成。可搜索并对照同期字幕、时间和原帧局部图 |

在 `ocr_complete` 事件中，`review` 是待核对字幕数，`map_review` 是待核对地图标注数。优先检查 JSON 中的 `review: true`、`alternatives` 和 `gaps`。空白区间可能是转场或画面本来没有字幕。地图分类由关键词推断，时间表示标注出现在画面的区间。小字、遮挡、竖排、快速切换和不同布局都可能漏识别。模型分数不等于正确率。

## 测试与维护

```powershell
python -X utf8 -m unittest discover -s .\skills\video-text-extract\tests -v
node --test .\skills\video-text-extract\tests\playback.test.mjs
# 另需本机 cat-catch、FFmpeg、FFprobe 和样本
python -X utf8 .\skills\video-text-extract\tests\media_validation.py
```

单元测试覆盖编号、哈希、原帧确认、中文编码损坏、数字保护、时间轴和输出防覆盖。真实模型验收需要运行完整任务，并核对原图和最终文件。语音样本入口为 [live_validation.py](skills/video-text-extract/tests/live_validation.py)。

### 如何复核一次实际运行

以 `BV1wqUGzjE9s` 的本地视频为例，使用默认采样率并开启 `--cards`，本次得到 125 条字幕。本地 Qwen 修正了 5 条，终审对照原帧又修正了 2 条，包括将“南目”改为“南日”。125 条的起止时间均与之前的校对稿一致。这组数字仅用于核对该样本，不能用来推算其他视频的识别率。

下面的 PowerShell 命令列出所有改动和待核实项。先看 `review` 为真的条目，再检查人名、地名、数字和引语是否与原画面一致。

```powershell
$report = Get-Content -LiteralPath '替换为复核版 JSON 路径' -Raw -Encoding UTF8 | ConvertFrom-Json
@($report.cues) + @($report.map.labels) |
    Where-Object { $_ -and ($_.review -or $_.ocr_text -cne $_.local_text -or $_.local_text -cne $_.text) } |
    Select-Object review_id, start, end, ocr_text, local_text, text, review
```

[技能操作流程](skills/video-text-extract/SKILL.md) · [OCR 终审模板](skills/video-text-extract/references/ocr-review.md) · [语音终审模板](skills/video-text-extract/references/final-review.md) · [运行参数](skills/video-text-extract/references/runtime.md)
