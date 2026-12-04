#!/usr/bin/env python3
"""
owrt_resize_win.py - grow and customize an OpenWrt Raspberry Pi image on Windows.

Does what ppp.py + GParted do on Linux, without GParted, losetup or admin rights:
  1. Unpacks the image and sets aside the OpenWrt sysupgrade metadata (fwtool block).
  2. Grows the last partition (rootfs, ext4) to the end of the new size (default 5 GiB).
     The MBR disk ID is not touched, so every PARTUUID stays the same.
  3. Checks and grows the ext4 filesystem with e2fsck + resize2fs (run in WSL, or
     native e2fsck.exe/resize2fs.exe/debugfs.exe if they are on PATH). UUID unchanged.
  4. Optional first-boot setup, written into the image with debugfs:
       - Realtek r8152 driver v2.22.1 (default): the kmod-r8152 build that matches the
         firmware's exact kernel is picked automatically (from next to this script or from
         github.com/nayim12/openwrt) and installed offline; replaces the stock driver
       - Wi-Fi on (default): access point on LAN with your SSID / WPA2 password
       - add packages: your own .apk/.ipk files, and/or package names from the
         OpenWrt repository; remove packages (e.g. the stock driver being replaced)
       - your LAN / WAN / Wi-Fi (optional): if owrt_lan_wan_wifi.tar.gz is next to this script
         (made once from a full router backup with --make-netcfg), only the LAN and WAN
         interfaces (and their bridge devices) and the Wi-Fi config are applied; everything
         else stays stock. That file holds your passwords: it is never uploaded.
     A one-time script (/etc/init.d/owrt-firstboot) does this on the Pi's first boot,
     logs to /root/owrt-firstboot.log, then deletes itself.
  5. Writes <name>_resized_5GB.img.gz next to the input, with the sysupgrade metadata
     put back (checksum recalculated), so it works for SD-card flashing AND LuCI/sysupgrade.
  6. Verifies the result.

The input file is never changed. The image is only ever grown, never shrunk.

Usage:
  python owrt_resize_win.py                          (opens a window)
  python owrt_resize_win.py IMAGE [--size 5G] [--add-pkg FILE ...] [--install "a b"]
                            [--remove "x y"] [--ssid NAME] [--wifi-key PASS]
                            [--country XX] [--no-wifi] [--no-restore] [--restore-backup FILE]
                            python owrt_resize_win.py --make-netcfg backup-OpenWrt-xxx.tar.gz [--no-r8152] [--keep-img] [--no-verify]

Needs Python 3.8+ and WSL with e2fsprogs (Ubuntu has it by default).
"""
import argparse
import glob
import hashlib
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib

SECTOR = 512
CHUNK = 4 << 20
MASK = 0xFFFFFFFF
FW_MAGIC = b"FWx0"
FW_TRAILER = struct.Struct(">4sIB3xI")     # magic, crc32, type, pad, size (fwtool)
FW_TYPES = {0: "signature", 1: "metadata"}
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
FB_DIR = "/etc/owrt-firstboot"
PKG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
# installing the first package automatically removes the stock packages it replaces
REPLACES = {"kmod-r8152": ["kmod-usb-net-rtl8152", "r8152-firmware"]}
# built-in Realtek r8152 driver: one build per OpenWrt kernel, kept in this GitHub repo
# (and/or next to this script). Build a new one with r8152/build.sh <release>.
R8152_REPO = "nayim12/openwrt"
R8152_TARGET = "bcm27xx/bcm2712"
KERNEL_DEP_RE = re.compile(rb"(\d+\.\d+\.\d+~[0-9a-f]{32}-r\d+)")


class ResizeError(Exception):
    pass


# ---------------------------------------------------------------- first-boot script (runs on the Pi)

FIRSTBOOT_SH = r"""#!/bin/sh /etc/rc.common
# One-time first-boot setup added by owrt_resize_win.py.
# Turns Wi-Fi on and adds/removes packages, then deletes itself.
# Log: /root/owrt-firstboot.log

START=99
D=/etc/owrt-firstboot
LOG=/root/owrt-firstboot.log

start() {
	[ -f "$D/config" ] || return 0
	( sleep 5; firstboot ) </dev/null >>"$LOG" 2>&1 &
}

say() { echo "$(date '+%F %T') $*"; logger -t owrt-firstboot "$*"; }

sections() { uci -q show wireless | sed -n "s/^wireless\.\([^.=]*\)=$1\$/\1/p"; }

setup_wifi() {
	[ "$WIFI" = 1 ] && [ ! -f "$D/wifi.done" ] || return 0
	i=0
	while [ -z "$(ls /sys/class/ieee80211 2>/dev/null)" ] && [ $i -lt 30 ]; do sleep 2; i=$((i+1)); done
	if [ -z "$(ls /sys/class/ieee80211 2>/dev/null)" ]; then
		say "wifi: no Wi-Fi radio found"; touch "$D/wifi.done"; return 0
	fi
	[ -n "$(sections wifi-device)" ] || wifi config
	if uci -q show wireless | grep -E "\.(encryption|key)=" | grep -qv "encryption='none'"; then
		say "wifi: already has a password (settings kept from an upgrade?), left unchanged"
		touch "$D/wifi.done"; return 0
	fi
	for r in $(sections wifi-device); do
		uci set wireless.$r.disabled='0'
		[ -n "$COUNTRY" ] && uci set wireless.$r.country="$COUNTRY"
	done
	for s in $(sections wifi-iface); do
		uci -q delete wireless.$s.disabled
		[ -n "$SSID" ] && uci set wireless.$s.ssid="$SSID"
		if [ -n "$KEY" ]; then
			uci set wireless.$s.encryption='psk2'
			uci set wireless.$s.key="$KEY"
		fi
	done
	uci commit wireless
	wifi reload
	if [ -n "$KEY" ]; then say "wifi: on, SSID '$SSID', WPA2"; else say "wifi: on, SSID '$SSID', OPEN (no password)"; fi
	touch "$D/wifi.done"
}

restore_cfg() {
	[ -f "$D/restore.sh" ] && [ ! -f "$D/restore.done" ] || return 0
	say "restore: LAN / WAN / Wi-Fi settings from your backup"
	if sh "$D/restore.sh"; then
		touch "$D/restore.done"
		/etc/init.d/network reload; /etc/init.d/firewall reload; wifi reload
		say "restore: done"
	else
		say "restore: FAILED (see messages above)"
	fi
}

wait_net() {
	i=0
	until $UPDATE >/dev/null 2>&1; do
		i=$((i+1)); [ $i -ge 40 ] && return 1
		[ $i = 1 ] && say "packages: waiting for internet"
		sleep 15
	done
}

setup_pkgs() {
	[ -f "$D/pkgs.done" ] && return 0
	if command -v apk >/dev/null 2>&1; then
		ADD="apk add --allow-untrusted"; OFF="--no-network"; DEL="apk del"; UPDATE="apk update"
	else
		ADD="opkg install"; OFF=""; DEL="opkg remove"; UPDATE="opkg update"
	fi
	FILES=$(ls "$D"/pkgs/* 2>/dev/null)
	case " $REMOVE $INSTALL $(ls "$D"/pkgs 2>/dev/null | tr '\n' ' ')" in *" kmod-"*) REBOOT=1 ;; esac
	if [ -n "$REMOVE" ] && [ ! -f "$D/removed" ]; then
		for p in $REMOVE; do say "packages: removing $p"; $DEL $p || say "packages: $p was not installed"; done
		touch "$D/removed"
	fi
	if [ -n "$FILES" ] && [ ! -f "$D/local.done" ]; then
		say "packages: installing" $(ls "$D"/pkgs)
		if $ADD $OFF $FILES || { wait_net && $ADD $FILES; }; then
			touch "$D/local.done"
		else
			say "packages: install FAILED"
			[ -n "$REMOVE" ] && wait_net && $ADD $REMOVE && say "packages: put back $REMOVE"
			return 1
		fi
	fi
	if [ -n "$INSTALL" ]; then
		wait_net || return 1
		say "packages: installing $INSTALL"
		$ADD $INSTALL || { say "packages: install FAILED"; return 1; }
	fi
	touch "$D/pkgs.done"
}

firstboot() {
	. "$D/config"
	say "start"
	restore_cfg
	setup_wifi
	if setup_pkgs; then
		say "all done; removing the first-boot script"
		rm -rf "$D" /etc/rc.d/S99owrt-firstboot /etc/init.d/owrt-firstboot
		if [ "$REBOOT" = 1 ]; then say "kernel modules changed: rebooting once"; sync; reboot; fi
	else
		say "packages not finished (no internet?); will try again at next boot"
	fi
}
"""


