# 伪回锁（Pseudo-Relock / NO_AVB GREEN-Locked）与厂商适配

[返回 README](../../README.md) | [新设备适配完整指南](new-device-guide.md) | [小米设备适配速查](xiaomi.md) | [联想设备适配速查](lenovo.md)

本文说明 PABL-FB 的伪回锁机制、验证口径、小米/红米/红魔/拯救者四类设备的适配状态，以及主机端编排工具 `scripts/pseudo_relock.py` 的完整用法。

## 1. 原理

伪回锁 = Bootloader 物理上仍处于解锁态，但 PABL-FB 在 Post-ABL 阶段把设备伪装成「已上锁 + Verified Boot GREEN」交给 Android：

- KeyMint：通过 `QCOM_VERIFIEDBOOT_PROTOCOL` 把 `BootState.Color` 置为 `GREEN`、`IsUnlocked=0`，并使用原厂 `vbmeta_system` 的 OEM 公钥（`PkSrc=vbmeta_system_a` / `xbmeta_a`），调用 `KeyMasterSetRotAndBootState` 与 `SetVerifiedBootHash+SPU`。
- bootconfig：写入 `androidboot.verifiedbootstate=green`、`androidboot.vbmeta.device_state=locked`，并给出与原厂整链一致的原厂 `vbmeta.digest` / `vbmeta.size`（VBH）。
- 不写 RPMB、不改 `devinfo`、不擦除数据；设备依旧可以通过 PABL-FB 的 Fastboot 刷写，解锁态随时可恢复。

固件侧默认路径即 spoofed GREEN/Locked（`vb-mode = noavb-green`，`noavb-orange = no`）；`fastboot oem noavb-orange 1` 才切换到使用真实解锁凭据的 `noavb-orange`。因此「实现伪回锁」= 让目标机型具备 NO_AVB 引导条件（零空洞更名 GPT + 保留 NO_AVB 路径的原厂签名 `abl` + PABL-FB 设备档案），并保证 VBH 与原厂整链一致。

| 模式 | 物理锁态 | Android 看到 | KeyMint 凭据 | 清数据 | 可刷写 |
| --- | --- | --- | --- | --- | --- |
| `noavb-green`（伪回锁，默认） | 解锁 | green / locked | GREEN + 原厂 OEM 公钥 | 否 | 是（PABL-FB Fastboot） |
| `noavb-orange`（真实 ORANGE） | 解锁 | orange / unlocked | ORANGE + 真实解锁状态 | 否 | 是 |
| `avb2-passthrough` | 解锁或锁定 | 取决于原厂 ABL | 原厂 ABL 透传 | 否 | 视透传门控 |
| 真回锁（RPMB / `oem lock`） | 锁定 | green / locked | GREEN + 原厂公钥 | 是 | 否 |

## 2. 设备与平台支持矩阵

适配状态由 `config/pseudo_relock/families.json` 声明，已建档档案由 `config/devices/<soc>/<device>.json` 自动发现；用 `python scripts/pseudo_relock.py families` 与 `profiles` 查看实时结果。

