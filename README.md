# 主机状态

![version](https://img.shields.io/badge/version-v2.1.0-blue) ![AstrBot](https://img.shields.io/badge/AstrBot-%E2%89%A54.0.0-orange) ![license](https://img.shields.io/badge/license-MIT-green)

查看运行 AstrBot 的 Linux 主机或容器状态。默认输出图片，也可切换为纯文本。

<img src="docs/images/compact.png" alt="状态概览" width="620">

<details>
<summary><b>状态详情图</b>（点击展开）</summary>

<img src="docs/images/detail.png" alt="状态详情" width="620">

</details>

- `/服务器状态`：常用信息概览
- `/主机详情`：系统、磁盘、网络和进程详情

数据从本机 `/proc`、`/sys`、`/etc/os-release` 和 `os.statvfs` 读取，不访问外部接口。文本模式和采集逻辑只使用 Python 标准库；图片模式需要 Playwright + Chromium。

当前版本：`v2.1.0`，要求 AstrBot ≥ 4.0.0。

## 指令

| 指令 | 别名 | 输出 |
| --- | --- | --- |
| `/服务器状态` | `/主机状态`、`/serverstatus` | 状态概览 |
| `/主机详情` | `/详细状态`、`/hostdetail` | 状态详情 |

同一用户 5 秒内重复触发会被节流，返回提示而不重新采集渲染。

## 权限

默认仅 AstrBot 管理员可用。

- `admin_only=true`：管理员和 `allowed_users` 中的用户可用。
- `admin_only=false`：所有用户可用。
- `allowed_users=[]`：额外授权的用户 ID。

无权限用户不会触发状态读取。

## 状态概览

包含系统版本、内核、负载、CPU、内存、SWAP、磁盘、流量、网络速率、进程数、网络连接数、运行环境和运行时长。

几点说明：

- 负载是 1/5/15 分钟平均值除以逻辑核心数，不是 CPU 使用率。
- 磁盘空间按真实分区合计；配置的 `disk_path` 若属于已统计的文件系统不会重复计入。
- 流量是网卡自系统启动以来的上传/下载总量。
- 网络连接数为 TCP 与 UDP 连接总数。
- NFS/CIFS/FUSE 等网络文件系统不读取容量，避免存储无响应时卡住状态采集。
- 概览只统计进程数量，不读取完整进程表。

## 状态详情

包含系统信息、资源使用、磁盘分区、网络连接和进程排行。默认展示 `/`、`/data` 和配置的 `disk_path`。

设置 `extended_metrics=true` 后，还会读取温度、NVIDIA GPU、Docker 容器和电池状态。该选项默认关闭，避免执行额外命令。

## 图片模式

`render_mode=image` 时，用 Playwright 启动 Chromium，将状态渲染为图片。

- 图片保存在 `data/images/`。
- 最多保留 40 张，超过 24 小时自动删除。
- 浏览器空闲 5 分钟后关闭。
- Playwright 未安装、启动失败或渲染超时时，自动改为发送文本。

`render_mode=text` 不会加载 Playwright，也不会启动浏览器。

## 配置

在 WebUI 插件配置页修改，**保存后必须在插件管理页重载插件（或重启 AstrBot）才会生效**；配置只在插件加载时读取一次。

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `disk_path` | `/` | 磁盘统计路径 |
| `network_interface` | 空 | 留空统计所有真实（非虚拟）网卡，也可指定网卡名（如 `eth0`、`ens3`） |
| `cpu_sample_interval` | `0.5` | 采样间隔，范围 `0.1 ~ 5` 秒 |
| `include_virtual_interfaces` | `false` | 是否统计虚拟网卡 |
| `render_mode` | `image` | `image` 或 `text` |
| `admin_only` | `true` | 是否仅管理员和授权用户可用 |
| `allowed_users` | `[]` | 额外授权用户 ID |
| `extended_metrics` | `false` | 温度、GPU、Docker、电池等扩展信息 |
| `snapshot_cache_ttl` | `1.5` | 状态缓存时间，范围 `0 ~ 30` 秒 |
| `top_n` | `5` | 进程排行条数，范围 `1 ~ 30` |
| `process_sort_key` | `cpu` | `cpu` 或 `memory` |
| `max_partitions` | `8` | 分区展示上限，范围 `1 ~ 64` |
| `show_system` | `true` | 系统信息 |
| `show_resource` | `true` | 资源使用 |
| `show_disk` | `true` | 磁盘分区 |
| `show_network` | `true` | 网络与连接 |
| `show_process` | `true` | 进程信息 |
| `show_errors` | `true` | 读取错误 |

## 文件结构

| 文件 | 用途 |
| --- | --- |
| `main.py` | 注册、权限、指令和配置 |
| `collector.py` | 状态采集与单位格式化 |
| `textreports.py` | 文本输出 |
| `renderer.py` | 图片渲染与浏览器管理 |
| `_conf_schema.json` | WebUI 配置定义 |
| `tests/test_host_monitor.py` | 回归测试 |

`collect_snapshot()` 支持三种进程模式：

- `none`：不读取进程。
- `count`：只统计进程数量。
- `details`：读取两次进程表并计算排行。

CPU、网络和磁盘速率通过两次采样计算。

## 安装与更新

将插件文件夹放到 AstrBot 的插件目录：

```text
data/plugins/astrbot_plugin_host_monitor/
```

然后在 WebUI 的插件管理页重载插件，或重启 AstrBot。

### 图片模式依赖

图片模式需要 Playwright 和 Chromium。安装插件依赖后，在运行 AstrBot 的 Python 环境中执行：

```bash
python -m playwright install chromium
python -m playwright install-deps chromium
```

如果暂时不想安装浏览器，把 `render_mode` 改为 `text` 即可正常使用文本输出。

### 数据范围

- 宿主机安装：显示这台宿主机的状态。
- 容器安装：只显示容器能看到的信息，不一定是整台宿主机的完整状态。

## 开发自检（可选）

以下命令仅供插件开发或排障使用，普通用户无需执行。请在 AstrBot 根目录运行：

```bash
cd data/plugins/astrbot_plugin_host_monitor
python -m py_compile *.py
python -m unittest discover -s tests -v
```

也可以直接在终端输出一次状态概览：

```bash
cd data/plugins
python - <<'PY'
import asyncio

from astrbot_plugin_host_monitor.collector import collect_snapshot
from astrbot_plugin_host_monitor.textreports import build_compact_report

async def main():
    snapshot = await collect_snapshot(
        interval=0.5,
        process_mode="count",
        include_deep=False,
        extended_metrics=False,
    )
    print(build_compact_report(snapshot))
    print("读取错误:", snapshot["errors"])

asyncio.run(main())
PY
```
