# Harbor Video Pipeline

基于 **Harbor 0.28.0** 的视频交互评测框架，支持沙箱执行、可替换的 harness/model、同会话顺序答题、视频增量公开、操作门控、独立匿名评分，以及逐物理请求的 token、缓存和成本记录。

**版本：0.1.0。** 正式数据源为已有的 `benchmark_final/` 数据包。克隆仓库后，通过 `VIDEO_DATASET_ROOT` 指定本地数据副本，导出 Harbor 任务并配置模型驱动与凭据。数据包独立存放，仓库提供代码、锁定依赖和测试；真实模型驱动需要按本文接口接入。

## 目录

- [安装](#安装)
- [快速开始](#快速开始)
- [数据集](#数据集)
- [Harness 与 Model 配置](#harness-与-model-配置)
- [API key 与 Endpoint](#api-key-与-endpoint)
- [驱动接口](#驱动接口)
- [超时与恢复](#超时与恢复)
- [结果、评分与成本](#结果评分与成本)
- [命令参考](#命令参考)
- [验证状态与故障排查](#验证状态与故障排查)

## 安装

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Linux |
| Python | 3.12 或 3.13 |
| 包管理 | [uv](https://docs.astral.sh/uv/getting-started/installation/) |
| 媒体处理 | FFmpeg，包含 `libx264` 编码器 |
| 沙箱 | Docker Engine、可访问的 Docker daemon、Docker Compose 插件 |
| 网络 | 首次安装依赖、拉取基础镜像和构建镜像需要联网 |

```bash
git clone https://github.com/txwang-cityu/harbor-video-pipeline.git
cd harbor-video-pipeline
uv sync --frozen --python 3.13 --extra dev

ffmpeg -version
docker version
docker compose version
```

`docker version` 应同时显示 Client 和 Server。FFmpeg 在宿主机处理视频；若不在 PATH 中，设置 `export FFMPEG=/absolute/path/to/ffmpeg`。无需 ffprobe。

以下命令均从仓库根目录执行。`uv.lock` 固定依赖，Harbor 接口和配置以 **0.28.0** 为准。

## 快速开始

### 指定数据集并导出任务

将 `VIDEO_DATASET_ROOT` 设置为本地已有的 `benchmark_final/` 根目录。该目录应直接包含 `manifest.json`，而非数据目录的上级。

```bash
export VIDEO_DATASET_ROOT="/absolute/path/to/benchmark_final"
test -f "$VIDEO_DATASET_ROOT/manifest.json"

uv run --frozen harbor-video export \
  --dataset "$VIDEO_DATASET_ROOT" \
  --out build/eval-single --mode single
uv run --frozen harbor-video validate --tasks build/eval-single/tasks
```

`VIDEO_DATASET_ROOT` 是供 shell 展开的路径变量，CLI 通过显式的 `--dataset` 参数读取它。数据副本路径不同，只需修改此变量。

上述步骤只读取真实数据，检查标注、操作映射和媒体文件，生成冻结计划与 Harbor tasks；无需 API key，不启动容器或模型。导出目录位于数据包之外，不修改数据源。

| 模式 | Harbor task | 会话范围 | 固定题槽 | 粗题 | 细题 |
| --- | ---: | --- | ---: | ---: | ---: |
| `single` | 100 | 每视频一个原生 SID | 1,075 | 627 | 448 |
| `domain_chain` | 20 | 每域五视频共用一个原生 SID | 1,075 | 627 | 448 |

表中数量对应 20 域、100 视频的完整发布数据集。两个模式是独立评测条件，分别运行时合计 2,150 个题槽。门控跳过题仍保留在固定分母中。

五视频连续会话的任务导出：

```bash
uv run --frozen harbor-video export \
  --dataset "$VIDEO_DATASET_ROOT" \
  --out build/eval-chain --mode domain_chain --chain-seed 20261107
uv run --frozen harbor-video validate --tasks build/eval-chain/tasks
```

每次导出使用新的 `--out` 目录，程序拒绝覆盖已有输出。继续同一次实验应复用原冻结计划和原生会话；重新导出不会自动恢复已有会话。

### 配置和启动评测

按 [Harness 与 Model 配置](#harness-与-model-配置) 安装驱动、设置网络并创建 `build/eval-single/job.json`；按 [API key 与 Endpoint](#api-key-与-endpoint) 配置 `.env`。然后运行：

```bash
uv run --env-file .env --frozen harbor-video validate \
  --tasks build/eval-single/tasks
uv run --env-file .env --frozen harbor run \
  --config build/eval-single/job.json --dry-run
uv run --env-file .env --frozen harbor run \
  --config build/eval-single/job.json
```

`validate` 检查 task/job schema。Harbor `--dry-run` 还检查 Docker daemon；最后一条命令才执行真实模型评测并产生 API 用量。导出任务默认 `no-network`，启动前需配置模型服务域名和驱动。

本文 job 配置默认并发 1、每 task 运行 1 次、自动重试 0。提高 `n_concurrent_trials` 可并行多个视频或域会话；同一会话内部保持顺序。仓库提供的驱动接口仍需对具体 harness/model 完成接入验证。

## 数据集

### Harbor 的组织方式

Harbor dataset 是一组 task；task 包含 `instruction.md`、`task.toml`、环境定义和 verifier。数据可以来自本地任务目录、Git 仓库或数据集服务。大型视频资产适合单独存放在有版本的数据包、对象存储或 Hugging Face 数据仓库，任务代码和依赖配置放在 Git 中；分发时固定版本、文件清单与校验和。[Harbor 数据集说明](https://docs.harborframework.com/datasets/datasets)、[Git 数据集](https://docs.harborframework.com/datasets/git-repos)。

本项目从视频数据包编译本地 Harbor tasks。一个 task 对应一个完整视频会话，或同域五视频连续会话，所有问题不会一次性写进 `instruction.md`。仓库提供任务生成器，不包含可直接用 `harbor run --repo ...` 启动的预生成真实任务集。

### 真实数据包

直接使用运行主机上已有的 `benchmark_final/` 副本，并通过快速开始中的路径变量指定。数据集由本地路径读取，无需经过下载服务。目录结构如下：

```text
benchmark_final/
├── manifest.json
├── operation_map.json
├── annotations/
│   └── <domain>/<video_id>.json
├── videos/                         # 实际位置由 video.path 指定
├── assets/                         # 实际位置由 input_image/reference_image 指定
└── indices/                        # 发布包中的媒体索引
```

`manifest.json` 的门控配置形如：

```json
{
  "format_version": 2,
  "question_scoring": "operation_gated",
  "videos": [{"domain": "example_domain", "video_id": "example_video"}],
  "fine_question_routing": {
    "policy": "parent_operation_present",
    "omitted_score": 0,
    "mapping_file": "operation_map.json"
  }
}
```

每个标注包含 `video` 和顺序题目 `items`。粗题具有参考答案与 rubric；细题具有 input/reference PNG、精确帧时间信息与 criteria。操作映射将细题关联到父粗题和待检查操作。媒体路径相对于数据包根目录，文件必须存在且不能越界。以发布包中的 manifest、标注和操作映射为准；`export` 会执行结构及媒体路径校验。

`export` 只编译与校验，不调用模型，也不创建评测 `job.json`；job 完整模板见下一节。可重复传入 `--domain DOMAIN` / `--video-id ID` 选择子集。`domain_chain` 要求每个选中域完整包含 5 个视频，顺序由 `--chain-seed` 固定，默认值为 20261107。

### 数据隔离与保存

数据包和冻结计划保留在宿主机。控制器仅公开当前问题、因果可见的视频片段和允许图片。完整视频、未来题目、参考答案、操作映射和评分数据不进入 agent 镜像构建目录。

生成目录包含私有轨迹描述与 HMAC 验证密钥，不应作为公开任务包上传。真实数据和运行产物也不加入 Git。计划含绝对路径，数据路径变化后需重新 `export`；同一次实验则复用原冻结计划，保留题目身份与固定分母。

## Harness 与 Model 配置

```mermaid
flowchart LR
    D[宿主数据集] --> C[VideoPipelineAgent / 顺序控制器]
    C -->|当前问题与可见素材| S[Harbor Docker / harness / 同一 SID]
    S -->|答案、原生事件、usage| C
    C --> G[宿主 checker 与匿名 grader]
    G --> C
    C -->|签名摘要| V[独立 verifier 容器]
    V --> R[结果与 reward]
```

Harbor agent 固定使用 `harbor_video.agent:VideoPipelineAgent`，被测 harness 在其管理的沙箱中运行。

| 配置 | 作用 |
| --- | --- |
| `harness=command` | 通过 JSON 文件协议调用沙箱中的外部驱动 |
| `driver_command` | 容器内驱动命令，JSON 字符串数组 |
| `agents[].model_name` | 原样传给驱动的确切模型标识；使用 job 文件时在此修改 |
| `effort` | 驱动应实际设置的推理强度 |
| `context_tokens` / `max_output_tokens` | 请求上下文与输出上限 |
| `checker_command` / `grader_command` | 宿主机上的独立辅助命令 |

正式评测的 job 使用 `harness=command`。切换模型修改 `agents[].model_name`；切换 harness 修改容器镜像与 `driver_command`，数据计划和评测协议保持一致。

### 接入真实驱动

1. 按下文协议实现驱动，在各 task 的 `environment/Dockerfile` 中安装 harness CLI、驱动与依赖。只复制公开驱动文件，不复制数据包、标注、凭据或宿主控制器。
2. 在宿主机安装 checker/grader 驱动，使用绝对命令路径。
3. 在各 task 的 `task.toml` 现有 `[environment]` section 中替换网络字段，保留其他配置：

```toml
network_mode = "allowlist"
allowed_hosts = ["api.your-provider.example"]
```

`allowed_hosts` 填实际服务域名，不填完整 URL；按驱动需求补充认证/工具服务域名。宿主 checker/grader 的网络由宿主环境控制。

4. 将以下 job 保存为 `build/eval-single/job.json`，替换模型、命令路径和推理配置。该模板要求驱动已经安装，不会凭模型名称自动安装 harness：

```json
{
  "schema_version": 2,
  "job_name": "video-eval-single",
  "jobs_dir": "build/eval-single/jobs",
  "n_samples": 1,
  "n_concurrent_trials": 1,
  "retry": {"max_retries": 0},
  "environment": {"type": "docker", "delete": true},
  "agents": [{
    "import_path": "harbor_video.agent:VideoPipelineAgent",
    "model_name": "provider/exact-model-id",
    "skip_model_parsing": true,
    "env": {
      "SUT_BASE_URL": "${SUT_BASE_URL}",
      "SUT_API_KEY": "${SUT_API_KEY}"
    },
    "kwargs": {
      "harness": "command",
      "driver_command": ["python", "/opt/my-harness/driver.py"],
      "effort": "max",
      "context_tokens": 1000000,
      "max_output_tokens": 128000,
      "checker_command": ["/absolute/host/path/checker-driver"],
      "grader_command": ["/absolute/host/path/grader-driver"]
    }
  }],
  "datasets": [{"path": "build/eval-single/tasks"}]
}
```

配置凭据后按下一节启动。chain 使用独立 tasks/jobs 路径。`n_concurrent_trials` 控制并行会话数量，每条会话内部仍顺序执行；`n_samples` 增大会重复完整轨迹。`retry` 保持 0，不用重试代替恢复。

`max`、1M 上下文和 128K 输出为示例，需按具体模型、harness 和通道支持的最高设置调整。驱动必须验证实际配置，不能静默降级。当前 agent 原样传递模型标识，不采用内置 agent 的供应商推断或通用 `--base-url` 路由；endpoint 由驱动读取环境变量。

切换 harness 应更换驱动和镜像，保留 `VideoPipelineAgent`。直接替换为 Harbor 内置 `claude-code` 等 agent 不会保留这里的逐题控制逻辑。

## API key 与 Endpoint

### Harbor 的常规做法

API key 在运行时提供，不随 dataset 或镜像分发。Harbor 区分宿主进程、sandbox、agent、verifier 的环境变量：`agents[].env` / `--ae` 用于 agent，`verifier.env` / `--ve` 用于 verifier。宿主变量不会全部自动进入容器，部分内置 agent 支持选择性读取供应商凭据；本项目使用显式注入。[环境变量说明](https://docs.harborframework.com/jobs/environment-variables)、[认证路由](https://docs.harborframework.com/agents/agent-auth-resolution)。

### 本项目的配置方式

创建本地 `.env`，使用编辑器填入凭据。该文件已被 `.gitignore` 排除：

```bash
umask 077
touch .env
chmod 600 .env
```

内容模板：

```dotenv
SUT_BASE_URL=https://api.your-provider.example/v1
SUT_API_KEY=replace_with_your_sut_key
CHECKER_BASE_URL=https://api.your-checker.example/v1
CHECKER_API_KEY=replace_with_your_checker_key
GRADER_BASE_URL=https://api.your-grader.example/v1
GRADER_API_KEY=replace_with_your_grader_key
```

这些变量名是给外部驱动的示例约定。驱动应读取它们，或将 job 中的名称改成实际 CLI 使用的变量名，如 `ANTHROPIC_API_KEY`。endpoint 格式由驱动决定，不假设不同供应商兼容同一种 API 协议。

```bash
uv run --env-file .env --frozen harbor-video validate \
  --tasks build/eval-single/tasks
uv run --env-file .env --frozen harbor run \
  --config build/eval-single/job.json --dry-run
uv run --env-file .env --frozen harbor run \
  --config build/eval-single/job.json
```

最后一条命令在真实驱动配置完成后会产生付费请求。仅导出数据和执行 `validate` 时无需 API key。

`uv run --env-file` 将变量加载到宿主进程；Harbor 运行时解析 job 中的 `${SUT_API_KEY}` 引用，只把显式配置的 SUT 变量传给容器驱动。checker/grader 在宿主机执行，继承宿主环境并读取各自变量。独立 verifier 只校验签名摘要，不调用评分模型，无需 grader key。

也可先在 shell 或 CI secret store 设置环境变量，再运行不含 `--env-file` 的命令。仅创建 `.env` 不会被本项目自动加载。CLI 覆盖变量时保留模板单引号，例如 `--ae 'SUT_API_KEY=${SUT_API_KEY}'`，避免将 key 展开到命令参数中。

不要把密钥放入 `kwargs.api_env`、`driver_command`、数据、Dockerfile 或 Git。驱动需对认证头和日志脱敏；宿主辅助日志也由辅助驱动处理，不能依赖 Harbor 自动识别所有外部日志中的秘密。注入的 SUT key 对容器内进程可见，宜使用专用、限额的评测凭据。

## 驱动接口

### Answer 驱动

```text
<driver_command...> --request /workspace/input/q_NNNN.json --response /workspace/harness/q_NNNN.response.json
```

| 请求字段 | 含义 |
| --- | --- |
| `request_id` | 固定调用身份；读取原响应时不变 |
| `resume_session_id` | 首题 null，后续必须恢复该原生 SID |
| `cache_task_id` | 整条轨迹固定；AIHub 驱动须传入每个物理 API 请求 |
| `session_state_path` | 会话状态位置；原生状态保存在同一个容器内 |
| `prompt`、`attachments` | 当前问题与允许素材 |
| `image_output` | 细题需写入的 PNG 路径，粗题 null |
| `model`、`effort`、`context_tokens`、`max_output_tokens` | 实际调用配置 |
| `timeout_policy` | 初始 600 秒、一次 active-turn 提醒、120 秒宽限 |

模型只接收 `prompt`、允许素材和既有上下文；不要将 SID、计时、缓存身份等驱动控制信息整体传成提示词。

完成响应结构：

```json
{
  "schema_version": 1,
  "request_id": "exact-received-request-id",
  "session_id": "actual-native-sid",
  "native_turn_id": "actual-native-turn-id",
  "status": "completed",
  "text": "untouched model answer",
  "terminal": true,
  "quiescent": true,
  "model": "provider/exact-model-id",
  "effort": "max",
  "context_tokens": 1000000,
  "max_output_tokens": 128000,
  "cache_task_id": "exact-received-cache-task-id",
  "native_events": [{
    "type": "turn_terminal",
    "session_id": "actual-native-sid",
    "turn_id": "actual-native-turn-id",
    "status": "completed",
    "quiescent": true,
    "native_receipt": {"original": "product completion evidence"}
  }],
  "timeout_metadata": {
    "version": "answer_timeout_steering_v2",
    "reminder_sent": false,
    "reminder_count": 0,
    "reminder_elapsed_seconds": null,
    "grace_elapsed_seconds": null,
    "outcome": "completed",
    "cancellation_confirmed": false
  },
  "physical_requests": []
}
```

真实驱动必须填入 `physical_requests`；留空会记为用量未知，不能记零成本。原生事件需来自实际产品状态，不能仅自报成功。返回未改写答案、按要求保存 PNG，并验证模型配置、SID、turn 与终止状态一致。

### Checker 与 Grader

宿主辅助命令使用 `<command...> --request FILE --response FILE`，输出包含 `result` 与 `physical_requests` 的 JSON envelope：

- **checker**：输入 `answer_text` 与匿名 operations；输出为 `vendor.gating.validate_result` 接受的 judgments，正向判断必须引用父回答原文。默认 180 秒。
- **grader**：输入 `{"case": {...}, "image_root": "/host/private/.../judge"}`；输出为 `vendor.grading.validate_result` 接受的 criteria，credit 只能为 0、0.5、1。正向 coarse 需原文引用；fine 需实际查看 input/reference/submitted 三图并返回 visual_support。默认每 case 300 秒。

辅助模型、推理强度与版本由驱动独立固定。失败保持 pending，不自动重试。整条答题轨迹完成后生成一次不可变的匿名评分交换。辅助调用按 `operation_checker` / `final_grader` 分账，排除于 SUT 指标和成本。

## 超时与恢复

- 600 秒后最多向原 active turn 发送一次非取消提醒：`Please finish your answer now based on what you have already seen.`，记录原生 ACK、原 turn 绑定与实际采用证据。排队为下一轮不等于 active-turn 提醒。
- 再等待 120 秒宽限，核验终止与工具清理。只有完整证据才能提交 `status=task_failure`、`answer_text=""`、`reason=answer_timeout_after_reminder` 的超时零分；还需完整 timeout metadata 和 `reminder_admitted_to_active_turn=true`。
- 外层 780 秒（600 +120 +60 清理余量）为传输保护时间。触发后保留 pending，不直接判模型零分。
- 每次发送前写 started 记录，已有响应优先复用。只有 started 且结果无法确认时停止，不重新发送。完成轨迹重入不会重答。
- 原沙箱与原生状态仍在时才可能续跑。Harbor 默认结束后删除容器；新 job、新容器或 retry 不会恢复原 SID。调试可设 `environment.delete=false`，恢复仍需核对原生状态。本版本不提供跨容器自动恢复。

父操作确定省略时，细题不公开、固定分母不变、计零分；基础设施错误、不确定执行或辅助失败保留 pending，不能当作零分完成。

## 结果、评分与成本

### 文件布局

```text
<out>/
├── plan/plan.json                  # 宿主冻结计划
├── tasks/<task>/                   # task、环境、private 描述与 verifier
├── job.json                        # 按本文模板配置
└── jobs/<job>/<trial>/
    ├── agent/results.json          # 已签名公开摘要
    ├── private-controller/         # 宿主私有执行与计费证据
    │   ├── report.json
    │   └── physical_requests.jsonl
    ├── verifier/                   # reward.json、验证状态
    └── artifacts/output/           # 收集的公开摘要
```

Harbor job/trial 名称由实际运行生成。`private-controller/` 与 `agent/` 同级，不在默认 `/logs/agent` 挂载内，保留原始响应、原生事件、提交、会话状态、匿名评分交换与账本。独立 verifier 用任务私有 HMAC 密钥校验摘要，pending 不写有效 reward。

```bash
uv run --frozen harbor-video collect \
  --plan build/eval-single/plan/plan.json \
  --jobs build/eval-single/jobs \
  --out build/eval-single/collected.json
```

chain 条件使用其对应的 plan/jobs 路径。聚合顺序为题目 → 视频 → 域，使用冻结分母，不能直接平均 Harbor trial reward。不同配置与模式分组统计，不混合不同冻结计划的 reports。

### 物理请求账本

每条实际请求（含失败请求）记录：

```json
{
  "physical_request_id": "stable-local-uuid",
  "provider_request_id": null,
  "served_model": "exact-model",
  "service_tier": null,
  "status": "completed",
  "input_tokens": 1200,
  "uncached_input_tokens": 200,
  "cache_read_tokens": 1000,
  "cache_write_tokens": null,
  "cache_write_5m_tokens": null,
  "cache_write_1h_tokens": null,
  "cache_ttl": null,
  "output_tokens": 300,
  "reasoning_tokens": 100,
  "cost_usd": null,
  "raw_usage": {}
}
```

供应商没返回 ID 时，也必须有稳定的本地 `physical_request_id`。输入/输出为 inclusive 口径，reasoning 是 output 子集，不能重复累加。缓存口径由驱动按供应商定义归一化；`cache_task_id` 本身不保证命中，但驱动须将其传给实际 AIHub 请求。

未知值为 `null`，不能推测为 0。回答、提醒、工具触发和 compaction 产生的 SUT 请求归入对应题；checker/grader 单列。未报告执行记入 `unreported_attempts.json`；存在未知 SUT 执行时总量/成本为 null，已知小计单独保留。找到原请求证据后可幂等补账，不能再次调用模型补 usage。

Harbor `AgentContext` 的 token/cache/cost 摘要只含 SUT。仓库不内置供应商价格表；`cost_usd` 由驱动提供，或后续按记录用量与固定价格版本计算。

## 命令参考

| 命令 | 用途 |
| --- | --- |
| `export --dataset DIR --out DIR` | 真实数据校验、冻结计划和 task 导出 |
| `validate --tasks DIR` | Harbor task 和相邻 job 配置检查 |
| `collect --plan FILE --jobs DIR --out FILE` | 按固定分母汇总评分 |

`export` 支持 `--mode single|domain_chain`、重复的 `--domain` / `--video-id` 和 `--chain-seed`。完整参数：`uv run --frozen harbor-video <command> --help`。

## 验证状态与故障排查

0.1.0 验证记录为 **110 个测试与 33 个 subtests 通过**，覆盖原协议、门控、评分、PTS 媒体、恢复、用量归一化、任务生成与 Harbor API/schema。真实 `benchmark_final` 发布集的 single/chain 导出及 Harbor task schema 检查通过；两个模式均包含 1,075 个题槽。

**实际 Docker 生命周期和真实 harness/model 接入尚未完成端到端验证。** 已记录的 Harbor dry-run 因 Docker daemon 不可连接而未通过环境预检；本地脚本测试不替代容器隔离或模型能力验证。证据见 [验证记录](docs/VALIDATION.md)。

| 现象 | 处理 |
| --- | --- |
| 找不到 FFmpeg | 安装或设置 `FFMPEG`，确认包含 `libx264` |
| Docker 无法连接 | 检查 daemon、socket 权限与 `docker version` Server 输出 |
| 输出目录已存在 | 新运行使用新目录；恢复先保留原证据并核对 SID |
| 缺少宿主环境变量 | 使用 `--env-file .env` 或先 export，核对 job 引用名 |
| API 无法访问 | 检查 endpoint、协议、task 网络模式与 allowed_hosts |
| 要求外部 driver/checker/grader | 安装并配置真实驱动，核对容器与宿主命令路径 |
| 没有有效 reward | 检查 private report、Harbor exception 和 verifier 状态；pending 不等于零分 |
| usage/cost 为 null | 补原请求证据或定价信息，不重发模型请求 |

## 项目结构与参考

```text
src/harbor_video/        # CLI、agent、控制器、沙箱、数据编译与用量
src/harbor_video/vendor/ # 冻结的顺序评测协议及来源记录
tests/                  # 单元、回归与协议集成测试
docs/                   # 补充接口说明和历史验证证据
pyproject.toml          # 包元数据与命令入口
uv.lock                 # 锁定依赖
```

源码出处和封装改动见 [provenance](src/harbor_video/vendor/PROVENANCE.md)。协议实现不接管既有实验进程或会话。

- [Terminal-Bench / Harbor](https://www.tbench.ai/run)
- [Harbor 自定义 Agent](https://docs.harborframework.com/agents/custom-agents)
- [任务配置](https://docs.harborframework.com/tasks/configuration)、[Verifier](https://docs.harborframework.com/tasks/verifier)、[Artifacts](https://docs.harborframework.com/tasks/artifacts)
- [Harbor 数据集](https://docs.harborframework.com/datasets/datasets)、[环境变量](https://docs.harborframework.com/jobs/environment-variables)
