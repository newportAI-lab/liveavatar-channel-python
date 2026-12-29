# Live Avatar Channel SDK (Python)

[English](./README.md) | **中文**

用于 Live Avatar WebSocket 协议的 Python SDK。将你的 AI 后端连接到实时数字人服务，支持文本、音频和图像通信。

**版本 0.4.10**

## 安装

```bash
pip install liveavatar-channel-sdk==0.4.10
```

## 开发模式安装

```bash
# 以可编辑模式安装（包含所有开发依赖）
pip install -e ".[dev]"

# 或使用 uv
uv sync
```

## 环境要求

- Python 3.9+
- `websockets >= 12`
- `httpx >= 0.25`

无其他运行时依赖。

## 开播嘴唇驱动模型

在 `AvatarAgentConfig` 中设置可选字符串参数 `renderer_profile`，为本次会话指定渲染模型。

| 参数值 | 渲染模型 |
| --- | --- |
| `normal` | 普通人物模型，不会自动选择 4K。 |
| `pet` | 动物模型。 |
| `4k` | 4K 模型。 |
| `cartoon` | 卡通模型。 |

省略 `renderer_profile` 或将其设为 `None` 时，平台按 Avatar 的默认规则选模。

```python
config = AvatarAgentConfig(api_key=api_key, avatar_id=avatar_id, renderer_profile="cartoon")
```

所选模型用于本次会话。

## 快速开始

SDK 的核心公开类型：

| 类型 | 用途 |
|---|---|
| `AvatarAgent` | 单一入口 —— 生命周期（start/stop）和全部 17 个 `send_*()` 方法 |
| `AgentListener` | 回调接口 —— 覆盖你关心的事件（所有方法默认空实现） |
| `AvatarAgentConfig` | 配置数据类 —— `api_key`、`avatar_id`、`base_url`、`sandbox`、`timeout`、`developer_tts`、`developer_asr`、`voice_id`、`voice_config`、`reconnect` |

其他公开类型包括 `ResponseStream`、`PromptStream`、`ResponseStateEvent`、
对应的状态错误、二进制帧类型和会话模型。

### 1. 实现监听器

```python
from liveavatar_channel_sdk import AgentListener, ResponseStateEvent

class MyAgent(AgentListener):
    async def on_text_input(self, text: str, request_id: str) -> None:
        response = self.agent.response_stream(request_id)
        async with response:
            async for token in my_ai.stream(text):
                await response.send_chunk(token)

        terminal = await response.wait_finished()
        if terminal.state == "FINISHED" and terminal.reason == "COMPLETED":
            advance_business_workflow(request_id)

    async def on_response_state(self, event: ResponseStateEvent) -> None:
        print(event.response_id, event.state, event.reason)

    async def on_session_init(self, session_id: str, user_id: str) -> None:
        print(f"会话已建立：{session_id}  用户：{user_id}")
```

### 2. 创建 Agent 并启动

```python
import asyncio
from liveavatar_channel_sdk import AvatarAgent, AvatarAgentConfig

async def main():
    listener = MyAgent()
    config = AvatarAgentConfig(
        api_key="sk-...",
        avatar_id="avatar-123",
        # base_url 默认为 https://facemarket.ai/vih/dispatcher
        # sandbox=True   # 添加 X-Env-Sandbox 请求头
    )
    agent = AvatarAgent(config, listener)
    listener.agent = agent   # 双向引用

    result = await agent.start()   # REST + WS + 自动发送 session.ready
    print(f"Session: {result.session_id}")
    print(f"User token: {result.user_token}")
    print(f"SFU URL: {result.sfu_url}")

    # ... 等待回调 ...

    await agent.stop()   # 幂等 —— 发送 session.stop 后关闭 WS

asyncio.run(main())
```

这就是完整的模式。`start()` 会阻塞直到 `session.init` 握手完成（或超时）。`session.ready` 由 SDK 自动发送，无需手动处理。

### 响应流迁移

