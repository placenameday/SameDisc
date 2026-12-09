# SameDisc · 续刻

为 macOS 做一个轻量的光盘续刻工具，让 Nero 和 Windows 自带刻录写过的开放 CD-R 能接着刻，并保留中文文件名、目录和已有文件。首个目标是 ISO9660/Joliet CD-R，DVD-R 单独验证。

`v0.1.0-alpha.1` 是专用 CD-R 测试版。`./samedisc` 可以只读检查光盘、生成镜像、确认并写入一次、回验已刻文件。一张专用 CD-R 已通过 SameDisc 首刻、SameDisc 追加、Nero 再追加和 Mac 读回。普通文件盘的连续续刻及 DVD-R 仍待验收。 [CLI v0.1 设计](docs/tool-design.md)

## 试用命令行

在项目目录用 Python 3.11 或更新版本运行。

```sh
./samedisc inspect --json
./samedisc inspect --fixture windows

preview_dir=$(mktemp -d)
printf 'SameDisc preview\n' > "$preview_dir/note.txt"
plan_path=$(TMPDIR="$preview_dir" ./samedisc plan --fixture nero "$preview_dir/note.txt" --json \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["plan_path"])')
./samedisc build --plan "$plan_path" --json
```

`inspect` 默认只读检查当前光盘，也可以选用 `nero` 或 `windows` 夹具。上面的续刻镜像示例使用合成来源，需要 PATH 中的 `xorriso`。输出的计划和 `session.iso` 位于本机私有临时目录。`--json` 输出包含版本号、操作状态及原因码，供后续 UI 使用。

## 从本机文件生成首段镜像

将要收录的文件和目录传给 `plan --initial-image`，再用显示的计划路径构建镜像。

```sh
./samedisc plan --initial-image ./资料 ./说明.txt
./samedisc build --plan "$PLAN_PATH"
```

`PLAN_PATH` 为第一条命令显示的计划路径。输出为可在 macOS 挂载的 `session.iso`，包含 ISO9660 和 Joliet 目录。构建会核对原名、目录和每个文件的 SHA-256，保留空目录和零字节文件。这个计划只生成本机镜像。

## 专用 CD-R 验收

在 Mac 上准备空白专用 CD-R 时，用 `./samedisc plan --blank-test-disc` 生成内置 A 数据的首刻计划。后续用 `append --plan` 确认并写入，读回核对内容及可追加状态。

用 Nero 或 Windows 自带的「使用 CD/DVD 播放器」模式准备专用盘时，首刻 `work/cd-01-source/A` 的内容并保持光盘开放。测试文件可用 `python3 fixtures/sessions.py` 生成。把盘交给 Mac 后，制定一次续刻计划。

```sh
./samedisc plan --test-disc work/cd-01-source/B/*
```

计划会核对 A 的路径和内容，再显示光驱、目标区段、容量和镜像 SHA-256。确认这个计划可以实写后，在终端运行 `./samedisc append --plan PLAN_PATH`，按提示输入本次确认短语。一次写入尝试只认一个计划，工具不会自动重试。光驱弹出或结果不明时，装回同一张盘并运行 `./samedisc verify --plan PLAN_PATH`。用计划命令显示的路径替换 `PLAN_PATH`。

写入期间请等工具返回再弹出光盘。SameDisc 会保护已开始的写入免受终端 Ctrl-C 中断。若另一终端正在写盘，`verify` 会先报告写入进行中。已验证读回后会清理临时镜像，保留私有计划供再次核对。结果仍不确定时保留镜像。

专用盘计划与写入记录保存在本机私有的 `~/Library/Application Support/SameDisc/`。当前物理入口接受空白专用 CD-R 的 A 首刻计划，以及符合项目夹具的开放 CD-R 续刻计划。两种计划均需要一台 USB 光驱。DVD-R 另行验收。

## 光盘异常时怎么做

| 现象 | SameDisc 的处理 | 下一步 |
|---|---|---|
| 盘满或新文件放不下 | 在写入前停止。空间不足时显示可用块数和含会话预留的所需块数 | 选少一些新文件，或换一张空白盘 |
| 已封盘或系统识别为只读 CD-ROM | `inspect` 显示原因，物理写入入口停止 | 若 Finder 能打开，先复制还需要的文件。新文件可写到新盘 |
| 光驱报告坏轨、目录无法验证或扇区读出失败 | 停止写入，可以检查各已写会话的目录 | 运行 `./samedisc inspect --history`，找出仍能读出目录的旧会话 |
| 光驱忙碌、等待读回或写入结果不明 | 保留写入记录和已验证镜像，通过原计划读回复查 | 等光驱空闲后运行 `./samedisc verify --plan PLAN_PATH` |

`inspect --history` 只报告区段、目录验证状态和文件数量。目录读得出时，文件内容仍应单独核对。`--json` 在可处理的异常中提供 `reason` 和 `hint`，空间不足时还提供 `required_blocks` 和 `free_blocks`。脚本可根据 `status` 区分 `verified` 和 `awaiting_readback`。

## 开发与测试

在 macOS 上用 Python 3.11 或更高版本运行。测试依赖 PATH 中的 `xorriso`、`isoinfo` 和 `mkisofs`。后两者来自 cdrtools。

```sh
python3 tests/offline_sessions.py
python3 tests/offline_sessions.py --backend xorrisofs
python3 tests/windows_mastered_import.py
python3 tests/cli_preview.py
python3 tests/preview_boundaries.py
python3 tests/dedicated_workflow.py
python3 tests/macos_visibility.py
```

这些测试覆盖 Mode 1、XA Form 1、中文名、混合区段、计划校验和设备状态脱敏。`preview_boundaries.py` 覆盖盘满、封盘、坏段和扇区短读。`dedicated_workflow.py` 用文件模拟写入、超时及弹出后读回。`macos_visibility.py` 在 macOS 只读挂载合成镜像，核对 Finder 所依赖的原生文件系统视图。测试使用生成的夹具，无需实体光盘。

提交问题时请提供可复现的合成数据或脱敏结果。目录清单、卷标和实际办公盘镜像请留在本机。

## English

SameDisc is an early-stage macOS CLI for ISO 9660/Joliet CD-R sessions. This alpha supports read-only inspection and guarded writes to dedicated test discs. A dedicated CD-R passed initial writing and appending with SameDisc, appending with Nero, and readback on macOS. Broader CD-R writing and DVD-R support are pending validation. See the [CLI design](docs/tool-design.md).

[MIT License](LICENSE)
