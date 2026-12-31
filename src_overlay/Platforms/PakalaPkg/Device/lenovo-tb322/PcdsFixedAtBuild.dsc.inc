[PcdsFixedAtBuild.common]
  gArmTokenSpaceGuid.PcdSystemMemorySize|0x300000000        # 12GB baseline (RamPartitionDxe probes full RAM)

  # CSOT NT36523 1904x3040 3K DSI Video-Mode LCD (Panel_elden_nt36523_csot_3k_dsc_video_panel)
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferWidth|1904
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferHeight|3040

  # SMBIOS Info (Lenovo TB322FC / elden)
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemBrand|"Lenovo"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailSku|"TB322FC"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailModel|"Lenovo Legion Y700 Gen4 (TB322)"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemModel|"TB322FC"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosBoardModel|"elden"

  gAndromedaPkgTokenSpaceGuid.PcdABLProduct|"elden"

  # Lenovo OEM platform capabilities (TB322FC / Elden shares Lenovo BSP feature set)
  gQcomTokenSpaceGuid.PcdOemLenovoHasOemOwnInfo|TRUE
  gQcomTokenSpaceGuid.PcdOemLenovoHasRpmbRegion|TRUE
  gQcomTokenSpaceGuid.PcdOemLenovoHasBoardIdDxe|TRUE
  gQcomTokenSpaceGuid.PcdOemLenovoHasBlUnlockSn|TRUE
  gQcomTokenSpaceGuid.PcdOemReportWifiOnlyNoImei|TRUE
  gAndromedaPkgTokenSpaceGuid.PcdBootHwWdogGuard|FALSE

[PcdsDynamicDefault.common]
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoHorizontalResolution|1904
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoVerticalResolution|3040
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoHorizontalResolution|1904
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoVerticalResolution|3040
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutColumn|238  # 1904 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutRow|160     # 3040 / 19
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutColumn|238       # 1904 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutRow|160          # 3040 / 19
