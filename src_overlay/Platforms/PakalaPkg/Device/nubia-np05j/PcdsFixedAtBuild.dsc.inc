[PcdsFixedAtBuild.common]
  gArmTokenSpaceGuid.PcdSystemMemorySize|0x400000000        # 16GB baseline (RamPartitionDxe probes full RAM)

  # RedMagic Pad 3 Pro (NP05J) 2400x1504 165Hz OLED (Panel_zte_himax_hx8874_9p06_dsc_cmd)
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferWidth|2400
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferHeight|1504

  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemBrand|"Nubia"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailSku|"NP05J"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailModel|"RedMagic Pad 3 Pro"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemModel|"NP05J"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosBoardModel|"NP05J"

  gAndromedaPkgTokenSpaceGuid.PcdABLProduct|"Pakala"
  gAndromedaPkgTokenSpaceGuid.PcdBootHwWdogGuard|FALSE

[PcdsDynamicDefault.common]
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoHorizontalResolution|2400
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoVerticalResolution|1504
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoHorizontalResolution|2400
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoVerticalResolution|1504
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutColumn|300  # 2400 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutRow|79      # 1504 / 19
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutColumn|300       # 2400 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutRow|79           # 1504 / 19
