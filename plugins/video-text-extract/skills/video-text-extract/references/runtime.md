# 本机运行接口

## 中文硬字幕 OCR

Windows x64 + Python 3.13，在技能目录运行 `python -X utf8 scripts/setup_ocr.py`。在用户 Documents/video-text-extract/runtime/ocr 中创建独立环境并校验 [官方 PP-OCRv5_mobile_rec ONNX 权重和字典](https://huggingface.co/PaddlePaddle/PP-OCRv5_mobile_rec_onnx/tree/ed152b8b495f84de93cda5709d768548a9127622)。使用 [ONNX Runtime DirectML](https://onnxruntime.ai/docs/execution-providers/DirectML-ExecutionProvider.html)，按 DXGI 序号选择 7900 XTX，检查首次推理的 GPU 调度记录。部分算子可在 CPU 执行。与语音模型共用显卡锁。

使用该环境的 python.exe 运行 scripts/video_ocr.py，参数为本地视频或公开视频页。网页依赖下方 cat-catch 安装中的 Playwright，仅接收公开播放器提供的完整单条 DASH 视频流。动态切换清晰度、登录限制、缺段或超时可能导致失败，可改用有权处理的本地视频。

默认需要下文的 llama.cpp 和 27B 权重，无需 Whisper。DirectML 退出后用 Vulkan 串行校对。字幕和地图标注按类型分批，每批最多 32 条。Qwen 的数字和否定改动会回退至原文；Luna 修改文字必须对照编号裁图。可传 `--glossary` 和 `--review-timeout`（默认 3600 秒）。临时媒体、日志和 evidence 裁图位于独占任务目录，保留到提交或取消。命令行本身不会启动 Codex 子代理。纯 OCR 使用 `--ocr-only`，无需 27B 或子代理，临时文件使用系统临时目录。

### 地图标注

重新执行 setup_ocr.py 可补齐[官方 PP-OCRv5 Mobile 检测模型](https://huggingface.co/PaddlePaddle/PP-OCRv5_mobile_det_onnx/tree/e6f4fa85f00e168c862bc462aebca69eef9b3d3d)。加入 `--map-labels` 后，程序在字幕之外检测地图区域内的横排中文，并单独处理左上红白日历卡。默认每 0.5 秒采样，`--map-interval` 不得短于字幕采样间隔。JSON 内的 map.labels 按文字归并，记录起止秒数、代表帧 sample、640×360 归一化坐标 box（左、上、右、下）及模型分数。分类采用关键词，仅作查找线索。单帧和低分结果标为待核对。HTML 内嵌标注局部图，可离线搜索；分发时留意这些图片。

布局按 16:9 地图讲解视频设计。日期卡位置、文字角度、字体、地图缩放和压缩质量都会影响结果。单字、英文、竖排、被遮挡的标记及过小字号可能缺失。连续检出只说明标注出现在画面中，不表示事件的实际持续时间。

默认每秒 4 帧，以实际时间戳定位。用 `--fps 6` 加密采样，`--band 0.84 0.895` 指定字幕行上下边界占画面高度的比例。适用于居中的浅色单行中文，默认取 360p 的第 302 至 322 像素区间。可选 `--cards` 适配下方浅底深字的引文及署名。若字体、纵横比或版式不同，先检查代表帧再调整。固定区域识别不包含通用文字检测器。

`--output-dir` 指定新输出目录，默认写入任务根目录 outputs 下的时间目录。三份文件使用同一标题且不覆盖。JSON 的 confidence 是获选文本的最高单帧分值，并非正确率。gaps 列出至少 1 秒的无字幕区间，不直接判定漏识别。重新出现的非相邻字幕保留。

## 语音依赖

Python 辅助脚本只使用标准库。需要现有 Node.js >=22、FFmpeg、FFprobe 以及以下相对于工具根目录的文件。工具根目录由 `VIDEO_TEXT_EXTRACT_CODES` 指定，默认 `%USERPROFILE%\Documents\codes`：

| 组件 | 本机位置 |
| --- | --- |
| cat-catch CLI | `cat-catch\cli\bin.js` |
| Whisper CLI | `whisper.cpp\build-vulkan\bin\Release\whisper-cli.exe` |
| Whisper 模型 | `whisper.cpp\models\ggml-large-v3.bin` |
| llama.cpp server | `llama.cpp\build-vulkan\bin\Release\llama-server.exe` |
| 本地纠错权重 | `llama.cpp\models\Qwen3.8-27B-Q4_K_M.gguf` |

本流程使用任务专属 native 进程，因为现有 MCP 纠错服务配置的是其他模型且缺少完整的临时任务生命周期控制。不修改那些服务。

可在任务根目录（默认 `%USERPROFILE%\Documents\video-text-extract`）用 UTF-8 编码的 `runtime.json` 指定本机依赖。仅支持 `whisper`、`whisper_model`、`llama`、`llama_model` 四个键，值为可信文件的绝对路径。未指定的键沿用工具根目录。启动前检查文件存在性、最小大小及文件头，无法据此保证权重完整或驱动兼容。

## 命令

`run URL` 开始任务并等待选择及终审。参数：`--output-dir PATH`（最终TXT父目录）、`--title TEXT`（已核实的视频标题）、`--resource-id ID`、`--audio-id ID`、`--storage-state PATH` 或 `--cookies PATH`、重复的 `--click CSS`、`--wait SECONDS`（默认15）、`--duration SECONDS`、`--language LANG`（默认auto）、`--glossary TEXT`、`--selection-timeout SECONDS`（默认600）、`--review-timeout SECONDS`（默认3600）。资源ID以本次捕获为准；优先在持续运行的任务中用 select 选择。

```text
status --job-dir PATH
select --job-dir PATH --resource-id ID [--audio-id ID]
finish --job-dir PATH
cancel --job-dir PATH
recover
```

默认运行目录：`%USERPROFILE%\Documents\video-text-extract`。临时文件在 `.work\job-<uuid>`；成功 TXT 在 `outputs\<日期时间-任务后缀>\<视频标题>.txt`。测试可设置进程环境变量 `VIDEO_TEXT_EXTRACT_HOME`，不更改用户设置。临时根目录不能作为最终输出目录。

worker 在选择和终审期间保持锁。finish 验证 review.json 并发送带内容哈希的完成信号；worker 再次验证，再通过同卷硬链接原子发布完整 TXT，保护已有同名 TXT，随后清理。目标文件系统需支持硬链接（本机 NTFS 支持）。失败保存简短错误记录；临时诊断日志随任务清理删除。

## 完整性检查

独立音轨直接转换，WAV 与预期音轨时长允许 0.5 秒偏差，指定 duration 时按上限计算。B 站公开播放回退复用 cat-catch 的 Playwright，仅收集选中路径的 HTTP 206 响应，要求字节从零连续至文件末尾，播放器和音轨时长相差不超过 1 秒。回退最长一小时，连续 120 秒没有新分段会失败。传入登录文件时不启用该回退。

转写检查会比较 TXT 和 JSON 的非空白正文，核对分段时间。对至少 3 秒的空白，两端各留 0.5 秒余量，按 100 毫秒分帧。累计至少 8 帧 RMS 超过约 −50 dBFS 即报告可疑时段并停止。音乐可能误报，短漏词和时间戳内部漏句仍需人工核对。

## 显存预算

Whisper：完整 large-v3、自动识别语言、beam size / best of 均为5、Vulkan设备0、Flash Attention。

llama.cpp：本地 GGUF、Vulkan0、单并发、context4096、batch256、micro-batch128、Flash Attention、reasoning off、关闭多模态投影和跨请求缓存。gpu-layers auto、fit on；通过 DXGI 定位显卡并查询 Windows 适配器实际占用，以3072 MiB为剩余显存目标。若 Vulkan 预算高于实际余量，将差值加入 fit-target，必要时减少卸载层数，保持同一个模型。采用真实模板分词，输入上限1792 tokens，输出上限2048 tokens；超限或格式失败进行最多三级拆分重试。

本地纠错输出最小字符串替换提案，只应用置信度>=0.85、在正文唯一出现且无重叠的替换。仍需 Luna 语义复核。

检查 Vulkan0 确实为7900 XTX。Whisper前至少8192 MiB可用显存、llama前至少6144 MiB。27B启动后确认剩余>=3072 MiB，不满足则结束本任务模型进程。动态新增负载仍可能影响运行，不能保证零负载或永不失败。

每个子进程及其后代绑定独立 Windows Job Object，关闭句柄终止该进程组；worker 意外退出也释放这些句柄。不会按进程名批量结束其他服务。

## 验证

```powershell
python -X utf8 -m unittest discover -s '<技能目录>/tests' -v
python -X utf8 '<skill-creator目录>/scripts/quick_validate.py' '<技能目录>'
```

`tests/media_validation.py` 使用临时 localhost 样本验证网页捕获、HLS 和分离音视频；不加载模型。`tests/live_validation.py --home PATH --kind short|chinese` 执行真实模型链，停在终审等待处，由主代理按技能完成 Luna 复核及发布。中文样本必须用 `--source PATH` 提供已授权的视频，默认验证其前三分钟，不修改原视频。测试不会自动伪造复核结果。

文件名由视频标题生成：网页读取 og:title、twitter:title 或页面标题；直链缺少标题时采用 URL 文件名并报告回退。`--title` 优先于自动获取的标题。Windows 非法字符替换为下划线，处理保留设备名、末尾点和空格，并将标题限制到120个 UTF-16 单元。标题读取复用 cat-catch 的 Playwright 依赖及本任务授权的登录文件；失败不输出凭据，不影响媒体下载。
