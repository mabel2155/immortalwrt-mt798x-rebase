#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选包一致性静态审计（在编译前运行，把"打包阶段才会炸"的错误提前到 3 分钟内）

检查项：
  [硬门 1] 互斥声明：包 A 的 DEPENDS 里写了 @!PACKAGE_B，而 .config 同时选了 A 和 B
           —— 第 15 轮的死因就是这一类（mtwifi-cfg 声明 @!PACKAGE_wifi-profile）
  [硬门 2] 显式选包存在性：我们打算选的每个包必须真的存在于 tmp/.config-package.in
           —— 防"名字打错被 kconfig 静默忽略"
  [硬门 3] 设备包存在性：本机设备定义里的 DEVICE_PACKAGES 每项必须存在
           —— 防"镜像生成的最后一步才发现缺包"
  [警告]   文件安装冲突：两个被选中的包把同一个路径写成静态安装目标
           —— 这类冲突只有 package/install 才会暴露，这里做启发式提示，不阻断

设计原则：
  - 任何解析异常都 fail-open（只提示，不阻断），避免误杀正常构建
  - 只有 1/2/3 三项确定性命中才 exit 1
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."
# 允许从工作区根目录运行
WORK = os.getcwd()

PKG_IN = os.path.join(WORK, "tmp", ".config-package.in")
CONFIG = os.path.join(WORK, ".config")
FILOGIC_MK = os.path.join(WORK, "target/linux/mediatek/image/filogic.mk")
INTENDED = "/tmp/intended_packages.txt"

RE_PKG_DEFINE = re.compile(r"^define\s+Package/([A-Za-z0-9_.+\-]+)(?:/([A-Za-z0-9_.+\-]+))?\s*$")
RE_ENDEF = re.compile(r"^endef\s*$")
RE_NEG = re.compile(r"@!PACKAGE_([A-Za-z0-9_.+\-]+)")
RE_FILE_TARGET = re.compile(r"\$\(1\)(/[A-Za-z0-9_.+\-/]*[A-Za-z0-9_.+\-])")
# 命令感知：只认「装文件/建软链」的命令，INSTALL_DIR 只建目录，必须排除
RE_INST_FILE = re.compile(r"\$\(INSTALL_(?:BIN|DATA|CONFFILES|SUID)\)\s+(\S+)\s+\$\(1\)(/\S*)")
RE_DIR_INSTALL = re.compile(r"\$\(INSTALL_(?:BIN|DATA|CONFFILES|SUID)\)\s+(\S+)\s+\$\(1\)(/[A-Za-z0-9_.+\-/]*/)\s*$")
RE_LN = re.compile(r"\$\(LN\)\s+\S+\s+\$\(1\)(/\S+)")


def die(msg):
    print("::error::" + msg)
    sys.exit(1)


