#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
向 target/linux/mediatek/image/filogic.mk 注入 Redmi AX6000 (Aurora stock layout) 设备定义。

幂等：已存在则先删除旧块再追加，可重复执行。
设计依据（全部为 2026-12-12 对实机的逐项实读，非推演）：
  - 实机 /proc/mtd 无 ubi_kernel，只有单一 ubi 0x600000/0x6e00000  -> KERNEL_IN_UBI
  - 实机 kernel 卷头部 magic = d00dfeed (FIT)                       -> 沿用 Device/Default 的 KERNEL
  - 实机卷名为 kernel / rootfs / rootfs_data                        -> sysupgrade-tar 默认路径
  - 实机 board_name = xiaomi,redmi-router-ax6000 (无后缀)            -> compatible 同名，免 -F 强刷
  - 实机无 NMBM (erasesize 128K, dmesg 无 nmbm)                      -> DTS 不加 mediatek,nmbm
"""
import pathlib
import re
import sys

TARGET = pathlib.Path("target/linux/mediatek/image/filogic.mk")
DEV = "xiaomi_redmi-router-ax6000-aurora"
MARK_BEGIN = "# >>> AX6000-AURORA-BEGIN"
MARK_END = "# <<< AX6000-AURORA-END"

BLOCK = f"""{MARK_BEGIN}
# Redmi Router AX6000 - Aurora stock layout
# 对齐实机：单一 ubi 110MiB，内核以 FIT 置于 ubi 的 kernel 卷，
# 原厂 U-Boot 经 bootm + FIT configurations/config-1 引导。
# 分区布局见 dts/mt7986a-xiaomi-redmi-router-ax6000-aurora.dts
define Device/{DEV}
  DEVICE_VENDOR := Xiaomi
  DEVICE_MODEL := Redmi Router AX6000
  DEVICE_VARIANT := (Aurora stock layout)
  # sysupgrade tar 包内目录名 = sysupgrade-$(BOARD_NAME 或 DEVICE_NAME)。
  # 本机 board_name 是 xiaomi,redmi-router-ax6000（无后缀），nand_do_platform_check
  # 按它找 sysupgrade-xiaomi_redmi-router-ax6000/CONTROL；不带这条时目录名是
  # …-aurora/，对不上 → "invalid sysupgrade file"（第 23/25 轮页面校验失败的真因）。
  BOARD_NAME := xiaomi,redmi-router-ax6000
  DEVICE_DTS := mt7986a-xiaomi-redmi-router-ax6000-aurora
  DEVICE_DTS_DIR := ../dts
  DEVICE_PACKAGES := kmod-leds-ws2812b
  SUPPORTED_DEVICES := xiaomi,redmi-router-ax6000
  UBINIZE_OPTS := -E 5
  BLOCKSIZE := 128k
  PAGESIZE := 2048
  KERNEL_IN_UBI := 1
  # IMAGE_SIZE 必须显式声明：factory.bin 的 check-size 用它当上限。
  # 第 27 轮实测教训：缺这行时 $(IMAGE_SIZE) 为空 => check-size 上限按 0 =>
  # 16.6MB 的 factory 镜像被判 "too big: 16646144 > 0" 而丢弃（WARNING 不阻断）。
  # 112640k = 110MiB，与实机 ubi 分区容量一致。
  IMAGE_SIZE := 112640k
  IMAGES := sysupgrade.bin factory.bin
  IMAGE/sysupgrade.bin := sysupgrade-tar | append-metadata
  # factory.bin = 纯 UBI 镜像（kernel/rootfs/rootfs_data 三卷），供 UBOOT web 恢复刷入。
  # 对照实锤：SundayRX 的 factory.bin 即 UBI# 魔数 + 三卷结构（2026-12-14 解剖确认）。
  IMAGE/factory.bin := append-ubi | check-size $$$$(IMAGE_SIZE)
endef
TARGET_DEVICES += {DEV}
{MARK_END}
"""


def main() -> int:
    if not TARGET.is_file():
        print(f"[FAIL] 找不到 {TARGET}", file=sys.stderr)
        return 1

    src = TARGET.read_text(encoding="utf-8", errors="surrogateescape")

    # 幂等：移除既有块
    if MARK_BEGIN in src:
        src = re.sub(
            re.escape(MARK_BEGIN) + r".*?" + re.escape(MARK_END) + r"\n?",
            "",
            src,
            flags=re.S,
        )
        print("[INFO] 已移除旧的注入块")

    # 冲突检查：设备名不得已存在
    if f"define Device/{DEV}\n" in src:
        print(f"[FAIL] 设备 {DEV} 已存在于 filogic.mk（非本脚本注入）", file=sys.stderr)
        return 1

    if not src.endswith("\n"):
        src += "\n"
    src += "\n" + BLOCK

    TARGET.write_text(src, encoding="utf-8", errors="surrogateescape")

    # 自验
    chk = TARGET.read_text(encoding="utf-8", errors="surrogateescape")
    for must in (
        f"define Device/{DEV}",
        f"TARGET_DEVICES += {DEV}",
        "KERNEL_IN_UBI := 1",
        "IMAGES := sysupgrade.bin factory.bin",
        "IMAGE/factory.bin := append-ubi | check-size",
        "mt7986a-xiaomi-redmi-router-ax6000-aurora",
        "SUPPORTED_DEVICES := xiaomi,redmi-router-ax6000",
    ):
        if must not in chk:
            print(f"[FAIL] 自验失败，缺少: {must}", file=sys.stderr)
            return 1

    print(f"[OK] 已注入设备定义 {DEV}")
    print(f"[OK] filogic.mk 现有 TARGET_DEVICES 行数: {chk.count('TARGET_DEVICES +=')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
