# Harbor 视频评测封装

这是独立于原实验的流程验证包。用 Harbor **0.28.0** 管理任务、沙箱、验证和结果目录；沿用原 `cross_agent_protocol` 的顺序出题、视频增量公开、操作门控和匿名评分逻辑。本次只运行合成数据和确定性脚本，没有调用受测模型、checker 或 grader 的 API。

**本机没有可连接的 Docker daemon。** 本地协议测试、真实 Harbor Python API 与配置检查的结果见 [验证记录](docs/VALIDATION.md)；Docker 沙箱完整运行留给下面的移机步骤。不能把本地 test double 的通过当成 Docker 隔离已验证。

## 在另一台机器测试

通过 GitHub 获取代码时，克隆此仓库后进入仓库目录，再执行下方的依赖安装和测试步骤。仓库为私有时，克隆机器需要具备对应 GitHub 访问权限。也可以使用下方的压缩包方式。

需要 Linux、Python 3.12/3.13、[uv](https://docs.astral.sh/uv/)、FFmpeg，以及 Docker Engine 和 Docker Compose 插件。代码、依赖版本和测试都在压缩包内；不需要旧项目、真实视频或 API key。首次安装依赖和构建 Docker 镜像需要联网。

```bash
sha256sum -c harbor-video-pipeline-0.1.0.tar.gz.sha256
tar -xzf harbor-video-pipeline-0.1.0.tar.gz
cd harbor-video-pipeline-0.1.0
```

```bash
# 在解压后的 harbor-video-pipeline 目录内
uv sync --frozen --extra dev
ffmpeg -version
docker version
docker compose version
```

若 FFmpeg 不在 PATH，可指定 `export FFMPEG=/absolute/path/to/ffmpeg`。不需要 ffprobe，不会探测原机器的私有路径。

先做不需要 Docker 的检查：

```bash
uv run --frozen pytest -q
uv run --frozen harbor-video smoke --backend local --out build/local-check --mode single
uv run --frozen harbor-video smoke --backend local --out build/local-chain --mode domain_chain
```

每次用一个新的输出目录。`local` 明确是未隔离的测试替身，只允许内置合成驱动，不能运行真实模型或任意命令。

再检查并启动 **真正的 Harbor Docker 流程**，仍然零模型调用：

```bash
uv run --frozen harbor-video prepare-smoke --out build/docker-check --mode single
uv run --frozen harbor-video validate --tasks build/docker-check/tasks
uv run --frozen harbor run --config build/docker-check/job.json --dry-run
uv run --frozen harbor run --config build/docker-check/job.json
```

最后一个命令才会启动容器。任务默认 `no-network`、并发 1、重复 1、重试 0；镜像构建拉取 Python/Pillow 不受运行期禁网设置替代。无需设置任何 API key。任务目录会生成 5 个独立视频 trial，每个 4 个题槽：3 次脚本回答、1 个门控零分。每个 trial 的 verifier reward 应为 `{"protocol_valid": 1.0}`，**不是 benchmark 准确率**。

五视频共用一个上下文的测试：

```bash
uv run --frozen harbor-video smoke --backend docker --out build/docker-chain --mode domain_chain
```

这次只有一个 trial、一个 SID、20 个题槽，预计 15 次脚本回答、5 个门控零分。跨视频尾段和同会话历史一起保留。

## 切换 harness 和 model

Harbor 的 agent 固定为 `harbor_video.agent:VideoPipelineAgent`，它是负责逐题推进的可信宿主控制器。**被测 harness** 通过 `--ak harness=...` 与 `driver_command` 切换；模型通过 Harbor 的 `-m` 或 job 中的 `model_name` 切换。

当前自带两个入口：`scripted` 使用内置脚本；`command` 使用 JSON 文件协议调用沙箱中的驱动。两者共用相同的会话与证据校验，`command` 默认也指向无费用示例。可先换一组确定性行为验证配置确实生效：

```bash
uv run --frozen harbor-video smoke --backend docker --out build/docker-omit \
  --harness command --model smoke/omit
```

`smoke/omit` 会漏掉两个细题操作点，每视频只答 2 个粗题、产生 2 个门控零分；`smoke/error` 注入服务错误，应该得到 pending，没有有效 reward。`smoke/perfect` 是脚本名，仍故意漏一个细题操作点，不代表满分。

接入真实 harness 时，需将其 CLI 和适配驱动安装进独立 Docker 镜像，并填写 `driver_command`、确切模型、effort、context/output 上限和独立 checker/grader 命令。详见 [驱动接口](docs/ADAPTER.md)。此包没有假定任意 Harbor 内置 agent 都支持原实验的逐题原生会话、视频输入或 active-turn 提醒；**本次未验证任何真实 harness/model 组合**。

## 导出真实数据的任务（只导出，不评测）

将原发布包 `benchmark_final/` 复制到测试机。它应包含 manifest、annotations、operation_map、视频及引用的 PNG。下面只读取数据并生成任务：

```bash
uv run --frozen harbor-video export \
  --dataset /absolute/path/to/benchmark_final \
  --out build/export-single --mode single
uv run --frozen harbor-video validate --tasks build/export-single/tasks
```

可用 `--domain DOMAIN`、`--video-id ID` 选范围；`--mode domain_chain` 要求每域完整 5 个视频，保持原顺序种子 20261107。完整发布集导出 100 个 single task 或 20 个 chain task，两种条件分开运行、分开统计。

真实数据没有默认启动命令或虚构评分器。导出后仍默认禁网；真正接入时明确设置 provider 的域名白名单。编译计划包含本机绝对数据路径，因此移动到另一台机器后重新 export，不要直接复用旧机器生成的 plan/job。

## 结果与成本数据

真正 Harbor trial 的目录约定如下：

- `agent/results.json`：已签名的公开摘要，以及 Harbor `AgentContext` 中的 SUT token/cost 汇总。
- `private-controller/`：宿主机私有的请求/原始响应、原生事件、同 SID 状态、不可变提交、匿名评分交换、`report.json` 和 `physical_requests.jsonl`。它不在 Harbor 默认 `/logs/agent` 挂载中。
- `verifier/`：`reward.json`、验证状态；pending 不写 reward。
- `artifacts/output/`：Harbor 收集的公开摘要（具体外层布局以 Harbor 版本为准）。

每个物理模型请求都应由驱动记录；输入、未缓存输入、缓存读/写、5m/1h 写入、输出、reasoning 子集、served model、request ID、service tier、原始 usage 和 cost 字段独立保留。未知为 null，不推断为 0。checker/grader 单列 role，不计入 SUT token 或成本；reasoning 不在 output 之外再次累加。合成脚本确实没有模型请求，才记为 0。

汇总整批时使用固定原始分母、先题目→视频→域，不能直接平均 Harbor 各 trial 的奖励：

```bash
uv run --frozen harbor-video collect --plan build/docker-check/plan/plan.json \
  --jobs build/docker-check/jobs --out build/collected.json
```

## 协议与隔离边界

一个 trial 对应一个原生会话；fine 只有在已提交 coarse 的操作检查通过后才公开。确定省略的 fine 保持固定分母并计零；服务错误、原生状态不确定、checker/grader 失败保持 pending。已有答复优先读已保存响应；未知调用不会重发。AIHub 的 `cache_task_id` 在同一轨迹保持固定，驱动须传到实际 API。

完整视频、未来题目、参考答案、操作映射与评分代码均不进入 agent Docker build context。独立 verifier 用每个 task 的私有密钥检查宿主摘要 HMAC；agent 只能看到签名，无法伪造完整摘要。Docker 沙箱的主机边界、允许联网目标和真实驱动能力仍需在测试机验证。

程序并未迁移或恢复旧实验 SID，未读旧 API key，未改旧实验文件，也未操作运行中的实验进程。封装源码出处和本地改动见 [vendor provenance](src/harbor_video/vendor/PROVENANCE.md)。

## 参考

- [Terminal-Bench：用 Harbor 运行](https://www.tbench.ai/run)
- [Harbor 0.28.0](https://pypi.org/project/harbor/0.28.0/)
- [自定义 Agent](https://docs.harborframework.com/agents/custom-agents)
- [任务配置](https://docs.harborframework.com/tasks/configuration)、[Artifacts](https://docs.harborframework.com/tasks/artifacts)、[Verifier](https://docs.harborframework.com/tasks/verifier)
