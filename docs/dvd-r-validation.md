# DVD-R 实盘验收

当前开发版支持单层 DVD-R 的实验流程，文件系统使用 ISO9660 + Joliet。离线已经走通首刻、两次追加和读回。首个实盘目标是测到 Mac 实际写入地址和是否保持开放，再确认 Windows 资源管理器能打开全部文件、Nero 能接着刻。

新数据 DVD 优先验证纯 UDF。当前待解决的是第一次续刻后 Finder 是否会自动打开最新区段。合成镜像已经证明新 UDF 目录能引用原位置的旧文件，纯 UDF 多区段的默认挂载仍待实体盘验证。切换默认格式前，需要确认 Windows 读取、Nero 续刻、中文路径与文件校验均通过，并保持盘可追加。 [GitHub issue #1](https://github.com/placenameday/SameDisc/issues/1)

## 第一张 · SameDisc 首刻

1. 插入一张空白的单层 4.7 GB DVD-R，把 USB 光驱交给 Mac。运行 `./samedisc inspect --json`。预期介质为 `DVD-R`、原因为 `BLANK_DISC`。若类型、连接或状态有异常，先做只读检查。
2. 运行 `./samedisc plan --blank-test-disc`。它识别 DVD-R 并准备内置 A 组的 4 个合成文件。核对光驱、目标地址 LBA 0、可用空间、预算和 SHA-256。经本次明确授权，再用 `./samedisc append --plan PLAN_PATH` 并按提示输入 `y`。将 `PLAN_PATH` 替换为计划显示的路径。
3. 首刻结束后核对读回 SHA-256 和可继续追加状态。若需单独复查，运行 `./samedisc verify --plan PLAN_PATH`。用 Finder 打开合成目录，确认 4 个文件和中文名。记录真实起点、下一可写地址（NWA）以及剩余块数。
4. 继续测 SameDisc 的第 2 段时，用 `./samedisc plan --test-disc work/cd-01-source/B/*`。它会先校验盘上的 A 组。经新一次授权再刻，确认最新目录中合计 6 个文件，A 组内容和数据地址保留。
5. 在 Windows 资源管理器里核对 6 个文件。用 Nero 的继续多区段功能追加 C 组，保持盘可追加。回到 Mac 检查三段目录、8 个合成文件的路径和 SHA-256。完整的 DVD-02 验收还会用一个独立的合成文件，验证 SameDisc 能在 Nero 写完后接着刻。 [Nero 多区段说明](https://support.nero.com/en/support/solutions/articles/44002393128-how-to-burn-a-multisession-disc)

A、B、C 组沿用现有的 `work/cd-01-source/`，相对路径及预期摘要在同目录的 `manifest.json`。干净检出时可用 `python3 fixtures/sessions.py` 生成。

## 第二张 · Nero 首刻

使用另一张空白单层 DVD-R。在 Nero Burning ROM 新建 DVD 数据项目，选择 **DVD-ROM (ISO)**、**ISO 9660 + Joliet** 和**开始多区段光盘**。把 A 组的内容放到盘根，取消封盘。回到 Mac 先运行 `./samedisc inspect --history`，再用 B 组准备续刻计划。按当次授权刻完后，在 Windows 资源管理器核对 A、B 组，并在 Nero 继续多区段追加 C 组。最后回到 Mac 核对盘面、路径、SHA-256 和可追加状态。 [Nero 文件系统选项](https://install.nero.com/eng/downloads/test-files/test-pdf.pdf#page=30)

每轮记录光驱型号和固件、刻录软件与系统版本、实际轨道起点、NWA、容量变化以及各端文件校验结果。若写入地址、读回或是否开放与计划有出入，保存本次结果并暂停后续写入，用原计划只读复查。当前 ISO 记录的单文件上限为 4 GiB 减 1 字节。DVD+R、双层、可擦写介质及 UDF 另行验证。

## 单层 DVD+R · 专用盘首刻试验

`samedisc` 以当前 MMC 配置和整盘节点的介质类型核对 DVD+R。光驱状态有时会显示 DVD+RW，真实的 DVD+RW 继续作为可重写介质另行验证。单层 DVD+R 可用 `samedisc plan --blank-test-disc` 准备 4 个 A 组合成文件。计划核对空白状态、LBA 0、2,048 字节扇区、插入绑定和容量，并标记为实验。已有内容的普通盘可在日常入口拖文件续刻，也能直接传入路径。仅专用验收的 `--test-disc` 模式额外核对 A 组。 [xorriso 介质分类](https://manpages.debian.org/trixie/xorriso/xorriso.1.en.html)

首轮目标是确认原生写入保留正确起点、读回与计划镜像一致，以及设备仍报告可续写地址。用这一轮的实际容量变化核对暂用的保守预算。后续 DVD+R 续刻需按实际轨道形态和 Windows/Nero 读回独立验证。

一次专用盘首刻已通过。轨道从 LBA 0 起，共 464 块。镜像的 188 块完整匹配，Mac 挂载后 4 个合成文件的 SHA-256 全部通过。下一可写地址为 2512。Windows 资源管理器可读第 1 段，Nero 在 LBA 2512 成功追加第 2 段。SameDisc 只读核验最新的 Joliet 目录，确认 4 个原文件保留且新增文件可读。

这张 DVD+R 的第 4 段有 8 个文件。用户确认 Windows 资源管理器能直接看到新增内容，Mac 重新插盘后 Finder 仍打开首段的 4 个文件。用户用 `samedisc open` 经管理员授权成功打开了最新会话。现在命令先以普通用户身份尝试只读挂载。macOS 返回权限不足时才请求管理员授权，设备忙时保留原挂载。普通用户已在合成双区段镜像上打开最新目录，6 个文件的 SHA-256 全部匹配。实体盘的免密切换仍待解锁状态实测。 [macOS 挂载手册](https://keith.github.io/xcode-man-pages/mount_cd9660.8.html)

`samedisc plan --test-disc <新增路径…>` 为专用 DVD+R 准备续刻计划。它核验第 1 段 A 组文件以及最新目录对它们的引用，再按当前下一可写地址生成镜像。SameDisc 已在 LBA 5168 接续 Nero 写入第 3 段。写后核对镜像和 7 个文件，包括 5 个原文件和 2 个新增合成文件。下一可写地址为 7680。Finder 默认挂载仍显示第 1 段，第三段的 Windows/Nero 读回待验。

### Finder 自动选择最新会话的离线对照

可在装有 `mkisofs` 的 Mac 上运行 `python3 tests/dvd_udf_visibility_probe.py` 复现。程序生成并挂载临时文件镜像，逐项比对默认卷、文件名和文件内容。

在 macOS 27.2.1 上用系统磁盘映像工具只读打开合成镜像。首段使用 ISO9660/Joliet，后续两段加入 UDF 并在各段重新写入全部测试文件，macOS 自动打开了第三段，4 个文件的 SHA-256 全部匹配。改用 `mkisofs -udf -M` 导入旧文件时，macOS 自动打开第二段且三个文件名正确，但两个旧文件无法读取。若首段也使用混合格式，或在混合格式之后再追加普通 ISO，对照样本均打开首段。这组文件镜像缺少实体光驱的会话信息。后续在专用 DVD+R 上验证了纯 UDF 会话保留原文件位置、Finder 自动选中最新会话，以及 Windows 读取和 Nero 再追加。 [ECMA 多区段 DVD+R 格式，第 6.13.1.4 节](https://ecma-international.org/wp-content/uploads/ECMA_TR-112-3_1st_edition_december_2023.pdf#page=156)

已有普通单层 DVD+R 的日常续刻在文件镜像上验证。ISO9660/Joliet 和支持的纯 UDF 1.02 各自接受自选内容作为来源。实体 UDF 已验证至 Windows 读取、Nero 追加和 Finder 回读。在同一张专用 DVD+R 上，SameDisc 已接续 Nero 写入的第 8 段，在 LBA 20752 追加第 9 段。12 个旧文件的路径、大小、数据地址和 SHA-256 与写前一致，新增文本的 76 字符中英文名称完整。macOS 自动挂载最新目录，13 个文件全部读回通过。光盘仍开放，下一可写 LBA 为 23344。用户已在 Windows 和 Nero 中确认第 9 段可读。

### 单层 DVD+R 续刻所需空间

第 9 段镜像为 544 个扇区（1.06 MiB）。写后下一可写地址前进了 2,592 个扇区（5.06 MiB），其中 2,048 个扇区是会话之间的间隔。

单层 DVD+R 的上一段实测间隔为 2,048 个扇区时，预检把镜像大小向上对齐到 16 个扇区，加上 2,048 个区段间隔、2,048 个保持可追加所需的空闲扇区，以及暂定的 512 个光驱填充余量。按第 9 段重算，需要 10.06 MiB 可写空间。间隔异常时使用至少 128 MiB 的间隔预留。512 个扇区是按现有光驱实测留出的余量，接近满盘的表现仍待实盘验证。第 191 段按规范必须封盘，SameDisc 会在写入前提示换盘。 [ECMA-349 表 12 及第 23.2 节](https://www.ecma-international.org/wp-content/uploads/ECMA-349_4th_edition_june_2008.pdf#page=79)

### 光驱报告的轨道长度与 UDF 镜像长度

上述 DVD+R 的 ISO 首刻镜像为 188 块，光驱报告 464 块，相差 276 块。文件后端按同样的差值复现了旧版本的 UDF 读回失败。SameDisc 按计划镜像的实际长度核对 SHA-256，再根据盘上的 UDF 锚点定位目录。常规尾锚位置全零时，最多检查 1,024 个 2 KiB 扇区的尾部填充。只有填充全零且三个锚点的位置、校验值和目录指针均吻合才接受。合成盘覆盖写后读回、历史复查、导入 Nero 目录再追加。同一光驱写入第 9 段 UDF 时，计划镜像与实录轨道均为 544 块，本次实测尾部填充为 0 块。
