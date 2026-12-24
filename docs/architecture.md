# WebResearch 架构与运行方式

WebResearch 为已有网页链接补读正文。接入 DeepSeek Harness（DSH）时，用户仍调用原有的 `web_fetch`。链接发现由 `web_search` 完成，插件只处理读取环节。

## 一次网页读取

```mermaid
flowchart TD
    A[DSH web_fetch] --> B{原生结果}
    B -->|正常或不可恢复| C[保留原结果]
    B -->|网络超时等可恢复错误| D[P1 静态 HTTPS 读取]
    B -->|截断、空正文或动态空壳| D
    D -->|正文可用| E[交由 DSH 校验和封装]
    D -->|失败、不完整或未改善且允许继续| F[P2 隔离 Chromium 渲染]
    D -->|访问受限或预算耗尽| C
    F -->|正文可用| E
    F -->|无可用正文| C
```

1. **原生 Fetch**。插件通过 `tools/execute` 包装调用。网络超时、部分服务端错误、空正文和特定加载占位文本可以触发补读。用户取消、认证失败、明确拒绝或限流时保留原结果。原生阶段默认最多 10 秒，补读共享工具的总时限，剩余不足 500 毫秒时跳过。
2. **P1 静态读取**。插件启动隔离模式的 Python 子进程，交给 `CascadeReader` 读取公开 HTTPS 页面。P1 检查 robots.txt 并从静态内容提取正文。P1 因 robots.txt 跳过时，P2 仍可单独尝试。站点要求认证、明确限制访问或限流时停止。
3. **P2 标准模式**。在独立环境中匿名打开目标页，主文档允许同源重定向和成功响应后的同源页面跳转。子资源允许跨源 HTTPS 脚本、样式、字体及 XHR/Fetch 数据请求。每个新主机均由沙箱外的代理校验全部 DNS 地址并固定公网连接目标，端口限 443。每次访问最多 8 个额外主机、55 次请求、20 条代理连接，合计传输上限 12 MiB。仅允许 GET，移除 Cookie、认证和来源页请求头，不使用个人浏览器配置。网页脚本仍可将数据放入公开请求，勿提交含隐私参数的网址。Windows 使用 WSL 的 Ubuntu 发行版，需要单独配置 Linux 隔离环境和 Chromium。仅安装 Python 包无法启用完整 P2。

**P2 高兼容模式**（`compat`）使用 Chromium 自身的请求栈，不逐条拦截网页资源。仅对可信的公开网址按需启用。页面可向第三方发出请求，包括可能改变服务端状态的 POST，请求可能携带本次临时会话的 Cookie 或来源信息。允许跨站 HTTPS 导航、WSS 和 Service Worker。正常的浏览器同源与证书检查仍生效。不会导入个人浏览器资料，不复用会话，不主动提交表单或保存下载。

兼容模式继续使用独立文件系统和网络命名空间。公网代理仅转发至通过地址校验的 443 端口，最多 64 个额外主机、160 条代理连接、64 MiB 双向流量。CPU 配额从 150% 调整为 300%，内存上限从 1.5 GiB 调整为 3 GiB。单页仍受调用方剩余时间和 30 秒上限约束。`usage.browser.compat` 标记模式，兼容模式的请求数字来自页面事件，不能用来推断所有后台请求或拦截数。

P2 等待可见文本稳定和 XHR/Fetch 短暂空闲，等待时间受总预算限制。对已有的标签内容，按 ARIA 关联、选中项与面板顺序、单选按钮与代码块的对应关系识别。备选内容去重后附在正文末尾，以 `[Tab: 标签名]` 标明来源。最多追加 24 个面板、60,000 个面板文本字符，整页上限仍为 360,000 字符。统计中的 `usage.browser.panels` 表示追加的面板数。不会点击标签触发新请求，尚未加载到 DOM 的内容可能缺失。

可恢复的错误、空正文、动态空壳及截断响应都先走 P1。截断依据为原生读取器的截断标记或内容超过 DSH 默认的 200,000 字符输入上限。触发不受估算正文长度限制。插件在 DSH 转换 Markdown 前运行，无法识别所有只在最终展示时发生的截断。

补读结果交回 DSH 作为外部网页内容处理。插件不重复调用 DeepSeek API，也不要求另行配置 API Key。评估补读效果时，应核对原生失败的同一 URL 是否得到有效正文，单看 HTTP 状态码无法判断。

