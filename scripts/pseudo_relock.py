#!/usr/bin/env python3
"""Host-side pseudo-relock (NO_AVB GREEN/Locked) orchestrator for PABL-FB.

Pseudo-relock keeps the bootloader physically unlocked while PABL-FB presents a
locked / verified-boot GREEN device to Android: KeyMint BootState is set to
Color=GREEN, Unlocked=0 with the stock vbmeta public key, bootconfig carries
``androidboot.verifiedbootstate=green`` + ``androidboot.vbmeta.device_state=locked``
and the VerifiedBootHash equals the stock vbmeta chain digest.  The device stays
flashable through PABL-FB and no RPMB / devinfo lock state is written.

This tool drives the whole flow for any adapted device profile (Xiaomi / Redmi,
RedMagic when adapted, Lenovo Legion) using the repository's own scripts:

  families      Vendor family + SoC/platform availability matrix
  profiles      Adapted device profiles and their pseudo-relock readiness
  probe         Inspect a live fastboot/ADB device (or a saved getvar dump)
  prepare-gpt   Build the zero-hole noavb-rename LUN4 GPT (main/backup/both)
  plan          Emit the ordered flash + pseudo-relock command plan
  bundle        Export ready-to-flash pseudo-relock files named by partition + manifest
  arm           Switch PABL-FB to spoofed GREEN/Locked (oem noavb-orange 0)
  verify        Verify the spoofed green/locked boot state + OEM KeyMint RoT

All write operations require explicit ``--apply --confirm-serial <SERIAL>``.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

if getattr(sys, "frozen", False):
    # PyInstaller onefile bundle: data dir (config/, scripts/) is sys._MEIPASS.
    ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
    SCRIPT_DIR = ROOT / "scripts"
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
    ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import device_config  # noqa: E402
import gpt_tool  # noqa: E402

FAMILIES_PATH = ROOT / "config" / "pseudo_relock" / "families.json"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

VENDOR_LIBRARY_TO_FAMILY = {
    "xiaomi": "xiaomi",
    "lenovo": "legion",
    "nubia": "redmagic",
    "redmagic": "redmagic",
    "null": "",
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def run_cmd(cmd: list[str], timeout: int = 60) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None


def find_binary(name: str) -> Optional[str]:
    return shutil.which(name)


def load_families() -> dict[str, Any]:
    return json.loads(FAMILIES_PATH.read_text(encoding="utf-8"))


def family_index(families: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {fam["id"]: fam for fam in families.get("families", [])}


def classify_family(text: str, families: dict[str, Any]) -> Optional[str]:
    low = (text or "").lower()
    if not low:
        return None
    for fam in families.get("families", []):
        for token in fam.get("match_tokens", []):
            if token.lower() in low:
                return fam["id"]
    return None


def profile_family(cfg: dict[str, Any]) -> Optional[str]:
    lib = str((cfg.get("oem_profile") or {}).get("library", "")).lower()
    fam = VENDOR_LIBRARY_TO_FAMILY.get(lib)
    if fam:
        return fam
    blob = " ".join(
        str(x)
        for x in [cfg.get("device", ""), cfg.get("product_tag", ""), *(cfg.get("aliases") or [])]
        if x
    )
    return classify_family(blob, load_families())


def parse_fastboot_vars(text: str) -> dict[str, str]:
    """Parse ``fastboot getvar all`` / ``fastboot getvar <name>`` output."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip("\r").strip()
        if not line:
            continue
        m = re.match(r"^(?:\(bootloader\)\s*)?([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if key in ("all", "getvar", "Finished. total time"):
            continue
        if not val or val.endswith("FAILED"):
            continue
        out.setdefault(key, val)
    return out


def parse_getprop(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\[([^\]]+)\]:\s*\[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def parse_boot_params(text: str) -> dict[str, str]:
    """Parse /proc/bootconfig, /proc/cmdline or a saved bootconfig dump.

    /proc/bootconfig uses ``key = value`` lines (quoted values allowed); /proc/cmdline
    packs many ``key=value`` tokens on one whitespace-separated line.  A line with
    more than one ``key=`` token is always treated as cmdline style.
    """
    params: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        token_pairs = re.findall(r"(?:^|\s)[A-Za-z0-9_.-]+=", line)
        if len(token_pairs) > 1:
            for tok in line.split():
                if "=" in tok:
                    key, _, val = tok.partition("=")
                    params[key] = val.strip('"').strip("'")
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*=\s*(.*)$", line)
        if m:
            params[m.group(1)] = m.group(2).strip().strip('"').strip("'")
        else:
            for tok in line.split():
                if "=" in tok:
                    key, _, val = tok.partition("=")
                    params[key] = val.strip('"').strip("'")
    return params


def normalize_token(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().lower()


def match_profile(product: str, model: str, pabl_device: str) -> tuple[Optional[str], Optional[dict[str, Any]], str]:
    """Resolve a config/devices/<soc>/<device> profile for the probed device."""
    for spec in device_config.list_device_specs():
        try:
            cfg = device_config.load_device_spec(spec)
        except (ValueError, FileNotFoundError):
            continue
        if pabl_device and pabl_device == spec:
            return spec, cfg, "pabl-fb-device"
    tokens_by_spec: list[tuple[str, dict[str, Any], set[str]]] = []
    for spec in device_config.list_device_specs():
        try:
            cfg = device_config.load_device_spec(spec)
        except (ValueError, FileNotFoundError):
            continue
        tokens = {normalize_token(cfg["device"])}
        tokens.update(normalize_token(str(a)) for a in (cfg.get("aliases") or []))
        tokens_by_spec.append((spec, cfg, tokens))
    for cand in (product, model):
        token = normalize_token(cand)
        if not token:
            continue
        for spec, cfg, tokens in tokens_by_spec:
            if token in tokens:
                return spec, cfg, "alias"
    return None, None, "none"


def resolve_fastboot_serial(serial: Optional[str]) -> Optional[str]:
    fb = find_binary("fastboot")
    if fb is None:
        return None
    proc = run_cmd([fb, "devices"], timeout=20)
    if proc is None or proc.returncode != 0:
        return None
    serials = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "fastboot":
            serials.append(parts[0])
    if serial and serial in serials:
        return serial
    if serial is None and len(serials) == 1:
        return serials[0]
    return None


def resolve_adb_serial(serial: Optional[str]) -> Optional[str]:
    adb = find_binary("adb")
    if adb is None:
        return None
    proc = run_cmd([adb, "devices"], timeout=20)
    if proc is None or proc.returncode != 0:
        return None
    serials = []
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    if serial and serial in serials:
        return serial
    if serial is None and len(serials) == 1:
        return serials[0]
    return None


# ---------------------------------------------------------------------------
# state classification
# ---------------------------------------------------------------------------

def classify_fastboot_state(vars_: dict[str, str]) -> dict[str, Any]:
    pabl_present = any(k.startswith("pabl-fb-") for k in vars_)
    vb_mode = vars_.get("vb-mode", "")
    unlocked = vars_.get("unlocked", "")
    if not pabl_present:
        state = "no-pabl"
    elif vb_mode == "noavb-green":
        state = "pseudo-relocked" if vars_.get("noavb-supported", "yes") == "yes" else "noavb-unsupported"
    elif vb_mode == "noavb-orange":
        state = "real-orange"
    elif vb_mode == "avb2-passthrough":
        state = "avb2-passthrough"
    elif vb_mode == "avb2-blocked":
        state = "avb2-blocked"
    elif vb_mode == "noavb-unsupported":
        state = "noavb-unsupported"
    else:
        state = "unknown"
    return {
        "state": state,
        "pabl_installed": pabl_present,
        "pabl_fb_version": vars_.get("pabl-fb-version", ""),
        "pabl_fb_device": vars_.get("pabl-fb-device", ""),
        "vb_mode": vb_mode,
        "noavb_orange": vars_.get("noavb-orange", ""),
        "noavb_supported": vars_.get("noavb-supported", ""),
        "avb2_passthrough": vars_.get("avb2-passthrough", ""),
        "physically_unlocked": unlocked == "yes" if unlocked else None,
        "trailing_boot": vars_.get("trailing-boot", ""),
        "primary_boot_os": vars_.get("primary-boot-os", ""),
        "devinfo_source": vars_.get("devinfo-source", ""),
        "oem_rot_status": vars_.get("oem-rot-status", ""),
        "oem_rot_source": vars_.get("oem-rot-source", ""),
        "oem_rot_pk_sha256": vars_.get("oem-rot-pk-sha256", ""),
        "oem_rot_digest_sha256": vars_.get("oem-rot-digest-sha256", ""),
        "oem_rot_vbh_source": vars_.get("oem-rot-vbh-source", ""),
        "oem_rot_vbh_sha256": vars_.get("oem-rot-vbh-sha256", ""),
        "oem_rot_vbh_size": vars_.get("oem-rot-vbh-size", ""),
    }


def classify_adb_state(props: dict[str, str]) -> dict[str, Any]:
    vbstate = props.get("ro.boot.verifiedbootstate", "")
    devstate = props.get("ro.boot.vbmeta.device_state", "")
    digest = props.get("ro.boot.vbmeta.digest", "")
    size = props.get("ro.boot.vbmeta.size", "")
    if vbstate == "green" and devstate == "locked":
        state = "green-locked"
    elif vbstate == "orange":
        state = "orange-unlocked"
    elif vbstate == "yellow":
        state = "yellow"
    else:
        state = "unknown"
    return {
        "state": state,
        "verifiedbootstate": vbstate,
        "device_state": devstate,
        "vbmeta_digest": digest,
        "vbmeta_size": size,
        "slot": props.get("ro.boot.slot_suffix", "").lstrip("_"),
        "product": props.get("ro.product.device", ""),
        "model": props.get("ro.product.model", ""),
        "brand": props.get("ro.product.brand", ""),
    }


def next_steps_for(
    probe_info: dict[str, Any],
    cfg: Optional[dict[str, Any]],
    families: dict[str, Any],
) -> list[str]:
    steps: list[str] = []
    relock = probe_info.get("relock") or {}
    state = relock.get("state", "")
    profile = probe_info.get("profile")
    family = probe_info.get("family")
    fam = family_index(families).get(family or "", {})
    pr_supported = bool((fam.get("pseudo_relock") or {}).get("supported", False))

    if family and not pr_supported and state in ("no-pabl", ""):
        steps.append(
            f"Family '{family}' has no adapted pseudo-relock profile in this repository yet: "
            "follow docs/adaptation/pseudo-relock.md and docs/adaptation/new-device-guide.md to create "
            "config/devices/<soc>/<vendor>-<device>.json plus the device overlay directory."
        )
    if profile is None:
        steps.append(
            "No adapted device profile matched (config/devices/<soc>/<device>.json). "
            "Specify --device <soc>/<device> after adapting the device."
        )
    elif cfg is not None and not (cfg.get("oem_profile") or {}).get("supports_no_avb", True):
        steps.append(
            f"Profile {profile} sets oem_profile.supports_no_avb=false: NO_AVB pseudo-relock (GREEN/Locked) "
            "is unavailable; only AVB2 passthrough is supported on this profile."
        )

    if state == "no-pabl":
        steps.append(
            "Install PABL-FB + noavb-rename GPT + NO_AVB-capable stock abl, then boot into PABL-FB: "
            "`python scripts/pseudo_relock.py plan --device <profile> --uefi <uefi.img> --boot <boot.img> --abl <abl.img>`"
        )
    elif state == "pseudo-relocked":
        if relock.get("physically_unlocked") is False:
            steps.append("Device is physically LOCKED (unlocked=no): not a pseudo-relock state; relock spoofer is idle.")
        else:
            steps.append(
                "Device is in pseudo-relock state (physical unlocked, spoofed GREEN/Locked). "
                "Run `python scripts/pseudo_relock.py verify --run-oem-rot` to confirm KeyMint RoT and bootconfig."
            )
        if not relock.get("oem_rot_vbh_sha256"):
            steps.append(
                "oem-rot-vbh-sha256 is empty: capture the stock VBH chain first "
                "(on-device `pabld sync-vbh` / full OTA, or set no_avb_vbh in the device profile)."
            )
    elif state == "real-orange":
        steps.append(
            "Device boots NO_AVB with real ORANGE credentials. Switch to spoofed GREEN/Locked: "
            "`fastboot oem noavb-orange 0` (confirm on device screen) or "
            "`python scripts/pseudo_relock.py arm --apply --confirm-serial <serial>`."
        )
    elif state in ("avb2-passthrough", "avb2-blocked"):
        steps.append(
            "Device is still in AVB2 mode: pseudo-relock needs NO_AVB (zero-hole noavb-rename LUN4 GPT "
            "plus a stock abl that still contains the NO_AVB path). Prepare GPT with "
            "`python scripts/pseudo_relock.py prepare-gpt --gpt gpt_main4.bin ...`."
        )
    elif state == "noavb-unsupported":
        steps.append("This build reports noavb-supported=no (PcdPablNoAvbSupported=FALSE); pseudo-relock is not compiled in.")
    elif state == "green-locked":
        steps.append(
            "Android side reports green/locked. Confirm it is a pseudo-relock (physical unlocked) by rebooting "
            "to PABL-FB and running `fastboot getvar vb-mode unlocked`; then `verify --run-oem-rot`."
        )
    elif state == "orange-unlocked":
        steps.append("Android side is orange/unlocked: boot through PABL-FB in noavb-green mode and re-check.")
    return steps


# ---------------------------------------------------------------------------
# commands: families / profiles
# ---------------------------------------------------------------------------

def cmd_families(args: argparse.Namespace) -> int:
    families = load_families()
    if args.json:
        print(json.dumps(families, indent=2, ensure_ascii=False))
        return 0
    print("SoC matrix:")
    for soc, info in families.get("soc_matrix", {}).items():
        print(
            f"  {soc:<8s} {info.get('marketing',''):<34s} silicon={info.get('silicon_overlay') or '-':<8s} "
            f"pkg={info.get('package') or '-':<10s} status={info.get('status')}"
        )
    print("\nVendor families:")
    for fam in families.get("families", []):
        pr = fam.get("pseudo_relock") or {}
        print(f"  [{fam['id']}] {fam['label']}")
        print(f"      oem_library : {fam.get('oem_library') or '-'}   hotkey: {fam.get('fastboot_hotkey','-')}")
        print(f"      pseudo-relock supported: {'yes' if pr.get('supported') else 'no'}   via: {pr.get('via','-')}")
        for tgt in fam.get("targets", []):
            profs = ", ".join(tgt.get("profiles") or []) or "-"
            print(f"      - {tgt['series']} [{tgt.get('soc')}] status={tgt.get('status')} profiles={profs}")
    return 0


def cmd_profiles(args: argparse.Namespace) -> int:
    rows: list[dict[str, Any]] = []
    for spec in device_config.list_device_specs():
        try:
            cfg = device_config.load_device_spec(spec)
        except (ValueError, FileNotFoundError):
            continue
        fam = profile_family(cfg)
        if args.family and fam != args.family:
            continue
        oem = cfg.get("oem_profile") or {}
        supports_no_avb = bool(oem.get("supports_no_avb", True))
        vbh = cfg.get("no_avb_vbh")
        if not supports_no_avb:
            readiness = "non-noavb"
        elif isinstance(vbh, dict) and vbh.get("digest_sha256"):
            readiness = "ready-static-vbh"
        else:
            readiness = "ready-needs-vbh-capture"
        rows.append(
            {
                "profile": spec,
                "family": fam or "-",
                "soc": cfg.get("soc"),
                "supports_no_avb": supports_no_avb,
                "pseudo_relock": readiness,
                "vbh_digest_sha256": (vbh or {}).get("digest_sha256", "") if isinstance(vbh, dict) else "",
                "fastboot_hotkey": oem.get("fastboot_hotkey", "vol_down"),
                "aliases": cfg.get("aliases") or [],
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("No device profiles matched.")
        return 0
    print(f"{'profile':<32s} {'family':<9s} {'no_avb':<6s} {'pseudo-relock readiness':<26s} vbh")
    for r in rows:
        vbh_short = (r["vbh_digest_sha256"][:12] + "...") if r["vbh_digest_sha256"] else "-"
        print(
            f"{r['profile']:<32s} {r['family']:<9s} {'yes' if r['supports_no_avb'] else 'no':<6s} "
            f"{r['pseudo_relock']:<26s} {vbh_short}"
        )
    return 0


# ---------------------------------------------------------------------------
# command: probe
# ---------------------------------------------------------------------------

def load_vars_file(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if text.lstrip().startswith("{"):
        data = json.loads(text)
        return {str(k): str(v) for k, v in data.items()}
    return parse_fastboot_vars(text)


def cmd_probe(args: argparse.Namespace) -> int:
    families = load_families()
    source = "vars-file" if args.vars_file else "unknown"
    serial_used: Optional[str] = None
    vars_: dict[str, str] = {}
    props: dict[str, str] = {}
    adb_state: Optional[dict[str, Any]] = None

    if args.vars_file:
        path = Path(args.vars_file)
        if not path.is_file():
            print(f"ERROR: vars file not found: {path}", file=sys.stderr)
            return 1
        vars_ = load_vars_file(path)
    else:
        fb = find_binary("fastboot")
        serial = resolve_fastboot_serial(args.serial) if fb else None
        if fb and serial:
            proc = run_cmd([fb, "-s", serial, "getvar", "all"], timeout=40)
            if proc is not None and proc.stdout:
                vars_ = parse_fastboot_vars(proc.stdout)
                serial_used = serial
                source = "fastboot"
        if source == "unknown":
            adb = find_binary("adb")
            serial = resolve_adb_serial(args.serial) if adb else None
            if adb and serial:
                proc = run_cmd([adb, "-s", serial, "shell", "getprop"], timeout=30)
                if proc is not None and proc.stdout:
                    props = parse_getprop(proc.stdout)
                    serial_used = serial
                    source = "adb"
                    adb_state = classify_adb_state(props)
        if source == "unknown":
            print(
                "ERROR: no fastboot/adb device detected (install platform-tools or use --vars-file <dump>).",
                file=sys.stderr,
            )
            return 2

    device_info: dict[str, Any] = {}
    if source == "adb":
        device_info = {
            "product": props.get("ro.product.device", ""),
            "model": props.get("ro.product.model", ""),
            "brand": props.get("ro.product.brand", ""),
            "slot": props.get("ro.boot.slot_suffix", "").lstrip("_"),
        }
        relock = adb_state or {}
    else:
        model = vars_.get("model", "") or vars_.get("product-name", "")
        product = vars_.get("product", "") or vars_.get("ro.product.device", "")
        brand = vars_.get("brand", "")
        device_info = {
            "product": product,
            "model": model,
            "brand": brand,
            "slot": vars_.get("current-slot", ""),
            "serialno_present": bool(vars_.get("serialno")),
        }
        relock = classify_fastboot_state(vars_)

    product = str(device_info.get("product", ""))
    model = str(device_info.get("model", ""))
    pabl_device = vars_.get("pabl-fb-device", "") if source != "adb" else ""
    if args.device:
        profile_spec, cfg, profile_source = args.device, None, "manual"
        if "/" in args.device:
            try:
                cfg = device_config.load_device_spec(args.device)
            except (ValueError, FileNotFoundError) as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
    else:
        profile_spec, cfg, profile_source = match_profile(product, model, pabl_device)
        if profile_spec is None:
            profile_spec, cfg, profile_source = match_profile("", model, "")

    identify_blob = " ".join(
        [
            product,
            model,
            str(device_info.get("brand", "")),
            " ".join(str(a) for a in ((cfg or {}).get("aliases") or [])),
        ]
    )
    family = classify_family(identify_blob, families)
    if family is None and cfg is not None:
        family = profile_family(cfg)

    info: dict[str, Any] = {
        "source": source,
        "serial": serial_used or vars_.get("serialno", ""),
        "device": device_info,
        "family": family,
        "profile": profile_spec,
        "profile_source": profile_source,
        "relock": relock,
    }
    info["next_steps"] = next_steps_for(info, cfg, families)

    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    print(f"Source        : {source}" + (f" ({serial_used})" if serial_used else ""))
    print(f"Device        : product={device_info.get('product') or '-'} model={device_info.get('model') or '-'} "
          f"brand={device_info.get('brand') or '-'} slot={device_info.get('slot') or '-'}")
    print(f"Family        : {family or 'unknown'}")
    print(f"Profile       : {profile_spec or 'none'} ({profile_source})")
    print(f"Relock state  : {relock.get('state', 'unknown')}")
    for key, val in relock.items():
        if key == "state":
            continue
        print(f"  {key:<22s}: {val if val not in ('', None) else '-'}")
    print("Next steps:")
    for step in info["next_steps"]:
        print(f"  - {step}")
    return 0


# ---------------------------------------------------------------------------
# command: prepare-gpt
# ---------------------------------------------------------------------------

def _build_noavb_gpt_outputs(
    src: Path, slot: str, out_dir: Path, fastboot_both: bool, force: bool,
    disk_sectors: Optional[int] = None,
) -> dict[str, Any]:
    """Build the zero-hole noavb-rename LUN4 GPT files into *out_dir*.

    Returns a result dict (same shape as ``prepare-gpt --json``) plus the parsed
    main GPT under the private key ``_parsed_main``.  Raises RuntimeError on
    parse/verification errors and FileExistsError when outputs exist and
    *force* is False.

    *disk_sectors*: total sectors of the device LUN4.  Required when *src* is an
    unexpanded factory template from a stock line package (``last_parti`` is a
    zero-length placeholder and ``backup_lba`` only covers a small LUN); the
    template is then expanded to the real LUN geometry before renaming.  A
    template without *disk_sectors* is rejected: flashing it would give the
    device a GPT whose backup LBA points into the middle of the disk.
    """
    gpt = gpt_tool.parse_gpt_bytes(src.read_bytes())
    lp = gpt.find_entry("last_parti")
    placeholder = lp is not None and gpt_tool.is_unexpanded_last_parti(lp, gpt)
    if placeholder:
        # Header geometry looks expanded to a real LUN when backup_lba lies past
        # the placeholder (device readback after patch4.xml).  A factory template
        # has backup_lba right at last_parti (e.g. 425240) and needs disk_sectors.
        header_expanded = gpt.backup_lba > lp.first_lba and gpt.last_usable_lba >= lp.first_lba
        if disk_sectors is not None:
            ds = int(disk_sectors)
            if header_expanded and gpt.backup_lba + 1 != ds:
                raise RuntimeError(
                    f"--disk-sectors {ds} 与该 GPT 的 backup_lba+1 ({gpt.backup_lba + 1}) 不一致；"
                    "输入已是展开后的 GPT，不需要再展开。"
                )
            if ds <= gpt.first_usable_lba + 16:
                raise RuntimeError(f"--disk-sectors {ds} is too small.")
            arr_sectors = (gpt.num_part_entries * gpt.part_entry_size + gpt.sector_size - 1) // gpt.sector_size
            gpt.backup_lba = ds - 1
            gpt.last_usable_lba = ds - (arr_sectors + 2)
            lp.last_lba = gpt.last_usable_lba
        elif header_expanded:
            if gpt.last_usable_lba < lp.first_lba:
                raise RuntimeError(
                    f"GPT 的 last_parti 为 0 长度占位（{lp.first_lba}..{lp.last_lba}），"
                    f"且 last_usable_lba={gpt.last_usable_lba} 小于其起始 LBA，无法自动补齐；"
                    "请提供 --disk-sectors <LUN4 总扇区数>。"
                )
            lp.last_lba = gpt.last_usable_lba
        else:
            raise RuntimeError(
                "gpt_main4.bin 是未展开的产线模板（last_parti 为 0 长度占位、backup_lba="
                f"{gpt.backup_lba}，仅按 {gpt.backup_lba + 1} 扇区的假盘生成）："
                "刷入后 GPT 几何与真实 LUN4 不符，设备会循环重启/卡 fastboot。"
                "请改用从设备 LUN4 读回的真实主表（backup_lba=设备 LUN4 总扇区数-1），"
                f"或提供 --disk-sectors <LUN4 总扇区数>（例如本机 LUN4 为 1048576 扇区）。"
            )
    elif disk_sectors and gpt.backup_lba + 1 != int(disk_sectors):
        raise RuntimeError(
            f"--disk-sectors {disk_sectors} 与该 GPT 的 backup_lba+1 ({gpt.backup_lba + 1}) 不一致；"
            "输入已是展开后的 GPT，不需要再展开。"
        )
    if slot in ("a", "b"):
        gpt_tool.switch_active_slot(gpt, slot)
    try:
        renamed = gpt_tool.apply_noavb_rename(gpt)
    except SystemExit as exc:
        raise RuntimeError(str(exc)) from exc
    gpt.recompute_crcs()
    main_bytes = gpt.serialize()
    main_parsed = gpt_tool.parse_gpt_bytes(main_bytes)
    ver_main = gpt_tool.verify_gpt(main_parsed, expect_layout="noavb-rename")
    if not ver_main["ok"]:
        raise RuntimeError(f"generated main GPT failed verification: {ver_main['errors']}")
    bak_bytes = main_parsed.build_backup_image().serialize()
    ver_bak = gpt_tool.verify_gpt(gpt_tool.parse_gpt_bytes(bak_bytes), expect_layout="noavb-rename")
    if not ver_bak["ok"]:
        raise RuntimeError(f"generated backup GPT failed verification: {ver_bak['errors']}")

    out_dir.mkdir(parents=True, exist_ok=True)
    main_path = out_dir / "gpt_main4_noavb.bin"
    bak_path = out_dir / "gpt_backup4_noavb.bin"
    for out_p in (main_path, bak_path):
        if out_p.exists() and not force:
            raise FileExistsError(str(out_p))
    main_path.write_bytes(main_bytes)
    bak_path.write_bytes(bak_bytes)

    result: dict[str, Any] = {
        "input": str(src),
        "slot": slot,
        "active_slot": ver_main["active_slot"],
        "layout": ver_main["layout"],
        "renamed": renamed,
        "main": {"path": str(main_path), "sha256": sha256_bytes(main_bytes), "size": len(main_bytes)},
        "backup": {"path": str(bak_path), "sha256": sha256_bytes(bak_bytes), "size": len(bak_bytes)},
        "_parsed_main": main_parsed,
    }
    if fastboot_both:
        both = gpt_tool.build_fastboot_both_bytes(main_parsed)
        parsed_both = gpt_tool.parse_gpt_both_bytes(both)
        if parsed_both is None:
            raise RuntimeError("generated fastboot-both image failed to parse back.")
        ver_both = gpt_tool.verify_gpt_both(parsed_both[0], parsed_both[1], expect_layout="noavb-rename")
        if not ver_both["ok"]:
            raise RuntimeError(f"fastboot-both verification failed: {ver_both['errors']}")
        both_path = out_dir / f"Fastboot_GPT_both4_{str(ver_main['active_slot']).upper()}.bin"
        if both_path.exists() and not force:
            raise FileExistsError(str(both_path))
        both_path.write_bytes(both)
        result["fastboot_both"] = {
            "path": str(both_path),
            "sha256": sha256_bytes(both),
            "size": len(both),
        }
    return result


def cmd_prepare_gpt(args: argparse.Namespace) -> int:
    src = Path(args.gpt)
    if not src.is_file():
        print(f"ERROR: GPT image not found: {src}", file=sys.stderr)
        return 1
    try:
        gpt_tool.parse_gpt_bytes(src.read_bytes())
    except Exception as exc:  # noqa: BLE001 - gpt_tool raises ValueError/struct errors
        print(f"ERROR: failed to parse GPT {src}: {exc}", file=sys.stderr)
        return 1
    out_dir = Path(args.out_dir) if args.out_dir else src.parent
    try:
        result = _build_noavb_gpt_outputs(src, args.slot, out_dir, bool(args.fastboot_both), bool(args.force))
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except FileExistsError as exc:
        print(f"ERROR: output exists (use --force): {exc}", file=sys.stderr)
        return 2
    result.pop("_parsed_main", None)

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    print(f"Input         : {src}")
    print(f"Active slot   : {result['active_slot']}  layout={result['layout']}")
    print(f"Renamed       : {', '.join(result['renamed']) if result['renamed'] else 'none'}")
    print(f"Main GPT      : {result['main']['path']} ({result['main']['size']} B, sha256={result['main']['sha256'][:16]}...)")
    print(f"Backup GPT    : {result['backup']['path']} ({result['backup']['size']} B, sha256={result['backup']['sha256'][:16]}...)")
    if "fastboot_both" in result:
        fb = result["fastboot_both"]
        print(f"Fastboot both : {fb['path']} ({fb['size']} B, sha256={fb['sha256'][:16]}...)")
    return 0


# ---------------------------------------------------------------------------
# command: bundle (export ready-to-flash pseudo-relock files)
# ---------------------------------------------------------------------------

_HOTKEY_LABELS = {
    "vol_down": "音量下键（Vol Down）",
    "vol_up": "音量上键（Vol Up）",
    "vol_up_down": "音量上键 + 音量下键（Vol Up + Vol Down）",
}


def _sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def cmd_bundle(args: argparse.Namespace) -> int:
    """Export ready-to-manually-flash pseudo-relock files into one flat folder.

    Required inputs: PABL-FB UEFI image, stock boot.img (trailing kernel) and
    stock gpt_main4.bin.  Optional: stock NO_AVB-capable abl.img (only needed
    when the device's current abl does not support the NO_AVB path), old
    xbl.img / xbl_config.img and stock vbmeta_system.img.  Output is a single
    folder (no sub-folders, no manifest, no backups, no checksum list) with
    every file named after the partition it goes to.  Nothing is written to
    any device.
    """
    try:
        cfg = device_config.load_device_spec(args.device)
    except (ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    oem = cfg.get("oem_profile") or {}
    if not oem.get("supports_no_avb", True):
        print(
            f"ERROR: profile {args.device} has oem_profile.supports_no_avb=false; "
            "NO_AVB pseudo-relock (GREEN/Locked) is not available for this device.",
            file=sys.stderr,
        )
        return 2

    required = (
        ("uefi", args.uefi), ("boot", args.boot), ("gpt", args.gpt),
    )
    optional = (
        ("abl", args.abl), ("xbl", args.xbl), ("xbl_config", args.xbl_config),
        ("stock_vbmeta", args.stock_vbmeta),
    )
    for role, val in required + optional:
        flag = "--" + role.replace("_", "-")
        if val is None:
            if (role, val) in required:
                print(f"ERROR: {flag} is required.", file=sys.stderr)
                return 1
            continue
        if not Path(val).is_file():
            print(f"ERROR: {flag} file not found: {val}", file=sys.stderr)
            return 1

    out_root = Path(args.out_dir) if args.out_dir else Path(args.uefi).resolve().parent
    out_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    pack = out_root / f"PABL伪回锁刷写文件_{cfg['device']}_{stamp}"
    pack.mkdir(parents=True, exist_ok=False)

    try:
        gpt_res = _build_noavb_gpt_outputs(
            Path(args.gpt), args.slot, pack, True, True,
            int(args.disk_sectors) if getattr(args, "disk_sectors", None) else None,
        )
    except Exception as exc:  # noqa: BLE001
        try:
            pack.rmdir()
        except OSError:
            pass
        print(f"ERROR: failed to build noavb-rename GPT: {exc}", file=sys.stderr)
        return 2
    parsed_gpt = gpt_res.pop("_parsed_main")
    slot = "b" if str(gpt_res["active_slot"]).strip().lower() == "b" else "a"
    slot_u = slot.upper()
    sector_size = parsed_gpt.sector_size or 4096
    gpt_parts = {e.name: e for e in parsed_gpt.entries if not e.is_empty}

    # GPT：主线只留主+备合一单文件 gpt_both4_noavb.bin（与 K80 Pro 的 gpt_both4_*.bin 同形式）；
    # 加 --with-edl-gpt 时保留成对的主/备表（9008/EDL 分两个位置写 LUN4 用）。
    both_path = Path(gpt_res["fastboot_both"]["path"])
    unified_gpt = pack / "gpt_both4_noavb.bin"
    both_path.replace(unified_gpt)
    edl_gpt: list[Path] = []
    if args.with_edl_gpt:
        edl_gpt = [Path(gpt_res["main"]["path"]), Path(gpt_res["backup"]["path"])]
    else:
        for extra_key in ("main", "backup"):
            try:
                Path(gpt_res[extra_key]["path"]).unlink()
            except OSError:
                pass

    uefi_dst = pack / f"boot_{slot}_PABL-FB.img"
    kernel_dst = pack / "kernel_boot_stock.img"
    abl_dst = None
    xbl_dst = None
    shutil.copyfile(args.uefi, uefi_dst)
    shutil.copyfile(args.boot, kernel_dst)
    if args.abl:
        abl_dst = pack / f"abl_{slot}.img"
        shutil.copyfile(args.abl, abl_dst)
    if args.xbl:
        xbl_dst = pack / f"xbl_{slot}.img"
        shutil.copyfile(args.xbl, xbl_dst)

    produced = [unified_gpt, *edl_gpt, uefi_dst, kernel_dst]
    if abl_dst is not None:
        produced.append(abl_dst)
    if xbl_dst is not None:
        produced.append(xbl_dst)

    if args.xbl_config:
        xc_dst = pack / f"xbl_config_{slot}.img"
        shutil.copyfile(args.xbl_config, xc_dst)
        produced.append(xc_dst)
    if args.stock_vbmeta:
        vb_dst = pack / "vbmeta_system_stock.img"
        shutil.copyfile(args.stock_vbmeta, vb_dst)
        produced.append(vb_dst)

    families = load_families()
    family = profile_family(cfg)
    fam = family_index(families).get(family or "", {})
    hotkey = fam.get("fastboot_hotkey") or oem.get("fastboot_hotkey") or "vol_down"
    hotkey_cn = _HOTKEY_LABELS.get(hotkey, hotkey)

    def part_desc(label: str) -> str:
        e = gpt_parts.get(label)
        if e is None:
            return f"未找到分区 {label}"
        return f"start_sector={e.first_lba} (0x{e.first_lba * sector_size:X}), {e.sectors} 扇区"

    has_static_vbh = isinstance(cfg.get("no_avb_vbh"), dict) and bool(cfg["no_avb_vbh"].get("digest_sha256"))

    print(f"伪回锁刷写文件已生成：{pack}")
    print(f"设备档案 : {args.device}   活动槽位: {slot_u}   输出为单层平铺文件（无子目录/清单/备份）")
    for fpath in produced:
        print(f"  {fpath.name}  ({fpath.stat().st_size} B)")
    print()
    print("对应分区：")
    print("  gpt_both4_noavb.bin     → LUN4 GPT（主+备合一，45,056 字节）：原厂 Fastboot 执行 fastboot flash partition:4（主表+备表一次写入）")
    if args.with_edl_gpt:
        print("  gpt_main4_noavb.bin     → 9008/EDL 用：LUN4 主表（写到 LUN4 开头主 GPT 位置，配合 rawprogram/patch4）")
        print("  gpt_backup4_noavb.bin   → 9008/EDL 用：LUN4 备份表（写到 LUN4 尾部备份 GPT 位置）")
    print(
        f"  boot_{slot}_PABL-FB.img → boot_{slot}（{part_desc('boot_' + slot)}）："
        "原厂 Fastboot 首次安装执行 fastboot flash boot；设备已装 PABL-FB 时改用 fastboot flash pabl_fb 更新（自动检测活动槽位、保留尾随内核）"
    )
    if abl_dst is not None:
        print(
            f"  abl_{slot}.img          → abl_a 与 abl_b（{part_desc('abl_' + slot)}）："
            "原厂 Fastboot 执行 fastboot flash abl；在 PABL-FB 内刷写须先 fastboot flashing unlock_critical"
        )
    else:
        print(
            "  （未提供 abl：设备当前 abl 若已支持 NO_AVB 路径可保持原厂不刷；"
            "若进不了 PABL-FB 或报 AVB 校验失败，重新生成时把 2026-02 前旧版 abl 选入并刷 abl）"
        )
    if args.xbl:
        print(f"  xbl_{slot}.img          → xbl_{slot}（及 xbl_config_{slot}；LUN1/LUN2 对应槽位）")
    else:
        print("  （未提供 xbl：按官方说明多数机型只换 abl 即可走 NO_AVB，xbl 保持原厂不变）")
    print(
        "  kernel_boot_stock.img   → 进 PABL-FB 后写入尾随内核："
        "fastboot flash boot <原厂 boot.img>（或等价的 fastboot flash kernel_boot <原厂 boot.img>）"
    )
    if args.xbl_config:
        print(f"  xbl_config_{slot}.img   → xbl_config_{slot}（随 xbl 配套）")
    if args.stock_vbmeta:
        print("  vbmeta_system_stock.img → 不刷，仅校验 OEM RoT 公钥")
    print()
    print("刷写顺序（与 docs/quick-start.md 一致）：")
    abl_step = f"fastboot flash abl <abl_{slot}.img> → " if abl_dst is not None else ""
    print(f"  1) 原厂 Fastboot（已解锁 Bootloader）：{abl_step}fastboot flash boot <boot_{slot}_PABL-FB.img> → fastboot flash partition:4 gpt_both4_noavb.bin")
    if abl_dst is None:
        print("     （未提供 abl：先不刷 abl 试机；若进不了 PABL-FB 或报 AVB 校验失败，再补刷 2026-02 前旧版 abl）")
    if args.xbl:
        print(f"     （仅在当前设备必须配套 xbl 才走 NO_AVB 时才追加 fastboot flash xbl <xbl_{slot}.img>）")
    else:
        print("     （未提供 xbl：一般只换 abl 即可走 NO_AVB；若实机必须配套 xbl，重新生成时把 xbl 一并选入）")
    print(f"  2) 重启进入 PABL-FB：fastboot flash boot <原厂 boot.img>（或 fastboot flash kernel_boot <原厂 boot.img>；两者等价，均自动检测活动槽位）")
    print("  3) 可选：fastboot oem set-primary-boot android 设为默认启动 Android（也可在 PABL 设置的「默认启动系统」里切换）")
    if not has_static_vbh:
        print("  4) 该档案没有静态 VBH 基线：首次进入系统后执行 pabld sync-vbh（或跑一次完整 OTA），否则 verify-oem-rot 不会返回 PASS")
    print(f"进 PABL-FB 热键：{hotkey_cn}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    try:
        cfg = device_config.load_device_spec(args.device)
    except (ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    oem = cfg.get("oem_profile") or {}
    if not oem.get("supports_no_avb", True):
        print(
            f"ERROR: profile {args.device} has oem_profile.supports_no_avb=false; "
            "NO_AVB pseudo-relock (GREEN/Locked) is not available for this device.",
            file=sys.stderr,
        )
        return 2
    for role, val, required in (
        ("uefi", args.uefi, True),
        ("boot", args.boot, True),
        ("abl", args.abl, True),
        ("xbl", args.xbl, False),
        ("xbl_config", args.xbl_config, False),
        ("gpt", args.gpt, False),
        ("stock_vbmeta", args.stock_vbmeta, False),
    ):
        if val is None:
            if required:
                print(f"ERROR: --{role.replace('_', '-')} is required.", file=sys.stderr)
                return 1
            continue
        if not Path(val).is_file():
            print(f"ERROR: --{role.replace('_', '-')} file not found: {val}", file=sys.stderr)
            return 1

    serial = args.serial
    transport = args.transport
    if transport == "auto":
        transport = detect_transport(serial)
        if transport == "offline" and args.gpt:
            transport = "edl"

    families = load_families()
    family = profile_family(cfg)
    fam = family_index(families).get(family or "", {})
    hotkey = fam.get("fastboot_hotkey") or oem.get("fastboot_hotkey") or "vol_down"
    has_static_vbh = isinstance(cfg.get("no_avb_vbh"), dict) and bool(cfg["no_avb_vbh"].get("digest_sha256"))
    serial_tok = serial or "<SERIAL>"
    out_dir = "<gpt_out_dir>"

    stages: list[dict[str, Any]] = []

    def add(stage_id: str, title: str, commands: list[str], notes: Optional[list[str]] = None) -> None:
        stages.append({"id": stage_id, "title": title, "commands": commands, "notes": notes or []})

    add(
        "preflight",
        "Backup and identity check",
        [
            f"fastboot -s {serial_tok} getvar product current-slot unlocked vb-mode noavb-supported noavb-orange",
            f"fastboot -s {serial_tok} fetch raw_boot_{'{slot}'} boot_orig.img",
            f"fastboot -s {serial_tok} fetch partition:4 gpt_main4_orig.bin",
            f"fastboot -s {serial_tok} fetch abl_{'{slot}'} abl_orig.img",
        ],
        [
            f"Profile: {args.device}  family={family or 'unknown'}  hotkey={hotkey}",
            "Keep the stock boot / gpt_main4 / abl backups; without stock signed images the device cannot be restored.",
            "For full LUN/partition backup use EDL readback or rooted ADB before any write.",
        ],
    )

    if args.gpt:
        add(
            "gpt-prepare",
            "Build zero-hole noavb-rename LUN4 GPT (vbmeta_a->xbmeta_a, pvmfw_a/b->qvmfw_a/b)",
            [
                f"python scripts/pseudo_relock.py prepare-gpt --gpt {args.gpt} --slot keep "
                f"--out-dir {out_dir} --with-backup --fastboot-both",
            ],
            ["The fastboot-both image is the 45056-byte form accepted by `fastboot flash partition:4`."],
        )
    gpt_flash_cmd = (
        f"fastboot -s {serial_tok} flash partition:4 {out_dir}/Fastboot_GPT_both4_<SLOT>.bin"
    )
    if transport == "fastboot":
        add("gpt-flash", "Write LUN4 GPT (noavb-rename)", [gpt_flash_cmd])
    elif transport == "adb":
        add(
            "gpt-flash",
            "Write LUN4 GPT (noavb-rename) handled by flash_pabl_android.py",
            ["See pabl-install stage (--gpt-mode noavb-rename)."],
        )
    else:
        add(
            "gpt-flash",
            "Write LUN4 GPT (noavb-rename) through EDL / stock fastboot",
            [
                f"python scripts/gpt_tool.py patch {args.gpt or '<gpt_main4.bin>'} --mode noavb-rename "
                f"--out-dir {out_dir} --with-backup --slot keep",
                f"fastboot -s {serial_tok} flash partition:4 {out_dir}/Fastboot_GPT_both4_<SLOT>.bin",
            ],
            ["From EDL write gpt_main4_noavb.bin / gpt_backup4_noavb.bin to LUN4 with the EDL tool instead of fastboot."],
        )

    abl_cmd = f"fastboot -s {serial_tok} flash abl {args.abl}"
    add(
        "abl",
        "Flash NO_AVB-capable stock abl (critical partition)",
        [f"fastboot -s {serial_tok} flashing unlock_critical", abl_cmd],
        ["Keep xbl at the phone's own version unless the profile notes say otherwise; use only a stock-signed abl that still carries the NO_AVB path."],
    )

    adb_flash_cmd = (
        f"python scripts/flash_pabl_android.py --serial {serial_tok} --uefi {args.uefi} --boot {args.boot} "
        f"--abl {args.abl}"
        + (f" --xbl {args.xbl}" if args.xbl else "")
        + (f" --xbl-config {args.xbl_config}" if args.xbl_config else "")
        + " --gpt-mode noavb-rename --apply --confirm-serial <SERIAL>"
    )
    if transport == "adb":
        add(
            "pabl-install",
            "Install PABL-FB UEFI + trailing kernel + noavb-rename GPT over rooted ADB",
            [
                adb_flash_cmd.replace(" --apply --confirm-serial <SERIAL>", ""),
                adb_flash_cmd,
            ],
            ["First invocation is a dry-run plan; the second performs the verified writes.",
             "After the ADB write and reboot, reach PABL-FB and continue with the fastboot stages using the PABL-FB USB serial."],
        )
    else:
        add(
            "pabl-install",
            "Flash PABL-FB UEFI image to boot_<slot> and boot into PABL-FB",
            [
                f"fastboot -s {serial_tok} flash boot {args.uefi}",
                f"Boot to PABL-FB: hold [{hotkey}] while powering on (or `fastboot -s {serial_tok} oem reboot-post-abl` when already installed).",
                f"fastboot -s {serial_tok} getvar pabl-fb-version pabl-fb-device",
            ],
            ["Check that `pabl-fb-device` equals the profile spec, e.g. " + args.device + "."],
        )

    add(
        "trailing-kernel",
        "Flash stock boot image as trailing kernel and set Android as primary boot",
        [
            f"fastboot -s {serial_tok} flash kernel_boot {args.boot}",
            f"fastboot -s {serial_tok} oem set-primary-boot android",
            f"fastboot -s {serial_tok} getvar trailing-boot primary-boot-os",
        ],
        ["`fastboot flash boot` on a PABL-FB device is redirected to the trailing kernel region; `kernel_boot` is the explicit name."],
    )

    add(
        "pseudo-relock",
        "Arm spoofed GREEN/Locked (pseudo-relock) and verify OEM RoT",
        [
            f"fastboot -s {serial_tok} oem noavb-orange 0",
            f"fastboot -s {serial_tok} oem verify-oem-rot",
            f"fastboot -s {serial_tok} getvar vb-mode noavb-orange oem-rot-status oem-rot-vbh-sha256 oem-rot-pk-sha256",
            f"fastboot -s {serial_tok} reboot",
        ],
        [
            "Expected: `vb-mode: noavb-green`, `noavb-orange: no`, `device_state: locked (noavb_color=green)`, `result: PASS (OEM RoT active)`.",
            "The `oem noavb-orange 0` switch requires confirmation on the device screen (Volume + Power).",
        ],
    )

    if not has_static_vbh:
        add(
            "vbh-capture",
            "Capture the stock vbmeta chain VBH (profile has no static no_avb_vbh baseline)",
            [
                f"adb -s {serial_tok} shell su -c 'pabld sync-vbh'",
                f"adb -s {serial_tok} shell su -c 'pabld status'",
                f"adb -s {serial_tok} shell 'cat /proc/bootconfig | grep -E \"verifiedbootstate|vbmeta\"'",
            ],
            [
                "Alternative: run one full OTA through the OTA Bridge module, or add a `no_avb_vbh` block to the device profile "
                "(scripts/gen_noavb_vbh_header.py consumes it; see config/devices/sm8750/xiaomi-dada.json).",
                "Without a VBH the spoofed GREEN state falls back or fails; complete this stage before verifying.",
            ],
        )

    verify_cmd = f"python scripts/pseudo_relock.py verify --serial {serial_tok} --run-oem-rot"
    if args.stock_vbmeta:
        verify_cmd += f" --stock-vbmeta {args.stock_vbmeta}"
    add(
        "verify",
        "Verify pseudo-relock state end to end",
        [
            f"fastboot -s {serial_tok} oem verify-oem-rot",
            verify_cmd,
            "adb -s " + serial_tok + " shell 'cat /proc/bootconfig'",
        ],
        ["Expected Android props: ro.boot.verifiedbootstate=green, ro.boot.vbmeta.device_state=locked, ro.boot.vbmeta.digest == oem-rot-vbh-sha256."],
    )

    plan = {
        "device": args.device,
        "family": family,
        "transport": transport,
        "profile_has_static_vbh": has_static_vbh,
        "inputs": {
            "uefi": args.uefi,
            "boot": args.boot,
            "abl": args.abl,
            "xbl": args.xbl,
            "xbl_config": args.xbl_config,
            "gpt": args.gpt,
            "stock_vbmeta": args.stock_vbmeta,
        },
        "stages": stages,
    }
    if args.json:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0
    print(f"=== Pseudo-Relock Plan: {args.device} (family={family or 'unknown'}, transport={transport}) ===")
    for idx, st in enumerate(stages, 1):
        print(f"\n[{idx}] {st['id']}: {st['title']}")
        for cmd in st["commands"]:
            print(f"    $ {cmd}")
        for note in st["notes"]:
            print(f"    # {note}")
    return 0


# ---------------------------------------------------------------------------
# command: arm / verify
# ---------------------------------------------------------------------------

def cmd_arm(args: argparse.Namespace) -> int:
    fb = find_binary("fastboot")
    if fb is None:
        print("ERROR: fastboot not found in PATH (install Android platform-tools).", file=sys.stderr)
        return 2
    serial = resolve_fastboot_serial(args.serial)
    if serial is None:
        print("ERROR: no fastboot device detected.", file=sys.stderr)
        return 2

    def fbc(*a: str) -> list[str]:
        return [fb, "-s", serial, *a]

    vb_cmd = fbc("getvar", "vb-mode")
    orange_cmd = fbc("oem", "noavb-orange", "0")
    verify_cmd = fbc("oem", "verify-oem-rot")

    if not args.apply:
        print(f"Device serial: {serial}")
        print("DRY-RUN: would run (add --apply --confirm-serial <SERIAL> to execute):")
        print("  $ " + " ".join(vb_cmd))
        print("  $ " + " ".join(orange_cmd) + "   # only if vb-mode is noavb-orange; confirm on device screen")
        print("  $ " + " ".join(verify_cmd))
        return 0
    if args.confirm_serial != serial:
        print(f"ERROR: --apply requires --confirm-serial {serial} (got {args.confirm_serial!r}).", file=sys.stderr)
        return 1

    proc = run_cmd(vb_cmd, timeout=30)
    if proc is None:
        print("ERROR: failed to query vb-mode.", file=sys.stderr)
        return 2
    current = parse_fastboot_vars(proc.stdout).get("vb-mode", "")
    print(f"Current vb-mode: {current or 'unknown'}")
    if current == "noavb-unsupported":
        print("ERROR: device reports noavb-unsupported; pseudo-relock is not available.", file=sys.stderr)
        return 2
    if current == "noavb-orange":
        print("Switching real ORANGE -> spoofed GREEN/Locked (confirm on device screen with Volume + Power)...")
        proc = run_cmd(orange_cmd, timeout=60)
        if proc is not None:
            print(proc.stdout.strip())
        # The on-device confirmation is asynchronous: the menu waits for the user on the panel.
        print("Confirm the prompt on the device screen, then re-run this command with --apply to verify.")
        return 0
    if current != "noavb-green":
        print(
            f"ERROR: vb-mode is '{current or 'unknown'}', expected 'noavb-green' (or 'noavb-orange' to switch from). "
            "Install PABL-FB with noavb-rename GPT and a NO_AVB-capable abl first (see `plan`).",
            file=sys.stderr,
        )
        return 2

    proc = run_cmd(verify_cmd, timeout=60)
    out = (proc.stdout or "") if proc is not None else ""
    print(out.strip())
    ok = "noavb_color=green" in out and ("PASS (OEM RoT active)" in out or "PASS (NO_AVB ORANGE" in out)
    if not ok:
        print(
            "FAIL: verify-oem-rot did not report a green pseudo-relock state; "
            "complete VBH capture (`pabld sync-vbh` / full OTA) and retry.",
            file=sys.stderr,
        )
        return 1
    print("PASS: pseudo-relock active (spoofed GREEN/Locked, OEM RoT matched).")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    params: dict[str, str] = {}
    source = ""
    serial_used: Optional[str] = None
    if args.bootconfig_file:
        path = Path(args.bootconfig_file)
        if not path.is_file():
            print(f"ERROR: bootconfig file not found: {path}", file=sys.stderr)
            return 1
        params = parse_boot_params(path.read_text(encoding="utf-8", errors="replace"))
        source = f"file:{path}"
    else:
        adb = find_binary("adb")
        if adb is None:
            print("ERROR: adb not found in PATH (or pass --bootconfig-file).", file=sys.stderr)
            return 2
        serial = resolve_adb_serial(args.serial)
        if serial is None:
            print("ERROR: no adb device detected (or pass --bootconfig-file).", file=sys.stderr)
            return 2
        serial_used = serial
        proc = run_cmd([adb, "-s", serial, "shell", "su", "-c", "cat /proc/bootconfig"], timeout=30)
        if proc is None or proc.returncode != 0 or "verifiedbootstate" not in (proc.stdout or ""):
            proc = run_cmd([adb, "-s", serial, "shell", "cat", "/proc/bootconfig"], timeout=30)
        if proc is None or not (proc.stdout or "").strip():
            print("ERROR: could not read /proc/bootconfig from the device.", file=sys.stderr)
            return 2
        params = parse_boot_params(proc.stdout)
        source = f"adb:{serial}"

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    vbstate = params.get("androidboot.verifiedbootstate") or params.get("ro.boot.verifiedbootstate") or ""
    devstate = params.get("androidboot.vbmeta.device_state") or params.get("ro.boot.vbmeta.device_state") or ""
    digest = params.get("androidboot.vbmeta.digest") or params.get("ro.boot.vbmeta.digest") or ""
    size = params.get("androidboot.vbmeta.size") or params.get("ro.boot.vbmeta.size") or ""
    avb_ver = params.get("androidboot.vbmeta.avb_version") or params.get("ro.boot.vbmeta.avb_version") or ""

    check("verifiedbootstate == green", vbstate == "green", f"got '{vbstate}'")
    check("vbmeta.device_state == locked", devstate == "locked", f"got '{devstate}'")
    digest_ok = bool(HEX64_RE.match(digest.lower())) and digest.lower() != "0" * 64
    check("vbmeta.digest is a non-zero sha256", digest_ok, f"got '{digest}'")
    if args.expect_vbh:
        check(
            "vbmeta.digest matches expected VBH",
            digest.lower() == args.expect_vbh.lower(),
            f"expected {args.expect_vbh}",
        )
    check("vbmeta.size reported", bool(size), f"got '{size}'")

    oem_rot: Optional[dict[str, Any]] = None
    if args.run_oem_rot:
        if serial_used is None:
            serial_used = args.serial
        cmd = [sys.executable, str(SCRIPT_DIR / "verify_oem_rot.py"), "--mode", "auto"]
        if serial_used:
            cmd += ["--serial", serial_used]
        if args.stock_vbmeta:
            cmd += ["--stock-vbmeta", args.stock_vbmeta]
        proc = run_cmd(cmd, timeout=120)
        out = (proc.stdout or "") if proc is not None else ""
        oem_rot = {"returncode": proc.returncode if proc else None, "tail": out[-1500:]}
        check("verify_oem_rot.py PASS", bool(proc) and proc.returncode == 0, f"returncode={oem_rot['returncode']}")

    ok = all(c["ok"] for c in checks)
    result = {"source": source, "pass": ok, "params": {"verifiedbootstate": vbstate, "device_state": devstate,
              "vbmeta_digest": digest, "vbmeta_size": size, "avb_version": avb_ver}, "checks": checks,
              "oem_rot": oem_rot}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"Source: {source}")
        for c in checks:
            print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['check']} ({c['detail']})")
        if oem_rot and oem_rot.get("tail"):
            print("--- verify_oem_rot.py output (tail) ---")
            print(oem_rot["tail"])
        print("RESULT:", "PASS (spoofed GREEN/Locked verified)" if ok else "FAIL")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Host-side PABL-FB pseudo-relock (NO_AVB GREEN/Locked) orchestrator for Xiaomi/Redmi, RedMagic and Lenovo Legion devices."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("families", help="Show vendor family and SoC/platform availability matrix")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_families)

    p = sub.add_parser("profiles", help="List adapted device profiles and pseudo-relock readiness")
    p.add_argument("--family", choices=("xiaomi", "redmagic", "legion"), default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_profiles)

    p = sub.add_parser("probe", help="Inspect a live fastboot/ADB device or a saved getvar dump")
    p.add_argument("--serial", default=None)
    p.add_argument("--vars-file", default=None, help="Saved `fastboot getvar all` output or JSON map")
    p.add_argument("--device", default=None, help="Override profile spec '<soc>/<device>'")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("prepare-gpt", help="Build zero-hole noavb-rename LUN4 GPT images")
    p.add_argument("--gpt", required=True, help="Stock gpt_main4.bin")
    p.add_argument("--slot", choices=("keep", "a", "b"), default="keep")
    p.add_argument("--out-dir", default="")
    p.add_argument("--with-backup", action="store_true", help="Accepted for parity with gpt_tool; backup GPT is always emitted")
    p.add_argument("--fastboot-both", action="store_true", help="Also emit Fastboot_GPT_both4_<SLOT>.bin")
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_prepare_gpt)

    p = sub.add_parser("plan", help="Emit the ordered install + pseudo-relock command plan")
    p.add_argument("--device", required=True, help="Device profile '<soc>/<device>'")
    p.add_argument("--uefi", required=True)
    p.add_argument("--boot", required=True)
    p.add_argument("--abl", required=True)
    p.add_argument("--xbl", default=None)
    p.add_argument("--xbl-config", default=None)
    p.add_argument("--gpt", default=None, help="Stock gpt_main4.bin for the noavb-rename GPT stage")
    p.add_argument("--stock-vbmeta", default=None)
    p.add_argument("--transport", choices=("auto", "adb", "fastboot", "edl"), default="auto")
    p.add_argument("--serial", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("bundle", help="Export ready-to-flash pseudo-relock files (flat, one folder)")
    p.add_argument("--device", required=True, help="Device profile '<soc>/<device>'")
    p.add_argument("--uefi", required=True, help="Built PABL-FB UEFI boot image")
    p.add_argument("--boot", required=True, help="Stock boot.img (trailing kernel)")
    p.add_argument("--abl", default=None, help="Optional official signed abl.img keeping the NO_AVB path (omit if the current abl already supports NO_AVB)")
    p.add_argument("--xbl", default=None, help="Optional official signed xbl.img (only devices that need the matching XBL for NO_AVB)")
    p.add_argument("--gpt", required=True, help="Stock gpt_main4.bin for the noavb-rename GPT")
    p.add_argument("--xbl-config", default=None)
    p.add_argument("--stock-vbmeta", default=None)
    p.add_argument("--with-edl-gpt", action="store_true", help="Also keep gpt_main4_noavb.bin + gpt_backup4_noavb.bin for EDL/9008 LUN4 writes")
    p.add_argument("--disk-sectors", type=int, default=None, help="LUN4 total sectors; expands an unexpanded factory-template gpt_main4.bin (e.g. 1048576)")
    p.add_argument("--slot", choices=("keep", "a", "b"), default="keep")
    p.add_argument("--out-dir", default="")
    p.set_defaults(func=cmd_bundle)

    p = sub.add_parser("arm", help="Switch PABL-FB to spoofed GREEN/Locked (oem noavb-orange 0) and verify")
    p.add_argument("--serial", default=None)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--confirm-serial", default=None)
    p.set_defaults(func=cmd_arm)

    p = sub.add_parser("verify", help="Verify spoofed green/locked boot state and OEM KeyMint RoT")
    p.add_argument("--serial", default=None)
    p.add_argument("--bootconfig-file", default=None)
    p.add_argument("--expect-vbh", default=None, help="Expected 64-hex VBH digest")
    p.add_argument("--stock-vbmeta", default=None)
    p.add_argument("--run-oem-rot", action="store_true", help="Also run scripts/verify_oem_rot.py")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