| 厂商族 | 代表机型 | SoC | 平台 | 伪回锁现状 |
| --- | --- | --- | --- | --- |
| 小米 / 红米 | Xiaomi 15 (`dada`)、15 Pro (`haotian`)、15 Ultra (`xuanyuan`)、Pad 8 Pro (`piano`)、Redmi K90 (`annibale`)、K90 Ultra (`warsaw`)、Turbo 4 Pro (`onyx`) | SM8750 / SM8735 | `PakalaPkg` | 已建档，`noavb-green` 可用；`dada`/`onyx` 带静态 VBH 基线，其余首次安装后捕获 VBH |
| 小米 / 红米 (8 Gen 2) | Redmi K60 Pro (`socrates`)、Xiaomi Pad 6S Pro 12.4 (`sheng`) | SM8550 | `KailuaPkg` | 已建档 `sm8550/xiaomi-socrates`、`sm8550/xiaomi-sheng`（覆盖层/PatchedBinaries/Sm8550 硅片层取自上游 `mu_aloha_platforms`），NO_AVB 伪回锁在该平台**待真机验证**；无静态 VBH |
| 小米（参考） | Xiaomi 12S (`mayfly`) | SM8475 | `WaipioPkg` | `supports_no_avb=false`，仅 AVB2 透传，不提供伪回锁 |
| 红魔 (RedMagic / nubia) | 红魔 10 系列 (`NX789S`) | SM8750 | `PakalaPkg` | 已建档 `sm8750/nubia-rm10`（上游并入，含 `Device/nubia-rm10` 覆盖层），`noavb-green` 可用；无静态 VBH，首次安装后需捕获 |
| 红魔 (RedMagic / nubia) | 红魔电竞平板 3 Pro（`NP05J`） | SM8750 | `PakalaPkg` | 已建档 `sm8750/nubia-np05j`（`Device/nubia-np05j` 覆盖层：2400×1504 面板、xbl_config 内存映射、NP05J 原厂 DXE / RawFiles），`noavb-green` 可用；无静态 VBH，首次安装后需捕获 |
| 红魔 (RedMagic / nubia) | 红魔 9 系列 / 红魔 8 系列 | SM8650 / SM8550 | 无 / `KailuaPkg` | 红魔 9 系列（SM8650）无硅片层；红魔 8 系列（SM8550）已有 `KailuaPkg` 平台层，可按指南建档 |
| 拯救者 (Lenovo Legion) | 拯救者 Y900 13" (`TB522FU`) | SM8750 | `PakalaPkg` | 已建档，`noavb-green` 可用，首次安装后需捕获 VBH |
| 拯救者 (Lenovo Legion) | `TB710FU` 及其他拯救者平板 | SM8650 等 | 无 / 待建 | 仅能力开关参考，需先补硅片层或按指南建档 |

`python scripts/pseudo_relock.py families` 会给出同一张表及 `needs-adaptation` / `blocked-soc` 的具体说明。

## 3. 各厂商适配要点

### 3.1 小米 / 红米

- 复用 `OemPlatformLibXiaomi`（`has_xiaomi_miproduct_noavb_patch`：运行时修补 HyperOS 4 一阶段 `init` 的 `InjectMiProductMountEntries` 相关 `avb` 位）。
- 进 PABL-FB 的物理键为 `Vol Up + Vol Down`（`fastboot_hotkey=vol_up_down`）。
- 部分 HyperOS 4 基线自带的 `abl` 已移除 `LoadImageAndAuthVB1` / NO_AVB 路径（如 `dada` 的 `OS4.0.5.0.XOCCNXM` 自带 `abl`），必须换回仍保留 NO_AVB 路径的官方签名旧版 `abl`；`xbl` 保持原机版本，并先核对 ARB。
- 新机型建档完成后，在 `config/devices/<soc>/<device>.json` 增加 `no_avb_vbh`（参考 `sm8750/xiaomi-dada.json` 的 `source` 字段写明链分区组成），或首次启动后在系统内捕获。
- 骁龙 8 Gen 2（SM8550）已接入 `Sm8550` + `KailuaPkg` 平台层，并建档 `sm8550/xiaomi-socrates`（Redmi K60 Pro，1440×3200）与 `sm8550/xiaomi-sheng`（Xiaomi Pad 6S Pro 12.4，3048×2032，Wi-Fi 平板 `wifi_only_no_imei=true`）。设备覆盖层（`Binaries`、`PatchedBinaries`、`ACPI/DSDT.aml`、`linux-*.dtb`、`PlatformMemoryMapLib` 等）与硅片层取自上游 `mu_aloha_platforms@14ef986`；平台侧补齐了 PABL-FB 所需的 `KailuaNoSb.dsc` / `Kailua.fdf`（`USE_SCREEN_FOR_SERIAL_OUTPUT=1`、OEM 平台库注入、`SecProtocolFinderLib`）与 `KailuaPkg/Library/SecProtocolFinderLib`。**注意**：SM8550 原厂 `abl` 是否保留 NO_AVB 路径尚未在真机上验证，`supports_no_avb=true` 仅为编译默认值；若实机回落 AVB2，需按 `sm8475/xiaomi-mayfly` 路线处理或在档案中改为 `supports_no_avb=false`。

