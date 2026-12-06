# 把自托管知识库接进 Claude Code：一次踩了七个坑的 MCP 接入实录

> 本文记录 DeepRAG 的 MCP server 从 v0.3.0 到 v0.3.1 的修复过程。v0.3.0 在开发机上三工具全通，发布说明写得漂漂亮亮；拿到干净环境和 Docker 部署下一测，新用户会在第一步就卡死。下面每个坑都有现象、定位、修法和实测数字。

## 背景

DeepRAG 是一个带纠错闭环的 RAG 系统（CRAG：检索 → 证据评估 → 生成 → 校验，证据不足会自动改写查询重检索）。v0.3.0 把它包装成 MCP server，Claude Code / Cursor 可以直接调三个工具：

- `kb_list`：列出可见知识库
- `kb_search`：混合检索 + 重排，返回片段，不调 LLM
- `kb_ask`：完整 CRAG 问答，答案带引用和校验标记

传输用 stdio：客户端把 server 当子进程拉起，stdin / stdout 走 JSON-RPC。听起来很简单，坑都在"我机器上是好的"之外。

## 坑 1：干净机器上装完就崩

**现象**：按 v0.3.0 的文档执行 `pip install -e ".[mcp]"`，启动 `deeprag-mcp` 直接 `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`。

**定位**：依赖声明是 `mcp>=1.2.0`，没有上限。开发机早就装了 1.28，一切正常；干净环境解析到 mcp 2.x，而 2.x 删掉了 `mcp.server.fastmcp`（改名为 `MCPServer`，API 也变了）。

**修法**：`mcp>=1.2.0,<2`。

**教训**：无上限的依赖等于把兼容性测试外包给上游。对照验证很直接——用已发布的 v0.3.0 tag 在隔离环境里装一遍，必崩。

## 坑 2：`uv tool install` 不装 extras

**现象**：`uv tool install "git+…"` 装完，`deeprag-mcp` 入口在，但环境里根本没有 `mcp` 包。

**定位**：uv 默认不装 extras。

**修法**：命令写成 `uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v0.3.1"`。

这条是先写了文档、再实测文档才发现的——**文档里的命令必须原样跑一遍**。

## 坑 3：令牌 24 小时过期

v0.3.0 让用户把登录 JWT 填进客户端配置，而登录 JWT 只活 24 小时。照文档配好，第二天必然 `auth_error`。取令牌的体验也差：只能从浏览器 localStorage 里抠，或者 curl。

**修法**：Web 端加一个「MCP 接入」面板，签发长效接入令牌（默认 90 天）：

- **单活可吊销**：库里只存 sha256 指纹，重新生成即覆盖，旧令牌立即失效
- **最小权限**：令牌带 `typ=mcp` 声明，REST API 一律拒收——泄露了也只能检索，没有改密码、删知识库这类写路径
- 面板按部署方式直接给出带令牌的完整配置，一键复制

## 坑 4：找不到配置，却报"令牌无效"

**现象**：用 uv 装的非 editable 包，从一个无关目录启动，`kb_list` 返回 `auth_error: DEEPRAG_MCP_TOKEN 未配置或无效`。令牌明明是对的。

**定位**：配置文件靠两处巧合定位——pydantic 的 `env_file=".env"` 相对当前目录；各模块的 `load_dotenv()` 从调用方文件所在目录往上找。editable 安装时源码就在仓库里，恰好能找到 `.env`；非 editable 安装时源码在 site-packages 下面，往上永远找不到。没有 `.env` 就没有验签密钥，验签必败，而错误信息把锅甩给了令牌。

**修法**：用 `DEEPRAG_ENV_FILE=/abs/path/to/DeepRAG/.env` 显式指定，文件里的相对路径以该文件所在目录为基准；找不到配置时，错误直接指向真因。

**教训**：错误信息要指向原因而不是症状。"令牌无效"会让用户去重新生成令牌，白折腾。

## 坑 5：不报错，但答案变差了

这是最隐蔽的一个。

**现象**：Docker 全栈部署的用户，按文档在宿主机上跑 MCP 去连它。三工具全部"成功"，`kb_ask` 还返回 `kb_grounded`。

