Realtek official r8152 v2.22.1 driver for OpenWrt on Raspberry Pi 5 (bcm27xx/bcm2712)
Supports RTL8152 / RTL8153 / RTL8156 / RTL8157 (5G). Replaces kmod-usb-net-rtl8152.
Check your version first:  grep DISTRIB_RELEASE /etc/openwrt_release

OpenWrt 25.12.6 (kernel 6.12.112):
apk del --no-network r8152-firmware kmod-usb-net-rtl8152; wget -qO /tmp/r8152.apk "https://raw.githubusercontent.com/nayim12/openwrt/main/kmod-r8152-6.12.112.2.22.1-r1.apk" && apk add --allow-untrusted /tmp/r8152.apk

OpenWrt 25.12.5 (kernel 6.12.94):
apk del --no-network r8152-firmware kmod-usb-net-rtl8152; wget -qO /tmp/r8152.apk "https://raw.githubusercontent.com/nayim12/openwrt/main/kmod-r8152-6.12.94.2.22.1-r1.apk" && apk add --allow-untrusted /tmp/r8152.apk