### 3.2 红魔（RedMagic / nubia）

- 红魔 10 系列（`NX789S`）已并入上游档案 `config/devices/sm8750/nubia-rm10.json` 与 `src_overlay/Platforms/PakalaPkg/Device/nubia-rm10/`，复用 `PakalaPkg`，与小米 / 拯救者走同一条 NO_AVB GREEN/Locked 路径；档案无静态 `no_avb_vbh`，首次安装后按方案提示用 `pabld sync-vbh` 或一次完整 OTA 捕获 VBH。
- 红魔电竞平板 3 Pro（`NP05J`）已建档 `config/devices/sm8750/nubia-np05j.json` 与 `src_overlay/Platforms/PakalaPkg/Device/nubia-np05j/`（共 270 个文件，与 `nubia-rm10` 同构）：以 RedMagicOS 11.0.17（`NP05J` 9008 线刷包）的 `uefi.img` 解包所得 186 个 FFS 条目为源，按 GUID 匹配 `nubia-rm10` 的 65 个 DXE 驱动 INF 与 74 个 FREEFORM RawFiles（全部命中，缺失 0）；`PlatformMemoryMapLib` 按 `xbl_config.img` 内嵌 FDT 的 `/soc/memorymap` 与 `/soc/registermap` 重写（`DBI_Dump` 0xB81C0000+0x00F00000、`DXE_Heap` 0xB90C0000+0x1D500000、多出 `RamConsole` 0xE4A00000+0x00200000、`Display_Demura` 0xA3500000+0x02C80000、`PIL_Reserved` 0x89E00000+0x19700000）；`PcdsFixedAtBuild.dsc.inc` 取 NP05J 面板 `Panel_zte_himax_hx8874_9p06_dsc_cmd.xml` 的 2400×1504 与 SMBIOS 品牌 `Nubia` / 型号 `NP05J`；`boot.img` 为 boot-header v4（其 dtb 段是 72 B 空 FDT，故 `intermediate_dtb` 为 `null`，与 `nubia-rm10` 一致）。与 `nubia-rm10` 一样没有 `dxe_binary_patches`（未打 DXE 二进制补丁），首次安装后按方案提示用 `pabld sync-vbh` 或一次完整 OTA 捕获 VBH。
- 注意 NP05J 线刷包的 `gpt_main4.bin` 是**未展开的产线模板**（`backup_lba=0`、`last_usable_lba=0`、`last_parti` 占位），不能直接喂给 `prepare-gpt`，必须改用设备读回的实际 GPT（或先用配套 `patch4.xml` + 实际 LUN4 扇区数展开）。
- 实证要点（真机前请逐条核对）：该包 `xbl_config.img` 的 int_param 与 `PlatformConfigurationMapLib` 一致（`DloadCookieAddr=0x01FD9000`、`PilSubsysDbgCookieAddr=0x146806DC`、`SecurityFlag=0xC4`、`SharedIMEMBaseAddr=0x14680000`、`ShmBridgememSize=0xA00000`、`MaxCoreCnt=8`、`NumCpus=8`、`UefiMemUseThreshold=0xE1`）；`xbl_config` 的 APRIORI 共 96 条，其中 `GlinkDxe` / `FeatureEnablerDxe` / `RscDxe` / `GpiDxe` / `CPRDxe` 不在 `uefi_app` FV 内，沿用 `nubia-rm10` 的 `APRIORI.inc` 跳过清单；`/soc/...` 面板候选里 9.06" 为 2400×1504、12.3" 为 3000×1920，NP05J 用前者。
- 需在真机核实 `fastboot getvar devinfo-source` 与 `oem device-info` 输出，确认解锁态存储位置（RPMB `DeviceInfo` 或 `devinfo` 分区）；若原厂 ABL 有私有解锁校验，再决定是否新增 `OemPlatformLibNubia`，不要改 `QcomModulePkg` 通用 Core。
- 红魔 9 系列（SM8650）仓库尚无 `Sm8650` 硅片层，属平台级工作，暂不支持；红魔 8 系列（SM8550）已有 `Sm8550` + `KailuaPkg` 平台层（上游含 `nubia-nx729j` 覆盖层），可参考 `sm8550/xiaomi-socrates` / `sm8550/xiaomi-sheng` 档案按 `new-device-guide` 建档。