**定位**：进程内探针显示，5 条命中的父块上下文全是空的。文档对象存在容器卷里，宿主机进程读不到；而读取失败的 `except` 直接返回空串——**静默降级**。父子分块（child 命中、parent 提供上下文）是这套系统的小到大策略，父块丢了，模型看到的上下文就少了一大截，但没有任何报错。

**修法**：

- MCP 改在容器内运行：镜像自带 `mcp` extra，`docker compose … run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp`，配置和对象存储沿用 api 服务的定义，宿主机不需要 Python
- 读取失败从静默改为告警
- `kb_search` 的每条结果带上 `parent_chars`（可用父块上下文的字符数），全是 0 就是这个症状

**教训**：降级必须可见。要么报错，要么至少在返回值里留下痕迹。

## 坑 6：首次调用空转一分钟

**现象**：首次 `kb_ask` 跑了 84.5 秒，文档写的是"10-30s"。

**定位**：看 server 日志的时间戳，从工具被调用到图的入口节点开始执行，中间空了 56 秒；之后首次 LLM 调用前又空了 10 秒。这段时间是 `langgraph` / `langchain` 这条重依赖链在**事件循环线程里首次 import**。同一台机器上，循环启动之前同步导入这条链要 12 秒；而在已经跑起来的 server 里，它花了 56 秒。

**取舍**：全部放进启动阶段？Windows 宿主机上要多花约 20 秒，`initialize` 可能撞上 MCP 客户端的启动超时。不预热？首次调用要等一分钟以上。

**修法**：启动前起一个后台线程预热，`kb_ask` 需要时等它——等待发生在工作线程，事件循环不被阻塞，`kb_list` / `kb_search` 照常并发。

**实测**：首次 84.5s → 15.7s，稳态 8.3s（Linux 容器里预热只要约 5 秒，首次调用就是 8 秒级）。

## 坑 7：一行 import 遮蔽了变量

```python
mcp = FastMCP("deeprag", ...)

def main():
    import mcp.server.stdio  # 想提前加载传输层
    mcp.run()                # AttributeError: module 'mcp' has no attribute 'run'
```

`import mcp.server.stdio` 在函数作用域里把名字 `mcp` 重新绑定到了 SDK 包，模块级的 FastMCP 实例被遮蔽。单测不覆盖 `main()`，所以只有真实启动才暴露——容器内 e2e 一跑就炸。

**修法**：改成 `from mcp.server import stdio as _stdio`，并加了一条 AST 静态检查防复发。

## 彩蛋：Windows 上 numpy 会让 stdio server 永久挂死

v0.3.0 调试时遇到的：numpy 这类 C 扩展如果在 stdio 的 anyio 事件循环跑起来之后才首次 import，Windows 上会无限期卡在 `multiarray.pyd` 的加载里。用 py-spy 连续 dump，每次都停在同一行。循环启动之前同步导入则只要两三秒。所以 server 的 `main()` 里有一段"预热 import"。

## 可复用的三条经验

1. **stdio 下 stdout 是协议通道**。任何 `print` 或日志写到 stdout，客户端就会刷 `Failed to parse JSONRPC message`。日志一律改道 stderr。
2. **写一个自检脚本**。`scripts/test_mcp_stdio.py` 用官方 SDK 的 stdio 客户端把三工具跑一遍，失败时打印原因、已知故障的修法和 server 日志尾部。上面七个坑里，它现在能直接指出三个（mcp 版本不对、镜像太旧、父块读不到）。用户报"接不上"时，先让他跑这个。
3. **用隔离的 compose 项目做 e2e**。`docker compose -p deeprag-e2e` 加端口覆盖，独立卷，不碰宿主机上的开发服务。坑 1、5、7 都是它抓出来的；本机能跑通的原因，恰恰是本机不干净。

## 接入方式（v0.3.1）

1. 网页左下角「MCP 接入」面板生成令牌
2. 复制面板给的配置（Docker 全栈 / 宿主机两套）
3. 重启客户端

项目：https://github.com/wzxsdf/DeepRAG ，本版说明见 [v0.3.1 Release](https://github.com/wzxsdf/DeepRAG/releases/tag/v0.3.1)。

> 诚实声明：以上实测均在 Windows + Docker Desktop 上完成，macOS / Linux 宿主机未覆盖；延迟数字来自单一 LLM 端点，换端点会有差异。
