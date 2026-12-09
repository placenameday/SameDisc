# MacDiscAppend

为 macOS 做一个轻量的光盘续刻工具，让 Nero 和 Windows 自带刻录写过的开放 CD-R 能接着刻，并保留中文文件名、目录和已有文件。首个目标是 ISO9660/Joliet CD-R，DVD-R 单独验证。

项目目前提供 CD-R 读取、区段镜像生成与校验的原型，以及可复现的合成测试。`macdisc` 命令正在筹备，接口见 [CLI v0.1 设计](docs/tool-design.md)。

## 开发与测试

在 macOS 上用 Python 3 运行。测试依赖 PATH 中的 `xorriso`、`isoinfo` 和 `mkisofs`。后两者来自 cdrtools。

```sh
python3 tests/offline_sessions.py
python3 tests/offline_sessions.py --backend xorrisofs
python3 tests/windows_mastered_import.py
python3 tests/macos_visibility.py
```

前三条生成并校验本地合成镜像，覆盖 Mode 1、XA Form 1、中文名和混合区段。最后一条在 macOS 只读挂载合成镜像，核对 Finder 所依赖的原生文件系统视图。测试使用生成的夹具，无需实体光盘。

提交问题时请提供可复现的合成数据或脱敏结果。目录清单、卷标和实际办公盘镜像请留在本机。

## English

MacDiscAppend is an early-stage macOS tool for continuing open ISO 9660/Joliet CD-R sessions, including discs recorded with Nero or Windows Explorer. The repository contains the prototype core, synthetic tests, and a [CLI design](docs/tool-design.md). DVD-R support will be validated separately.

[MIT License](LICENSE)
