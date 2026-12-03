# 向量模型选型与双机异地组网指南

> 一句话结论：**本系统 `工具/config.json` 已内置 `"embed_dimensions": "auto"`**。不管你选下面哪一档，换模型**完全不用改代码**，改两行配置再跑一次 `build-index.py` 即可生效。

---

## 一、四档检索方案怎么选？（按你的电脑配置对号入座）

| 档位 | 适合谁 | 要装 Ollama 吗 | 内存占用 | `工具/config.json` 关键配置 | 特点 |
|---|---|---|---|---|---|
| **档位 0：纯本地零依赖**（最推荐新手先跑通） | 想 3 分钟先体验、内存紧张、不想装额外软件 | **不用** | 0 MB | `"ollama_url": ""` | 仅靠本地 SQLite FTS5 + 可选 `jieba` 分词 + 双链扩散，毫秒级响应，完全够日常用 |
| **档位 1：本机轻量语义版** | 8GB～16GB 内存的 Mac 或 Windows 笔记本 | 需要（本机） | ~0.6 GB～1.2 GB | `"ollama_url": "http://127.0.0.1:11434"`<br>`"embed_model": "qwen3-embedding:0.6b"`（或 `"bge-m3"`） | 既懂字面又懂意思（比如搜“太贵了”能命中“零付费路线”），不卡电脑，离线断网也能算 |
| **档位 2：本机高精度版** | 24GB+ 内存的 Mac，或带独立显卡的 Windows/Linux 主机 | 需要（本机） | ~2.5 GB | `"ollama_url": "http://127.0.0.1:11434"`<br>`"embed_model": "qwen3-embedding:4b"` | 中文语义理解最强（`qwen3-embedding:4b` 支持 512 维高效截断，体积与精度最平衡） |
| **档位 3：双机 / 算力机版** | 宿舍或家里有一台闲置旧电脑 / 实验室服务器 | 装在另一台电脑 | 主力机 0 MB | `"ollama_url": "http://<对方虚拟IP>:11434"`<br>`"embed_model": "qwen3-embedding:4b"` | 主力机零负担；另一台电脑休眠或断网时自动毫秒级降级为本地字面检索，绝不卡死 |

---

## 二、怎么装 Ollama 和拉模型？（档位 1～3）

1. **安装 Ollama**：
   - macOS：官网 [ollama.com](https://ollama.com) 下载安装，或 `brew install ollama`
   - Windows：官网下载安装包，或 PowerShell 运行 `winget install Ollama.Ollama`
   - Linux：`curl -fsSL https://ollama.com/install.sh | sh`
2. **拉取对应向量模型**（只下你选的那一个）：
   ```sh
   # 档位 1（轻量首选，约 640MB）
   ollama pull qwen3-embedding:0.6b

   # 档位 1 备选（经典中文稳健模型，约 1.2GB）
   ollama pull bge-m3

   # 档位 2 / 3（高精度，约 2.5GB）
   ollama pull qwen3-embedding:4b
   ```
3. **验证是否在线**：
   ```sh
   curl http://127.0.0.1:11434/api/tags
   ```
   能返回 JSON 列表就成功了，随后运行一次 `build-index.py` 即可建立语义索引。

---

## 三、双机异地组网避坑指南（仅档位 3 需要）

如果你把 Ollama 跑在宿舍/家里的第二台 Windows 电脑上，出门在外也想连回去算向量：

1. **装组网软件**：两台电脑都装 [Tailscale](https://tailscale.com)（免费、端到端加密，登录后两台机器自动拿到固定的 `100.x.y.z` 虚拟内网 IP）。
   - 如果主力机开了代理软件的 **TUN 虚拟网卡模式**，记得把 `100.64.0.0/10` 加入绕过网段。
2. **Windows 算力机三项必改设置**（缺一项都可能出门连不上）：
   - **不断电不休眠**：设置 → 系统 → 电源与电池 → 接通电源时“进入睡眠”选**从不**；合盖操作选**不采取任何操作**。
   - **解除 Ollama 仅限本机访问 + 常驻内存**：在 Windows 环境变量新建两条用户变量，设完后右键托盘图标 **Quit Ollama** 再重开：
     - `OLLAMA_HOST` = `0.0.0.0:11434`
     - `OLLAMA_KEEP_ALIVE` = `-1`
   - **防火墙只放行内网/虚拟专线**（管理员 PowerShell）：
     ```powershell
     New-NetFirewallRule -DisplayName "Ollama-Tailscale-LAN" -Direction Inbound -Protocol TCP -LocalPort 11434 -RemoteAddress 100.64.0.0/10,192.168.0.0/16,10.0.0.0/8 -Action Allow
     ```
3. 把对方机器的 Tailscale IP 填进主力机的 `工具/config.json`：
   ```json
   "ollama_url": "http://100.x.y.z:11434"
   ```
   然后跑一次 `build-index.py` 测试连通性即可。以后哪怕算力机休眠断网，检索也会自动降级到本地字面模式并明确提醒你。