推荐使用 `response_stream()`。它会创建一个 `response_id`、保持 `seq`
按顺序递增，并在异步上下文正常退出时发送 `response.done`。请原样传播入站
`request_id`，不要根据墙上时钟时间生成它。

底层响应方法仍可按现有签名调用，但 `send_response_start`、
`send_response_chunk`、`send_response_done` 和 `send_response_cancel` 已弃用。
旧集成中，请在第一个 chunk 之前只创建一次 response ID，并一直复用到 `done`：

```python
import uuid

response_id = str(uuid.uuid4())
await agent.send_response_start(request_id, response_id)
await agent.send_response_chunk(request_id, response_id, 0, timestamp, token)
await agent.send_response_done(request_id, response_id)
```

活动中的旧响应在 chunk 或 done 调用中收到不同的 `response_id` 时，SDK 会发送
活动 ID 并发出 `DeprecationWarning`，以便调用方安全迁移。错误的 `request_id`
绝不会被重写：SDK 会在发送前抛出 `ResponseStreamStateError`。保留的
`send_response_cancel(response_id)` 签名没有 `request_id`；它仅在该 response ID
对应恰好一个活动的旧响应时取消。零个或多个匹配都会抛出 `ResponseStreamStateError`。

默认情况下，`response_stream()` 会先注册生成的响应标识，再发送
`response.start`。只有明确兼容旧 dispatcher 时才应设置 `send_start=False`。
`response.done` 仅表示文本生产结束，不表示数字人播报完成；
`wait_finished()` 只会被平台首个匹配的 `REJECTED` 或 `FINISHED` 事件完成。

### 流式系统提示词

空闲提示或课程提示由多个文本片段产生时，使用 `prompt_stream()`：

```python
async with agent.prompt_stream("course-step-42") as prompt:
    await prompt.send("现在我们来看下一题。")
    await prompt.send("请慢慢思考。")

terminal = await prompt.wait_finished()
if terminal.state == "FINISHED" and terminal.reason == "COMPLETED":
    advance_course_once()
```

SDK 会生成一个 `response_id`，发送 `system.prompt.start`，从 1 开始为 chunk
编号，并在上下文正常退出时发送 `system.prompt.done`。chunk 无需等待
`ACCEPTED` 即可连续发送。原有 `send_prompt()` 仍是行为不变的一次性兼容 API。

流式提示要求 dispatcher 支持 `system.prompt.start/chunk/done` 和
`response.state`。

不要把 `session.state=IDLE`、`response.done`、`system.prompt.done`、
`response.audio.finish`、媒体 track 结束或本地任务取消当作 response 完成。
业务推进必须同时匹配预期 `response_id`、`state == "FINISHED"` 和
`reason == "COMPLETED"`。

## 构建二进制帧

仅在**开发者 TTS**模式（`AudioFrame`）或**多模态图像输入**（`ImageFrame`）时需要二进制帧。

```python
from liveavatar_channel_sdk import AudioFrameBuilder, ImageFrameBuilder

# 16 kHz 单声道 PCM 音频（640 个采样点 / 40 ms）
audio_bytes = (
    AudioFrameBuilder()
    .mono()
    .sample_rate_16k()
    .pcm()
    .seq(0)
    .timestamp(0)
    .samples(640)
    .payload(pcm_data)
    .build()
)
await agent.send_audio_frame(audio_bytes)

# JPEG 图像帧
image_bytes = (
    ImageFrameBuilder()
    .jpeg()
    .quality(85)
    .image_id(1)
    .size(1280, 720)
    .payload(jpeg_data)
    .build()
)
```

`AudioFrame` 数据类也可用于直接构造：

```python
from liveavatar_channel_sdk import AudioFrame

frame = AudioFrame(
    channel=0, seq=100, timestamp=5000,
    sample_rate=0, samples=640, codec=0,
    payload=pcm_data,
)
packed = frame.pack()   # bytes（9 字节头部 + 负载）
```

## 发送方法

