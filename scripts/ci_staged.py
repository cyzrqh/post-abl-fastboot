#!/usr/bin/env python3
"""CI 辅助：从单文件固件产物 `PABL-FB_<TAG>_<DATE>.img` 解析设备元数据。

`build-firmware.yml` 每台设备只上传一个镜像文件；`release.yml` 与 `nightly.yml`
的发布步骤需要设备规格、`product_tag`、是否生成 `update.json` 等信息，本脚本从
镜像文件名与仓库内设备配置推导，无需额外的 `BUILD_META.env` / `_intermediates.zip`。

用法：
  python3 scripts/ci_staged.py meta --staged-dir staged_devices --meta-dir staged_meta \
      --build-timestamp 2026-01-01T00:00:00Z
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import device_config  # noqa: E402

IMG_RE = re.compile(r"^PABL-FB_([A-Za-z0-9._-]+)_([0-9]{8})\.img$")


def tag_to_spec() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for spec in device_config.list_device_specs():
        cfg = device_config.load_device_spec(spec)
        mapping[str(cfg["product_tag"])] = spec
    return mapping


def collect_staged_devices(staged_dir: Path) -> dict[str, dict]:
    """扫描 `<staged_dir>/<artifact>/PABL-FB_<TAG>_<DATE>.img`，返回 `{spec: info}`。"""
    devices: dict[str, dict] = {}
    if not staged_dir or not staged_dir.is_dir():
        return devices
    mapping = tag_to_spec()
    for img in sorted(staged_dir.rglob("*.img")):
        if not img.is_file():
            continue
        m = IMG_RE.match(img.name)
        if not m:
            raise SystemExit(f"ERROR: 无法识别的构建产物文件名: {img}")
        tag, build_date = m.group(1), m.group(2)
        spec = mapping.get(tag)
        if not spec:
            raise SystemExit(
                f"ERROR: 镜像 {img.name} 的 product_tag {tag!r} 未匹配任何设备配置"
            )
        cfg = device_config.load_device_spec(spec)
        devices[spec] = {
            "spec": spec,
            "soc": cfg["soc"],
            "device": cfg["device"],
            "product_tag": tag,
            "build_date": build_date,
            "img_name": img.name,
            "img_path": img,
            "img_dir": img.parent,
            "generate_update_json": bool(cfg["release"].get("generate_update_json", False)),
        }
    return devices


def write_meta_env(meta_dir: Path, spec: str, info: dict, build_timestamp: str) -> Path:
    meta_dir.mkdir(parents=True, exist_ok=True)
    slug = f"{info['soc']}-{info['device']}"
    fields = [
        ("DEVICE_SPEC", info["spec"]),
        ("SOC", info["soc"]),
        ("DEVICE", info["device"]),
        ("PRODUCT_TAG", info["product_tag"]),
        ("IMG_NAME", info["img_name"]),
        ("IMG_DIR", str(info["img_dir"])),
        ("GENERATE_UPDATE_JSON", "1" if info["generate_update_json"] else "0"),
        ("BUILD_DATE_UTC", build_timestamp or ""),
    ]
    text = "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in fields)
    path = meta_dir / f"{slug}.env"
    path.write_text(text, encoding="utf-8")
    return path


def cmd_meta(args: argparse.Namespace) -> int:
    staged = Path(args.staged_dir)
    meta_dir = Path(args.meta_dir)
    devices = collect_staged_devices(staged)
    if not devices:
        raise SystemExit(f"ERROR: {staged} 下没有找到任何单文件构建产物（PABL-FB_*.img）")
    for old in meta_dir.glob("*.env") if meta_dir.is_dir() else []:
        old.unlink()
    for spec, info in sorted(devices.items()):
        write_meta_env(meta_dir, spec, info, args.build_timestamp)
        print(
            f"resolved {info['img_name']} -> {spec} "
            f"(generate_update_json={'1' if info['generate_update_json'] else '0'}, dir={info['img_dir']})"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解析单文件固件构建产物的设备元数据")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_meta = sub.add_parser("meta", help="为已下载的单文件产物生成可 source 的 .env 元数据")
    p_meta.add_argument("--staged-dir", default="staged_devices", help="已下载产物的目录")
    p_meta.add_argument("--meta-dir", default="staged_meta", help="输出的元数据目录")
    p_meta.add_argument("--build-timestamp", default="", help="UTC 构建时间戳")
    p_meta.set_defaults(func=cmd_meta)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
