Realtek official r8152 v2.22.1 driver for OpenWrt on Raspberry Pi 5 (bcm27xx/bcm2712)
Supports RTL8152 / RTL8153 / RTL8156 / RTL8157 (5G). Replaces kmod-usb-net-rtl8152.
Check your version first:  grep DISTRIB_RELEASE /etc/openwrt_release

OpenWrt 25.12.6 (kernel 6.12.112):
apk del --no-network r8152-firmware kmod-usb-net-rtl8152; wget -qO /tmp/r8152.apk "https://raw.githubusercontent.com/nayim12/openwrt/main/kmod-r8152-6.12.112.2.22.1-r1.apk" && apk add --allow-untrusted /tmp/r8152.apk

OpenWrt 25.12.5 (kernel 6.12.94):
apk del --no-network r8152-firmware kmod-usb-net-rtl8152; wget -qO /tmp/r8152.apk "https://raw.githubusercontent.com/nayim12/openwrt/main/kmod-r8152-6.12.94.2.22.1-r1.apk" && apk add --allow-untrusted /tmp/r8152.apk

--------------------------------------------------------------------------------
owrt_resize_win.py - grow an OpenWrt Raspberry Pi image to 5 GB on Windows
--------------------------------------------------------------------------------
Grows the rootfs of an OpenWrt ext4 image (.img.gz or .img) to 5 GB (or any size) on Windows,
with no GParted and no admin rights. Keeps the disk ID, PARTUUIDs and UUIDs, and keeps the
sysupgrade metadata, so the result can be flashed to an SD card or uploaded in LuCI / sysupgrade.
The original file is not changed. Output: <name>_resized_5GB.img.gz next to the input.

Optional first-boot setup (done once by the Pi, no internet needed, log in /root/owrt-firstboot.log):
- Realtek r8152 driver ON by default: the tool reads the firmware's kernel and picks the matching
  kmod-r8152 from this repo (or a file next to the script), packs it into the firmware and swaps
  out the stock driver on first boot. A wrong/old driver file is replaced by the matching one.
- Wi-Fi ON by default (access point on LAN) with your SSID, WPA2 password and country
- add packages: your own .apk/.ipk files and/or names from the internet (names need internet)
- remove packages (adding kmod-r8152 removes the stock kmod-usb-net-rtl8152 automatically)
- your LAN / WAN / Wi-Fi (optional): make it once from a full router backup
  (LuCI > System > Backup):  python owrt_resize_win.py --make-netcfg backup-OpenWrt-xxx.tar.gz
  This saves ONLY the LAN and WAN interfaces (with their bridge ports) and the Wi-Fi config in
  owrt_lan_wan_wifi.tar.gz next to the script. When that file is there, the window shows a
  "Restore my LAN, WAN and Wi-Fi" box (ticked) - nothing to browse. The restored interfaces are
  added to the firewall lan/wan zones; everything else stays stock. It replaces the Wi-Fi options.
  Keep that file and your full backup private (they hold your WAN and Wi-Fi passwords); they are
  never uploaded here.

Needs: Windows with Python 3.8+ and WSL (Ubuntu): wsl --install

Download and open the window:
curl.exe -L -o owrt_resize_win.py https://raw.githubusercontent.com/nayim12/openwrt/main/owrt_resize_win.py
python owrt_resize_win.py

Or command line, e.g. 25.12.6 image + Wi-Fi (r8152 driver is added automatically):
python owrt_resize_win.py openwrt-25.12.6-bcm27xx-bcm2712-rpi-5-ext4-sysupgrade.img.gz --ssid MyWifi --wifi-key MyPassword --country SE

Other options: --size 8G  --add-pkg file.apk  --install "pkg1 pkg2"  --remove "pkg"  --no-r8152  --no-wifi  --keep-img
               --no-restore  --restore-backup other-backup.tar.gz
Only ext4 images can be grown (not squashfs).

Next OpenWrt release (new kernel): build the driver for it and upload the .apk to this repo,
e.g.  bash r8152/build.sh 25.12.7  ->  kmod-r8152-<kernel>.2.22.1-r1.apk
owrt_resize_win.py then finds it by itself. Until then it stops with a clear message
(it never puts a driver for a different kernel into the firmware).
Driver builds here now: 25.12.6 (kernel 6.12.112), 25.12.5 (kernel 6.12.94).