所有发送方法均位于 `AvatarAgent` 上，按协议角色分组。

### Platform TTS（默认 —— 平台从文本渲染音频）

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_response_start(request_id, response_id, *, speed, volume, mood, metadata=None)` | `response.start` | 已弃用；可选：在流式传输前配置 TTS 参数 |
| `send_response_chunk(request_id, response_id, seq, timestamp, text, metadata=None)` | `response.chunk` | 已弃用；流式文本片段 |
| `send_response_done(request_id, response_id, metadata=None)` | `response.done` | 已弃用；流式响应结束 |
| `send_response_cancel(response_id)` | `response.cancel` | 已弃用；按精确 response ID 取消进行中的响应流 |

### HiThink 情感 SSML

**普通文本。** 无需指定情感时，直接调用 `await agent.send_prompt(text)`。在提示流或回复流中，直接调用 `await prompt.send(text)` 或 `await response.send_chunk(text)`。无需构造 SSML 或传 `label`。

**情感 SSML。** 仅用于配置了平台 HiThink TTS 的数字人，音色 ID 取自该数字人的 HiThink 配置。导入 `liveavatar_channel_sdk.hithink_ssml` 中的辅助方法。将未转义的普通文本传给 `hithink_emotion_ssml_segments(text, voice_id, label)`，同一个 `label` 应用于每个片段。按列表顺序将每个片段单独发到同一条提示流或回复流。完整 SSML 能放进一片时，返回一个片段。

**情感标签。** HiThink 文档列出 `natural`、`non`、`neutral`、`happy`、`sad`、`angry`、`fearful`、`disgust`、`surprised`，实际效果取决于音色。拼错或未识别的标签仍会写入 SSML，HiThink 按未指定情感处理。空标签或含非法 XML 字符的标签会在生成时抛出 `ValueError`。

**片段长度。** 默认每片最多 3,000 个 Unicode 码点，包含标签和 XML 转义。可用 `hithink_emotion_ssml_segments_with_limit(text, voice_id, label, 4000)` 自定义。播放建议不超过 4,000，参数允许 1 至 10,000，且必须能容纳标签和转义后的正文。

### Developer TTS（你直接提供音频帧）

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_response_audio_start(request_id, response_id, metadata=None)` | `response.audio.start` | 表示音频输出开始 |
| `send_audio_frame(frame: AudioFrame)` | *(二进制)* | 发送二进制音频帧（9 字节头部 + PCM/Opus） |
| `send_response_audio_finish(request_id, response_id, metadata=None)` | `response.audio.finish` | 表示音频输出结束 |
| `send_prompt_audio_start()` | `response.audio.promptStart` | 空闲提示音频开始 |
| `send_prompt_audio_finish()` | `response.audio.promptFinish` | 空闲提示音频结束 |
| `send_external_audio(pcm, timestamp_us=0)` | *(二进制)* | 伴奏 PCM。只播放，不驱动口型。不要使用 `response.audio.*` |
| `send_external_playback(request_id, response_id, frames)` | `response.audio.start` / 二进制 / `response.audio.finish` | 平台 TTS 会话中把开发者 PCM 当人声轮播放。`data.purpose` 为 `external`。SDK 不重采样 |

### Developer ASR / Omni（你在原始音频上运行 ASR + VAD）

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_voice_start(request_id, metadata=None)` | `input.voice.start` | 检测到语音活动 |
| `send_asr_partial(request_id, text, seq, metadata=None)` | `input.asr.partial` | 流式 ASR 结果（部分） |
| `send_voice_finish(request_id, metadata=None)` | `input.voice.finish` | 语音活动结束 |
| `send_asr_final(request_id, text, metadata=None)` | `input.asr.final` | 最终 ASR 结果 |

### 控制

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_interrupt(request_id=None, metadata=None, interrupt_scope=None)` | `control.interrupt` | 停止语音、清除外部音频，或两者都做。取值见下表 |
| `send_prompt(text, metadata=None)` | `system.prompt` | 推送空闲唤醒文本触发 TTS 播放 |