# ---------------------------------------------------------------- helpers

def parse_size(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:I?B)?\s*", text.upper())
    if not m:
        raise ResizeError(f"Bad size: {text!r} (use e.g. 5G, 8G, 4096M)")
    mult = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2)]
    size = int(float(m.group(1)) * mult) // (1 << 20) * (1 << 20)     # whole MiB
    if size < (64 << 20):
        raise ResizeError("Size is too small")
    return size


def size_label(n):
    return f"{n >> 30}GB" if n % (1 << 30) == 0 else f"{n >> 20}MB"


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def pkg_names(text):
    names = text.replace(",", " ").split() if isinstance(text, str) else list(text or [])
    for n in names:
        if not PKG_NAME_RE.match(n):
            raise ResizeError(f"Bad package name: {n!r}")
    return names


def fw_crc(data):
    """fwtool stores the raw CRC-32 register: ~crc32(all bytes before the trailer)."""
    return ~zlib.crc32(data) & MASK


def split_fwtool(buf):
    """Return (end of image data, [blocks]) for the fwtool blocks at the end of buf."""
    mv = memoryview(buf)
    end, blocks = len(buf), []
    while end >= FW_TRAILER.size:
        magic, crc, typ, size = FW_TRAILER.unpack_from(buf, end - FW_TRAILER.size)
        if magic != FW_MAGIC or size < FW_TRAILER.size or size > end:
            break
        start = end - size
        blocks.insert(0, {
            "type": typ,
            "data": bytes(mv[start:end - FW_TRAILER.size]),
            "crc_ok": crc == fw_crc(mv[:end - FW_TRAILER.size]),
        })
        end = start
    return end, blocks


def iter_gunzip(data, leftover):
    """Yield the decompressed bytes of every gzip member in data.
    Non-gzip bytes after the last member are appended to leftover."""
    mv, pos = memoryview(data), 0
    while True:
        d = zlib.decompressobj(31)
        while not d.eof:
            if d.unconsumed_tail:
                buf = d.unconsumed_tail
            else:
                if pos >= len(mv):
                    raise ResizeError("The gzip data is truncated (incomplete download?)")
                buf = mv[pos:pos + CHUNK]
                pos += len(buf)
            try:
                out = d.decompress(buf, CHUNK)
            except zlib.error as e:
                raise ResizeError(f"The gzip data is damaged: {e}")
            if out:
                yield out
        rest = d.unused_data + bytes(mv[pos:])
        if rest[:2] == b"\x1f\x8b":
            mv, pos = memoryview(rest), 0
            continue
        leftover.append(rest)
        return


def parse_mbr(mbr):
    if mbr[510:512] != b"\x55\xaa":
        raise ResizeError("No MBR partition table found (is this a Raspberry Pi image?)")
    parts = []
    for i in range(4):
        off = 446 + 16 * i
        _, _, ptype, _, start, count = struct.unpack_from("<B3sB3sII", mbr, off)
        if ptype == 0xEE:
            raise ResizeError("GPT images are not supported")
        if ptype and count:
            parts.append({"num": i + 1, "off": off, "type": ptype, "start": start, "count": count})
    if not parts:
        raise ResizeError("The MBR has no partitions")
    return struct.unpack_from("<I", mbr, 440)[0], parts


def fmt_uuid(b):
    h = b.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def ext4_info(sb):
    """Parse an ext2/3/4 superblock (the 1024 bytes at offset 1024)."""
    if len(sb) < 0x160 or struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
        return None
    blocks = struct.unpack_from("<I", sb, 0x04)[0]
    bsize = 1024 << struct.unpack_from("<I", sb, 0x18)[0]
    if struct.unpack_from("<I", sb, 0x60)[0] & 0x80:          # 64bit feature
        blocks |= struct.unpack_from("<I", sb, 0x150)[0] << 32
    return {"uuid": fmt_uuid(sb[0x68:0x78]),
            "label": sb[0x78:0x88].split(b"\0")[0].decode(errors="replace"),
            "size": blocks * bsize}


def fat_info(boot):
    if boot[510:512] != b"\x55\xaa":
        return None
    off = 0x43 if boot[0x52:0x57] == b"FAT32" else 0x27
    vid = struct.unpack_from("<I", boot, off)[0]
    lab = boot[off + 4:off + 15].decode(errors="replace").strip()
    return {"uuid": f"{vid >> 16:04X}-{vid & 0xFFFF:04X}", "label": lab, "kind": "vfat"}


def make_sparse(f):
    """Mark a file sparse on NTFS so the empty part of the image takes no disk space."""
    if os.name != "nt":
        return
    try:
        import ctypes
        import msvcrt
        h = msvcrt.get_osfhandle(f.fileno())
        ret = ctypes.c_ulong()
        ctypes.windll.kernel32.DeviceIoControl(ctypes.c_void_p(h), 0x000900C4, None, 0,
                                               None, 0, ctypes.byref(ret), None)
    except Exception:
        pass


class CrcWriter:
    """File wrapper that keeps a running CRC-32 of everything written."""
    def __init__(self, f):
        self.f, self.crc, self.size = f, 0, 0

    def write(self, b):
        self.crc = zlib.crc32(b, self.crc)
        self.size += len(b)
        return self.f.write(b)

    def flush(self):
        self.f.flush()


