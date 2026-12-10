# SameDisc CLI v0.1 设计

首版做一个名为 `samedisc` 的轻量 CLI。直接给出文件路径可启动刻录流程，也可先运行裸命令看盘，再在提示后拖入文件。程序根据当前光盘选择首刻或追加，显示写入计划并等待确认，默认保持盘可追加，写入后自动尝试读回。诊断和写后核对也可以分别运行。后续的原生 SwiftUI 单窗口应用复用同一套核心和确认流程。

当前开发版本可直接运行 `./samedisc <路径…>`，也可用 `python3 scripts/bundle.py` 构建放进 PATH 的单文件命令。实体盘预检可运行 `plan <路径…>`。专用盘验收也可用 `plan --blank-test-disc`、`plan --test-disc <路径…>`，之后经确认用 `append --plan`，用 `verify --plan` 只读复查。离线续刻镜像可通过 `plan --fixture nero|windows <路径…>` 和 `build --plan` 复现。

## 首版范围

- **首个目标介质**是已经写过、仍开放的 ISO9660/Joliet CD-R。兼容 Nero 和 Windows 资源管理器「使用 CD/DVD 播放器」写入的来源盘。按实际轨道格式选择 Mode 1 或 XA Form 1，保留中文名、目录层级和旧文件的数据地址。
- **第一批开发**实现只读检查、追加预览和合成镜像生成。随后接入经授权的专用盘续刻与读回。同一入口自动识别单层 DVD-R，确认摘要标记实验状态。DVD+R、可擦写介质、Windows Live File System/UDF 和旧盘恢复单独验收。 [DVD-R 实盘步骤](dvd-r-validation.md)
- **已知依据**包括单张 CD-R 上 Mac 与 Nero 的实体接续、Mac 续刻后 Windows 写入并由 Mac 读回，以及两种来源的离线回归。受控验收使用已知清单的专用盘。 [复现离线测试](../README.md#开发与测试)

## 命令与交互

| 命令 | 行为 |
|---|---|
| `samedisc` | 查看光驱、盘型、已刻次数、可读文件、剩余空间和可写状态。可写时拖入文件进入同一刻录流程。 |
| `samedisc inspect [--json]` | 只读显示光驱、介质、最新区段、目录类型、是否可追加及剩余空间。显示无法追加的具体原因。 |
| `samedisc plan <路径…> [--json]` | 预览要加入盘根的文件和目录。每个顶层路径保留原名，重复的目录可合并，文件冲突必须处理。显示新旧文件数、预计占用和可用预算，并返回本机计划路径。 |
| `samedisc build --plan <计划> [--json]` | 生成并校验新区段镜像，返回已验证的计划路径及 SHA-256。供离线验证和未来 UI 使用。 |
| `samedisc <路径…>` | 日常刻录入口。检查介质并准备首刻或追加，确认后写入，保持盘可追加并尝试读回。 |
| `samedisc append --plan <已验证计划>` | 从已验证计划继续到确认和写入，与日常入口共用全部复核。 |
| `samedisc verify --plan <写入计划> [--json]` | 只读复查。光驱弹出后可重插原盘继续校验，或用来判断一次中断写入的结果。 |

所有命令均提供 `--help`。人读输出默认简短，优先显示状态、占用和下一步。当前预览只支持一台光驱，检测到多台时会停止，明确指定设备的入口留待实盘阶段验证。设备缺失时说明如何恢复。文件、镜像、盘面任一项变化都会让已验证计划失效。

`inspect --history` 可逐段核对已录目录，只输出会话号、可验证的目录文件数和原因码。遇到坏轨或无法校验的最新目录时，可据此定位早期目录。目录可读与文件正文完整分别验收。

以下是界面文案示例，数字为示意。

```text
$ samedisc ./讲义.pdf ./附录
Checking the disc and preparing your files…

 Review append
   CD-R · Session 3 → 4 · USB Optical Drive (disk4)

 Selected
   •  讲义.pdf
   •  附录

   Files  15 kept · 3 added
   Space  14.0 MiB needed / 510.0 MiB free
   Disc stays open for appending

   ›  Write to disc? [y/N]
```

日常看盘页先显示盘面状态、盘型与会话数，下一行显示容量。文件大小右对齐。交互终端用青色标识主要操作，绿、黄、红分别标识就绪或校验通过、警告和失败。符号和状态文字在 `NO_COLOR` 模式下仍可阅读。

确认摘要显示所选文件或文件夹、光驱、目标会话和容量。区段起点（NWA）、计划路径和完整镜像 SHA-256 可在显式预览中查看。输入 `y` 或 `yes` 确认。终端直接回车会取消，默认入口会清理尚未尝试写入的任务。确认后用固定宽度的单行显示整体进度、当前阶段和预计剩余时间。整体进度按阶段区间推进，阶段内纳入 `drutil` 报出的写入百分比和实际读回扇区比例。剩余时间按近期传输速度、同类任务的收尾耗时和读回速度估算。样本不足或读数过期时显示占位。读回校验通过时显示 100%。结果摘要显示实际总用时、会话、文件数、校验结果和可追加空间。读回尚未完成时给出复查命令，脚本可通过状态码和 JSON 的 `status` 继续处理。

## 共享核心

- **读取盘面。** 复用 `scripts/cd_device.py` 和 `scripts/iso9660.py` 的只读逻辑。CD-R 从 2352 字节原始扇区提取数据。DVD-R 在核对整盘设备后读取 2048 字节逻辑块。两者都在已核对的轨道边界内检查 ISO9660/Joliet 描述符、目录和大小端路径表。
- **计划。** 维护盘面快照、源文件清单和追加目标。提前检查中文名能否按 Joliet 原样保存、大小写和规范化后的同名、文件与目录冲突，以及容量。预览容量是估算，生成后根据镜像实测大小加保守的区段开销再比较可用块数。
- **生成。** 复用已经验证的 xorriso 路线，只对本地普通文件工作。按 NWA 放置新区段，旧文件继续引用盘上原地址。独立解析器检查旧文件路径、大小、地址，以及新增文件内容 SHA-256。镜像和计划写完且验证通过后才标记可写。
- **追加与读回。** macOS 适配层使用 `drutil` 追加并保持开放，完成操作设为挂载，便于就地读回。写完核查新区段起始地址、镜像哈希、目录、可追加状态和新文件内容。专用测试盘的产品验收还逐项比对已知清单中的旧文件哈希。 [drutil 手册](https://keith.github.io/xcode-man-pages/drutil.1.html)

DVD-R 实验路线沿用 `drutil` 接收已验证 ISO，并请求写后挂载。写前以本机插入记录、光驱、轨道和 NWA 绑定计划，续刻另外保存源目录的 SHA-256。读回可容许 macOS 重新注册介质，但须核对旧轨道、源目录摘要和新区段镜像摘要。DVD-R 容量估算计入 16 扇区对齐、首个边界的最低位置和 128 MiB 暂定预留。若观测到更大的上一段间隔，按该间隔预留。本机烧录器的实际地址和容量消耗需用专用盘测量。

首版用 Python 标准库组织命令、计划、进度和错误，复用现有 Python 解析器。外部依赖为本机的 macOS 工具和镜像生成所需的 xorriso。安装方式和最低版本在实施时单独验证。

## 计划与一次性写入

计划有版本号，先预览，生成和校验通过后才可以提交。写入前即时复查光驱与盘的身份、完整轨道布局、下一可写地址、容量、新文件和镜像哈希。设备节点只用于定位光驱。目录损坏、封盘、空间不足、未知模式或换盘时，显示原因并停在确认之前。

预览计划带规范化内容摘要，构建会核对计划摘要、源镜像和新增文件。合成新区段的卷标为 `SAMEDISC`，预览时显示并在生成后校验。盘面浏览只在交互终端显示经核对的 Joliet 相对路径。JSON、重定向的盘面检查及日志保留脱敏统计。文件名保留原拼写，对大小写和 Unicode 规范化后重名的路径报错。含启动记录、隐藏记录或非 Joliet 的额外卷描述符时停止追加准备。

提交时按设备独占一次写入，并先落盘记录尝试。区分已确认尚未启动、正在写入、等待读回和状态未知。已启动的任务只能读回复查，工具退出或状态不明时不自动重试。独立后台进程持有光驱锁，负责写入和读回，无需常驻服务。终端退出时后台进程继续运行。`samedisc status` 读取最近一次任务在本机保存的进度或结果。镜像、临时清单和未完成状态放在本机仅当前用户可访问的任务目录。读回成功后清理临时镜像，常规结果和日志只保留脱敏统计及原生工具退出码。办公盘按当前项目规则只读，私有目录和内容不进入计划、镜像或日志。

## 实盘耗时的影响因素

- **光驱、固件和盘型。** 同一光驱对 CD-R、DVD-R 和可擦写介质可能选用不同写速和转速策略。同盘型的介质也有不同的额定写速，光驱会按支持的组合选择策略。SameDisc 按光驱与盘型分组，用本次实际进度估算写速。 [LG 光驱规格](https://www.lg.com/us/support/products/documents/LG-Data-Storage-Spec-GP70NS50-121306-PR.pdf#page=2) · [ECMA-394 多速 CD-R](https://ecma-international.org/publications-and-standards/standards/ecma-394/) · [Pioneer 写入策略说明](https://pioneer.jp/device_e/product-e/ibs/device_e/dev00003r_e.html)
- **首刻、续刻和盘上位置。** CD-R 每个会话含导入区、数据区和导出区，DVD-R 的增量写入有自己的边界区。支持恒定角速度或分区写入的光驱在不同盘上位置可能有不同吞吐量。首刻与续刻已分组，进一步比较时可以用计划已有的下一可写地址和会话数，分别观察收尾时间和实际写速。 [NEMA CD-R 区段结构](https://dicom.nema.org/medical/dicom/2022c/output/chtml/part12/sect_F.2.html) · [ECMA-359 DVD-R 增量写入](https://www.ecma-international.org/wp-content/uploads/ECMA-359_1st_edition_december_2004.pdf#page=139) · [LG 光驱速度策略](https://www.lg.com/us/support/products/documents/LG-Data-Storage-Spec-GP70NS50-121306-PR.pdf#page=2)
- **镜像大小、文件数和目录。** SameDisc 先生成 ISO 镜像，再按扇区写入光盘。对实际写入时长，直接的输入是镜像块数。PDF、Word、图片等文件在组成镜像之后统一按数据扇区处理。文件数和目录结构会改变镜像元数据和目录校验工作量。比较这项影响时固定镜像大小，用少数大文件和大量小文件对比镜像准备与目录校验各自的时长。 [ECMA-119 的卷与文件结构](https://ecma-international.org/publications-and-standards/standards/ecma-119/) · [SameDisc 独立读回](../scripts/dedicated_cd.py)
- **介质状态和实际波动。** 盘片质量、读回重试和接驳情况可能影响完成时间。用同一批次盘片和同一光驱比较样本，对同时改变的条件保留记录。已有资料说明这些变量为何相关，量化它们在本机上的影响需要实盘计时。 [加拿大文物保护研究所的光盘质量说明](https://www.canada.ca/en/conservation-institute/services/conservation-preservation-publications/canadian-conservation-institute-notes/longevity-recordable-cds-dvds.html)

## 给 SwiftUI 留的接口

- 核心返回数据和结果，CLI 负责文字、确认提示和退出状态。SwiftUI 初版可在本机启动同一个可执行文件，无需重写光盘逻辑，也无需后台服务。
- `--json` 的标准输出返回一份带 `schema_version` 的结果，进度提示走标准错误。约定稳定字段 `status`、`reason`、`plan_id`，以及光盘和验证结果。错误结果可附 `hint`，容量不足时附 `required_blocks`、`free_blocks`，单位均为 2,048 字节的用户数据块。机器调用依靠字段和原因码，文案可翻译。需要连续进度时再增加独立的 `--events` 事件流。
- SwiftUI 先展示已验证计划，再在用户点击确认后提交对应的 `plan_id`。实现时为确认定义单次提交接口，沿用 CLI 的即时复核和写入记录。普通机器调用和预览都无法直接触发物理写入。

建议状态与原因码如下，供终端和 UI 共用。

| 字段 | 首版取值示例 |
|---|---|
| `status` | `planned`、`ready`、`rejected`、`cancelled`、`awaiting_readback`、`verified`、`verify_failed`、`write_unknown` |
| `reason` | `NO_DISC`、`UNSUPPORTED_FORMAT`、`DISC_CHANGED`、`NAME_CONFLICT`、`INSUFFICIENT_SPACE`、`IMAGE_MISMATCH`、`READBACK_MISMATCH` |

## 开发和验收顺序

1. 实现 `inspect`、`plan`、`build`，从现有脚本抽取共享读取和生成逻辑。用 Nero 风格、Windows 风格与混合轨道夹具跑完整命令，验证旧地址、中文名、SHA-256 和失败提示。
2. 实现 `append` 和 `verify`。先用模拟设备状态覆盖确认、换盘、容量不足、重复提交和中断恢复。用专用 CD-R 按单次授权实写，并在 Mac、Windows Explorer 和 Nero 验收。DVD-R 单独验收。
3. 完成 P0 后接 SwiftUI。一个窗口包含盘面状态、待追加文件、占用、确认和读回结果。界面沿用同一验证结果和写入条件。

[返回项目首页](../README.md)