`send_interrupt` 新增字符串参数 `interrupt_scope`。

| 取值 | 效果 |
|---|---|
| 不传、空字符串或 `VOICE_ONLY` | 只停止语音播放。外部音频继续播放 |
| `BGM_ONLY` | 只清除尚未播放的外部音频。语音继续播放 |
| `VOICE_AND_ACCOMPANIMENT` | 停止语音播放，并清除尚未播放的外部音频 |

该参数的值写入事件 `control.interrupt` 的 `data.interruptScope`。取值前后的空格会被去掉，其他取值在发送前被拒绝。底板视频中的音频不会被清除。

`AvatarAgentConfig` 新增可选参数 `external_audio_config`。

| 字段 | 取值 |
|---|---|
| `sampleRate` | `0` 或不填表示跟随本次语音格式。其他值只能是 16000、24000、44100 或 48000 |
| `channels` | `0` 或不填表示跟随本次语音格式。其他值为 1 或 2 |

开播时这个参数以 `externalAudioConfig` 发送。`send_external_audio(pcm, timestamp_us=0)` 是新增方法。`pcm` 为 16 位小端 PCM，`timestamp_us` 为 `0` 时由平台填写呈现时间。采样率和声道必须与 `external_audio_config` 一致；未设置该参数时，必须与本次会话的 TTS 音频格式一致。

单个二进制帧含协议头后不得超过 65536 字节，超过后 WebSocket 会被关闭。后续每个包都要在已发送音频播放完之前送到。例如一包含 200 毫秒音频时，不要等满 200 毫秒再发下一包。第一包可以比后面的包更长，用来先准备一段可播放的音频，但仍然不能超过 65536 字节。

`metadata` 是可选业务上下文，会合并到消息的 `data` payload 中。它适合用来关联面试等多步业务流程里的 prompt、ASR、response 和 control 事件。Metadata 不能覆盖 `text`、`final`、`audioConfig` 等协议保留字段。

### 错误

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_error(code, message, request_id=None)` | `error` | 向平台报告错误 |

### 自定义

| 方法 | 事件 | 说明 |
|---|---|---|
| `send_custom_event(request_id, event, data=None)` | *(自定义)* | 发送标准协议之外的应用自定义事件 |

## 监听器回调

覆盖 `on_platform_error(code, message, request_id)` 接收结构化平台反馈。默认只调用一次原 `on_error(code, message)`；覆盖结构化回调后由该回调处理，不再默认委托。缺失的 `code` 和 `request_id`（协议字段为 `requestId`）保留 None，旧回调收到的 `code` 也可能为 None；缺失 `message` 时使用 `Unknown platform error`。

`SWITCH_VIDEO_PARTIAL_SUCCESS` 表示部分目标已受理，`SWITCH_VIDEO_RESULT_UNKNOWN` 表示受理结果未知。按 `code` 判断，通过 `request_id` 关联原请求，不解析 `message`，不自动整单重试。受理不代表已发生播放切换；通过 `on_resource_transition` 观察实际资源切换。

REST 切视频状态码为 `0`（全部受理）、`41005`（部分受理）及既有失败码；`41004` 也可能表示结果未知。

在 `AgentListener` 上覆盖这些方法。所有方法都是 `async`，默认空实现，但 `on_platform_error` 默认委托给 `on_error`。

| 回调 | 触发时机 | 何时覆盖 |
|---|---|---|
| `on_text_input(text, request_id)` | 收到用户文本（输入或平台 ASR 结果） | **核心** —— 在这里回复用户消息 |
| `on_session_init(session_id, user_id)` | 握手完成 | 日志、监控 |
| `on_session_state(state: SessionState)` | 会话状态改变 | UI 同步、调试 |
| `on_response_state(event: ResponseStateEvent)` | Response 生命周期变化 | 处理完成、拒绝、打断和失败 |
| `on_resource_transition(data: ResourceTransitionData)` | renderer 即将切换视频资源 | 日志、分析、业务同步 |
| `on_session_closing(reason)` | 平台即将关闭连接 | 优雅关闭 |
| `on_idle_trigger(reason, idle_time_ms)` | 用户长时间不活跃 | 发送空闲唤醒提示 |
| `on_scene_ready()` | 前端数字人画面就绪（平台转发 `scene.ready`） | 开始对话 |
| `on_audio_frame(frame: AudioFrame)` | 来自平台的原始二进制音频 | 仅开发者 ASR 模式 |
| `on_platform_error(code, message, request_id)` | 结构化平台反馈 | 关联原请求；默认委托给原 `on_error` |
| `on_error(code, message)` | 原平台反馈回调，或传输层错误 | 错误处理/降级 |
| `on_closed(code, reason)` | WebSocket 连接关闭 | 清理、重连逻辑 |

### 视频资源切换回调

`scene.resourceTransition` 只会通过 agent WebSocket 下发。它表示 renderer
即将切换视频资源，包括自然结束、HARD 中途强切、GRACEFUL 实际切换及同资源循环。
该事件是单向通知：
回调返回值不会被平台读取，也不能确认、取消或延迟本次视频切换。

```python
class MyListener(AgentListener):
    async def on_resource_transition(self, data: ResourceTransitionData) -> None:
        logger.info(
            "avatar video switched: %s -> %s, nextDurationMs=%s",
            data.previous_resource_id,
            data.next_resource_id,
            data.next_duration_ms if data.next_duration_ms is not None else "unknown",
        )