### 3.3 拯救者（Lenovo Legion）

- 复用 `OemPlatformLibLenovo`，五个能力开关（`PcdOemLenovoHasOemOwnInfo` / `HasRpmbRegion` / `HasBoardIdDxe` / `HasBlUnlockSn` / `PcdOemReportWifiOnlyNoImei`）按机型在设备目录 `PcdsFixedAtBuild.dsc.inc` 中开启，取值方法见 [联想设备适配速查](lenovo.md)。
- 区域锁与解锁态来自 RPMB `DeviceInfo` 扩展（`+0x0CC8` `OemRegionInfo`），伪回锁全程只读，不写 RPMB。
- `TB522FU` 档案没有 `no_avb_vbh` 静态基线：首次安装后必须用 `pabld sync-vbh`（或一次全量 OTA）捕获原厂整链 VBH，否则 `verify-oem-rot` 不会返回 `PASS`。

## 4. 图形界面（免命令）

不想敲命令时直接用单文件程序：双击工作区根目录的 **`PABL伪回锁工具.exe`**（构建产物同份位于 `pabl_fb/output/exe/`）。exe 约 37 MB，已内嵌 Python 运行时、PySide6、`scripts/pseudo_relock.py` 后端与 `config/`、`partition_table/`，拷到任何 Windows 10/11 机器无需安装 Python 即可运行，运行时只依赖系统的 `fastboot` / `adb`（platform-tools）。源码方式也可双击 `gui/pabl_fb` 下的 `gui/run_gui.bat`（需 `gui/_runtime` 里的 PySide6），所有操作仍调用 `scripts/pseudo_relock.py`：

当前界面只保留一个页签「生成刷写文件」（运行日志面板在右侧；文件框与输出目录均支持从资源管理器拖入，只生成文件、不刷设备）：

| 页签 | 作用 | 对应子命令 |
| --- | --- | --- |
| 生成刷写文件 | 选机型档案 + UEFI 镜像 / 原厂 `boot.img` / 原厂 `gpt_main4.bin`（`abl`、`xbl`、`xbl_config`、原厂 `vbmeta_system` 均为选填：设备当前 abl 已支持 NO_AVB 时可留空 abl 不刷；勾选 EDL 选项可另存主/备 GPT），输出单层平铺、按分区命名的刷写文件（主+备合一的单文件 GPT 与各分区镜像） | `bundle` |

重新打包（改动 `gui/pseudo_relock_gui.py` 或 `scripts/`、`config/` 后）：在 `pabl_fb` 目录执行

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "PABL伪回锁工具" `
  --distpath output/exe --workpath gui/_build/work --specpath gui/_build `
  --paths gui/_runtime --paths scripts `
  --add-data "$PWD/scripts;scripts" --add-data "$PWD/config;config" --add-data "$PWD/partition_table;partition_table" `
  --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.QtNetwork `
  --exclude-module PySide6.QtSql --exclude-module PySide6.QtTest --exclude-module PySide6.QtXml `
  --exclude-module PySide6.QtOpenGL --exclude-module PySide6.QtDBus --exclude-module PySide6.QtSvg `
  --exclude-module PySide6.QtPrintSupport gui/pseudo_relock_gui.py
```

自检：`PABL伪回锁工具.exe --selftest report.txt`（隐藏参数，跑一遍 profiles / probe / prepare-gpt / verify 并写出结果，不弹窗）。

