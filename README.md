# SameDisc · 续刻

为 macOS 做一个轻量的光盘续刻工具，让 Nero 和 Windows 自带刻录写过的开放 CD-R 能接着刻，并保留中文文件名、目录和已有文件。首个目标是 ISO9660/Joliet CD-R，DVD-R 单独验证。

项目目前可通过 `./samedisc` 只读检查 CD-R、预览测试文件并生成已校验的续刻镜像。初版也提供专用测试盘的确认、单次追加和读回入口，写入流程已用模拟设备测试，实体刻录待验收。 [CLI v0.1 设计](docs/tool-design.md)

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

`inspect` 默认只读检查当前光盘，也可以选用 `nero` 或 `windows` 夹具。`plan` 和 `build` 使用显式选择的合成来源，需要 PATH 中的 `xorriso`。输出的计划和 `session.iso` 位于本机私有临时目录。`--json` 输出包含版本号、操作状态及原因码，供后续 UI 使用。

## 专用 CD-R 验收

使用项目自带的合成数据。在一张专用 CD-R 上用 Nero 或 Windows 自带的「使用 CD/DVD 播放器」模式首刻 `work/cd-01-source/A` 的内容，保持光盘开放。测试文件可用 `python3 fixtures/sessions.py` 生成。把盘交给 Mac 后，制定一次续刻计划：

```sh
./samedisc plan --test-disc work/cd-01-source/B/*
```

计划会核对 A 的路径和内容，再显示光驱、目标区段、容量和镜像 SHA-256。确认这个计划可以实写后，在终端运行 `./samedisc append --plan PLAN_PATH`，按提示输入本次确认短语。一次写入尝试只认一个计划，工具不会自动重试。光驱弹出或结果不明时，装回同一张盘并运行 `./samedisc verify --plan PLAN_PATH`。用计划命令显示的路径替换 `PLAN_PATH`。

写入期间请等工具返回再弹出光盘。SameDisc 会保护已开始的写入免受终端 Ctrl-C 中断。若另一终端正在写盘，`verify` 会先报告写入进行中。已验证读回后会清理临时镜像，保留私有计划供再次核对。结果仍不确定时保留镜像。

专用盘计划与写入记录保存在本机私有的 `~/Library/Application Support/SameDisc/`。当前物理入口只接受符合项目已知夹具的开放 CD-R，需要一台 USB 光驱。DVD-R 另行验收。

## 开发与测试

在 macOS 上用 Python 3 运行。测试依赖 PATH 中的 `xorriso`、`isoinfo` 和 `mkisofs`。后两者来自 cdrtools。

```sh
python3 tests/offline_sessions.py
python3 tests/offline_sessions.py --backend xorrisofs
python3 tests/windows_mastered_import.py
python3 tests/cli_preview.py
python3 tests/preview_boundaries.py
python3 tests/dedicated_workflow.py
python3 tests/macos_visibility.py
```

这些测试覆盖 Mode 1、XA Form 1、中文名、混合区段、计划校验和设备状态脱敏。`dedicated_workflow.py` 用文件模拟写入、超时和弹出后读回，不向光驱发命令。`macos_visibility.py` 在 macOS 只读挂载合成镜像，核对 Finder 所依赖的原生文件系统视图。测试使用生成的夹具，无需实体光盘。

提交问题时请提供可复现的合成数据或脱敏结果。目录清单、卷标和实际办公盘镜像请留在本机。

## English

SameDisc is an early-stage macOS tool for continuing open ISO 9660/Joliet CD-R sessions, including discs recorded with Nero or Windows Explorer. The repository contains the prototype core, synthetic tests, and a [CLI design](docs/tool-design.md). DVD-R support will be validated separately.

[MIT License](LICENSE)
