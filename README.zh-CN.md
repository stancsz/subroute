<p align="center"><img src="site/assets/subroute-mark.svg" alt="Subroute 本地模型网关" width="420"></p>

# Subroute

[English](README.md) · [产品定位与成熟度](docs/market-position.md) · [可选客户端工具](clients/README.md)

Subroute 早期选择器曾把 `gpt-6-luna` 显示为 `catalog-openai/gpt-6-luna`；研究记录若使用这个网关自造名称，就无法直接与供应商目录对应。Subroute 为开发者和研究者提供一个本地入口，按供应商原始模型 ID 路由、去重模型目录，并检查每条路由实际返回了什么。

## Subroute 解决什么问题

模型比较只有在记录中能确认实际运行的模型时才有意义。网关别名、重复目录项和被改写的响应名称，会让不同客户端的结果难以比较，也难以重跑。把订阅和 API 供应商分别配置到每个编程客户端，还会带来新的配置漂移。

Subroute 把这些路由放进一个本地 LiteLLM 网关。选择器和 `GET /v1/models` 显示供应商的原始模型 ID；推理强度与模型名分开；供应商返回模型 ID 时，网关会保留它。刷新供应商目录并对路由发送一次小请求，可以区分“目录中列出”与“实际成功响应”。

## 工作方式

```mermaid
flowchart LR
    client["编程客户端或研究脚本"] -->|"model = gpt-6-luna"| gateway["本机 Subroute 网关"]
    gateway -->|"供应商原始 ID"| provider["订阅、API 或本地模型"]
    provider -->|"响应模型 ID、结果或错误"| gateway
    gateway -->|"请求与结果"| record["探测报告"]
```

- **身份准确：** 选择供应商列出的原始 ID，不把推理强度或速度编码进自造模型名。
- **一个入口：** 兼容客户端可使用 Chat Completions、Responses 和 Anthropic Messages。
- **可用目录：** 刷新供应商列表、排序并去重；遇到供应商归属不明确的 ID 时拒绝注册。
- **每条路由有证据：** 探测指定 ID，并记录状态码、响应 ID 和供应商错误，不保存生成的回答文本。
- **路由选择清晰：** `default` 跟随已保存的选择；`auto` 使用配置好的回退链。要做受控比较时，请显式指定模型 ID。

## 启动本地网关

需要 Docker Compose v2，以及所用路由对应的供应商凭据。Codex 订阅目录读取 `~/.codex/auth.json`。其他 API 模型使用 Compose 环境中配置的凭据。Antigravity 订阅桥接服务是可选项。默认监听地址是 `127.0.0.1`，请让服务只供本机访问。

在仓库根目录运行：

```powershell
docker compose up -d --build gateway

Invoke-RestMethod http://127.0.0.1:4000/health/readiness
```

网关就绪时会返回 `status: healthy` 和 `db: connected`。

刷新模型目录并查看当前账号可用的精确 ID：

```powershell
$catalog = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:4000/api/model-catalog/refresh
$catalog.openai.models

$models = Invoke-RestMethod http://127.0.0.1:4000/v1/models
$models.data | Select-Object -ExpandProperty id
```

在 [http://127.0.0.1:4000/control/](http://127.0.0.1:4000/control/) 使用模型选择器。OpenAI 兼容客户端的 Base URL 设为 `http://127.0.0.1:4000/v1`。Anthropic Messages 客户端的 Base URL 设为 `http://127.0.0.1:4000`。

## 使用固定模型 ID 发送请求

从刚刚刷新的 `/v1/models` 中选一个 ID，例如：

```powershell
$body = @{
  model = "gpt-6-luna"
  messages = @(@{ role = "user"; content = "Reply with OK." })
} | ConvertTo-Json -Depth 5

$response = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:4000/v1/chat/completions -ContentType "application/json" -Body $body
$response.model
```

供应商返回模型 ID 时，响应字段会保留该 ID。2026-11-30 对 `gpt-6-luna` 的探测返回了 `gpt-6-luna`。请分别记录所选模型 ID 和 `reasoning_effort`；研究需要固定模型时，显式指定 ID，不要依赖可能变化的 `default`。

## 探测模型路由

对单个模型发送一次小请求：

```powershell
uv run python scripts/probe_models.py --output docs/reports/model-probes.json --model gpt-6-luna
```

脚本会先刷新目录，并检查选择器与 `/v1/models` 是否包含相同且唯一的 ID。重复添加 `--model` 可限定探测范围。探测 MiMo 语音识别和声音克隆时，通过 `--sample-wav` 提供一段较短的合成 WAV。报告记录请求和返回的 ID、HTTP 状态、最小输出检查及供应商错误，不保存生成的回答文本。

运行探测命令需要安装 `uv`。要使用可选的 Antigravity 订阅适配器，请运行 `docker compose --profile antigravity up -d antigravity`。如需独立的本地 staging 数据库和路由状态，请查看[共享 PostgreSQL 操作说明](docs/operations/shared-postgres.md)。

### 已观测快照

2026-11-30 的本机探测目录包含 49 个唯一模型 ID；46 项探测通过，另外 3 项供应商或桥接错误详见[完整报告](docs/reports/model-probes-2026-11-30.json)。目录中的 6 个 Sol/Astra ID 全部返回 HTTP 200，且响应 ID 与请求 ID 完全一致；见[新增模型探测记录](docs/reports/model-probes-2026-11-30-sol-astra.json)。

这些探测只检查路由是否可用，不是模型质量、成本、性能或独立兼容性基准。例如，报告记录了 `mimo-v2.6-pro-ultraspeed` 被上游判为不支持、`gemini-4-carbon-high` 超时，以及 Antigravity 桥接因 `gpt-oss-120b-medium` 返回多轮结果而拒绝该响应。开展研究时应保留这些失败记录。

## 供应商与限制

Subroute 维护 Codex 和 Antigravity 订阅适配器。API 和本地供应商通过 LiteLLM 的 `model_list` 配置，见[config/litellm.yaml](config/litellm.yaml)。LiteLLM 负责标准供应商协议、重试、回退和用量报告。Antigravity CLI 桥接会缓冲输出，也不会提供独立的响应模型 ID。

Subroute 目前是面向单一操作者的自托管 Beta。项目尚未验证多个独立部署之间的广泛兼容性，也没有受控的质量、成本、可靠性、安全或隐私结论。当前证据和待验证事项见[产品定位与成熟度](docs/market-position.md)。

## 反馈

请在 [GitHub Issues](https://github.com/stancsz/subroute/issues) 提交可复现的问题，并注明 Subroute revision、接口、精确请求模型 ID、返回模型 ID、UTC 时间和脱敏后的探测记录。分享日志前，请移除凭据、私有提示词、用户数据和音频。