界面顶部横幅与「支持机型」页会如实标注：骁龙 8 至尊（SM8750）与 8s Gen 4（SM8735）已支持，8 Gen 2（SM8550，`KailuaPkg`）已接入 Redmi K60 Pro / Xiaomi Pad 6S Pro（待真机验证），8+ Gen 1（SM8475）仅 AVB2 透传，**8 Gen 3（SM8650）与 8s Gen 3（SM8635）仓库缺硅片层、暂不支持**。

## 5. 主机端编排工具 `scripts/pseudo_relock.py`

工具只依赖 Python 标准库与仓库内 `scripts/gpt_tool.py`、`scripts/flash_pabl_android.py`、`scripts/verify_oem_rot.py`；设备操作统一走 `fastboot` / `adb`（需自备 platform-tools）。

```powershell
# 1) 厂商族与平台矩阵 / 已建档档案就绪度
python scripts/pseudo_relock.py families
python scripts/pseudo_relock.py profiles
python scripts/pseudo_relock.py profiles --family legion --json

# 2) 探测在线设备：厂商族、匹配档案、当前是否已处于伪回锁
python scripts/pseudo_relock.py probe
python scripts/pseudo_relock.py probe --vars-file getvar_dump.txt --json

# 3) 一步生成伪回锁刷写文件（GUI「生成刷写文件」页调用的就是这个命令）
#    输出到 PABL伪回锁刷写文件_<device>_<YYYYmmdd-HHMMSS>/（单层平铺）：
#    gpt_both4_noavb.bin（主备合一，fastboot flash partition:4 用）、boot_<slot>_PABL-FB.img、
#    kernel_boot_stock.img、abl_<slot>.img；xbl 为选填（官方说明多数机型只换 abl 即可，提供时才输出 xbl_<slot>.img）
#    加 --with-edl-gpt 时额外保留 EDL/9008 用主/备表 gpt_main4_noavb.bin + gpt_backup4_noavb.bin
#    输入必须是真机读回/已展开的 gpt_main4.bin（backup_lba = LUN4 总扇区数 - 1）；
#    9008 回读的 GPT 若只有 last_parti 为 0 长度占位（如 425236..425235），工具会自动按 last_usable_lba 补齐后再改名。
#    若只有线刷包里未展开的模板（last_parti 为 0 长度占位、backup_lba 只对应小容量），会被直接拒绝；
#    此时要加 --disk-sectors <LUN4 总扇区数>（如 TB322 LUN4 为 1048576）让工具按真实容量展开后再改名。
python scripts/pseudo_relock.py bundle --device sm8750/lenovo-tb322 `
  --uefi PABL-FB_TB322_*.img --boot boot.img --gpt gpt_main4.bin `
  [--abl abl.img] [--disk-sectors 1048576] [--xbl xbl.elf] [--with-edl-gpt] --out-dir out_pack

# 3b) 由原厂 gpt_main4.bin 生成零空洞 noavb-rename GPT（主/备/fastboot-both 三件套；bundle 已内置）
python scripts/pseudo_relock.py prepare-gpt --gpt gpt_main4.bin --slot keep --out-dir out_gpt --with-backup --fastboot-both

# 4) 生成完整刷入 + 伪回锁命令计划（不自动执行，按设备连接状态选择传输通道）
python scripts/pseudo_relock.py plan --device sm8750/xiaomi-dada `
  --uefi uefi_dada_nosb_v4.img --boot boot.img --abl abl_noavb.img --gpt gpt_main4.bin `
  --transport fastboot

# 5) 切换/确认伪回锁状态（写入类操作必须 --apply --confirm-serial）
python scripts/pseudo_relock.py arm
python scripts/pseudo_relock.py arm --apply --confirm-serial <SERIAL>

# 6) 验证 Android 侧 bootconfig 与 OEM KeyMint RoT
python scripts/pseudo_relock.py verify --serial <SERIAL> --run-oem-rot --stock-vbmeta vbmeta_system.img
```

`plan` 的阶段顺序（与 [Fastboot 扩展命令与安全门控](../fastboot-commands.md) 的命令语义一致）：