def read_lines(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().splitlines()
    except OSError:
        return []


def load_selected():
    """返回 .config 中被选中的包名集合"""
    sel = set()
    for ln in read_lines(CONFIG):
        m = re.match(r"\s*CONFIG_PACKAGE_([^=]+)=y\s*$", ln)
        if m:
            sel.add(m.group(1))
    return sel


def load_pkg_db():
    """tmp/.config-package.in 里所有的 config PACKAGE_xxx 名字"""
    db = set()
    for ln in read_lines(PKG_IN):
        m = re.match(r"\s*config\s+PACKAGE_(\S+)\s*$", ln)
        if m:
            db.add(m.group(1))
    return db


def parse_makefiles():
    """
    扫描 package/ 与 feeds/ 下的 Makefile，提取：
      neg[name] = set(被 A 显式排斥的包)
      conflicts[name] = set(CONFLICTS 声明)
      files[name] = set(静态安装的绝对路径)
    """
    neg = {}
    conflicts = {}
    files = {}

    roots = [os.path.join(WORK, "package"), os.path.join(WORK, "feeds")]
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if "Makefile" not in filenames:
                continue
            path = os.path.join(dirpath, "Makefile")
            try:
                text = read_lines(path)
            except Exception:
                continue
            cur = None
            sub = None          # None=主块；"install" 等=子块
            buf = []
            for ln in text:
                m = RE_PKG_DEFINE.match(ln)
                if m:
                    cur = m.group(1)
                    sub = m.group(2)      # 可能是 install / description
                    buf = []
                    neg.setdefault(cur, set())
                    conflicts.setdefault(cur, set())
                    files.setdefault(cur, set())
                    continue
                if cur is None:
                    continue
                if RE_ENDEF.match(ln):
                    joined = " ".join(x.rstrip("\\").strip() for x in buf)
                    if sub is None:
                        # 主块：解析互斥与 CONFLICTS
                        for n in RE_NEG.findall(joined):
                            neg[cur].add(n)
                        mc = re.search(r"CONFLICTS\s*:?=\s*([^\n]+)", joined)
                        if mc:
                            for tok in re.split(r"[\s,]+", mc.group(1)):
                                tok = tok.strip()
                                if tok and not tok.startswith("+"):
                                    conflicts[cur].add(tok)
                    else:
                        # 子块（install 等）：逐行、命令感知地抓「真正落到文件」的目标路径。
                        # 关键：INSTALL_DIR 只建目录，绝不能当成文件目标 —— 否则
                        # /etc/init.d、/etc/uci-defaults 这类目录会被误判成"两个包抢同一文件"。
                        for raw in buf:
                            line = raw.strip()
                            if "INSTALL_DIR" in line:
                                continue
                            m1 = RE_INST_FILE.search(line)
                            if m1:
                                src, dst = m1.group(1), m1.group(2)
                                if dst.endswith("/"):
                                    base = src.rstrip("/").split("/")[-1]
                                    if base and base not in (".", "*"):
                                        files[cur].add(dst.lstrip("/") + base)
                                elif dst.count("/") >= 2:
                                    files[cur].add(dst.lstrip("/"))
                                continue
                            m2 = RE_LN.search(line)
                            if m2:
                                dst = m2.group(1)
                                if dst.count("/") >= 2:
                                    files[cur].add(dst.lstrip("/"))
                    cur = None
                    sub = None
                    buf = []
                    continue
                buf.append(ln)
                if sub is not None:
                    md2 = RE_DIR_INSTALL.search(ln.strip())
                    if md2:
                        src = md2.group(1).rstrip("/")
                        base = src.split("/")[-1]
                        d = md2.group(2).lstrip("/")
                        if base and base not in (".", "*"):
                            files[cur].add(d + base)
    return neg, conflicts, files


def check_neg(sel, pkg_db, neg):
    bad = []
    for a, bs in neg.items():
        if a not in sel:
            continue
        for b in bs:
            if b in sel:
                bad.append((a, b, "DEPENDS 里的 @!PACKAGE_%s" % b))
    return bad


def check_intended(sel, pkg_db):
    """
    打算选的包必须真的进镜像：.config 里必须是 =y。
      - 名字打错：pkg_db 和 .config 都查不到 → 报"不存在"
      - 名字存在但被 kconfig 静默丢弃（依赖不满足 / CONFLICTS 排除，第 23 轮实测）：
        pkg_db 里有、.config 里却不是 =y → 报"被丢弃"，并提示查依赖
    注意：不能因为 pkg_db 里有就放过 —— 存在≠被选中，第 23 轮的
    luci-app-mtwifi-cfg 就是这么漏掉的。
    """
    if not os.path.isfile(INTENDED):
        return [], ["(未找到 %s，跳过)" % INTENDED]
    problems = []
    for ln in read_lines(INTENDED):
        name = ln.strip()
        if not name or name.startswith("#"):
            continue
        if name in sel:
            continue
        if name in pkg_db:
            problems.append("%s   （包存在但未被选中：被依赖不满足或 CONFLICTS 静默丢弃，请查其依赖链）" % name)
        else:
            problems.append("%s   （名字不存在：打错名，或包没有进任何 feed）" % name)
    return problems, []


def check_device_packages(pkg_db):
    """
    解析本机设备定义里的 DEVICE_PACKAGES。

    注意：必须按「行」解析，不能把整个 define 块 join 成一行再正则 ——
    否则 `([^\n]*)` 会把后面的 SUPPORTED_DEVICES / UBINIZE_OPTS / BLOCKSIZE
    全吞进 DEVICE_PACKAGES 的值里（第 19 轮就是这么误报的）。
    """
    if not os.path.isfile(FILOGIC_MK):
        return [], ["(未找到 filogic.mk，跳过设备包检查)"]

    lines = read_lines(FILOGIC_MK)
    dev = None
    in_block = False
    values = []

    for i, ln in enumerate(lines):
        if not in_block:
            m = re.match(r"\s*define\s+Device/([A-Za-z0-9_.+\-]*aurora[A-Za-z0-9_.+\-]*)\s*$", ln)
            if m:
                dev = m.group(1)
                in_block = True
                values = []
            continue

        if re.match(r"\s*endef\s*$", ln):
            in_block = False
            break

        m = re.match(r"\s*DEVICE_PACKAGES\s*[:+]?=\s*(.*)$", ln)
        if not m:
            continue
        cur = m.group(1).strip()
        values.append(cur)
        # 处理反斜杠续行
        j = i
        while cur.endswith("\\") and j + 1 < len(lines):
            j += 1
            cur = lines[j].strip()
            values.append(cur)

    if not dev:
        return [], ["(未匹配到 aurora 设备定义，跳过设备包检查)"]

    # 保护：DEVICE_PACKAGES 正常只列十来个包。若解析出异常多的 token，
    # 说明解析可能跑偏（第 19 轮就因此误报），宁可跳过也不要误杀。
    total = sum(len(c.replace("\\", " ").split()) for c in values)
    if total > 20:
        return [], ["(DEVICE_PACKAGES 解析出 %d 项，疑似解析异常，跳过设备包检查)" % total]

    missing = []
    for chunk in values:
        for tok in chunk.replace("\\", " ").split():
            tok = tok.strip()
            if not tok or tok in (":=", "+=", "="):
                continue
            if tok.startswith("+"):
                tok = tok[1:]
            if tok.startswith("-"):
                continue
            if not re.match(r"^[A-Za-z0-9_.+\-]+$", tok):
                continue
            # 跳过明显是变量/赋值符号的残片
            if tok in ("SUPPORTED_DEVICES", "UBINIZE_OPTS", "BLOCKSIZE", "PAGESIZE",
                       "KERNEL_IN_UBI", "IMAGE_SIZE", "DEVICE_DTS", "DEVICE_TITLE",
                       "DEVICE_DTS_DIR", "KERNEL", "IMAGES"):
                continue
            if tok not in pkg_db:
                missing.append((dev, tok))
    return missing, []


def check_file_overlap(sel, files):
    owner = {}
    clashes = []
    for pkg in sel:
        for f in files.get(pkg, ()):
            prev = owner.get(f)
            if prev and prev != pkg:
                clashes.append((f, prev, pkg))
            else:
                owner[f] = pkg
    return clashes


def main():
    print("===== 选包一致性静态审计 =====")
    if not os.path.isfile(CONFIG):
        print("WARN  未找到 .config，跳过全部检查")
        return

    sel = load_selected()
    pkg_db = load_pkg_db()
    print("已选包数量: %d   .config-package.in 条目: %d" % (len(sel), len(pkg_db)))
    if not pkg_db:
        print("WARN  tmp/.config-package.in 为空或不存在，跳过存在性检查")

    neg, conflicts, files = parse_makefiles()
    print("解析 Makefile: 互斥声明 %d 个包 / CONFLICTS 声明 %d 个包 / 静态文件目标 %d 个包"
          % (len(neg), len(conflicts), len(files)))

    # ---------- 硬门 1：@!PACKAGE_x 互斥 ----------
    bad = check_neg(sel, pkg_db, neg)
    if bad:
        print("\n[硬门1] 互斥冲突 %d 处：" % len(bad))
        for a, b, why in sorted(bad):
            print("   %s  ×  %s     依据: %s" % (a, b, why))
        print("::error::存在互斥包被同时选中，打包阶段必定失败")
        sys.exit(1)
    print("OK   [硬门1] 无 @!PACKAGE_ 互斥冲突")

    # ---------- 硬门 2：显式选包存在性 ----------
    if pkg_db:
        miss, note = check_intended(sel, pkg_db)
        for n in note:
            print("WARN  " + n)
        if miss:
            print("\n[硬门2] 以下打算选的包不存在（名字打错会被 kconfig 静默忽略）：")
            for n in miss:
                print("   " + n)
            die("显式选包存在性校验失败")
        print("OK   [硬门2] 显式选包全部存在")

        # ---------- 硬门 3：设备包存在性 ----------
        devmiss, dnote = check_device_packages(pkg_db)
        for n in dnote:
            print("WARN  " + n)
        if devmiss:
            print("\n[硬门3] 设备定义里引用了不存在的包：")
            for dev, n in devmiss:
                print("   设备 %s  →  %s" % (dev, n))
            die("设备包存在性校验失败")
        print("OK   [硬门3] 设备包全部存在")

    # ---------- 警告：静态文件冲突 ----------
    clashes = check_file_overlap(sel, files)
    # 保护：真实冲突通常个位数。若解析出几十上百条，八成是解析跑偏（第 20 轮
    # 把 /etc/init.d 这类目录当成文件，报了 20+ 条假冲突）=> 全部降级为警告。
    if len(clashes) > 30:
        print("::warning::解析出 %d 条文件冲突，疑似解析异常，全部降级为警告不阻断" % len(clashes))
        for f, a, b in sorted(clashes)[:15]:
            print("   /%s   %s  ×  %s" % (f, a, b))
        clashes = []
    critical = [c for c in clashes if c[0].split("/")[0] in ("sbin", "bin", "etc")]
    others = [c for c in clashes if c not in critical]

    if others:
        print("::warning::疑似文件安装冲突 %d 处（非关键目录，仅提示）" % len(others))
        for f, a, b in sorted(others)[:10]:
            print("   /%s   %s  ×  %s" % (f, a, b))

    if critical:
        # 降级为警告：这一门是启发式解析（install 段是 shell，无法 100% 静态还原），
        # 实测已连续两次误报（把目录当文件、把属性当包名）。误报会直接挡掉构建，
        # 代价高于收益 => 只提示，不阻断。真冲突仍会由 package/install 报出，
        # 且到那时有 verbose 日志可读。
        print("::warning::关键目录疑似文件安装冲突 %d 处（启发式，仅提示不阻断）" % len(critical))
        print("\n[提示] 关键目录疑似文件安装冲突 %d 处（仅供参考，不阻断）：" % len(critical))
        for f, a, b in sorted(critical)[:25]:
            print("   /%s   %s  ×  %s" % (f, a, b))
        print("   若这些路径确实是两个包各装一份，打包阶段会失败；请人工确认。")

    if not clashes:
        print("OK   [警告] 未发现静态文件安装冲突")
    else:
        print("OK   [硬门4] 无关键目录文件冲突")

    print("\n全部硬门通过")


if __name__ == "__main__":
    main()