```

字段含义：

| 字段 | 是否必填 | 含义 |
|---|---|---|
| `previous_resource_id` | 是 | 即将切走的上一个视频资源的稳定业务 ID。它不是 URL、文件路径或展示名称。 |
| `next_resource_id` | 是 | 即将切到的下一个视频资源的稳定业务 ID。它不是 URL、文件路径或展示名称。 |
| `next_duration_ms` | 否 | 下一完整素材的总时长，不是剩余播放时长。单位为毫秒，取值为正有符号 int64 整数（`1`–`9223372036854775807`）；类型为 `Optional[int]`，未知为 `None`，协议字段为 `nextDurationMs`。 |
| `message` | 否 | 平台补充的可读说明文本。它可能为空，只适合日志和排查，不要用它做业务分支判断。 |

时长未知时，协议 payload 不带该字段。时长缺失或非法时读取为 `None`；事件的必填字段合法时，SDK 仍会分发该事件。

`session_id`、`request_id`、`timestamp` 是消息信封字段，不属于
`ResourceTransitionData`。事件里刻意不提供 `stream_id`，因为当前 WebSocket
会话已经限定了 stream 范围。如果平台下发的 payload 缺少任一资源 ID，或任一资源
ID 为空白字符串，SDK 会丢弃该事件，不会触发 `on_resource_transition`。

## AvatarAgentConfig

| 字段 | 默认值 | 说明 |
|---|---|---|
| `api_key` | *(必填)* | 平台 API Key（仅服务端使用） |
| `avatar_id` | *(必填)* | 唯一数字人标识符 |
| `base_url` | `https://facemarket.ai/vih/dispatcher` | 平台基础 URL |
| `sandbox` | `False` | 启用沙箱模式（添加 `X-Env-Sandbox` 请求头） |
| `timeout` | `30.0` | HTTP 请求 + 握手超时（秒） |
| `developer_tts` | `False` | 当你提供 TTS 音频帧时设为 `True` |
| `developer_asr` | `True` | 默认由开发者运行 ASR + VAD；设为 `False` 使用平台 ASR |
| `voice_id` | `None` | 覆盖数字人的默认音色 |
| `voice_config` | `None` | 可选的 `/session/start` 音色参数：`volume`、`speed`、`stability`、`similarity_boost`、`style`、`pitch` |
| `reconnect` | `True` | 断开时启用自动重连 |
| `reconnect_base_delay` | `1.0` | 指数退避的基础延迟（秒） |
| `reconnect_max_delay` | `60.0` | 指数退避的最大延迟（秒） |