1. `preflight`：只读备份 `raw_boot_<slot>`、`partition:4`、`abl_<slot>`，核对 `product` / `current-slot` / `unlocked` / `vb-mode`。
2. `gpt-prepare` / `gpt-flash`：`prepare-gpt` 产出 45056 字节 `Fastboot_GPT_both4_<SLOT>.bin`，由 `fastboot flash partition:4` 写入（ADB 通道由 `flash_pabl_android.py --gpt-mode noavb-rename` 一次完成）。
3. `abl`：`fastboot flashing unlock_critical` 后刷入保留 NO_AVB 路径的原厂签名 `abl`。
4. `pabl-install`：ADB 通道调用 `scripts/flash_pabl_android.py`（默认 dry-run，第二次带 `--apply --confirm-serial` 才落盘）；Fastboot/EDL 通道刷 `boot` 为 PABL-FB UEFI 镜像。设备已装 PABL-FB 时更新前段镜像用 `fastboot flash pabl_fb <firmware.img>`（自动检测活动槽位、保留尾随内核，并校验镜像头 `pabl_fb.device=` 与当前设备一致）。
5. `trailing-kernel`：`fastboot flash kernel_boot <stock boot.img>`（或等价的 `fastboot flash boot <stock boot.img>`）+ `fastboot oem set-primary-boot android`。
6. `pseudo-relock`：`fastboot oem noavb-orange 0`（需要设备屏幕 Volume + Power 确认）+ `fastboot oem verify-oem-rot`。
7. `vbh-capture`（仅档案无静态 `no_avb_vbh` 时出现）：系统内 `adb shell su -c 'pabld sync-vbh'` 或执行一次全量 OTA。
8. `verify`：`oem verify-oem-rot` + `pseudo_relock.py verify --run-oem-rot`。

### 5.1 成功判据

- `fastboot getvar vb-mode noavb-orange unlocked` → `noavb-green` / `no` / `yes`。
- `fastboot oem verify-oem-rot` 输出包含 `device_state: locked (noavb_color=green)` 与 `result: PASS (OEM RoT active)`。
- `fastboot getvar oem-rot-vbh-sha256` 非空，且等于原厂整链 VBH。
- Android `/proc/bootconfig`：`androidboot.verifiedbootstate = green`、`androidboot.vbmeta.device_state = locked`、`androidboot.vbmeta.digest` 等于 `oem-rot-vbh-sha256`；`verify_oem_rot.py` 在 ADB 模式下检查 `logfs` 中 `NoAVB KeyMint: ... PkSrc=vbmeta_system* / KeyMasterSetRotAndBootState -> Success / SetVerifiedBootHash+SPU -> Success` 与 `/metadata/vold/metadata_encryption/key/keymaster_key_blob` 的 KMKD 标签。

`scripts/pseudo_relock.py verify --bootconfig-file <dump>` 支持离线校验保存下来的 bootconfig / cmdline 文本。

## 6. 回退

- 退出伪回锁但仍保留 PABL-FB：`fastboot oem noavb-orange 1`（仅物理解锁且 DeviceInfo 有效时可切到真实 ORANGE）。
- 完整恢复原厂签名链（**先确认已备份原厂 `boot`、`abl`、`gpt_main4.bin` 与 `vbmeta*`，没有原厂镜像不要动 `partition:4` 或 `abl`**）：
  1. `fastboot flash partition:4 <原厂 Fastboot_GPT_both4_<SLOT>.bin>`（或 `python scripts/gpt_tool.py patch <原厂 gpt_main4.bin> --mode restore --with-backup --out-dir out_gpt` 后按 Fastboot/EDL 写回）。
  2. `fastboot flash raw_boot <原厂 boot.img>`、`fastboot flash abl <原厂 abl.img>`。
  3. 重刷原厂 `init_boot` / `vendor_boot` 等被修改分区，确认 `fastboot oem verify-oem-rot` 或原厂 ABL 状态正常后再考虑正式回锁。
