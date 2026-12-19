# 服务状态

AstrBot 的 Linux 服务器状态插件，提供状态概览、详情和自检三个命令。数据来自本机 `/proc`、`/sys`、`/etc/os-release` 和 `statvfs`，不访问外部接口。

## 功能

- 概览：系统版本、内核版本、负载、CPU 型号与利用率、运行内存、虚拟内存、存储空间、网络流量与速率、进程数、连接数、运行环境、当前时间和开机时长。
- 详情：在概览基础上增加虚拟架构、各核心占用、磁盘分区与读写、容器信息、连接状态明细和进程排行。
- 输出：支持图片和纯文本。图片渲染失败或缺少浏览器时自动发送文本。
- 单位：容量与流量按 1024 进制；网络速率可在 `MiB/s` 与 `Mbps` 之间切换。
- 容错：单项采集失败只写入报告的“采集错误”，不影响其他指标。

## 环境要求

- Linux。采集依赖 `/proc`、`/sys`，其他系统会直接提示不支持。
- AstrBot >= 4.0.0。
- 文本模式仅使用 Python 标准库；图片模式需要 Playwright 和 Chromium。

## 命令

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/服务器状态` | `/服务状态`、`/serverstatus` | 状态概览 |
| `/服务详情` | `/主机详情`、`/详细状态`、`/hostdetail` | 状态详情 |
| `/服务诊断` | `/主机诊断`、`/hostdiag` | 配置、采集耗时与错误信息 |

同一用户 5 秒内重复请求会被拦截并返回提示。图片渲染为单并发，渲染繁忙时后续请求自动改用文本。

## 输出

概览示例：

```
服务状态
────────────────────────
系统版本:Debian GNU/Linux 13 (trixie)
内核版本:6.12.118+deb13-amd64
运行负载:20% (1.64，3.21，2.09)
CPU型号:Intel Xeon Processor (Cascadelake)
CPU利用:27% 8核心
运行内存:70% (10.88GiB/15.62GiB)
虚拟内存:0% (0B/2.00GiB)
存储空间:37% (64.53GiB/103.48GiB/176.44GiB)
网络流量:上传 15.75MiB　下载 37.77MiB
网络速率:上传 5.64KiB/s　下载 6.71KiB/s
运行进程:370个
网络连接:131个
运行环境:宿主机
当前时间:2026-12-11 18:40:10
开机时长:0天00小时07分钟02秒
全栈开发:轻侯雨筠
```

详情包含以下部分：

- `系统信息`：运行环境、系统版本、内核版本、CPU 型号、虚拟架构、运行时间、启动时间、系统时间。
- `资源概览`：系统负载、CPU 利用率与前 8 个核心、运行内存、虚拟内存。
- `磁盘分区`：配置路径及默认挂载点的容量与磁盘 IO。
- `容器信息`：Docker 容器数量、异常（非 running）容器列表，以及 `docker0`、`br-*`、`veth*` 虚拟网卡与网桥总数。
- `网络统计`：累计流量、当前速率、连接数量与 TCP 状态。
- `进程信息`：进程与线程总数，以及按 CPU 或内存排序的排行榜。

字段说明：

- `虚拟架构` 输出 KVM、QEMU、VMware、VirtualBox、Xen、OpenStack、AWS、Alibaba Cloud、Tencent Cloud、Microsoft 等平台名；未检测到虚拟化时输出 `物理机`。
- `运行环境` 只区分 `宿主机` 和 `容器`。
- 插件自身运行在容器内时，容器数量与虚拟网桥显示 `不存在值`，因为此时没有宿主机口径。
- CPU 型号保持系统原始英文，不做翻译。进程排行中的内存列名为 `RAM`，条数支持 1 到 10。

## 单位

容量和流量固定使用 1024 进制：`B`、`KiB`、`MiB`、`GiB`、`TiB`。

网络速率由配置项 `network_rate_unit` 控制：

| 取值 | 换算方式 | 示例 |
| --- | --- | --- |
| `MiB/s` | 1024 进制字节速率 | `5.64KiB/s`、`1.20MiB/s` |
| `Mbps` | 1 Mbps = 10^6 bit/s | `5.64Mbps` |

## 配置

在 WebUI 插件配置页修改，保存后下一条命令自动生效，无需重载插件。

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `admin_only` | `true` | 仅管理员和白名单用户可用 |
| `allowed_users` | `[]` | 额外授权用户 ID，每行一个 |
| `render_mode` | `image` | `image` 全部发送图片，`combined` 概览发窄版图片、详情发文本，`text` 全部发送文本 |
| `network_rate_unit` | `MiB/s` | 网络速率单位，可选 `MiB/s`、`Mbps` |
| `network_interface` | 空 | 只统计指定网卡（如 `eth0`）；留空为全部物理网卡 |
| `include_virtual` | `false` | 是否把 docker0、br-*、veth* 等虚拟网卡计入流量；多容器宿主机建议关闭 |
| `disk_path` | `/` | 磁盘统计路径 |
| `cpu_sample_interval` | `0.5` | 采样间隔，范围 0.1 到 5 秒 |
| `snapshot_cache_ttl` | `1.5` | 状态缓存时间，范围 0 到 30 秒 |
| `top_n` | `5` | 进程排行条数，范围 1 到 10 |
| `process_sort_key` | `cpu` | 进程排行依据，可选 `cpu`、`memory` |
| `max_partitions` | `8` | 分区展示上限，范围 1 到 64 |
| `show_system` | `true` | 显示系统信息 |
| `show_resource` | `true` | 显示资源概览 |
| `show_disk` | `true` | 显示磁盘分区 |
| `show_container` | `true` | 显示容器信息 |
| `show_network` | `true` | 显示网络统计 |
| `show_process` | `true` | 显示进程信息 |
| `show_errors` | `true` | 显示采集错误 |

## 图片输出

图片模式由 Playwright 启动 Chromium，将报告渲染为 PNG。

- 概览图使用 560px 窄视口（2 倍图输出 1120px 宽），手机上缩放后字号仍清晰；详情图使用 760px 视口。
- 图片保存在 `data/images/`，最多保留 40 张，超过 24 小时的自动清理（文本模式下也会按小时兜底清理）。
- 浏览器空闲 5 分钟后关闭。
- 未安装 Playwright 或 chrome-headless-shell 时，文字报告顶部会增加一行提示：

  ```
  未检测到 chrome-headless-shell，自动转为文字模式发送
  ```

- 渲染超时、浏览器异常或并发繁忙时同样回退文本，但不显示上述浏览器缺失提示。

安装图片模式依赖：

```bash
pip install -r requirements.txt
python -m playwright install chromium
python -m playwright install-deps chromium
```

不需要图片时，将 `render_mode` 设为 `text` 即可，不影响其他功能。

手机电脑兼顾可设为 `combined`：概览发窄版图片（一屏内读完），详情发纯文本（可复制、不截断、无需缩放）。

## 权限

默认仅 AstrBot 管理员可用。关闭 `admin_only` 后，所有能触发机器人的用户都可以查看服务器负载、内存、进程和连接数，请谨慎配置。

`allowed_users` 用于追加授权用户 ID。无权限用户触发命令时不会执行采集。

## 安装

将插件目录放入 AstrBot 插件目录：

```
data/plugins/astrbot_plugin_host_monitor/
```

在 WebUI 插件管理页重载插件，或重启 AstrBot。

## 升级与卸载

升级时替换插件目录后重载插件。卸载时删除目录并重载；如果图片模式残留 Chromium 进程，可执行 `pkill chromium` 清理。

## 目录结构

| 文件 | 说明 |
| --- | --- |
| `main.py` | 插件注册、权限、命令、配置与诊断 |
| `collector.py` | 指标采集、cgroup 修正与外部命令调用 |
| `parsers.py` | `/proc` 文本解析，纯函数实现 |
| `textreports.py` | 文本报告生成 |
| `renderer.py` | HTML 与图片渲染 |
| `_conf_schema.json` | WebUI 配置定义 |
| `tests/` | 单元测试与 `/proc` 样本 |

快照支持三种进程采集模式：

- `none`：不读取进程。
- `count`：只统计进程数量。
- `details`：读取两次进程表并计算占用排行。

CPU、网络和磁盘速率均由两次采样差值计算，短时间内的数值波动属于正常现象。

## 测试

```bash
cd data/plugins/astrbot_plugin_host_monitor
python -m py_compile *.py
python -m unittest discover -s tests -v
```

测试内置最小的 `astrbot` stub，可直接在宿主机 Python 运行。`tests/fixtures/` 提供真实格式的 `/proc` 样本，用于解析回归。测试通过仅代表纯函数与解析逻辑正常，实际采集结果仍需在目标机器验证。

在终端直接生成一次概览：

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
    )
    print(build_compact_report(snapshot))
    print("读取错误:", snapshot["errors"])

asyncio.run(main())
PY
```

## 已知限制

- `运行负载` 为 1/5/15 分钟平均负载除以逻辑核心数，并非 CPU 使用率。
- 磁盘容量按真实分区累加；`disk_path` 与已统计分区属于同一文件系统时不会重复计入。
- 网络流量与速率默认只统计物理网卡；开启 `include_virtual` 后会包含 Docker 创建的虚拟网卡，宿主机上多容器场景会重复计算（同一份流量经过 veth、网桥和物理网卡）。累计流量在重启后归零。
- 容器内运行时，内存、虚拟内存、swap 与 CPU 配额优先采用 cgroup 限额，负载百分比也按配额核心数折算；读不到限额才回退宿主机 `/proc` 数据。详情会显示“配额 N 核 / 宿主机 M 核”。
- NFS、CIFS、FUSE 等网络挂载只登记挂载点，不读取容量，避免 `statvfs` 阻塞采集线程。
- 温度、GPU 与电池检测已移除，服务器和云主机环境通常无法获取这些数据。
- 图片模式资源占用较高，内存紧张的机器建议使用文本模式。

## 版本

当前版本：`v2.2.0`

作者：轻侯雨筠

仓库：https://github.com/qhyj4869/astrbot_plugin_host_monitor
