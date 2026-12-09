# 验证记录（2026-12-07）

本次未调用任何模型 API，未读旧实验凭据、修改旧实验或启动旧实验 runner。实现位于原项目外的独立工作目录。

| 检查 | 结果 |
|---|---|
| Python 测试 | **110 passed，33 subtests passed，0 failed，0 skipped** |
| 原协议回归 | 包含 controller、chain、门控、匿名评分、严格 PTS 媒体的 65 项原测试 |
| 单视频完整本地流程 | 5 trial，20 题槽，15 回答，5 门控零分；全部已评分 |
| 五视频连续本地流程 | 1 trial、同一 SID；20 题槽，15 回答，5 门控零分；HMAC 摘要验证通过 |
| 恢复 | 已完成不重发；保存响应可恢复；图像下载中断后利用原响应恢复 |
| 故障 | 基础设施错误保持 pending；不给后续题目伪造零分 |
| 用量 | SUT/aux 分账、unknown→known 幂等恢复、不重复计 reasoning、数值校验通过 |
| 隔离相关结构检查 | build context 无私有数据；controller 不在 agent 日志挂载；摘要被篡改时验签失败 |
| 真实 Harbor API | BaseAgent 集成和 Task/JobConfig 解析通过，使用官方 harbor==0.28.0 |
| 原生 `harbor run --dry-run` | **未通过环境预检**：Docker daemon 不可连接。没有启动容器或模型 |
| 实际 Docker 生命周期 | **未运行、未验证**，需要目标机器执行 README 命令 |
| 真实发布包只读兼容 | single 100 task / domain_chain 20 task；100 视频、20 域；每条件 1075 题（627 coarse +448 fine），媒体路径均存在 |
| 真实 harness / model | **未评测、未做原生能力验收** |

完整测试使用 Python 3.13.12、Harbor 0.28.0、Pillow 12.3.0；本地 FFmpeg 为 7.0.2，通过显式 FFMPEG 环境变量选择。运行期工具环境放在新建临时目录，未全局安装或升级旧实验依赖。Dockerfile 的 Pillow 与验证版本相同。

本地 smoke 的执行器是明示的 LocalSandbox **测试替身**，不具备 OS 隔离能力；它只能调用内置确定性脚本。测试通过表明协议和 I/O 合同连通，不代表真实容器、原生模型或网络隔离已经通过验收。

原生 dry-run 在启动容器前仍检查 Docker daemon；本机的失败不能写成“Harbor dry-run 全部通过”。数据编译和 Harbor schema 验证则已实际执行并通过。

证据：[机器可读摘要](validation/results.json)、[JUnit 测试结果](validation/tests.xml)、[原生 dry-run 输出](validation/harbor-dry-run.log)。这些文件只记录验证摘要；不包含真实 benchmark 问题、参考答案、API key 或旧实验运行数据。

## 移机通过标准

1. `uv sync --frozen --extra dev` 完成，`docker version` 同时显示 Client/Server，Compose 可用。
2. `pytest -q` 通过；本地 single/chain smoke 的 `all_verified` 都为 true。
3. 真正 Harbor Docker smoke 完成。每个独立 verifier 的 reward 是 `protocol_valid=1`，不是模型准确率。
4. `smoke/omit` 改变门控行为；`smoke/error` 产生 pending，verifier 不输出有效 reward。
5. 查看 trial 的 private-controller、agent、verifier 与 artifacts，确认私有 plan/reference 未进入 SUT。

容器 smoke 出错时保留 Harbor 的 exception、agent/stdout、verifier/status 和任务配置即可排查；不要启动真实模型来验证基础流程。