class E2fsprogs:
    """Runs e2fsck / resize2fs / debugfs natively or inside WSL, in a given folder."""
    TOOLS = ("e2fsck", "resize2fs", "debugfs")
    SH = 'PATH="$PATH:/usr/sbin:/sbin"; exec "$0" "$@"'

    def __init__(self):
        search = os.environ.get("PATH", "") + ("" if os.name == "nt" else ":/usr/sbin:/sbin")
        self.exe = {t: shutil.which(t, path=search) for t in self.TOOLS}
        if all(self.exe.values()):
            self.mode = "native"
            return
        if os.name != "nt":
            raise ResizeError("Install e2fsprogs:  sudo apt install e2fsprogs")
        if not shutil.which("wsl"):
            raise ResizeError("Need WSL (run: wsl --install) or e2fsprogs .exe tools on PATH")
        self.mode = "wsl"
        rc, out = self._exec(self._cmd("sh", "-c", "command -v " + " && command -v ".join(self.TOOLS)), None)
        if rc != 0:
            raise ResizeError("WSL has no e2fsprogs. Run:  wsl -u root apt install e2fsprogs\n" + out)

    def _cmd(self, tool, *args, cwd=None):
        if self.mode == "native":
            return [self.exe[tool], *args]
        return ["wsl", *(["--cd", cwd] if cwd else []), "-e", "sh", "-c", self.SH, tool, *args]

    @staticmethod
    def _exec(cmd, cwd):
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, cwd=cwd)
        return p.returncode, p.stdout.decode("utf-8", "replace").replace("\x00", "").strip()

    def run(self, cwd, tool, *args):
        """Run tool in folder cwd; returns (printable command, exit code, output)."""
        rc, out = self._exec(self._cmd(tool, *args, cwd=cwd), cwd if self.mode == "native" else None)
        return f"{tool} {' '.join(args)}", rc, out


# ---------------------------------------------------------------- kernel matching for kmod packages

def apk_kernel_dep(path):
    """Exact kernel a kmod .apk was built for (e.g. '6.12.112~294a...-r1'), or None if unknown."""
    try:
        with open(path, "rb") as f:
            data = f.read()
        if data[:4] == b"ADBd":                         # apk v3: 'ADB' + 'd' (deflate)
            data = zlib.decompressobj(-15).decompress(data[4:])
        elif data[:2] == b"\x1f\x8b":                   # .ipk (gzip): look in the outer stream
            data = zlib.decompressobj(31).decompress(data)
        m = KERNEL_DEP_RE.search(data)
        return m.group(1).decode() if m else None
    except (OSError, zlib.error):
        return None