示例：

```python
config = AvatarAgentConfig(
    api_key="sk-...",
    avatar_id="avatar-123",
    voice_config={
        "volume": 80,
        "speed": 1.25,
        "stability": 0.6,
        "similarity_boost": 0.7,
        "style": 0.2,
        "pitch": 1.1,
    },
)
```

SDK 会在 `/session/start` 请求中发送 `voiceConfig`；其中 `similarity_boost` 会序列化为 `similarityBoost`。

## 架构说明

```
开发者代码（实现 AgentListener，调用 agent.start() / agent.send_*()）
    |
    v
AvatarAgent（单一入口：生命周期、REST、WS、事件分发）
    |         内部：_AvatarWsClient / MessageBuilder / AudioFrameBuilder
    v
平台（Live Avatar Service）
```

SDK 在 `start()` 内部自动完成以下步骤：

1. 使用你的 API Key 创建 HTTPX 客户端。
2. 使用你的 `avatar_id` 调用 `POST /v1/session/start`。
3. 通过 WebSocket 连接到返回的 `agentWsUrl`。
4. 等待 `session.init` 并自动回复 `session.ready`。
5. 将入站事件分发到你的 `AgentListener` 回调。
6. `stop()` 通过 WebSocket 发送 `session.stop`，随后断开连接。

### 会话状态

平台通过 `session.state` 事件同步状态。状态定义在 `SessionState` 中：

| 状态 | 说话者 | 系统行为 |
|---|---|---|
| `IDLE` | -- | 等待输入 |
| `LISTENING` | 用户 | ASR 激活 |
| `THINKING` | 系统（大脑） | LLM / TTS 准备中 |
| `STAGING` | 系统（身体） | 数字人渲染准备中 |
| `SPEAKING` | 系统（身体） | 数字人正在输出响应 |
| `PROMPT_THINKING` | 系统（大脑） | 准备空闲唤醒脚本 |
| `PROMPT_STAGING` | 系统（身体） | 数字人渲染准备中（提示） |
| `PROMPT_SPEAKING` | 系统（身体） | 数字人播放空闲唤醒音频 |

## 运行示例

SDK 包含一个模拟器，演示完整的 Agent 模式。

你需要一个运行中的平台端点。本地测试时可指向任何实现了 Live Avatar WebSocket 协议的服务器。

```bash
# 设置你的平台信息
PLATFORM_URL=http://localhost:8080 \
API_KEY=sk-local-test-key \
AVATAR_ID=default-avatar \
python -m liveavatar_channel_sdk.example.live_avatar_service_simulator
```

模拟器（`live_avatar_service_simulator.py`）展示完整流程：创建 `AgentListener`、连接 `AvatarAgent`、启动会话、逐词回显用户输入、最后优雅关闭。

## 协议概览

所有文本消息均为 JSON，事件类型遵循三段式命名规则：

```
<域>.<动作>[.<阶段>]
```

示例：`session.init`、`input.text`、`response.chunk`、`control.interrupt`

### 接收的事件（通过 AgentListener 回调）

| 事件 | 回调 | 说明 |
|---|---|---|
| `session.init` | `on_session_init` | 开启会话（SDK 自动回复 `session.ready`） |
| `session.state` | `on_session_state` | 状态同步（含 `seq` 和 `timestamp`） |
| `session.closing` | `on_session_closing` | 平台即将关闭（如超时） |
| `scene.ready` | `on_scene_ready` | 前端画面就绪，可以开始对话 |
| `scene.resourceTransition` | `on_resource_transition` | renderer 即将切换视频资源 |
| `input.text` | `on_text_input` | 用户文本输入或平台 ASR 最终结果 |
| `system.idleTrigger` | `on_idle_trigger` | 数字人空闲（`reason`、`idle_time_ms`） |
| `error` | `on_error` | 平台错误 |
| *(二进制音频)* | `on_audio_frame` | 原始音频帧（仅开发者 ASR 模式） |