标准策略下，对于已有非空正文的截断页，候选须完整、至少 200 字符且达到原长度的 1.5 倍，并覆盖至少一半的原词汇和部分开头词汇。这些条件用于决定是否替换，无法保证所有原始事实都保留。P1 失败或不完整时，Python 读取器按剩余预算尝试 P2。若 P1 返回完整结果，插件比较后发现仍是空壳或无改善，会在剩余时间内单独调用一次 P2。候选未通过时保留原结果。

插件在比较正文时跳过 HTML 注释和未闭合的标签，识别引号内的尖括号，避免把截断的属性值当成页面正文。调试日志中的 `overlap` 和 `anchors` 分别给出命中的词汇数和开头词汇数，不包含词汇本身。

### 高质量策略

宿主在加载插件时读取 `WEBRESEARCH_FETCH_MODE`，仅 `quality` 启用高质量策略。它额外检查少于 400 字符的可见正文，以及带脚本且包含表格、网格或常见应用挂载点的 HTML。已有的访问限制、取消信号、总时限和 P2 权限配置仍然生效。

对已有正文的升级尝试，候选须无截断标记、至少 200 字符、达到原长度的 80%，且至少新增两个不同词。保留开头词汇检查。达到原长度 1.5 倍时至少覆盖原词汇的 50%，其余候选需增加不同词的总数，并覆盖至少 70% 的原词汇，若比原文短则需覆盖至少 85%。词汇按连续字母或数字统计，对没有空格分词的语言判断可能不准。

若 P1 已通过比较且预算允许，会继续尝试 P2。P2 必须同时通过与原生正文、P1 正文的比较才能替换 P1。浏览器失败时仍可交付已通过的 P1。原生失败或仅返回空壳时仍走原有顺序补读，不强制启动浏览器。

### 排查补读路径

在启动 DSH 前设置 PowerShell 变量 `$env:WEBRESEARCH_TRACE = "1"`，从启动进程的标准错误查看 `[webresearch]` 记录。默认关闭，不记录网址、凭据或正文。

- `pass` 表示不补读，`cascade` 和 `upgrade` 均先走 P1，后者还会对照原生正文。`quality` 表示高质量策略介入，`p1_accepted` 表示已有可用的 P1 候选，准备比较 P2。出现 `p1_no_gain` 或 `p1_shell` 后的 `browser` 表示追加 P2。
- `p1:start` 和 `p2:start` 表示进入相应读取器。`received` 只说明读取器返回了页面。阶段时间从启动 Python 子进程前开始累计。
- `static-v1` 或 `native-dom-v1` 表示采用的补读来源，`preserved_*` 表示保留原结果，后缀说明原因。插件层时间从原生调用前开始累计。

## 命令行与 Python

| 入口 | 用途 |
| --- | --- |
| `fetch URL --out DIR` | 返回标题和 Markdown 正文，默认按 P1、P2 顺序尝试 |
| `read URL --mode search --query 关键词 --out DIR` | 在指定页面提取与查询相关的证据 |
| `search` | 通过显式配置的搜索服务发现链接 |
| `recall` | 从本地归档按快照和区块编号回读证据 |

独立命令行可加 `--fetch-first deepseek` 将公开 URL 先交给 DeepSeek Fetch，需要自行配置凭据。Python 调用方通过 `Service` 注入读取器，使用 `CascadeReader()` 启用 P1 和 P2。正文模式按页面内容判断是否继续，证据模式还会检查目标字段和摘录。

### 离线示例

在仓库根目录使用 Python 3.11 或更高版本和 uv。首次同步需要下载依赖。每次演示请使用新的输出目录，归档可能含网页内容，应保留在本地。

```sh
uv sync --locked
uv run --locked web-research demo --case release --out runs/demo-release
uv run --locked web-research recall --run runs/demo-release --snapshot s1 --block b1
uv run --locked python -m pytest -q
```

### 构建 DSH 插件

当前适配 DSH 0.3.0-rc.4，Node.js 版本范围为 `^24.22.3 || >=26.13.1`。完成上述同步后，在 PowerShell 中执行以下命令。

```powershell
$env:WEBRESEARCH_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
Set-Location plugins/dsh
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm pack
```

通过 DSH 插件管理器将生成的 `.tgz` 安装到目标 Profile。启动 DSH 的进程需要继承 `WEBRESEARCH_PYTHON`，其值为已安装 WebResearch 的 Python 可执行文件绝对路径。上面的设置只对当前终端及子进程生效。
