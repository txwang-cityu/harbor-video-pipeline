# 接入、协议与故障语义

## 为什么以会话为 Harbor task

原协议有两种轨迹：单视频顺序答题，或一个域的五视频连续答题。它们分别对应一个 Harbor task/trial，内部始终恢复同一个原生 SID。粗题回答决定后续细题是否被公开，因此不能把所有题目写进一个 `instruction.md`，也不能把每题拆成独立 Harbor trial。

```mermaid
flowchart LR
    D[宿主私有发布数据] --> C[宿主 VideoPipelineAgent / 原协议 controller]
    C -->|只公开当前问题和已见片段| S[Harbor agent Docker / harness / 一个 SID]
    S -->|原文、PNG、原生事件、usage| C
    C --> G[宿主私有 checker 与匿名 grader]
    G --> C
    C -->|签名摘要| V[全新 verifier Docker]
    V --> R[Harbor reward / 结果文件]
```

现有 `controller/gating/grading/mapping/natural/usage/continuation/timeout_policy` 已冻结复制；media 使用从原模块抽取的严格 PTS 工具，移除了旧项目 import 和主机 FFmpeg 后备路径。原实验的 UI/PTY 控制进程及运行中会话没有复制或接管。

## 两层配置

Harbor `-a` 始终使用 `harbor_video.agent:VideoPipelineAgent`。不要直接改为内置 `claude-code`/`codex` agent 并期待动态门控自动工作：内置 agent 不负责这里的宿主逐题发布。

在 job JSON 的 agents 项中分别配置：

```json
{
  "import_path": "harbor_video.agent:VideoPipelineAgent",
  "model_name": "provider/exact-model-id",
  "skip_model_parsing": true,
  "kwargs": {
    "harness": "command",
    "driver_command": ["python", "/opt/my-harness/driver.py"],
    "effort": "max",
    "context_tokens": 1000000,
    "max_output_tokens": 128000,
    "checker_command": ["/absolute/host/path/checker-driver"],
    "grader_command": ["/absolute/host/path/grader-driver"]
  }
}
```

这是接入格式，不是一套已验证的真实模型配置。`driver_command` 在 agent 容器执行；checker/grader 在宿主私有空间执行。参数必须是 JSON 字符串数组，程序使用 shell quoting，不解释用户传入的 shell 代码。

把真实 harness、驱动及依赖安装进生成任务的 `environment/Dockerfile`；程序只会把公开观察和驱动请求传入容器。不同 harness 用不同镜像/命令，相同协议与模型配置可复用。模型最大上下文和最高单 agent 推理强度依赖具体产品、版本及通道：传参和响应回显只是合同校验，不证明上游真的接受或使用了这些设置。

通过 Harbor agent 环境变量配置（`--ae` / agent config `env`）传入 endpoint 和 key。不要将 key 放进 `driver_command`、task 文件或 Git；也不要复用本机旧实验凭据。驱动必须对原始日志中的认证头做脱敏。当前自定义 agent 不声明 Harbor 通用 `--base-url` capability，连接参数由驱动自己的环境变量解释。

真正启用网络时可在导出后用 Python 的 `generate_tasks(plan_path,out,network_mode="allowlist",allowed_hosts=["api.example.com"])`，或修改新任务 `task.toml` 的对应环境字段。`no-network` 是默认值。允许联网的域名及 Docker 后端对策略的支持，需要在目标机验证；这不是对宿主 checker/grader 进程的 egress 限制。

## 沙箱驱动文件协议 v1

控制器每次启动：

```text
<driver_command...> --request /workspace/input/q_NNNN.json --response /workspace/harness/q_NNNN.response.json
```

请求字段：

| 字段 | 含义 |
|---|---|
| `request_id` | 本次控制器调用的固定身份；重新读取响应时不变 |
| `resume_session_id` | 首题 null；后续必须恢复该原生 SID |
| `cache_task_id` | 一整条轨迹固定，AIHub 驱动必须传入每个物理 API 请求 |
| `session_state_path` | 示例驱动的会话文件位置；真实驱动也须把原生状态保存在同一个容器内 |
| `prompt`、`attachments` | 自然语言问题和此次允许公开的素材路径 |
| `image_output` | 细题必须写入的 PNG 绝对路径；粗题 null |
| `model`、`effort`、`context_tokens`、`max_output_tokens` | 显式配置，禁止静默降级 |
| `timeout_policy` | 初始 600 秒、最多一次 active-turn 提醒、120 秒宽限 |

不要把请求 envelope 本身作为模型提示词：SID、额度配置、计时及协议字段属于驱动控制信息。模型只应看到 `prompt`、允许素材与自己的既有工作。

响应至少包含：