### 发送的事件（通过 agent.send_*() 方法）

| 事件 | 发送方法 | 说明 |
|---|---|---|
| `response.start` | `send_response_start` | 可选：配置 TTS 速度/音量/语气 |
| `response.chunk` | `send_response_chunk` | 流式文本片段 |
| `response.done` | `send_response_done` | 流式响应结束 |
| `response.cancel` | `send_response_cancel` | 取消进行中的流 |
| `response.audio.start` | `send_response_audio_start` | 开发者 TTS：音频开始 |
| `response.audio.finish` | `send_response_audio_finish` | 开发者 TTS：音频结束 |
| `response.audio.promptStart` | `send_prompt_audio_start` | 空闲提示音频开始 |
| `response.audio.promptFinish` | `send_prompt_audio_finish` | 空闲提示音频结束 |
| `input.voice.start` | `send_voice_start` | 开发者 ASR：语音活动开始 |
| `input.voice.finish` | `send_voice_finish` | 开发者 ASR：语音活动结束 |
| `input.asr.partial` | `send_asr_partial` | 开发者 ASR：部分识别结果 |
| `input.asr.final` | `send_asr_final` | 开发者 ASR：最终识别结果 |
| `control.interrupt` | `send_interrupt` | 主动打断（业务逻辑驱动） |
| `system.prompt` | `send_prompt` | 推送空闲唤醒文本 |
| `error` | `send_error` | 错误报告 |
| *(自定义)* | `send_custom_event` | 应用自定义事件，包括 `scene.switchVideo`。见 [切视频](#切视频) |

> **双向事件：** `input.asr.*` / `input.voice.*` 由 ASR 提供方发送（Omni 模式下由开发者发送，否则由平台发送）。SDK 同时提供监听器回调（接收）和发送辅助方法（发送）。当你的代码运行 ASR 时，在配置中设置 `developer_asr=True`。

完整协议规范请参见 [`PROTOCOL.zh.md`](https://newportai-lab.github.io/liveavatar-integration-guide/PROTOCOL.zh.html)。

## 切视频

没有 `switch_video()`。`await agent.start()` 之后，建议等到 `on_scene_ready()`，再用 `send_custom_event(request_id, event, data)` 发送 `scene.switchVideo`。参数顺序是 request id 在前。三个视频字段至少一个非空。消息写出后即返回，画面是否切过去看 `on_resource_transition`。

```python
await agent.send_custom_event(
    request_id=None,
    event="scene.switchVideo",
    data={
        "onceVideos": ["fist_bump"],  # resourceId 或 alias
        "loopVideos": ["01KTJNMD7NZJF4KMGCCFSTJN4X"],
        "mode": "HARD",  # HARD 硬切，GRACEFUL 软切（默认）
    },
)
```

| 字段 | 含义 |
|---|---|
| `onceVideos` | 按顺序各播一次，然后进入循环内容 |
| `loopVideos` | `onceVideos` 之后循环。编排分组非空时忽略 |
| `videoChoreographyGroups` | 分组抽片，每组随机一条 |
| `mode` | `GRACEFUL`（软切，默认）、`HARD`（硬切）。无法识别时按 `GRACEFUL` |

alias：3–32 位，字母开头，小写字母数字下划线，不能以下划线结尾。字段名必须是 camelCase。alias 需要 0.4.1 或更高。`live_avatar_service_simulator.py` 里这段调用是注释。

### 心跳

WebSocket 原生 ping/pong 控制帧（RFC 6455，`0x9` / `0xA`）由 `websockets` 库自动处理，`ping_interval=5` 秒。

## 更新记录

[CHANGELOG.zh-CN.md](./CHANGELOG.zh-CN.md) 

## 运行测试

```bash
pytest
# 显示详细输出
pytest -s -v
```

## 代码规范

```bash
ruff check .
black .
```
