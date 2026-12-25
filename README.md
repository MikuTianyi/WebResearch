# WebResearch

**DSH 插件 0.1.7 · 实验性** · [安装 P2](#安装-p2) · [综合测试报告](docs/evaluation.md) · [架构说明](docs/architecture.md) · [MIT](LICENSE)

**WebResearch 用于补回常规抓取未能取得的网页正文。** 例如，AI 已经找到了正确的文档链接，但打开后只读到标题，或者表格里缺少浏览器加载后才出现的数据。插件会对同一个公开 HTTPS 网址再尝试静态读取，必要时用 Chromium 渲染页面。

在 DSH 中，插件只介入 `web_fetch`。它不会改写搜索词、改变 `web_search` 的结果或调整排名。项目评估的是同一网址能否读到原先缺失的信息，不衡量搜索质量或最终回答的准确率。

- **在 DeepSeek Harness（DSH）中**，继续使用原有的 `web_search` 和 `web_fetch`。插件接入读取环节，无需改变提示词。参见[接入 DSH](#接入-dsh)。
- **在命令行或 Python 中**，可以读取格式化正文，按关键词提取摘录，或从本地快照回查原文。参见[快速开始](#快速开始)和[独立使用](#独立使用)。

## 支持平台

当前支持 **Windows 和 Ubuntu**。macOS 暂不在支持范围内。

| 平台 | 静态读取（P1） | 浏览器补读（P2） |
| --- | --- | --- |
| Windows | 支持 | 通过 WSL2 调用名为 `Ubuntu` 的发行版 |
| Ubuntu | 支持 | 在本机 Linux 隔离环境中运行 |
| macOS | 未验证 | 暂不支持 |

仅运行 `uv sync` 即可使用 P1 和离线演示。需要动态渲染时，请另行[安装 P2](#安装-p2)，无需 Docker。安装脚本面向 x86_64 Ubuntu，其他 Linux 发行版未纳入持续集成验证。

## 能补回多少内容？

0.1.7 补充浏览器安装和环境检查，沿用 0.1.6 的补读策略。以下为此前版本的实测结果。

在 **0.1.6 的 8 个新站点**上，原生读取有 5 页未命中，插件补回其中 **1 页**。例如，[Tailwind CSS 的 Vite 安装页](https://tailwindcss.com/docs/installation/using-vite)原先只返回了部分内容，补读后能在正文中找到 `@tailwindcss/vite` 和 `npm run dev`。Three.js 文档原本就能找到两条线索，补读后消除了截断标记。NOAA 页面仍返回 HTTP 403。

每轮对照中，原生组和插件组使用相同的网址。表中箭头表示原生 → 启用插件。正文清洗后至少 250 字符，且包含两条预设线索才算命中。

| 版本与样本 | 正文命中 | 命中且无明确截断 | 原生未命中后补回 |
| --- | ---: | ---: | ---: |
| 0.1.6 · 8 个新站点 | 3/8 → 4/8 | 1/8 → 3/8 | 1/5 |
| 0.1.5 · 21 个历史样本 | 10/21 → 15/21 | 6/21 → 14/21 | 5/11 |

0.1.6 由付费模型 `deepseek-flash` 在两个独立的 DSH 会话中调用 `web_fetch`，每组每页一次。插件组使用[高质量策略](#切换补读策略)和高兼容浏览器。原先命中的 3 页均保留。两组各自并发执行，未统计逐页耗时。

0.1.5 的串行对照中，平均每页耗时从 0.75 秒增至 3.73 秒。两轮样本和执行方式不同，不能直接据此比较版本优劣。另有[四页定向验证](docs/evaluation.md)专门检查 0.1.6 对已知问题的改善，未计入新站点结果。

## 标准策略读取流程

```mermaid
flowchart LR
    A[DSH 原生 Fetch] -->|正文可用| R[返回正文]
    A -->|网络超时等可恢复错误| B[P1 静态读取]
    A -->|截断、空正文或动态空壳| B
    B -->|正文可用| R
    B -->|失败、不完整或未改善且允许继续| C[P2 浏览器渲染]
    C -->|正文可用| R
    C -->|补读失败| D[保留原生结果]
```

- **原生 Fetch** 取得可用正文时直接返回。遇到网络超时、部分服务错误、正文截断、空正文或特定加载提示时，插件会在剩余时间内尝试补读。
- **P1** 直接读取静态 HTML 或文本，适合正文已随页面返回的文章和文档。
- **P2** 用独立的 Chromium 渲染页面，等待动态数据加载，并将已加载的备选标签面板附在正文后。需要点击才向服务器取回的内容仍可能缺失。浏览器环境需要另行配置。

插件不会再次调用 DeepSeek Fetch。若补读失败或时间不足，插件返回原生调用的结果。原生阶段提前超时时，调用方可能只看到通用的中止错误。具体触发条件见[架构说明](docs/architecture.md)。

## 快速开始

准备 Python 3.11 或更高版本和 [uv](https://docs.astral.sh/uv/)。在仓库根目录执行以下命令。首次同步需要下载依赖，之后的示例可离线运行，无需 API 密钥或浏览器。

```sh
uv sync --locked
uv run --locked web-research demo --case release --out runs/release
uv run --locked web-research recall --run runs/release --snapshot s1 --block b1
```

最后一条命令会从演示归档中读出一段原文，其中包含“工具甲 3.1 的离线导出仅面向测试账号”。每次运行请为 `--out` 指定一个新目录。

## 安装 P2

可选。使用包含 `scripts/` 的源码目录，先完成上面的快速开始。仅安装插件压缩包或在 Windows 上运行 `playwright install` 无法准备 Linux 沙箱。以下命令在 **WSL2 的 Ubuntu 26.04.1 x86_64** 上验证过。安装时需联网，建议预留 1 GB 空间。

### 1. 准备 Ubuntu

原生 Ubuntu 用户直接进入下一步。Windows 用户先在 PowerShell 中运行 `wsl -l -v`。启动器使用名称为 `Ubuntu`、版本为 2 的发行版。尚未安装时参考 [微软 WSL 安装指南](https://learn.microsoft.com/windows/wsl/install)，在管理员终端执行 `wsl --install -d Ubuntu`，按提示重启并创建普通用户。用 `wsl -d Ubuntu` 进入该发行版。

### 2. 安装系统依赖

在 Ubuntu 终端执行。P2 使用系统的 `/usr/bin/python3`（3.12–3.14），与运行 WebResearch CLI 的虚拟环境相互独立。

```bash
/usr/bin/python3 --version
systemctl --user status --no-pager
sudo apt-get update
sudo apt-get install python3 ca-certificates ubuntu-keyring bubblewrap dbus-user-session \
  fonts-dejavu-core fonts-noto-cjk libglib2.0-0t64 libatk1.0-0t64 libatk-bridge2.0-0t64 \
  libdbus-1-3 libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxrandr2 \
  libgbm1 libexpat1 libxcb1 libxkbcommon0 libudev1 libasound2t64 libnspr4 libnss3
```

如果无法连接用户总线，请先按下方排错说明启用 systemd。仅系统包安装需要管理员权限。后续请以运行 P2 的普通用户操作。

### 3. 初始化浏览器

回到源码根目录，按平台任选一组。Windows 用户退出 WSL 终端，在项目所在的本机盘符下运行 PowerShell。

```powershell
.\scripts\setup-p2.ps1
.\scripts\setup-p2.ps1 -CheckOnly
```

原生 Ubuntu 用户在 Bash 中执行以下命令。Windows 用户也可在 Ubuntu 终端的源码根目录执行这组命令。

```bash
bash scripts/setup-p2.sh
bash scripts/setup-p2.sh --check
```

第一条命令将 Playwright 及其依赖安装到用户目录，下载匹配的 Chromium Headless Shell，并在隔离环境内执行一段修改网页正文的 JavaScript。验证成功后才启用新目录。重复执行或使用第二条命令只检查已有环境，不覆盖文件。检查成功会显示 `P2 OK: Chromium ...`，无需 API 密钥或访问外部网页。

<details>
<summary>手动安装方式（可选，适用于空目录）</summary>

完成第 2 步后，在 Ubuntu 中用 `sudo apt-get install python3-pip` 准备 pip。回到源码根目录，以普通用户在 Bash 中执行以下命令。已有 `p2` 时会停止，请先按下方说明备份。这里使用系统库，因此仍需创建空的依赖挂载目录。

```bash
(
  set -eu
  umask 077
  base="$HOME/.local/share/web-research/p2"
  mkdir -p "$(dirname "$base")"
  mkdir "$base"
  mkdir -p "$base"/{pylibs,browsers,deps/usr/lib/x86_64-linux-gnu}
  /usr/bin/python3 -m pip install --require-hashes --only-binary=:all: \
    --target "$base/pylibs" -r scripts/p2-requirements.txt
  PYTHONPATH="$base/pylibs" PLAYWRIGHT_BROWSERS_PATH="$base/browsers" \
    /usr/bin/python3 -P -S -B -m playwright install --only-shell chromium
  bash scripts/setup-p2.sh --check
)
```

P2 独立使用 `scripts/p2-requirements.txt` 固定的 Playwright 1.62.0。更新时需同时安装该版本对应的浏览器。

</details>

### 4. 验证真实补读

在运行 CLI 的系统上，从仓库根目录执行。第一条检查隔离与会话分离，第二条直接使用 P2 联网读取公开动态表格，跳过 P1。

```sh
uv run --locked python tests/smoke_isolation.py
uv run --locked web-research fetch https://datatables.net/examples/ajax/simple.html --reader p2 --p2-mode compat --out runs/p2-check
```

检查 `runs/p2-check/content.md` 中是否有表格数据，例如 `Tiger Nixon`、`Ashton Cox`。外部网页可能变化。此例启用高兼容模式，仅用于可信公开网页，详见[浏览器权限说明](#选择-p2-模式)。

### 目录结构与排错

Linux 运行目录为 `~/.local/share/web-research/p2/`。启动器只读挂载以下三个目录。它们必须属于当前 Linux 用户，路径不能经过符号链接。

```text
p2/
├── pylibs/                       # 沙箱内 /runtime
├── browsers/                     # 沙箱内 /browsers
└── deps/usr/lib/x86_64-linux-gnu/ # 沙箱内 /deps，系统库齐全时可为空
```

- **无法连接用户总线**。在 WSL 的 `/etc/wsl.conf` 中保留其他设置，在 `[boot]` 下设置 `systemd=true`。保存工作后，从 PowerShell 执行 `wsl --terminate Ubuntu` 并重新进入。参考 [WSL systemd 配置](https://learn.microsoft.com/windows/wsl/systemd)。
- **缺少库或下载失败**。检查系统依赖和到 PyPI、Playwright CDN 的连接。若缺少 NSS、NSPR 或 ALSA，脚本会从 Ubuntu 官方签名索引下载对应软件包，仅解压到用户目录。安装过程不修改系统 Python。可用 `/usr/bin/python3 -I -B scripts/check-p2.py` 在 Ubuntu 端单独检查。
- **已有目录不完整或需要升级**。先停止正在使用 P2 的任务，在 Ubuntu 中将整个 `p2` 目录改名备份，再运行安装命令。保留备份直到新环境通过检查。不要对安装脚本使用 `sudo`。
- **沙箱启动失败**。检查系统是否允许用户命名空间、Bubblewrap 和用户级 systemd。无法满足隔离要求时可继续使用 P1，请勿关闭 Chromium 沙箱或系统安全策略。

## 接入 DSH

当前插件适配 **DSH 0.3.0-rc.4**，需要 Node.js `^24.22.3 || >=26.13.1`。完成依赖同步后，在仓库根目录设置 Python 路径。

Windows（PowerShell）

```powershell
$env:WEBRESEARCH_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
```

Ubuntu（Bash）

```bash
export WEBRESEARCH_PYTHON="$PWD/.venv/bin/python"
```

在同一终端中构建并检查插件。

```sh
cd plugins/dsh
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm pack
cd ../..
```

1. 从同一终端启动 DSH，让它继承 `WEBRESEARCH_PYTHON`。若使用其他启动器，请在启动器中设置相同的 Python 绝对路径。
2. 用 DSH 插件管理器将 `plugins/dsh/dsh-webresearch-0.1.7.tgz` 安装到实际使用的 Profile。
3. 确认 `dsh-webresearch` 已启用，再让 DSH 用 `web_fetch` 读取一个公开网页。插件复用现有工具，无需安装 MCP Server 或额外配置 DeepSeek 密钥。

### 切换补读策略

在启动 DSH 的 PowerShell 窗口中任选一条命令，再从该窗口启动或重启 DSH。Ubuntu 的 Bash 可用 `export WEBRESEARCH_FETCH_MODE=quality` 或 `export WEBRESEARCH_FETCH_MODE=standard`。切换无需重装插件。未设置或填写其他值时使用标准策略。

```powershell
$env:WEBRESEARCH_FETCH_MODE = "standard"  # 日常阅读，减少额外请求
$env:WEBRESEARCH_FETCH_MODE = "quality"   # 额外检查短正文、动态表格和应用页面
```

两种策略都先调用原生 Fetch。“高质量”指更积极地检查正文是否完整。插件会对可疑页面比较原生正文、P1 和 P2，即使 P1 已有改善也可能继续尝试浏览器。这可能增加耗时和流量，无法保证保留全部信息。

补读策略与浏览器权限分别配置。`WEBRESEARCH_FETCH_MODE` 决定插件何时补读、如何选正文，`WEBRESEARCH_P2_MODE` 决定浏览器的网络与资源策略。开启高质量策略会沿用现有浏览器配置。仅在可信公开网页上使用下文的 `compat` 模式。

## 独立使用

以下 PowerShell 示例对同一篇 NumPy 文档执行两种操作。

```powershell
$url = "https://numpy.org/doc/stable/user/quickstart.html"
uv run --locked web-research fetch $url --out runs/body
uv run --locked web-research read $url --mode search --query "ndarray" --out runs/excerpts
```

| 目标 | 命令 | 查看结果 |
| --- | --- | --- |
| 获取整页正文 | `fetch` | 标准输出为包含 `title` 和 `content` 的 JSON，有正文时另存为 `content.md` |
| 提取相关段落 | `read --mode search` | 在 `report.md` 和 `evidence.json` 中查找摘录及来源编号 |
| 核对原文 | `recall` | 使用摘录中的快照和区块编号离线回读 |

独立的 `fetch` 默认从 P1 开始，适合上游已经尝试过 Fetch 的场景。关键词读取默认只走静态路径。要让工具先调用 DeepSeek Fetch，可设置 `DEEPSEEK_API_KEY` 并加上 `--fetch-first deepseek`。如果还没有网址，可设置 `BRAVE_SEARCH_API_KEY`，通过 Brave Search 查找候选页面。

```powershell
uv run --locked web-research fetch $url --fetch-first deepseek --out runs/upstream
uv run --locked web-research search "NumPy quickstart ndarray" --provider brave --out runs/search
```

使用外部服务会将网址或查询发送给对应提供商。请勿在命令或仓库文件中写入密钥。

### 选择 P2 模式

默认使用 `standard`。高兼容模式 `compat` 允许跨站 HTTPS 导航、网页自行发送 POST、临时 Cookie、WSS 和 Service Worker。它会加载更多第三方内容，可能产生额外流量和服务端操作。仅对可信的公开页面启用，不要传入含隐私信息或令牌的链接。两种模式均要求已配置 P2 环境。

```powershell
uv run --locked web-research fetch $url --p2-mode compat --out runs/auto-compat
uv run --locked web-research fetch $url --reader p1 --out runs/p1
uv run --locked web-research fetch $url --reader p2 --out runs/p2
uv run --locked web-research fetch $url --reader p2 --p2-mode compat --out runs/p2-compat
```

在启动 DSH 的 PowerShell 中设置 `$env:WEBRESEARCH_P2_MODE = "compat"` 即可选择高兼容模式。要切回标准浏览器模式，设置 `$env:WEBRESEARCH_P2_MODE = "standard"` 后重启 DSH。模型工具参数不能切换这一策略。插件仍先调用原生 Fetch，只有实际进入 P2 时才使用所选模式。

上述命令中第一条仍然先尝试静态读取。其余三条分别独立运行 P1、标准 P2 和高兼容 P2，便于对照。Python 可用 `NativeReader(compat=True)`。放宽资源限制并不保证加速，详见[架构说明](docs/architecture.md)。

## 运行边界

- P1 检查 robots.txt。P2 使用匿名会话，标准模式的主页面限同源导航。公开 HTTPS 脚本、样式、字体和数据请求可来自其他主机，这些主机能看到请求和出口 IP。遇到登录要求、明确访问限制或限流时停止。资源预算和访问限制可能导致正文不完整。
- 网页内容来自外部，可能包含不可信指令。接入程序应检查退出码和 `result.json` 中的状态。运行归档可能包含网页原文，请勿公开上传。

## 开发与验证

```sh
uv run --locked python -m pytest -q
uv run --locked ruff check src tests scripts plugins/dsh/worker.py plugins/dsh/test
uv run --locked python -m build --no-isolation
uv run --locked python tests/smoke_wheel.py dist
```

离线测试覆盖读取流程、证据回读及插件补读逻辑。评估真实网站时，应对照同一批网址，单独统计原生 Fetch 失败后找回有效正文的比例。HTTP 请求成功本身无法证明正文可用。

## 开发历史

公开仓库从已有的静态读取原型快照开始。早期原型在本地开发，后续代码变更按原作者和作者时间保留。为保护隐私，公开历史省略了文档草稿和原提交正文，定稿文档在最后统一加入。建议使用当前主分支构建，部分历史快照缺少打包所需的 README。

## 许可证

[MIT](LICENSE) © MikuTianyi
