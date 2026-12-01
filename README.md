# Colab ComfyUI 控制台 (`colab-comfyui` v0.2.2)

一个面向 **Antigravity** 的插件（MCP Server + MCP App 控制台 + Agent Skill），用于在 **Google Colab + Google Drive** 上监控算力额度、管理活跃实例并编排 **ComfyUI**（支持 MiniMax-H3 等大模型）无头队列与自动开关机。

## 核心功能

- **算力额度与活跃设备监控**：实时展示 Colab Compute Units（CU）余额、消耗速率（CU/hr）与当前活跃 GPU/CPU 运行时列表，支持单个实例关闭或一键释放全部实例。
- **异步轮询与进度反馈**：后端采用后台轮询线程池与快速快照响应，前端按钮、状态徽章与 Toast 均配备等待进度转圈与乐观状态更新，操作不卡顿。
- **双端登录与存储状态自检**：支持面板内 OAuth 登录、退出登录与切换账号，同时检测 Google Drive 存储挂载状态，未登录或未连接时给出明确引导。
- **桌面与面板内通知**：实例申请成功或任务状态变更时，提供 Windows 桌面通知、提示音及面板内提示。
- **ComfyUI 无头队列与自动开关机**：支持配置空闲自动关机超时（`idle_timeout`），提交并跟踪 ComfyUI 生成任务，防止闲置浪费 CU。
- **内置 `colab-comfyui-runner` Skill**：提供 5 阶段 SOP 与 CU 防浪费门禁规范，包含 Hugging Face 模型体积查询、下载 Notebook 与 ComfyUI 部署 Notebook 生成脚本。

## 目录结构

```text
colab-comfyui-plugin/
├── plugin.json                         # Antigravity 插件清单 (v0.2.2)
├── mcp_config.json                     # MCP Server 启动配置
├── assets/
│   └── logo.svg                        # 插件图标
├── server/
│   └── server.py                       # FastMCP 后端服务与异步轮询器
├── ui/
│   ├── build.mjs                       # 前端打包脚本（内联资源至单文件 HTML）
│   ├── package.json
│   ├── assets/web/                     # 面板 WebP 插画资源
│   ├── src/                            # TypeScript / HTML / CSS 源码
│   └── dist/dashboard.html             # 编译后的 MCP App 面板
└── skills/
    └── colab-comfyui-runner/           # Agent Skill（SOP、脚本与模型清单模板）
```

## 安装与配置说明

1. **Python 运行环境**：准备 Python 3.12+ 虚拟环境，并安装以下依赖：
   ```bash
   pip install "mcp<2" google-colab-cli pillow
   ```
2. **调整 `mcp_config.json`**：根据本机虚拟环境位置，修改 `mcp_config.json` 中的 `command` 为你自己的 Python 解释器路径：
   ```json
   {
     "mcpServers": {
       "colab-comfyui-server": {
         "command": "<your-venv-path>/Scripts/python.exe",
         "args": ["${PLUGIN_ROOT}/server/server.py", "--data_dir=${PLUGIN_DATA}"]
       }
     }
   }
   ```
   > 若 `colab.exe`、输出目录或模型清单模板不在默认路径，请同步按本机环境调整。
3. **前端重新构建（可选）**：仓库已包含预编译的 `ui/dist/dashboard.html`；如需修改前端源码并重新构建：
   ```bash
   cd ui
   npm install
   npm run build
   ```
4. **安装插件**：将本目录放入 Antigravity 插件目录（例如 `~/.gemini/config/plugins/colab-comfyui/`）并刷新 MCP 服务，即可在插件面板中打开 **Colab ComfyUI 控制台**。