def image_info(e2, work):
    """Kernel package version, release and target of the OpenWrt rootfs."""
    info = {"kernel": None, "release": "?", "target": "?"}
    for src, dst in (("/lib/apk/db/installed", "fb/apkdb"), ("/usr/lib/opkg/status", "fb/opkgdb"),
                     ("/etc/openwrt_release", "fb/release")):
        e2.run(work, "debugfs", "-R", f"dump {src} {dst}", "rootfs.ext4")
    def read(name):
        try:
            with open(os.path.join(work, "fb", name), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""
    m = (re.search(r"^P:kernel\nV:(\S+)", read("apkdb"), re.M)
         or re.search(r"^Package: kernel\nVersion: (\S+)", read("opkgdb"), re.M))
    if m:
        info["kernel"] = m.group(1)
    rel = read("release")
    for key, var in (("release", "DISTRIB_RELEASE"), ("target", "DISTRIB_TARGET")):
        m = re.search(rf"^{var}='([^']*)'", rel, re.M)
        if m:
            info[key] = m.group(1)
    return info


def _http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "owrt-resize", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def find_r8152(info, work, search_dirs, log):
    """Return a kmod-r8152 .apk built for exactly this firmware's kernel."""
    kernel = info["kernel"]
    if info["target"] != R8152_TARGET:
        raise ResizeError(f"The built-in r8152 driver is for Raspberry Pi 5 ({R8152_TARGET}); this firmware is "
                          f"{info['target']}. Untick the r8152 option (or use --no-r8152).")
    if not kernel:
        raise ResizeError("Can't read the firmware's kernel version, so the r8152 driver can't be matched.")
    kver = kernel.split("~")[0]
    name_glob = f"kmod-r8152-{kver}.*.apk"
    for d in search_dirs:                                   # 1. next to the script / the image
        for p in sorted(glob.glob(os.path.join(d, name_glob)), reverse=True):
            if apk_kernel_dep(p) == kernel:
                log(f"r8152 driver: {os.path.basename(p)} (local file, kernel {kernel} OK)")
                return p
    try:                                                    # 2. from GitHub
        items = json.loads(_http_get(f"https://api.github.com/repos/{R8152_REPO}/contents/", 30))
        cands = sorted((i for i in items if i.get("type") == "file" and i["name"].startswith(f"kmod-r8152-{kver}.")
                        and i["name"].endswith(".apk")), key=lambda i: i["name"], reverse=True)
        for i in cands:
            data = _http_get(i["download_url"])
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != i["sha"]:
                raise ResizeError(f"Download of {i['name']} is damaged (checksum mismatch); try again.")
            os.makedirs(os.path.join(work, "dl"), exist_ok=True)
            p = os.path.join(work, "dl", i["name"])
            with open(p, "wb") as f:
                f.write(data)
            if apk_kernel_dep(p) == kernel:
                log(f"r8152 driver: {i['name']} (downloaded from github.com/{R8152_REPO}, "
                    f"checksum OK, kernel {kernel} OK)")
                return p
            log(f"r8152 driver: {i['name']} on GitHub is for kernel {apk_kernel_dep(p)}, not {kernel}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ResizeError(f"Can't reach GitHub to get the r8152 driver ({e}).\n"
                          f"Put a {name_glob} file next to this script, or untick the r8152 option.")
    raise ResizeError(f"No r8152 driver for OpenWrt {info['release']} (kernel {kernel}) yet.\n"
                      f"Build it with  r8152/build.sh {info['release']}  and upload the .apk to "
                      f"github.com/{R8152_REPO} (or put it next to this script), "
                      f"or untick the r8152 option.")


# ---------------------------------------------------------------- restore LAN / WAN / Wi-Fi from a backup

NETCFG_FILE = "owrt_lan_wan_wifi.tar.gz"   # your LAN/WAN/Wi-Fi, kept next to this script (never uploaded)
RESTORE_IFACE_RE = re.compile(r"^(lan|wan)\w*$")       # lan, wan, wan6, wan_6 ... (not WG, wwan, tailscale)


def parse_uci(text):
    """Parse a UCI config file into [{'type', 'name', 'opts': [(kind, key, value)]}]."""
    import shlex
    secs = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            w = shlex.split(line, comments=True)
        except ValueError:
            raise ResizeError(f"Can't read this line of the backup config: {raw!r}")
        if not w:
            continue
        if w[0] == "config":
            secs.append({"type": w[1], "name": w[2] if len(w) > 2 else None, "opts": []})
        elif w[0] in ("option", "list") and secs and len(w) >= 3:
            secs[-1]["opts"].append((w[0], w[1], " ".join(w[2:])))
    return secs


def _opts(sec):
    return dict((k, v) for kind, k, v in sec["opts"] if kind == "option")


def pick_network(secs):
    """The lan/wan* interfaces and the device sections (bridges) they use."""
    chosen = [s for s in secs if s["type"] == "interface" and s["name"] and RESTORE_IFACE_RE.match(s["name"])]
    devs = {_opts(s).get("device") for s in chosen}
    return chosen, [s for s in secs if s["type"] == "device" and _opts(s).get("name") in devs]


def uci_text(secs):
    """Write sections back in UCI file format."""
    q = lambda v: "'" + v.replace("'", "'\\''") + "'"
    out = []
    for sec in secs:
        out.append(f"config {sec['type']}" + (f" {q(sec['name'])}" if sec["name"] else ""))
        out += [f"\t{kind} {k} {q(v)}" for kind, k, v in sec["opts"]]
        out.append("")
    return "\n".join(out)


def read_backup(path):
    """(network, wireless) text from an OpenWrt backup or a saved LAN/WAN/Wi-Fi file."""
    import tarfile
    try:
        with tarfile.open(path, "r:gz") as t:
            def get(name):
                try:
                    return t.extractfile(name).read().decode("utf-8", "replace")
                except (KeyError, AttributeError):
                    return None
            return get("etc/config/network"), get("etc/config/wireless")
    except (OSError, tarfile.TarError) as e:
        raise ResizeError(f"Can't open the backup {path}: {e}")


def save_netcfg(backup, dest, log=print):
    """Keep only LAN/WAN (+ their bridges) and Wi-Fi from a full router backup, in a small file."""
    import io, tarfile
    network, wireless = read_backup(backup)
    files = []
    if network:
        chosen, dev_secs = pick_network(parse_uci(network))
        if not chosen:
            raise ResizeError("The backup's network config has no lan/wan interface")
        files.append(("etc/config/network", uci_text(dev_secs + chosen)))
    if wireless:
        parse_uci(wireless)
        files.append(("etc/config/wireless", wireless))
    if not files:
        raise ResizeError("The backup has no etc/config/network or etc/config/wireless")
    tmp = dest + ".tmp"
    with tarfile.open(tmp, "w:gz") as t:
        for name, text in files:
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
            t.addfile(ti, io.BytesIO(data))
    os.replace(tmp, dest)
    log(f"Saved LAN / WAN / Wi-Fi from {os.path.basename(backup)} -> {dest}")
    log("Keep it private: it holds your WAN and Wi-Fi passwords.")
    return dest


def find_netcfg(dirs):
    for d in dirs:
        p = os.path.join(d, NETCFG_FILE)
        if d and os.path.isfile(p):
            return os.path.abspath(p)
    return None


def _uci_cmds(pkg, sec):
    q = sh_quote
    out = []
    if sec["name"]:
        ref = f"{pkg}.{sec['name']}"
        out += [f"uci -q delete {ref} || true", f"uci set {ref}={sec['type']}"]
    else:
        out.append(f"s=$(uci add {pkg} {sec['type']})")
        ref = f"{pkg}.$s"
    for kind, k, v in sec["opts"]:
        out.append(f"uci {'set' if kind == 'option' else 'add_list'} {ref}.{k}={q(v)}")
    return out


def build_restore(backup, log):
    """Read network + wireless from an OpenWrt backup (.tar.gz) and return (restore.sh text, has_wifi)."""
    network, wireless = read_backup(backup)
    if not network and not wireless:
        raise ResizeError("The backup has no etc/config/network or etc/config/wireless")

    sh = ["#!/bin/sh", "# LAN / WAN / Wi-Fi from your backup (added by owrt_resize_win.py)", "set -e"]
    ifaces = []
    if network:
        secs = parse_uci(network)
        chosen, dev_secs = pick_network(secs)
        if not chosen:
            raise ResizeError("The backup's network config has no lan/wan interface")
        sh.append("# --- network: bridge/devices used by lan/wan")
        for d in dev_secs:
            name = dict((k, v) for kind, k, v in d["opts"] if kind == "option")["name"]
            sh.append(f"for x in $(uci -q show network | sed -n \"s/^network\\.\\([^.=]*\\)=device$/\\1/p\"); do "
                      f"[ \"$(uci -q get network.$x.name)\" = {sh_quote(name)} ] && uci delete network.$x; done; true")
            sh += _uci_cmds("network", d)
        sh.append("# --- network: lan / wan interfaces")
        for s in chosen:
            sh += _uci_cmds("network", s)
            ifaces.append(s["name"])
        sh.append("uci commit network")
        sh.append("# --- firewall: put the restored interfaces in the lan / wan zones (rest of firewall untouched)")
        for n in ifaces:
            zone = "lan" if n.startswith("lan") else "wan"
            sh.append(f"z=$(uci -q show firewall | sed -n \"s/^firewall\\.\\([^.=]*\\)\\.name='{zone}'$/\\1/p\" | head -n1); "
                      f"if [ -n \"$z\" ] && ! uci -q get firewall.$z.network | grep -qw {sh_quote(n)}; then "
                      f"uci add_list firewall.$z.network={sh_quote(n)}; fi")
        sh.append("uci commit firewall")
        for s in chosen:
            o = dict((k, v) for kind, k, v in s["opts"] if kind == "option")
            detail = ", ".join(x for x in (
                o.get("proto"), o.get("device") and f"device {o['device']}",
                o.get("ipaddr") and f"{o['ipaddr']}/{o.get('netmask', '')}") if x)
            log(f"Restore network '{s['name']}': {detail}")
        for d in dev_secs:
            o = [(k, v) for kind, k, v in d["opts"]]
            log(f"Restore device {dict(o).get('name')}: ports {' '.join(v for k, v in o if k == 'ports') or '-'}")
        skipped = [s["name"] for s in secs if s["type"] == "interface" and s["name"] not in ifaces and s["name"] != "loopback"]
        if skipped:
            log(f"Not restored (only LAN/WAN/Wi-Fi): {' '.join(skipped)}")
    if wireless:
        parse_uci(wireless)                                   # must be readable
        sh += ["# --- Wi-Fi: whole wireless config from the backup",
               "cat > /etc/config/wireless <<'OWRT_WIRELESS_EOF'", wireless.rstrip("\n"), "OWRT_WIRELESS_EOF"]
        for s in parse_uci(wireless):
            o = dict((k, v) for kind, k, v in s["opts"] if kind == "option")
            if s["type"] == "wifi-device":
                log(f"Restore Wi-Fi radio {s['name']}: {o.get('band', '')} channel {o.get('channel', 'auto')}, "
                    f"country {o.get('country', '-')}" + (", DISABLED" if o.get("disabled") == "1" else ""))
            elif s["type"] == "wifi-iface":
                enc = o.get("encryption", "none")
                log(f"Restore Wi-Fi '{o.get('ssid', '')}' ({o.get('mode', '')}, network {o.get('network', '')}, "
                    + ("OPEN - no password!" if enc == "none" else enc) + ")")
    return "\n".join(sh) + "\n", bool(wireless)


# ---------------------------------------------------------------- first-boot setup (written into rootfs)

def check_custom(c):
    """Validate the first-boot options; returns a cleaned copy (or None if nothing to do)."""
    if not c:
        return None
    c = dict(c)
    c["pkgs"] = [os.path.abspath(p) for p in c.get("pkgs") or []]
    for p in c["pkgs"]:
        if not os.path.isfile(p):
            raise ResizeError(f"Package file not found: {p}")
        if not p.lower().endswith((".apk", ".ipk")):
            raise ResizeError(f"Not an .apk/.ipk package: {p}")
    c["r8152"] = bool(c.get("r8152"))
    r = c.get("restore")
    c["restore"] = "auto" if r == "auto" else (os.path.abspath(r) if r else None)
    if c["restore"] not in (None, "auto") and not os.path.isfile(c["restore"]):
        raise ResizeError(f"Backup file not found: {c['restore']}")
    c["install"] = pkg_names(c.get("install"))
    c["remove"] = None if c.get("remove") is None else pkg_names(c.get("remove"))
    c["ssid"] = (c.get("ssid") or "").strip()
    c["key"] = c.get("key") or ""
    c["country"] = (c.get("country") or "").strip().upper()
    if c.get("wifi"):
        if not c["ssid"] or len(c["ssid"].encode()) > 32:
            raise ResizeError("Wi-Fi name (SSID) must be 1-32 characters")
        if c["key"] and not 8 <= len(c["key"]) <= 63:
            raise ResizeError("Wi-Fi password must be 8-63 characters (or empty for an open network)")
        if c["country"] and not re.fullmatch(r"[A-Z]{2}", c["country"]):
            raise ResizeError("Country must be a 2-letter code like US, GB, DE, SE, BD")
    if not (c.get("wifi") or c["pkgs"] or c["r8152"] or c["restore"] or c["install"] or c["remove"]):
        return None
    return c


def write_firstboot(e2, work, c, log, search_dirs=()):
    stage = os.path.join(work, "fb")
    os.makedirs(os.path.join(stage, "pkgs"))

    # which package manager, kernel, release and target does the image have?
    _, _, out = e2.run(work, "debugfs", "-R", "stat /lib/apk/db/installed", "rootfs.ext4")
    pm = "apk" if "Inode:" in out else "opkg"
    info = image_info(e2, work)
    log(f"Firmware: OpenWrt {info['release']} {info['target']}, kernel {info['kernel']}, package manager {pm}")

    # kernel modules must be built for exactly this kernel
    pkgs, want_r8152 = [], c["r8152"]
    for p in c["pkgs"]:
        base, dep = os.path.basename(p), apk_kernel_dep(p)
        if dep and info["kernel"] and dep != info["kernel"]:
            if base.startswith("kmod-r8152-"):
                log(f"{base} is for kernel {dep}, not {info['kernel']}: using the matching r8152 build instead")
                want_r8152 = True
                continue
            raise ResizeError(f"{base} is built for kernel {dep}, but this firmware has kernel "
                              f"{info['kernel']}. A kernel module only loads on its own kernel.")
        if base.startswith("kmod-r8152-"):
            want_r8152 = False                   # a matching r8152 file was given: use it
        pkgs.append(p)
    if want_r8152:
        pkgs.append(find_r8152(info, work, search_dirs, log))

    want = ".apk" if pm == "apk" else ".ipk"
    for p in pkgs:
        if not p.lower().endswith(want):
            raise ResizeError(f"This OpenWrt uses {pm}, so packages must be {want} files: {os.path.basename(p)}")

    remove = c["remove"]
    if remove is None:                       # not given: remove what the added packages replace
        remove = []
        for p in pkgs:
            for prefix, old in REPLACES.items():
                if os.path.basename(p).startswith(prefix + "-"):
                    remove += [o for o in old if o not in remove]
        if remove:
            log(f"Will replace the stock package(s): {' '.join(remove)}")

    files = []
    for p in pkgs:
        safe = re.sub(r"[^A-Za-z0-9._+-]", "_", os.path.basename(p))
        shutil.copyfile(p, os.path.join(stage, "pkgs", safe))
        files.append(safe)

    wifi = bool(c.get("wifi"))
    restore = c.get("restore")
    if restore == "auto":
        restore = find_netcfg(search_dirs)
        log(f"Restoring your LAN / WAN / Wi-Fi from {restore}" if restore else
            f"No {NETCFG_FILE} next to the script: LAN / WAN / Wi-Fi stay OpenWrt defaults")
    if restore:
        text, has_wifi = build_restore(restore, log)
        with open(os.path.join(stage, "restore.sh"), "w", newline="\n") as f:
            f.write(text)
        if has_wifi and wifi:
            log("The backup's Wi-Fi settings replace the Wi-Fi options of this tool")
            wifi = False

    cfg = (f"WIFI={1 if wifi else 0}\nSSID={sh_quote(c['ssid'])}\nKEY={sh_quote(c['key'])}\n"
           f"COUNTRY={sh_quote(c['country'])}\nREMOVE={sh_quote(' '.join(remove))}\n"
           f"INSTALL={sh_quote(' '.join(c['install']))}\n")
    with open(os.path.join(stage, "config"), "w", newline="\n") as f:
        f.write(cfg)
    with open(os.path.join(stage, "init"), "w", newline="\n") as f:
        f.write(FIRSTBOOT_SH)

    owned = []                                  # (path in image, mode)

    def put(local, dest, mode):
        cmds.extend([f"rm {dest}", f"write {local} {dest}"])
        owned.append((dest, mode))
    cmds = []
    for d in (FB_DIR, FB_DIR + "/pkgs"):
        cmds.append(f"mkdir {d}")
        owned.append((d, 0o40755))
    put("fb/config", FB_DIR + "/config", 0o100600)
    if restore:
        put("fb/restore.sh", FB_DIR + "/restore.sh", 0o100600)
    for name in files:
        put(f"fb/pkgs/{name}", f"{FB_DIR}/pkgs/{name}", 0o100644)
    put("fb/init", "/etc/init.d/owrt-firstboot", 0o100755)
    cmds += ["rm /etc/rc.d/S99owrt-firstboot",
             "symlink /etc/rc.d/S99owrt-firstboot ../init.d/owrt-firstboot"]
    for path, mode in owned:
        cmds += [f"set_inode_field {path} uid 0", f"set_inode_field {path} gid 0",
                 f"set_inode_field {path} mode 0{mode:o}"]
    with open(os.path.join(stage, "cmds.txt"), "w", newline="\n") as f:
        f.write("\n".join(cmds) + "\n")

    cmd, rc, out = e2.run(work, "debugfs", "-w", "-f", "fb/cmds.txt", "rootfs.ext4")
    if rc != 0:
        raise ResizeError(f"debugfs failed (exit {rc}):\n{out}")

    # read back what is now in the image
    _, _, ls1 = e2.run(work, "debugfs", "-R", f"ls -l {FB_DIR}/pkgs", "rootfs.ext4")
    _, _, ls2 = e2.run(work, "debugfs", "-R", "stat /etc/rc.d/S99owrt-firstboot", "rootfs.ext4")
    _, _, ls3 = e2.run(work, "debugfs", "-R", "stat /etc/init.d/owrt-firstboot", "rootfs.ext4")
    for n in files:
        if n not in ls1:
            raise ResizeError(f"{n} was not written into the image:\n{ls1}")
    if "Fast link dest" not in ls2 and "Type: symlink" not in ls2 or "Mode:  0755" not in ls3:
        raise ResizeError(f"First-boot script was not installed correctly:\n{ls2}\n{ls3}")

    if restore and has_wifi:
        log("Wi-Fi at first boot: your own Wi-Fi settings (restored, see above)")
    elif wifi:
        log(f"Wi-Fi at first boot: ON, SSID '{c['ssid']}', "
            + ("WPA2 password set" if c["key"] else "OPEN network (no password!)")
            + (f", country {c['country']}" if c["country"] else ""))
    else:
        log("Wi-Fi at first boot: left as OpenWrt default (off)")
    for n in files:
        log(f"Add package (from file): {n}")
    if c["install"]:
        log(f"Add package (from internet): {' '.join(c['install'])}")
    if remove:
        log(f"Remove package: {' '.join(remove)}")
    log(f"Written: /etc/init.d/owrt-firstboot (+ /etc/rc.d/S99owrt-firstboot), {FB_DIR}/")
    return files


# ---------------------------------------------------------------- main job

def resize_image(src, target, keep_img=False, verify=True, log=print, custom=None):
    t0 = time.time()
    src = os.path.abspath(src)
    custom = check_custom(custom)
    hr = lambda title: log("\n" + "=" * 60 + f"\n{title}\n" + "=" * 60)

    hr("INPUT")
    log(f"File: {src}")
    with open(src, "rb") as f:
        raw = f.read()
    log(f"Size: {human(len(raw))}")
    is_gz = raw[:2] == b"\x1f\x8b"

    blocks = []
    if is_gz:
        gz_end, blocks = split_fwtool(raw)
        if blocks:
            for b in blocks:
                log(f"Sysupgrade {FW_TYPES.get(b['type'], b['type'])} block: {len(b['data'])} bytes, "
                    f"checksum {'OK' if b['crc_ok'] else 'BAD'}")
            if not all(b["crc_ok"] for b in blocks):
                log("WARNING: the input's metadata checksum is wrong; it will be recalculated.")
            if any(b["type"] != 1 for b in blocks):
                log("WARNING: a signature block can't be kept after changing the image; it is dropped.")
                blocks = [b for b in blocks if b["type"] == 1]
        else:
            log("No sysupgrade metadata in the input (only SD-card flashing will be possible).")
    else:
        gz_end = len(raw)

    name = os.path.basename(src)
    for ext in (".gz", ".img"):
        if name.lower().endswith(ext):
            name = name[:-len(ext)]
    out_dir = os.path.dirname(src)
    stem = os.path.join(out_dir, f"{name}_resized_{size_label(target)}")
    if os.path.exists(stem + ".img.gz") or (keep_img and os.path.exists(stem + ".img")):
        stem += time.strftime("_%Y%m%d_%H%M%S")
    out_gz, out_img = stem + ".img.gz", stem + ".img"

    work = tempfile.mkdtemp(prefix=".owrt-resize-", dir=out_dir)
    try:
        hr("UNPACKING")
        orig = os.path.join(work, "orig.img")
        leftover = []
        with open(orig, "wb") as f:
            if is_gz:
                for chunk in iter_gunzip(raw[:gz_end], leftover):
                    f.write(chunk)
            else:
                f.write(raw)
        del raw
        if leftover and leftover[0]:
            log(f"WARNING: {len(leftover[0])} unknown bytes after the gzip data were ignored.")
        orig_size = os.path.getsize(orig)
        log(f"Image: {human(orig_size)}  (gzip test OK)")

        hr("PARTITIONS (before)")
        with open(orig, "rb") as f:
            mbr = bytearray(f.read(SECTOR))
            disk_id, parts = parse_mbr(mbr)
            log(f"MBR disk ID: 0x{disk_id:08x}")
            infos = {}
            for p in parts:
                f.seek(p["start"] * SECTOR)
                first = f.read(2048)
                fs = ext4_info(first[1024:]) or fat_info(first[:512])
                infos[p["num"]] = fs
                kind = fs.get("kind", "ext4") if fs else f"type 0x{p['type']:02x}"
                log(f"p{p['num']}: {kind:5} {human(p['count'] * SECTOR):>11}  start {p['start']}  "
                    f"PARTUUID {disk_id:08x}-{p['num']:02d}"
                    + (f"  LABEL {fs['label']}  UUID {fs['uuid']}" if fs else ""))

        last = max(parts, key=lambda p: p["start"])
        root = infos[last["num"]]
        if last["type"] != 0x83 or not root or "kind" in root:
            raise ResizeError(f"The last partition (p{last['num']}) is not ext4. Squashfs images "
                              "can't be grown this way; use the ext4 image.")
        p_start = last["start"] * SECTOR
        p_end = p_start + last["count"] * SECTOR
        if target % SECTOR or target <= p_end or target < orig_size:
            raise ResizeError(f"The image is already {human(max(p_end, orig_size))}; "
                              f"choose a size larger than that (this tool only grows).")
        new_count = target // SECTOR - last["start"]
        new_psize = new_count * SECTOR

        hr(f"GROWING p{last['num']} {human(last['count'] * SECTOR)} -> {human(new_psize)}")
        rootfs = os.path.join(work, "rootfs.ext4")
        with open(orig, "rb") as fi, open(rootfs, "wb") as fo:
            make_sparse(fo)
            fi.seek(p_start)
            left = p_end - p_start
            while left:
                b = fi.read(min(CHUNK, left))
                fo.write(b)
                left -= len(b)
            fo.truncate(new_psize)

        e2 = E2fsprogs()
        log(f"Using e2fsprogs ({e2.mode})")

        def e2run(ok_codes, tool, *args):
            cmd, rc, out = e2.run(work, tool, *args)
            log(f"COMMAND: {cmd}\n{out}")
            if rc not in ok_codes:
                raise ResizeError(f"{tool} failed (exit {rc})")
        e2run((0, 1, 2), "e2fsck", "-f", "-y", "rootfs.ext4")
        e2run((0,), "resize2fs", "rootfs.ext4")
        e2run((0, 1, 2), "e2fsck", "-f", "-y", "rootfs.ext4")      # tidy up after resize2fs

        added = []
        if custom:
            hr("FIRST-BOOT SETUP (packages / Wi-Fi)")
            here = os.path.dirname(os.path.abspath(__file__))
            added = write_firstboot(e2, work, custom, log,
                                    search_dirs=[here, os.path.dirname(src), os.getcwd()])

        e2run((0,), "e2fsck", "-f", "-n", "rootfs.ext4")           # must now be clean

        with open(rootfs, "rb") as f:
            f.seek(1024)
            new_root = ext4_info(f.read(1024))
        if not new_root or new_root["uuid"] != root["uuid"]:
            raise ResizeError("The filesystem UUID changed during the resize")
        log(f"Filesystem: {human(root['size'])} -> {human(new_root['size'])}, "
            f"UUID {new_root['uuid']} unchanged")

        # new partition table: only the last partition's size (and end CHS) change
        struct.pack_into("<I", mbr, last["off"] + 12, new_count)
        mbr[last["off"] + 5:last["off"] + 8] = b"\xfe\xff\xff"
        with open(orig, "rb") as f:
            head = bytearray(f.read(p_start))
        head[:SECTOR] = mbr
        head_sha = hashlib.sha256(head).hexdigest()

        hr("CREATING FINAL GZIP")
        log(f"Output: {out_gz}" + (f"\n        {out_img}" if keep_img else ""))
        import gzip
        img_f = open(out_img, "wb") if keep_img else None
        try:
            if img_f:
                make_sparse(img_f)
            with open(out_gz + ".part", "wb") as fz:
                cw = CrcWriter(fz)
                with gzip.GzipFile(filename="", mode="wb", fileobj=cw, compresslevel=9, mtime=0) as gz:
                    def emit(b):
                        gz.write(b)
                        if img_f:
                            if b.count(0) == len(b):
                                img_f.seek(len(b), 1)
                            else:
                                img_f.write(b)
                    emit(bytes(head))
                    done, step = len(head), 0
                    with open(rootfs, "rb") as fr:
                        while True:
                            b = fr.read(CHUNK)
                            if not b:
                                break
                            emit(b)
                            done += len(b)
                            if done * 10 // target > step:
                                step = done * 10 // target
                                log(f"  {step * 10:3d}%  {human(done)}  compressed {human(cw.size)}")
                    if done != target:
                        raise ResizeError(f"Internal size error ({done} != {target})")
                for b in blocks:
                    cw.write(b["data"])
                    tr = FW_TRAILER.pack(FW_MAGIC, ~cw.crc & MASK, b["type"],
                                         len(b["data"]) + FW_TRAILER.size)
                    cw.write(tr)
            if img_f:
                img_f.truncate(target)
        finally:
            if img_f:
                img_f.close()
        os.replace(out_gz + ".part", out_gz)
        if blocks:
            log(f"Sysupgrade metadata put back ({sum(len(b['data']) + 16 for b in blocks)} bytes)")
        log(f"Compressed size: {human(os.path.getsize(out_gz))}")
    except BaseException:
        if os.path.exists(out_gz + ".part"):
            os.remove(out_gz + ".part")
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if verify:
        hr("VERIFYING FINAL GZIP")
        with open(out_gz, "rb") as f:
            data = f.read()
        end, vblocks = split_fwtool(data)
        if len(vblocks) != len(blocks) or not all(b["crc_ok"] for b in vblocks):
            raise ResizeError("Sysupgrade metadata check FAILED")
        if vblocks:
            log("Sysupgrade metadata: present, checksum OK")
        need = p_start + 2048
        got, total, h, leftover = bytearray(), 0, hashlib.sha256(), []
        for chunk in iter_gunzip(data[:end], leftover):
            if total < p_start:
                h.update(chunk[:p_start - total])
            if len(got) < need:
                got += chunk[:need - len(got)]
            total += len(chunk)
        log(f"Gzip test: OK, {human(total)}")
        if leftover and leftover[0]:
            raise ResizeError("Unexpected bytes after the gzip data")
        if total != target:
            raise ResizeError(f"Size check FAILED: {total} != {target}")
        if h.hexdigest() != head_sha:
            raise ResizeError("Boot area / partition table check FAILED")
        v_id, v_parts = parse_mbr(got[:SECTOR])
        for p in v_parts:
            if p["num"] == last["num"]:
                off = p["start"] * SECTOR
                fs = ext4_info(got[off + 1024:off + 2048])
            else:
                fs = infos[p["num"]]
            orig_fs = infos[p["num"]]
            ok = v_id == disk_id and fs and orig_fs and fs["uuid"] == orig_fs["uuid"]
            log(f"p{p['num']}: PARTUUID {v_id:08x}-{p['num']:02d}  UUID {fs['uuid'] if fs else '?'}  "
                f"{human(p['count'] * SECTOR)}  {'MATCH' if ok else 'MISMATCH'}")
            if not ok:
                raise ResizeError("UUID check FAILED")
        if ext4_info(got[p_start + 1024:p_start + 2048])["size"] > new_psize:
            raise ResizeError("Filesystem is larger than its partition")

    hr("ALL PROCESSING COMPLETE")
    log(f"Final file: {out_gz}  ({human(os.path.getsize(out_gz))})")
    if keep_img:
        log(f"Raw image:  {out_img}")
    log(f"Time: {time.time() - t0:.0f} s")
    log("Flash it to the SD card (Raspberry Pi Imager / balenaEtcher), "
        + ("or upload it in LuCI / sysupgrade." if blocks else "(no sysupgrade metadata)."))
    if custom:
        log("On first boot the Pi applies the setup above; see /root/owrt-firstboot.log"
            + (" (it reboots once after changing kernel modules)." if any(
                n.startswith("kmod-") for n in added) else "."))
    return out_gz


# ---------------------------------------------------------------- window

def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title("OpenWrt image resizer (Windows)")
    root.geometry("960x780")
    q = queue.Queue()

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    v_in, v_size, v_keep = tk.StringVar(), tk.StringVar(value="5G"), tk.BooleanVar()
    ttk.Label(top, text="Image (.img.gz / .img):").grid(row=0, column=0, sticky="w")
    ttk.Entry(top, textvariable=v_in).grid(row=0, column=1, sticky="we", padx=4)

    def browse():
        p = filedialog.askopenfilename(filetypes=[("OpenWrt image", "*.img.gz *.img *.gz"), ("All", "*.*")])
        if p:
            v_in.set(os.path.normpath(p))
    ttk.Button(top, text="Browse...", command=browse).grid(row=0, column=2)
    sz = ttk.Frame(top)
    sz.grid(row=1, column=1, sticky="w", pady=4)
    ttk.Label(top, text="New size:").grid(row=1, column=0, sticky="w")
    ttk.Entry(sz, textvariable=v_size, width=8).pack(side="left", padx=4)
    ttk.Checkbutton(sz, text="Also keep the uncompressed .img", variable=v_keep).pack(side="left", padx=12)
    top.columnconfigure(1, weight=1)

    # --- packages
    pk = ttk.LabelFrame(root, text="Packages (installed on first boot)", padding=8)
    pk.pack(fill="x", padx=8)
    lst = tk.Listbox(pk, height=3)
    lst.grid(row=0, column=0, rowspan=2, sticky="we")
    v_install, v_remove = tk.StringVar(), tk.StringVar()

    def add_files():
        for p in filedialog.askopenfilenames(filetypes=[("OpenWrt package", "*.apk *.ipk"), ("All", "*.*")]):
            p = os.path.normpath(p)
            if p not in lst.get(0, "end"):
                lst.insert("end", p)
            for prefix, old in REPLACES.items():
                if os.path.basename(p).startswith(prefix + "-") and not v_remove.get().strip():
                    v_remove.set(" ".join(old))

    def del_file():
        for i in reversed(lst.curselection()):
            lst.delete(i)
    ttk.Button(pk, text="Add .apk/.ipk files...", command=add_files).grid(row=0, column=1, sticky="we", padx=4)
    ttk.Button(pk, text="Remove selected", command=del_file).grid(row=1, column=1, sticky="we", padx=4)
    ttk.Label(pk, text="Install from internet (names):").grid(row=2, column=0, sticky="w", pady=(6, 0))
    ttk.Entry(pk, textvariable=v_install).grid(row=3, column=0, columnspan=2, sticky="we")
    ttk.Label(pk, text="Remove packages (names), e.g. a stock package being replaced:").grid(row=4, column=0, sticky="w", pady=(6, 0))
    ttk.Entry(pk, textvariable=v_remove).grid(row=5, column=0, columnspan=2, sticky="we")
    v_r8152 = tk.BooleanVar(value=True)
    ttk.Checkbutton(pk, variable=v_r8152, text="Add Realtek r8152 driver v2.22.1 (RTL8152/8153/8156/8157 USB Ethernet), "
                    "matched to this firmware automatically").grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
    pk.columnconfigure(0, weight=1)

    # --- wifi
    wf = ttk.LabelFrame(root, text="Wi-Fi", padding=8)
    wf.pack(fill="x", padx=8, pady=4)
    v_wifi, v_ssid, v_key, v_cc = tk.BooleanVar(value=True), tk.StringVar(value="OpenWrt"), tk.StringVar(), tk.StringVar()
    ttk.Checkbutton(wf, text="Wi-Fi ON at first boot (access point on LAN)", variable=v_wifi).grid(row=0, column=0, columnspan=6, sticky="w")
    ttk.Label(wf, text="Name (SSID):").grid(row=1, column=0, sticky="w")
    ttk.Entry(wf, textvariable=v_ssid, width=24).grid(row=1, column=1, padx=4)
    ttk.Label(wf, text="Password (8+ chars, WPA2):").grid(row=1, column=2, sticky="w", padx=(12, 0))
    ttk.Entry(wf, textvariable=v_key, width=24).grid(row=1, column=3, padx=4)
    ttk.Label(wf, text="Country:").grid(row=1, column=4, sticky="w", padx=(12, 0))
    ttk.Entry(wf, textvariable=v_cc, width=4).grid(row=1, column=5, padx=4)

    # --- your LAN / WAN / Wi-Fi (attached file next to the script)
    rs = ttk.LabelFrame(root, text="Your LAN / WAN / Wi-Fi (optional)", padding=8)
    rs.pack(fill="x", padx=8, pady=(0, 4))
    here = os.path.dirname(os.path.abspath(__file__))
    found = find_netcfg([here, os.getcwd()])
    v_restore = tk.BooleanVar(value=bool(found))
    ttk.Checkbutton(rs, variable=v_restore, text=(
        f"Restore my LAN, WAN and Wi-Fi on first boot (from {found})" if found else
        f"Restore my LAN, WAN and Wi-Fi on first boot ({NETCFG_FILE} not found next to this script)")
    ).grid(row=0, column=0, sticky="w")

    btn = ttk.Button(root, text="Start")
    btn.pack(anchor="e", padx=8)
    txt = scrolledtext.ScrolledText(root, font=("Consolas", 9))
    txt.pack(fill="both", expand=True, padx=8, pady=(4, 8))

    def start():
        custom = {"pkgs": list(lst.get(0, "end")), "install": v_install.get(), "r8152": v_r8152.get(),
                  "remove": v_remove.get().strip() or None, "wifi": v_wifi.get(), "ssid": v_ssid.get(),
                  "key": v_key.get(), "country": v_cc.get(), "restore": "auto" if v_restore.get() else None}
        try:
            if not os.path.isfile(v_in.get()):
                raise ResizeError("Choose an image file first")
            size = parse_size(v_size.get())
            check_custom(custom)
        except ResizeError as e:
            messagebox.showerror("Error", str(e))
            return
        if v_wifi.get() and not v_key.get() and not custom["restore"] and not messagebox.askyesno(
                "Open Wi-Fi", "No Wi-Fi password: the network will be OPEN (anyone nearby can join).\n\nContinue?"):
            return
        btn.state(["disabled"])
        txt.delete("1.0", "end")

        def work():
            try:
                q.put(("done", resize_image(v_in.get(), size, v_keep.get(),
                                            log=lambda m: q.put(("log", m)), custom=custom)))
            except Exception as e:
                q.put(("error", str(e)))
        threading.Thread(target=work, daemon=True).start()
    btn.configure(command=start)

    def poll():
        while not q.empty():
            kind, msg = q.get()
            if kind == "log":
                txt.insert("end", msg + "\n")
                txt.see("end")
            else:
                btn.state(["!disabled"])
                if kind == "done":
                    messagebox.showinfo("Complete", f"Processing completed successfully.\n\nFinal file:\n{msg}")
                else:
                    txt.insert("end", f"\nERROR: {msg}\n")
                    txt.see("end")
                    messagebox.showerror("Error", msg)
        root.after(100, poll)
    poll()
    root.mainloop()


def main():
    if len(sys.argv) == 1:
        gui()
        return
    ap = argparse.ArgumentParser(description="Grow and customize an OpenWrt Raspberry Pi ext4 image on Windows.")
    ap.add_argument("image", nargs="?", help=".img.gz or .img file (not changed)")
    ap.add_argument("--size", default="5G", help="new image size, e.g. 5G, 8G, 4096M (default 5G)")
    ap.add_argument("--add-pkg", action="append", default=[], metavar="FILE",
                    help=".apk/.ipk file to install on first boot (repeat for more)")
    ap.add_argument("--install", default="", metavar="NAMES", help="package names to install from the internet on first boot")
    ap.add_argument("--remove", default=None, metavar="NAMES", help="package names to remove on first boot")
    ap.add_argument("--no-r8152", action="store_true",
                    help="don't add the Realtek r8152 driver (added by default, matched to the firmware's kernel)")
    ap.add_argument("--no-wifi", action="store_true", help="leave Wi-Fi off (OpenWrt default)")
    ap.add_argument("--ssid", default="OpenWrt", help="Wi-Fi name (default OpenWrt)")
    ap.add_argument("--wifi-key", default="", help="Wi-Fi WPA2 password (8-63 chars); empty = open network")
    ap.add_argument("--country", default="", help="Wi-Fi country code, e.g. US, GB, SE")
    ap.add_argument("--no-restore", action="store_true",
                    help=f"don't apply the LAN/WAN/Wi-Fi in {NETCFG_FILE} (used by default when it is next to the script)")
    ap.add_argument("--restore-backup", default=None, metavar="FILE",
                    help="use this router backup .tar.gz instead (only its LAN, WAN and Wi-Fi are applied)")
    ap.add_argument("--make-netcfg", default=None, metavar="BACKUP",
                    help=f"save only LAN/WAN/Wi-Fi from a full router backup into {NETCFG_FILE} next to this script, then exit")
    ap.add_argument("--keep-img", action="store_true", help="also write the uncompressed .img")
    ap.add_argument("--no-verify", action="store_true", help="skip the final check")
    a = ap.parse_args()
    if a.make_netcfg:
        try:
            save_netcfg(a.make_netcfg, os.path.join(os.path.dirname(os.path.abspath(__file__)), NETCFG_FILE))
        except ResizeError as e:
            sys.exit(f"ERROR: {e}")
        return
    if not a.image:
        ap.error("the image file is required")
    custom = {"pkgs": a.add_pkg, "install": a.install, "remove": a.remove, "wifi": not a.no_wifi,
              "r8152": not a.no_r8152, "restore": a.restore_backup or (None if a.no_restore else "auto"),
              "ssid": a.ssid, "key": a.wifi_key, "country": a.country}
    try:
        resize_image(a.image, parse_size(a.size), a.keep_img, not a.no_verify, custom=custom)
    except ResizeError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
