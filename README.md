# 主机状态（屎山预警 ⚠️）

![version](https://img.shields.io/badge/version-v2.1.0-blue) ![AstrBot](https://img.shields.io/badge/AstrBot-%E2%89%A54.0.0-orange) ![license](https://img.shields.io/badge/license-MIT-green) ![tests](https://github.com/qhyj4869/astrbot_plugin_host_monitor/actions/workflows/tests.yml/badge.svg)

> **🚨 警告：这是一个屎山插件，不要轻易使用。**
>
> 本插件由个人自用需求演化而来，代码是在一次次「能跑就行」的补丁上堆出来的。它能在作者的 Ubuntu 机器上侥幸工作，不代表能在你的环境里正常工作。请先读完下面这段再决定是否安装。

## 为什么说它是屎山

- **强绑定 Linux，且只认 Ubuntu/Debian 系**：大量假设直接来自 `/proc`、`/sys` 的字段格式和 Debian 的目录习惯，换发行版（尤其 Alpine、CentOS 老内核、非 x86 架构）大概率读到空值或异常。
- **解析逻辑靠猜**：`/proc/stat`、`/proc/diskstats`、`/proc/net/*`、DMI 等文件没有稳定 ABI，内核或容器运行时一升级，字段就可能对不上，数字会莫名其妙变成 0 或负数。好消息是解析逻辑现在集中在 `parsers.py`，且有真实样本回归测试，坏了至少能测出来。
- **容器环境信息残缺**：在容器里只看得到容器自己的 cgroup 视角，内存、CPU、进程数都可能是「假」的，别拿它当宿主机监控用。
- **采集有副作用**：会扫描 `/proc` 全量进程表、读取网络连接表、按配置执行 `nvidia-smi` / `docker` 等外部命令；在进程数或连接数上万的机器上，单次采集可能肉眼可见地卡顿。
- **图片模式很重**：依赖 Playwright + Chromium，冷启动慢、内存占用高，浏览器进程管理一旦出问题会留下孤儿进程。默认还开着图片模式。
- **测试只覆盖纯函数**：单测能跑通不代表真机没问题，`/proc` 解析相关的路径基本靠人肉验证。
- **作者不承诺维护**：适合自用、折腾、答辩演示；不适合生产环境的正式监控方案。

如果你需要的是一个长期稳定、可告警、可对接 Prometheus/Grafana 的监控，请直接用 node_exporter + 现成面板，别用这个。

## 它到底能干什么

查看运行 AstrBot 的 Linux 主机（或容器）的状态，支持图片和纯文本两种输出：

- `/服务器状态`：常用信息概览
- `/主机详情`：系统、磁盘、网络和进程详情

<img src="docs/images/compact.png" alt="状态概览" width="620">

<details>
<summary><b>状态详情图</b>（点击展开）</summary>

<img src="docs/images/detail.png" alt="状态详情" width="620">

</details>

数据从本机 `/proc`、`/sys`、`/etc/os-release` 和 `os.statvfs` 读取，不访问外部接口。文本模式和采集逻辑只使用 Python 标准库；图片模式需要 Playwright + Chromium。

当前版本：`v2.1.0`，要求 AstrBot ≥ 4.0.0。**当前已知可用环境：Ubuntu 22.04/24.04 宿主机（KVM），其他环境未验证。**

## 指令

| 指令 | 别名 | 输出 |
| --- | --- | --- |
| `/服务器状态` | `/主机状态`、`/serverstatus` | 状态概览 |
| `/主机详情` | `/详细状态`、`/hostdetail` | 状态详情 |
| `/主机诊断` | `/hostdiag` | 配置、采集耗时与错误信息（排障用） |

同一用户 5 秒内重复触发会被节流，返回提示而不重新采集渲染。图片渲染有全局并发上限，多个请求同时到达时部分请求会自动回退为文本。

## 权限

默认仅 AstrBot 管理员可用。**不要轻易设成 `admin_only=false`**：这等于把主机的负载、内存、进程、连接数等内部信息暴露给所有能触发机器人的人。

- `admin_only=true`：管理员和 `allowed_users` 中的用户可用。
- `admin_only=false`：所有用户可用。
- `allowed_users=[]`：额外授权的用户 ID。

无权限用户不会触发状态读取。

## 状态概览

包含系统版本、内核、负载、CPU、内存、SWAP、磁盘、流量、网络速率、进程数、网络连接数、运行环境和运行时长。

几点说明（也是几个坑）：

- 负载是 1/5/15 分钟平均值除以逻辑核心数，不是 CPU 使用率，别拿它当 CPU 占用看。
- 磁盘空间按真实分区合计；配置的 `disk_path` 若属于已统计的文件系统不会重复计入。
- 流量是网卡自系统启动以来的上传/下载总量，重启后归零。
- 网络连接数为 TCP 与 UDP 连接总数，数值会随 TIME_WAIT 涨落，看起来「忽大忽小」是正常的。
- 在容器里运行时，内存与 CPU 优先读取 cgroup 限额；读不到限额才回退到宿主机的 `/proc`，所以「容器限额」和「宿主机总量」不会混在一起显示。
- NFS/CIFS/FUSE 等网络文件系统不读取容量（只登记挂载信息），因为服务端卡死时 `statvfs` 会把采集线程一起拖进 D 状态。
- 概览只统计进程数量，不读取完整进程表。
- 某些字段（如温度、GPU）在虚拟机里读不到属于正常现象，别当 bug 报。

## 状态详情

包含系统信息、资源使用、磁盘分区、网络连接和进程排行。默认展示 `/`、`/data` 和配置的 `disk_path`。

设置 `extended_metrics=true` 后，还会读取温度、NVIDIA GPU、Docker 容器和电池状态。该选项默认关闭，因为会执行额外外部命令（`nvidia-smi`、`docker`），在没装这些工具的机器上会白白等待超时。

## 图片模式

`render_mode=image` 时，用 Playwright 启动 Chromium，将状态渲染为图片。**这是最不稳定的部分**，也是内存占用的大头。

- 图片保存在 `data/images/`。
- 最多保留 40 张，超过 24 小时自动删除。
- 浏览器空闲 5 分钟后关闭。
- Playwright 未安装、启动失败或渲染超时时，自动改为发送文本。

`render_mode=text` 不会加载 Playwright，也不会启动浏览器。**内存紧张或经常重载插件时，强烈建议用文本模式。**

## 配置

在 WebUI 插件配置页修改，**保存后会在下一次触发指令时自动生效**（插件会在每次命令开始时重新读取配置）；万一不生效，再重载一次插件即可。

另外，`extended_metrics=true` 时执行的 `nvidia-smi`、`docker` 结果会缓存 30 秒，避免每次详情命令都重新执行外部命令。

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `disk_path` | `/` | 磁盘统计路径 |
| `network_interface` | 空 | 留空统计所有真实（非虚拟）网卡，也可指定网卡名（如 `eth0`、`ens3`） |
| `cpu_sample_interval` | `0.5` | 采样间隔，范围 `0.1 ~ 5` 秒 |
| `include_virtual_interfaces` | `false` | 是否统计虚拟网卡 |
| `render_mode` | `image` | `image` 或 `text`；资源紧张请用 `text` |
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
| `main.py` | 注册、权限、指令、配置与诊断 |
| `collector.py` | 采集入口、cgroup 修正与 I/O（`/proc` 读取、statvfs、外部命令） |
| `parsers.py` | 纯解析层：`/proc` 文本 → 数据（无文件 I/O，可单独测试） |
| `textreports.py` | 文本输出 |
| `renderer.py` | 图片渲染与浏览器管理 |
| `_conf_schema.json` | WebUI 配置定义 |
| `tests/test_host_monitor.py` | 回归测试（纯函数与权限） |
| `tests/fixtures/` + `tests/test_parser_fixtures.py` | 真实 `/proc` 样本与解析回归 |
| `.github/workflows/tests.yml` | GitHub Actions 自动跑测试 |

`collect_snapshot()` 支持三种进程模式：

- `none`：不读取进程。
- `count`：只统计进程数量。
- `details`：读取两次进程表并计算排行。

CPU、网络和磁盘速率通过两次采样计算，采样间隔内机器繁忙时数值会抖动，这是特性不是 bug。

## 安装与更新

将插件文件夹放到 AstrBot 的插件目录：

```text
data/plugins/astrbot_plugin_host_monitor/
```

然后在 WebUI 的插件管理页重载插件，或重启 AstrBot。

### 图片模式依赖

图片模式需要 Playwright 和 Chromium。文本模式不需要任何第三方依赖，`requirements.txt` 里只声明了 Playwright（AstrBot 安装插件时会自动装）。如果安装插件时没有自动装，或你想手动补装：

```bash
pip install -r requirements-image.txt   # 内容与 requirements.txt 一致，仅 playwright
python -m playwright install chromium
python -m playwright install-deps chromium
```

如果暂时不想安装浏览器，把 `render_mode` 改为 `text` 即可正常使用文本输出。

### 数据范围

- 宿主机安装：显示这台宿主机的状态。
- 容器安装：只显示容器能看到的信息，不一定是整台宿主机的完整状态。

## 卸载

删掉插件目录并重载插件即可。如果图片模式残留了 Chromium 进程，手动 `pkill chromium` 清理。

## 开发自检（可选）

以下命令仅供插件开发或排障使用，普通用户无需执行。请在 AstrBot 根目录运行：

```bash
cd data/plugins/astrbot_plugin_host_monitor
python -m py_compile *.py
python -m unittest discover -s tests -v
```

注意：测试依赖 `astrbot` 模块，仓库里的测试自带一个最小 stub，所以宿主机 Python 也能跑；但这只说明语法和纯函数逻辑没坏，**不代表真机采集正常**。GitHub Actions 会在每次 push 时自动跑这套测试（见 `tests` 徽章）。

`tests/fixtures/` 下保存了真实格式的 `/proc` 样本，`tests/test_parser_fixtures.py` 用它们回归解析逻辑，不依赖运行环境。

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

## 最后

再次提醒：**这是一个自用玩具，不是监控产品。** 出了问题请先怀疑它，再怀疑你的机器。
