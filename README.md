# Video Evidence｜视频证据检索

把本地视频变成**可打开的时间戳证据**：在字幕和转写中检索段落、抽取变化画面、生成故事板，核对处理范围和未覆盖时段。CLI 做预处理和检索，回答由人或宿主助手根据证据撰写。**不调用收费模型 API，也不会替你下载链接。**

这是现有视频理解工具的公开候选精简版，不是绑定某一台电脑的启动器。可单独用命令行，也提供 Agent Skill 和 Codex 插件清单；不需要 MCP 服务。

## 快速开始

使用 Python 3.12，建议独立虚拟环境。在本仓库根目录运行：

```text
python -m pip install -r skills/video-evidence/scripts/requirements.txt
python skills/video-evidence/scripts/video_review.py index "demo.mp4" --subtitle "demo.srt"
python skills/video-evidence/scripts/video_review.py query RUN_ID "提到校准的地方在什么时候？"
python skills/video-evidence/scripts/video_review.py inspect RUN_ID --start 2 --end 6 --fps 4
```

把 `RUN_ID` 切换为索引返回的 ID。字幕可省略，也支持 UTF-8 VTT。可选参数 `--transcript` 接收带时间戳的既有转写（也是 SRT/VTT）；它不会被标为新推理。无字幕和转写时，画面可以检查，但不能据此总结对白。输入仅接受受信来源的本地常见媒体容器；不接受 URL、播放列表或浏览器凭据。

默认生成目录为当前工作目录下的 `.video-evidence/`。设置环境变量 `VIDEO_EVIDENCE_STATE` 可换位置；例如 PowerShell 使用 `$env:VIDEO_EVIDENCE_STATE = 'D:\video-evidence-state'`。不同命令使用同一个位置。生成状态含原文件路径、图像、字幕和问题，不要提交 Git，也不要把从他人处取得的运行目录当输入。

### 可选本地模型

- **语音识别**：安装 `requirements-asr.txt`，准备完整的本地 faster-whisper/CTranslate2 模型目录（至少有 `model.bin`、`tokenizer.json` 及模型配置），然后给 `index` 加 `--asr-model DIRECTORY --language auto`。用 CPU 推理，不自动下载模型。语音识别不是听写真值。
- **画面文字识别（实验选项）**：安装 `requirements-ocr.txt`，给 `index` 加 `--ocr-models DIRECTORY`，目录需有与 RapidOCR 默认 PP-OCR 结构兼容、版本匹配的 `det.onnx`、`rec.onnx` 和字符表 `keys.txt`。不提供模型即不启用；不打包模型。抽帧 OCR 不是对白字幕，也不是全帧文字覆盖。

### 查结果

| 文件 | 用途 |
|---|---|
| `coverage_report.json` | 先读：处理了哪些区间、哪些模态缺失、抽样是否截断 |
| `evidence.html` / `timeline.md` | 按 ID 打开字幕、画面和时间戳 |
| `queries/.../context.md` | 当前问题的检索线索；未命中不证明视频没有该内容 |
| `issues.json` | 候选矛盾提醒，需结合原片复核 |

CLI 还支持 `status`、受控分块 `index --resume RUN_ID`、`mark`、`summarize` 与 `answer-check`。视觉抽样有上限，`inspect` 每次至多验证 48 个抽样位置；不要把“机器处理过”“片段已查看”和“正确理解”混为一谈。

## 给 Codex 使用

- **项目级 Skill**：把完整的 `skills/video-evidence/` 复制到目标项目的 `.agents/skills/` 下，启动新聊天，显式调用 `$video-evidence`。按上面的方式准备 Python 依赖。
- **插件分发**：根 `plugin.json` 是便携清单，`.codex-plugin/plugin.json` 是 Codex 兼容清单。将仓库作为一个插件目录加入自己的本地市场目录；见 [OpenAI 插件打包说明](https://developers.openai.com/plugins/build/plugins)。GitHub 仓库和官方插件市场是两个不同的分发入口。

## 自测和发布状态

运行 `python tests/smoke_video.py`。它会生成合成视频、创建演示字幕，检查检索、局部画面、HTML 和覆盖状态。可以设置 `VIDEO_EVIDENCE_TEST_ROOT` 将演示写到单独的盘；设置 `VIDEO_EVIDENCE_TEST_ASR_MODEL` 可另外跑一次 CPU 模型推理。测试不会使用历史视频。

本仓库源码采用 [MIT 许可证](LICENSE)，未提交官方插件市场。依赖包、媒体和模型适用各自的许可证，本仓库不附带它们。
