# 服务状态

[![tests](https://github.com/qhyj4869/astrbot_plugin_host_monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/qhyj4869/astrbot_plugin_host_monitor/actions/workflows/tests.yml)
[![license](https://img.shields.io/github/license/qhyj4869/astrbot_plugin_host_monitor)](LICENSE)
[![version](https://img.shields.io/badge/version-v2.2.0-blue)](CHANGELOG.md)
![astrbot](https://img.shields.io/badge/AstrBot-%E2%89%A54.0.0-4a7cff)

AstrBot 的 Linux 服务器状态插件，提供状态概览、详情和自检三个命令。数据来自本机 `/proc`、`/sys`、`/etc/os-release` 与 `statvfs`，不访问外部接口。既可直接查看当前值，也支持短时快照缓存，减少重复扫描 `/proc` 的开销。

## 目录

- [功能](#功能) · [环境要求](#环境要求) · [命令](#命令) · [效果图](#效果图) · [输出](#输出)
- [单位](#单位) · [配置](#配置) · [图片输出](#图片输出) · [权限](#权限)
- [安装](#安装) · [升级与卸载](#升级与卸载) · [目录结构](#目录结构) · [测试](#测试) · [已知限制](#已知限制) · [版本](#版本)

## 功能

- 概览：系统版本、内核版本、负载、CPU 型号与利用率、运行内存、虚拟内存、存储空间、网络流量与速率、进程数、连接数、运行环境、当前时间和开机时长。
- 详情：在概览基础上增加虚拟架构、各核心占用、磁盘分区与读写、容器信息（含异常容器列表）、连接状态明细和进程排行。
- 输出：支持 `image`（全部图片）、`combined`（概览窄版图片 + 详情纯文本）、`text`（全部文本）三种方式。图片渲染失败或缺少浏览器时自动发送文本。
- 单位：容量与流量按 1024 进制；网络速率可在 `MiB/s` 与 `Mbps` 之间切换。
- 网络口径：默认只统计物理网卡，避免宿主机多容器场景下同一份流量经 `veth`、网桥、物理网卡重复计算；可通过配置指定单网卡或包含虚拟网卡。
- 容器口径：插件运行在容器内时，内存、swap、CPU 配额优先按 cgroup 限额修正，负载百分比按配额核心数折算。
- 容错：单项采集失败只写入报告的“采集错误”，不影响其他指标。
- 生产加固：采集有整体超时兜底；配置未变化时不重复刷日志；进程用户名只对最终展示的排行解析；外部命令 `stdin` 置空避免卡住。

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

- 同一用户 5 秒内重复请求会被拦截并返回提示（诊断命令不计入限流）。
- 图片渲染为单并发，渲染繁忙时后续请求自动改用文本。
- 采集整体超时 40 秒，超时按采集失败处理并返回提示。

## 效果图

概览（`render_mode=image` 窄版图，560px @2x，点开看原图）：

<p><img src="docs/images/compact.png" width="300" alt="服务状态概览"></p>

详情（760px 视口，限高 2400 CSS 像素裁剪，点开看原图）：

<p><img src="docs/images/detail.png" width="420" alt="服务状态详情"></p>

## 输出

### 概览示例（文本）

```
服务状态
────────────────────────
系统版本:Debian GNU/Linux 13 (trixie)
内核版本:6.12.122+deb13-amd64
CPU型号:Intel Xeon Processor (Cascadelake)

运行负载:29% (2.34 / 3.48 / 2.10)
CPU利用:5% 8核心
运行内存:59% (9.17GiB/15.62GiB)
虚拟内存:0% (0B/2.00GiB)

存储空间:41% (72.69GiB/95.32GiB/176.44GiB)
网络流量:上传 1.52GiB　下载 14.61GiB
网络速率:上传 122.54KiB/s　下载 61.08KiB/s
运行进程:393个
网络连接:142个

运行环境:宿主机
当前时间:2026-12-19 15:26:38
开机时长:0天15小时35分钟18秒
全栈开发:轻侯雨筠
```

概览文本按“系统 / 资源 / 存储与网络 / 环境时间”四组用空行分隔；负载三个数按 1 / 5 / 15 分钟分隔为 ` / `。

### 详情示例（文本）

```
服务状态
────────────────────────
【系统信息】
 运行环境:宿主机
 系统版本:Debian GNU/Linux 13 (trixie)
 内核版本:6.12.122+deb13-amd64（x86_64）
 CPU型号:Intel Xeon Processor (Cascadelake) · 8 核心 / 2.49GHz
 虚拟架构:KVM
 运行时间:15小时35分钟
 启动时间:2026-12-18 23:51:20
 系统时间:2026-12-19 15:26:38
【资源概览】
 系统负载:29% (2.34 / 3.48 / 2.10)
 CPU利用:5% (各核心 6% 8% 4% 6% 6% 4% 6% 4%)
 运行内存:59% (9.17GiB/15.62GiB，可用 6.46GiB，缓存 4.30GiB)
 虚拟内存:0% (0B/2.00GiB)
【磁盘分区】共 2 个
 /dev/sda1 → 被挂载到 /（ext4）　52%　40.48GiB/78.56GiB
 /dev/sdb1 → 被挂载到 /data（ext4）　33%　32.21GiB/97.87GiB
 磁盘 IO:读取 0B/s　写入 0B/s　（累计 读取 21.26GiB / 写入 54.82GiB）
【容器信息】
 容器数量:16个
 虚拟网桥:21个
 异常容器:LLBot-KTZ(exited)、PMHQ-KTZ(exited)
【网络统计】
 累计流量:上传 1.52GiB　下载 14.61GiB
 当前速率:上传 122.54KiB/s　下载 61.08KiB/s
 连接数量:142 个（TCP 116 / UDP 2；已经建立 45 / 正在监听 67 / 时间等待 25）
【进程信息】393 个进程 / 2464 个线程
 Top 4（按CPU）:
  1. python　CPU 3.9%　RAM 21.00MiB（0.1%）
  2. harness-server　CPU 1.9%　RAM 336.93MiB（2.1%）
  3. sshd-session　CPU 1.9%　RAM 6.93MiB（0.0%）
  4. ksoftirqd/2　CPU 1.9%　RAM 0B（0.0%）
全栈开发:轻侯雨筠
```

容器内运行时 `CPU利用` 会合并显示配额，例如：

```
 CPU利用:5% (配额 1.5 核 / 宿主机 8 核，各核心 6% 8% 4% ...)
```

各区块说明：

- `系统信息`：运行环境、系统版本、内核版本、CPU 型号、虚拟架构、运行时间、启动时间、系统时间。
- `资源概览`：系统负载、CPU 利用率与前 8 个核心（含配额时显示 `配额 N 核 / 宿主机 M 核`）、运行内存、虚拟内存。
- `磁盘分区`：`disk_path` 与 `/`、`/data` 默认挂载点的分区容量与磁盘 IO。
- `容器信息`：Docker 容器数量、异常（非 running）容器列表（最多展示 6 个），以及 `docker0`、`br-*`、`veth*` 虚拟网卡与网桥总数。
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

在 WebUI 插件配置页修改，保存后下一条命令自动生效，无需重载插件（配置签名变化时日志会打印一条“配置已（重）加载”）。

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `admin_only` | `true` | 仅管理员和白名单用户可用 |
| `allowed_users` | `[]` | 额外授权用户 ID，每行一个 |
| `render_mode` | `image` | `image` 全部发送图片，`combined` 概览发窄版图片、详情发文本，`text` 全部发送文本 |
| `network_rate_unit` | `MiB/s` | 网络速率单位，可选 `MiB/s`、`Mbps` |
| `network_interface` | 空 | 只统计指定网卡（如 `eth0`）；留空为全部物理网卡 |
| `include_virtual` | `false` | 是否把 `docker0`、`br-*`、`veth*` 等虚拟网卡计入流量；多容器宿主机建议关闭 |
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

### 输出模式选择

| `render_mode` | `/服务器状态`（概览） | `/服务详情`（详情） | 适用场景 |
| --- | --- | --- | --- |
| `image` | 窄版图片 | 详情图片（限高裁剪） | 手机群聊、只看图 |
| `combined` | 窄版图片 | 纯文本 | 手机看概览、需要复制详情 |
| `text` | 纯文本 | 纯文本 | 低内存机器、终端或需要复制内容 |

## 图片输出

图片模式由 Playwright 启动 Chromium，将报告渲染为 PNG。

- 概览图使用 560px 窄视口（2 倍图输出 1120px 宽），手机上缩放后字号仍清晰；详情图使用 760px 视口，限高 2400 CSS 像素（超出裁剪）。
- 图片保存在 `data/images/`，最多保留 40 张，超过 24 小时的自动清理；文本模式下命令触发时也会按小时兜底清理旧图。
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
| `main.py` | 插件注册、权限、命令、配置解析、采集超时与诊断 |
| `collector.py` | 指标采集、cgroup 修正、快照组装与外部命令调用 |
| `parsers.py` | `/proc` 文本解析，纯函数实现 |
| `textreports.py` | 文本报告生成 |
| `renderer.py` | HTML 与图片渲染（Chromium / Playwright） |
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

- `运行负载` 为 1/5/15 分钟平均负载除以逻辑核心数（容器内按 cgroup CPU 配额核心数），并非 CPU 使用率。
- 磁盘容量按真实分区累加；`disk_path` 与已统计分区属于同一文件系统时不会重复计入。
- 网络流量与速率默认只统计物理网卡；开启 `include_virtual` 后会包含 Docker 创建的虚拟网卡，宿主机上多容器场景会重复计算（同一份流量经过 veth、网桥和物理网卡）。累计流量在重启后归零。
- 容器内运行时，内存、swap 与 CPU 配额优先采用 cgroup 限额，未设 swap 限额时虚拟内存显示未启用；读不到限额才回退宿主机 `/proc` 数据。详情会显示“配额 N 核 / 宿主机 M 核”。
- NFS、CIFS、FUSE 等网络挂载只登记挂载点，不读取容量，避免 `statvfs` 阻塞采集线程。
- 温度、GPU 与电池检测已移除，服务器和云主机环境通常无法获取这些数据。
- 图片模式资源占用较高，内存紧张的机器建议使用文本模式。

## 版本

当前版本：`v2.2.0`（完整变更见 [CHANGELOG.md](CHANGELOG.md)）

作者：轻侯雨筠

仓库：https://github.com/qhyj4869/astrbot_plugin_host_monitor

## 许可证

[MIT](LICENSE)

