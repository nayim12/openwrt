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

Optional first-boot setup (done once by the Pi, log in /root/owrt-firstboot.log):
- Wi-Fi ON by default (access point on LAN) with your SSID, WPA2 password and country
- add packages: your own .apk/.ipk files (e.g. kmod-r8152 above) and/or names from the internet
- remove packages (adding kmod-r8152 removes the stock kmod-usb-net-rtl8152 automatically)

Needs: Windows with Python 3.8+ and WSL (Ubuntu): wsl --install

Download and open the window:
curl.exe -L -o owrt_resize_win.py https://raw.githubusercontent.com/nayim12/openwrt/main/owrt_resize_win.py
python owrt_resize_win.py

Or command line, e.g. 25.12.6 image + Realtek r8152 driver + Wi-Fi:
python owrt_resize_win.py openwrt-25.12.6-bcm27xx-bcm2712-rpi-5-ext4-sysupgrade.img.gz --add-pkg kmod-r8152-6.12.112.2.22.1-r1.apk --ssid MyWifi --wifi-key MyPassword --country SE

Other options: --size 8G  --install "pkg1 pkg2"  --remove "pkg"  --no-wifi  --keep-img
Only ext4 images can be grown (not squashfs).