```json
{
  "schema_version": 1,
  "request_id": "exact request id",
  "session_id": "actual native SID",
  "native_turn_id": "actual native turn id",
  "status": "completed",
  "text": "the untouched model answer",
  "terminal": true,
  "quiescent": true,
  "model": "provider/exact-model-id",
  "effort": "max",
  "context_tokens": 1000000,
  "max_output_tokens": 128000,
  "cache_task_id": "exact received value",
  "native_events": [{
    "type": "turn_terminal",
    "session_id": "actual native SID",
    "turn_id": "actual native turn id",
    "status": "completed",
    "quiescent": true,
    "native_receipt": {"retain": "the original product completion evidence here"}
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

示例的空 `physical_requests` 在真实运行会被记录为用量未知，不能据此记零成本。驱动负责从实际产品事件中生成 normalized `turn_terminal`，控制器验证其 SID/turn/status 一致。这个适配层是可信边界：本包不直接解析每种产品的私有日志，也不能通过一个自报 boolean 证明模型的真实行为。

### 超时与恢复

- 600 秒到期只能向当前活动 turn 投递一次非取消提醒：`Please finish your answer now based on what you have already seen.`。保存投递、原生 ACK、与原 active turn 的绑定及实际采用证据；普通下一轮排队不能冒充 active-turn steering。
- 120 秒宽限结束后才允许经过核验的停止，记录 native terminal 与 owned-work quiescence。要提交超时零分，响应须为 `status=task_failure`、`answer_text=""`、`reason=answer_timeout_after_reminder`，带完整 timeout_metadata 及 `reminder_admitted_to_active_turn=true`。
- 外层 780 秒是驱动传输的保护时间（600+120+60 清理余量）。它触发只会产生 pending，不能证明模型超时，也不会直接记零。
- 真实驱动尚未在本次验证：尤其需要逐产品验证提醒、同 SID、工具清理与媒体读取；不支持就返回 infrastructure_error/pending，不使用取消后重发替代。
- 每次发送前创建 started 记录。响应已落盘优先复用；若只有 started 且无法从同一沙箱取回响应，停止，不发送第二次。
- 已完成轨迹重入不会重答。中断后只有原沙箱与原生状态还在时才可能安全续跑；Harbor 默认在结束时删容器。新建 Harbor job 或新容器不是旧 SID 自动恢复方式，本包不提供跨机器/跨容器的自动恢复。
- 工程调试可将新 job 的 environment.delete 改为 false 来保留沙箱。恢复仍需核对真实原生状态，不能把 Harbor retry 当续答机制。生成的 job 已将 retry.max_retries 设为 0。

### checker 与 grader

辅助命令使用宿主绝对路径，接收同样的 `--request FILE --response FILE` 形式。

checker 请求仅包含 `answer_text` 与匿名 operations；输出 envelope 的 `result` 为原 `gating.validate_result` 接受的 judgments。正向判断必须有父回答原文的精确引用。checker 默认 180 秒。

grader 请求为 `{"case": {...}, "image_root": "/host/private/.../judge"}`，case 使用匿名 criterion ID。fine 的 input/reference/submitted 三图都必须由视觉评分器实际查看。输出 `result` 为原 `grading.validate_result` 接受的 criteria，credit 只能为 0、0.5、1，正向 coarse 需原文引用，fine 需 visual_support。默认每 case 300 秒。

辅助 envelope 另有 `physical_requests`，按 `operation_checker` 或 `final_grader` 分账。没有内置真实辅助模型，外部命令须自己冻结独立模型/推理强度，例如原实验采用的 Sol/high。本包不能替辅助服务验证模型身份。辅助失败保留 pending、不可自动重试；只在整段答题完成后生成一次不可变评分交换，避免前缀重导出导致评分重复或 ID 变化。

## 用量合同

每条物理请求必须包含稳定、唯一的本地 `physical_request_id`（上游没返回 ID 也需要）；另保存 `provider_request_id`、`served_model`、`service_tier`、`status`、`cache_ttl` 和原始 usage。规范字段如下：

```json
{
  "physical_request_id": "local-uuid",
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

input/output 为 inclusive，reasoning 是 output 的子集。缓存读写的供应商定义需要驱动正确归一化，不能直接假设每个通道一致。缺失一律 null；数值冲突保留原响应并停止核对，不凭猜测修账。所有 answer/reminder/工具触发/compaction 产生的请求都归同题 SUT；失败请求也要保留。

未知执行单独写 `unreported_attempts.json`，不会伪造“1 个物理请求”。有未知 SUT 执行时主总量和成本保持 null，已知小计在 known_totals。随后找到原物理请求可幂等记账并消除未知项，不能通过再次请求去补 usage。

## 还有什么未验证

本次只交付协议封装与无费用验证，不宣称真实模型已可开跑。目标机器仍要验证 Docker 构建/运行、独立 verifier、挂载和网络边界；每个真实 driver 还需验证产品版本、视频能力、同 SID、最大设置、超时提醒和原始 usage。所有这些都能在新的工作目录完成，不需要操作原实验。
