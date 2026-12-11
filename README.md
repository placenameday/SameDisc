# SameDisc · 续刻

SameDisc 是一个 macOS 光盘续刻工具。把文件或文件夹拖进终端，确认后即可追加。旧文件保留在原来的盘面位置，写完会自动读回校验，光盘保持可追加。

CLI 初版已进入日常试用，当前版本为 `v0.1.0-alpha.5`。它支持 CD-R 的 ISO9660/Joliet 续刻，以及单层 DVD+R 的 ISO9660/Joliet、纯 UDF 1.02 实验性续刻。专用 CD-R 和 DVD+R 已有 Windows 读取、Nero 续刻及 Mac 回读记录。DVD-R 有独立的离线测试，实盘验收待做。 [试用版本](https://github.com/placenameday/SameDisc/releases/tag/v0.1.0-alpha.5) · [CLI 设计](docs/tool-design.md)

## 安装试用版

在已安装 Homebrew 的 Mac 上运行以下命令。Homebrew 会同时安装所需的 Python 和 `xorriso`。 [Homebrew](https://brew.sh/)

```sh
brew install placenameday/tap/samedisc
```

装好后可以用内置样本检查，无需插盘。第一条显示 SameDisc 的版本，第二条返回 4 个合成文件的检查结果。

```sh
samedisc --version
samedisc inspect --fixture nero --json
```

以后运行 `brew update` 和 `brew upgrade placenameday/tap/samedisc` 升级。也可以从发布页下载 `samedisc-0.1.0-alpha.5-macos.tar.gz`。手动安装请准备 Python 3.11 或更新版本和 `xorriso`，解压后按包内的 `INSTALL.md` 操作。 [下载试用版](https://github.com/placenameday/SameDisc/releases/tag/v0.1.0-alpha.5)

## 使用命令行

日常可以任选一种方式。

1. **先看盘。** 输入 `samedisc` 并按回车。它显示光驱和盘型、已刻次数、可读文件列表和能否刻录。容量条合并显示已用空间与剩余可写空间。列表内过长的名称按终端宽度在中间省略。盘可以写时，在提示后拖入文件或文件夹，再按回车。直接按回车可退出。
2. **直接选文件。** 输入 `samedisc` 加一个空格，把文件或文件夹拖进去，再按回车。

```sh
samedisc '/路径/会议 资料.pdf'
```

两种方式都按盘面准备首刻或续刻。空间不足时保留已选文件，可移除其中几项或再拖入文件，然后按回车重新检查。所选文件打不开或名称冲突时会提示重新选择。如果还没插盘、盘已满或封盘，可以在插盘或换盘后按提示重新检查。确认时显示文件和容量，输入 `y` 或 `yes` 开始写入，输入 `n`、`no` 或直接回车取消。输错字母时仍停在确认处。默认保持盘可追加，写完请求挂载并自动读回。完成行显示校验结果、会话号、总用时、盘上文件数和剩余可写空间。两种入口已用模拟光驱验证。

空间不足时，清单会列出编号和文件大小。输入 `remove 2` 可移除第 2 项，`remove 1 3` 可同时移除两项。直接拖入其他文件即可添加，输入 `replace` 后可重新拖入整组文件。按回车重新核对容量，然后才会询问是否写入。

可以反复拖入同一个文件夹。SameDisc 会核对盘上同路径文件的内容，只把新增文件和目录写入下一区段。全部相同会提示没有新内容并结束。同名文件改过内容时，终端会指出冲突。想保留两个版本，可以给新版本改名再拖入。

确认时可以看到本次要写的数据量、含预留所需的空间，以及盘上剩余空间。已录单层 DVD+R 会按上一段结尾与下一写入位置之间的间隔估算。日常使用只需看盘型和空间，想查目录格式可运行 `samedisc inspect`。

交互终端用目录树显示盘上文件。确认刻录后，一行显示整体进度、当前阶段和预计剩余时间。估算结合实际读写速度与同类任务的耗时，并在有历史样本时把目录校验计入剩余时间。收尾超过平常耗时时，会用同类较慢的样本重估。依据不足时显示 `--:--:--`。读回校验通过时显示 100%，结果摘要显示实际总用时。设置 `NO_COLOR=1` 可以关闭颜色。

刻录开始后，写入与校验在独立进程中完成。误关终端后，重新打开终端运行 `samedisc status`，即可查看最近一次刻录的进度或结果。刻录期间请让 Mac 和光驱保持通电、连接。

```sh
samedisc inspect
samedisc inspect --history
samedisc plan '/路径/会议 资料.pdf'
```

`inspect` 只读检查盘面，空盘显示零区段及可用容量，`--history` 会逐段核对可读目录，包括可识别的只读数据盘。`plan` 只准备镜像和计划，之后可从同一计划确认写入。盘上文件名只显示在交互终端的盘面视图。需要供脚本读取时，可用 `samedisc --json` 或 `samedisc inspect --json` 获取脱敏结果。

## 单层 DVD 实验支持

单层 DVD-R 走相同入口。确认摘要会标明 DVD-R 刻录仍处于实验阶段。先用无重要数据的专用盘。首刻、续刻、保持开放、中文名与内容校验均已通过文件模拟，实体光驱和 Windows/Nero 互操作待验收。 [DVD-R 实盘步骤](docs/dvd-r-validation.md)

已有内容的开放单层 DVD+R 可直接拖文件续刻。SameDisc 按盘面核对目录、剩余空间和下一次写入的位置。空白 DVD+R 的首刻目前使用专用测试入口，生成 ISO9660/Joliet 首段。从第一段就用纯 UDF 的实体 DVD+R 仍待验证。 [DVD+R 试验步骤](docs/dvd-r-validation.md#单层-dvdr--专用盘首刻试验)

如果 Finder 显示的是 ISO9660/Joliet DVD 上较早的会话，运行 `samedisc open`。SameDisc 核对最新目录，以当前用户身份只读挂载，再用 Finder 打开。只有 macOS 明确要求更高权限时才会提示输入管理员密码。若 Mac 已锁屏或有文件正在使用，解锁并关闭占用的文件后再试。重新插盘后可再次运行这条命令。

分步测试时，可以先只准备第 1 段计划。

```sh
./samedisc plan --blank-test-disc
```

### 从 UDF 继续追加

已有内容的开放单层 DVD+R 可以从受支持的 UDF 1.02 目录继续追加。新会话保留旧文件的光盘地址，只写目录和新增正文。日常使用 `samedisc 文件路径`。分步核对时，可以用 `samedisc inspect --history` 查看文件系统，用 `samedisc plan 文件路径` 准备区段，再用 `samedisc append --plan PLAN_PATH` 确认写入并读回。

在这种 UDF 盘上，文件名或文件夹名只用英文、数字等 Latin-1 字符时，最长 254 个字符。名称里有汉字时，整段名称用双字节保存，上限为 127 个字符，扩展名也算在内。超过上限会在准备刻录时提示改名。Joliet 盘的上限仍是 64 个字符。

当前范围是使用单一物理分区和连续文件区段的纯 UDF 1.02 会话。UDF Bridge、带独立 Mac 目录的 HFS 混合盘、虚拟分区和其他 UDF 版本暂未支持。在由 ISO9660/Joliet 迁移到 UDF 的专用 DVD+R 上，SameDisc 从 UDF 续刻后，Finder 自动显示最新目录。该盘随后通过 Windows 读取、Nero 再续刻以及 Mac Finder 回读。SameDisc 在 Nero 写完第 8 段后又追加了第 9 段。Finder 自动挂载的 13 个文件全部通过内容校验，光盘仍可追加。用户也在 Windows 和 Nero 中确认第 9 段可读。纯 UDF 首刻后的续刻另待实盘验收。`samedisc open` 可打开已由 Finder 挂载且目录匹配的 UDF 卷。

## 专用 CD-R 验收

在 Mac 上准备空白专用 CD-R 时，用 `./samedisc plan --blank-test-disc` 查看内置 A 数据的首刻计划。SameDisc 会自动生成并校验写入数据。核对计划后，用 `append --plan` 确认并写入，再读回核对文件和可追加状态。

用 Nero 或 Windows 自带的「使用 CD/DVD 播放器」模式准备专用盘时，首刻 `work/cd-01-source/A` 的内容并保持光盘开放。测试文件可用 `python3 fixtures/sessions.py` 生成。把盘交给 Mac 后，制定一次续刻计划。

```sh
./samedisc plan --test-disc work/cd-01-source/B/*
```

计划会核对 A 的路径和内容，再显示光驱、目标区段、容量和镜像 SHA-256。确认这个计划可以实写后，在终端运行 `./samedisc append --plan PLAN_PATH`，按提示输入 `y` 确认。一次写入尝试只认一个计划，工具不会自动重试。光驱弹出或结果不明时，装回同一张盘并运行 `./samedisc verify --plan PLAN_PATH`。用计划命令显示的路径替换 `PLAN_PATH`。

写入期间请等工具返回再弹出光盘。SameDisc 会保护已开始的写入免受终端 Ctrl-C 中断。若另一终端正在写盘，`verify` 会先报告写入进行中。默认刻录入口在写前取消会清理临时任务，单独运行 `plan` 保存的计划可稍后继续。读回校验通过后会清理临时镜像，保留私有计划供再次核对。结果仍不确定时保留镜像。

专用盘计划与写入记录保存在本机私有的 `~/Library/Application Support/SameDisc/`。通常用空白专用 CD-R 的 A 首刻计划或符合项目夹具的开放 CD-R 续刻计划。两种计划均需要一台 USB 光驱。

## 光盘异常时怎么做

| 现象 | SameDisc 的处理 | 下一步 |
|---|---|---|
| 新文件放不下 | 显示含会话预留的所需容量和剩余可写容量，保留已选清单 | 移除较大的项目，或用小些的文件替换，再按回车检查 |
| Mac 临时空间不足 | 在准备新区段时检查本机空间，能估算时显示还差多少 | 腾出本机空间后按回车重查，或缩小本次选择 |
| 盘满、封盘或系统识别为只读 CD-ROM | 显示盘面状态，并可按提示重新检查 | 新文件可写到新盘。若 Finder 能打开原盘，可以复制所需文件 |
| 所选文件无法使用 | 显示问题，回到文件选择 | 文件找不到时重新拖入。同名或不兼容的文件可改名后再选 |
| 光驱报告坏轨、目录无法验证或扇区读出失败 | 停止写入，可以检查各已写会话的目录 | 运行 `./samedisc inspect --history`，找出仍能读出目录的旧会话 |
| 光驱忙碌、等待读回或写入结果不明 | 保留写入记录和已验证镜像，通过原计划读回复查 | 等光驱空闲后运行 `./samedisc verify --plan PLAN_PATH` |
| 光盘卸载后，写入尚未开始即中止 | 核对原盘并尝试恢复挂载，报告恢复结果 | 若系统无法恢复，可在磁盘工具中重新挂载已确认的原盘 |

`inspect --history` 只报告区段、目录验证状态和文件数量。`verify --plan` 按原计划校验指定区段，即使盘已封盘、写满或后来继续追加。校验结果另带盘面可写状态。`--json` 在可处理的异常中提供 `reason` 和 `hint`，容量不足时还提供 `required_blocks` 和 `free_blocks`。已拒绝、写入未开始、读回待定或校验失败的作业结果均使用非零退出码，主动取消仍正常退出。

## 开发与测试

在 macOS 上用 Python 3.11 或更高版本运行。测试依赖 PATH 中的 `xorriso`、`isoinfo` 和 `mkisofs`。后两者来自 cdrtools。 源码检出后可运行 `./samedisc --help`。使用 `python3 scripts/bundle.py` 可在 `work/dist/samedisc` 生成单文件命令。

以下命令使用合成来源复现镜像构建。计划和生成的镜像保存在本机私有临时目录。

```sh
./samedisc inspect --fixture windows

preview_dir=$(mktemp -d)
printf 'SameDisc preview\n' > "$preview_dir/note.txt"
plan_path=$(TMPDIR="$preview_dir" ./samedisc plan --fixture nero "$preview_dir/note.txt" --json \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["plan_path"])')
./samedisc build --plan "$plan_path" --json
```

```sh
python3 tests/offline_sessions.py
python3 tests/offline_sessions.py --backend xorrisofs
python3 tests/windows_mastered_import.py
python3 tests/cli_preview.py
python3 tests/preview_boundaries.py
python3 tests/workspace_capacity.py
python3 tests/dedicated_workflow.py
python3 tests/dvd_r_workflow.py
python3 tests/dvd_plus_data_workflow.py
python3 tests/macos_visibility.py
python3 tests/joliet_parents.py
python3 tests/udf_append_workflow.py
```

这些测试覆盖 CD Mode 1、XA Form 1、DVD 2048 字节扇区、中文名、混合区段、计划校验、盘满和短读。CD-R 和 DVD-R 的物理写入流程都可以用文件模拟。`macos_visibility.py` 在 macOS 只读挂载合成镜像，核对 Finder 所依赖的原生文件系统视图。测试使用生成的夹具，无需实体光盘。

## 反馈试用结果

欢迎报告遇到的问题，也欢迎告诉我们哪些光驱和盘型成功完成续刻。请附上 `samedisc --version`、macOS 版本、盘型和操作步骤。如果做过跨平台测试，可注明 Windows 或 Nero 能否看见新增文件、能否继续追加。公开反馈请使用合成文件名和脱敏截图，保留原始办公文件在本机。 [提交反馈](https://github.com/placenameday/SameDisc/issues)

## English

Install with `brew install placenameday/tap/samedisc`. To check the installation without a disc, run `samedisc inspect --fixture nero --json`. [Download the macOS trial](https://github.com/placenameday/SameDisc/releases/tag/v0.1.0-alpha.5) · [Report an issue](https://github.com/placenameday/SameDisc/issues)

SameDisc is a macOS CLI for appending files to open data discs. Drop the same folder again to add new files. The CLI checks matching files by content, asks before writing, and verifies the recorded session. CD-R and a dedicated DVD+R have been tested across macOS, Windows, and Nero. File-backed tests cover ordinary single-layer DVD+R media with ISO9660/Joliet or supported UDF 1.02 layouts. DVD-R physical validation is pending. [CLI design](docs/tool-design.md)

[MIT License](LICENSE)
