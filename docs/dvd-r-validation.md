# DVD-R 实盘验收

当前开发版支持单层 DVD-R 的实验流程，文件系统使用 ISO9660 + Joliet。离线已经走通首刻、两次追加和读回。首个实盘目标是测到 Mac 实际写入地址和是否保持开放，再确认 Windows 资源管理器能打开全部文件、Nero 能接着刻。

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

`samedisc` 以当前 MMC 配置和整盘节点的介质类型核对 DVD+R。光驱状态有时会显示 DVD+RW，真实的 DVD+RW 继续作为可重写介质另行验证。单层 DVD+R 可用 `samedisc plan --blank-test-disc` 准备 4 个 A 组合成文件。计划核对空白状态、LBA 0、2,048 字节扇区、插入绑定和容量，并标记为实验。核验过 A 组的盘可在日常入口拖文件续刻，也能直接传入路径。 [xorriso 介质分类](https://manpages.debian.org/trixie/xorriso/xorriso.1.en.html)

首轮目标是确认原生写入保留正确起点、读回与计划镜像一致，以及设备仍报告可续写地址。用这一轮的实际容量变化核对暂用的保守预算。后续 DVD+R 续刻需按实际轨道形态和 Windows/Nero 读回独立验证。

一次专用盘首刻已通过。轨道从 LBA 0 起，共 464 块。镜像的 188 块完整匹配，Mac 挂载后 4 个合成文件的 SHA-256 全部通过。下一可写地址为 2512。Windows 资源管理器可读第 1 段，Nero 在 LBA 2512 成功追加第 2 段。SameDisc 只读核验最新的 Joliet 目录，确认 4 个原文件保留且新增文件可读。

在这张 DVD+R 上，Finder 自动挂载的卷仍显示第 1 段。SameDisc 可从盘面列出并核验最新目录。`samedisc open` 用 macOS 的 `mount_cd9660` 按最新起始扇区做临时只读挂载，并打开 Finder。第一次切换视图时由 macOS 请求管理员权限。若验证失败，会尝试恢复默认挂载。当前已用模拟设备核对挂载、目录校验和恢复行为，实体盘的指定会话挂载待验证。 [macOS 挂载手册](https://keith.github.io/xcode-man-pages/mount_cd9660.8.html)

`samedisc plan --test-disc <新增路径…>` 为专用 DVD+R 准备续刻计划。它核验第 1 段 A 组文件以及最新目录对它们的引用，再按当前下一可写地址生成镜像。SameDisc 已在 LBA 5168 接续 Nero 写入第 3 段。写后核对镜像和 7 个文件，包括 5 个原文件和 2 个新增合成文件。下一可写地址为 7680。Finder 默认挂载仍显示第 1 段，第三段的 Windows/Nero 读回待验。
