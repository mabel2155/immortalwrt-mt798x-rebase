#!/usr/bin/ucode

/*
 * Copyright (C) 2025  chasey-dev <ellenyoung0912@gmail.com>
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program; if not, write to the Free Software
 * Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.
 */

'use strict';

import * as fs from 'fs';
import * as uci from 'uci';
import * as l1parser from 'l1parser';

import * as driver from 'mtwifi.driver';

// check if driver is installed in kmods
if (!driver.is_kmod()) {
    exit(1);
}

let cursor = uci.cursor();
// load uci config
cursor.load("wireless");

let l1 = l1parser.open();

// unordered object
let all_devs = l1.getall();
// get devnames listed by order
let all_devnames = l1.list();

// helper to set default settings by band
function get_band_defaults(band) {
    if (band == "2g") {
        return { htmode: "HE40", htbsscoex: 1, ssid: "ImmortalWrt-2.4G" };
    } else if (band == "5g") {
        return { htmode: "HE160", htbsscoex: 0, ssid: "ImmortalWrt-5G" };
    } else {
        return { htmode: "HE160", htbsscoex: 0, ssid: "ImmortalWrt-6G" };
    }
}

// helper to batch setting properties
function set_section_options(config, section, values) {
    for (let k, v in values) {
        // uci.set(config, section, option, value)
        cursor.set(config, section, k, v);
    }
}

// 通过 iwinfo 读取射频当前工作信道/能力清单，判定真实频段。
// 背景：l1profile/dat 不携带频段信息（band=nil），旧兜底按 subidx 硬编码
// （编号1=2.4G），但驱动枚举顺序随内核/驱动构建而异，导致频段标签
// 可能与真实射频相反。改为读取运行态：射频已被驱动按 dat 默认值调起，
// 当前信道与能力清单即真实频段的直接证据。任何读取失败返回 null，
// 由调用方回退 subidx 猜测（最坏情况=修复前行为）。
function detect_band(ifname) {
    if (!ifname) return null;
    let p = fs.popen('iwinfo ' + ifname + ' info 2>/dev/null', 'r');
    if (!p) return null;
    let out = p.read('all');
    p.close();
    if (!out) return null;
    let m = match(out, /Channel: ([0-9]+)/);
    if (m) {
        let ch = int(m[1]);
        if (ch >= 15) return '5g';
        if (ch >= 1) return '2g';
    }
    // 射频尚未调谐时（信道 0）：能力清单兜底，VHT80+/HE80+ 仅 5G 射频具备
    if (match(out, /VHT80|VHT160|HE80|HE160/)) return '5g';
    if (match(out, /HT20|HT40/)) return '2g';
    return null;
}

let need_commit = false;

// iter by ordered devnames, preventing vif disorder in UCI cfgs
for (let devname in all_devnames) {
    let cur_dev = all_devs[devname];
    // returns null if not exist
    let type = cursor.get("wireless", devname);
    
    // if node exists, skip
    if (type == "wifi-device") {
        continue;
    }

    let subidx = int(cur_dev.subidx);
    let band = cur_dev.band;
    if (!band || band == "nil") {
        band = detect_band(cur_dev.main_ifname) ?? ((subidx == 1) ? "2g" : "5g");
    }

    let dbdc_main = (subidx == 1) ? 1 : 0;
    let defs = get_band_defaults(band);

    // create wifi-device node
    cursor.set("wireless", devname, "wifi-device");
    
    // call helper functions to batch set properties
    set_section_options("wireless", devname, {
        "type": "mtwifi",
        "phy": cur_dev.main_ifname,
        "band": band,
        "dbdc_main": dbdc_main,
        "channel": "auto",
        "txpower": 100,
        "htmode": defs.htmode,
        "country": "CN",
        "mu_beamformer": 1,
        "noscan": defs.htbsscoex,
        "serialize": 1
    });

    // create wifi-iface node
    let iface_name = "default_" + devname;
    cursor.set("wireless", iface_name, "wifi-iface");
    
    // call helper functions to batch set properties
    set_section_options("wireless", iface_name, {
        "device": devname,
        "network": "lan",
        "mode": "ap",
        "ssid": defs.ssid,
        "encryption": "none"
    });

    need_commit = true;
}

l1.close();

// commit in one shot
if (need_commit) {
    cursor.commit("wireless");
}