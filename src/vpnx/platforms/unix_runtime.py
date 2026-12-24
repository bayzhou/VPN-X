"""Run one private Mihomo per session. Elevate the TUN core only."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from vpnx.core.catalog import VPNError


# The supervisor owns the child even when authorization changes its UID. Only the
# GUI holds the write end. EOF stops the core on close or crash without polling.
_SUPERVISOR = """
umask 077
cd "$1" || exit 1
test -p lease && kill -0 "$2" 2>/dev/null || exit 1
exec 3<lease
"$3" -d "$1" -f "$1/bench.json" 3<&- </dev/null >/dev/null 2>&1 &
child=$!
trap 'kill -TERM "$child" 2>/dev/null' HUP INT TERM
(read -r line <&3; kill -TERM "$child" 2>/dev/null) &
guard=$!
wait "$child"
status=$?
kill "$guard" 2>/dev/null
wait "$guard" 2>/dev/null
exit "$status"
"""


def core_command(exe, directory, tun):
    command = ["/bin/sh", "-c", _SUPERVISOR, "vpn-x-mihomo", str(directory), str(os.getpid()), str(exe)]
    if tun and sys.platform == "linux" and not Path("/dev/net/tun").exists():
        raise VPNError("系统缺少 /dev/net/tun，请启用 TUN 设备或选择系统代理")
    if not tun or os.geteuid() == 0:
        return command
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-e", "on run argv",
                "-e", 'do shell script (item 1 of argv) with administrator privileges',
                "-e", "end run", shlex.join(command)]
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise VPNError("启动虚拟网卡需要 polkit 的 pkexec 和桌面授权服务，或可选择系统代理")
    return [pkexec, *command]


def native_environment():
    # A frozen Qt process prepends its own library path. System tools and
    # Mihomo must run against the OS libraries, including GLib and D-Bus.
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def start_core(exe, directory, tun):
    command = core_command(exe, directory, tun)
    path = directory / "lease"
    os.mkfifo(path, 0o600)
    lease = os.fdopen(os.open(path, os.O_RDWR | os.O_NONBLOCK), "wb", buffering=0)
    try:
        process = subprocess.Popen(command, env=native_environment(), start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except BaseException:
        lease.close()
        raise
    return process, lease


def stop_core(process, directory, lease):
    (directory / "lease").unlink(missing_ok=True)
    lease.close()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        # Authorization dialogs may still be waiting for a reply.
        try:
            process.terminate()
            process.wait(timeout=3)
        except (PermissionError, subprocess.TimeoutExpired):
            raise VPNError("等待 Mihomo 退出超时，请关闭授权窗口后重试") from None
