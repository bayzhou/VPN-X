"""Reversible proxy settings for macOS network services and Linux desktops."""
import ast
import os
import shutil
import subprocess
import sys

from vpnx.core.catalog import VPNError
from vpnx.platforms.unix_runtime import native_environment


_MAC = "/usr/sbin/networksetup"
_MAC_PROXIES = ("webproxy", "securewebproxy", "socksfirewallproxy")
_KDE_OPTIONS = ("--file", "kioslaverc", "--group", "Proxy Settings")
_KDE_MISSING = "__vpn_x_unset__"


def _run(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                                env=dict(native_environment(), LC_ALL="C"), timeout=10, check=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        # Do not log arguments or stderr: native tools can include the prior proxy address.
        if args[0] == _MAC:
            raise VPNError("macOS 网络服务设置失败，请检查管理员权限和网络服务后重试") from None
        raise VPNError("无法访问桌面代理设置，请检查桌面会话及权限，或使用虚拟网卡（TUN）") from None
    text = result.stdout.strip()
    if args[0] == _MAC and ("** Error:" in text or "Error: " in text):
        raise VPNError("macOS 拒绝操作网络服务，请检查代理设置权限后重试")
    return text


def _desktop():
    if sys.platform == "darwin":
        return "mac"
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    if "kde" in desktop or os.environ.get("KDE_FULL_SESSION") == "true":
        for version in ("6", "5"):
            if all(shutil.which(cmd) for cmd in (f"kreadconfig{version}", f"kwriteconfig{version}", "dbus-send")):
                return f"kde{version}"
    elif any(name in desktop for name in ("gnome", "x-cinnamon", "unity", "budgie", "pantheon")):
        if shutil.which("gsettings"):
            return "gnome"
    return None


def _exceptions(direct, previous):
    domains, addresses = direct
    values = ["localhost", "*.localhost", "local", "*.local", "lan", "*.lan", "home.arpa", "*.home.arpa",
              "127.0.0.1", "::1",
              "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"]
    for name in domains:
        values.extend((name, "*." + name))
    return list(dict.fromkeys((*previous, *values, *addresses)))


def _mac_read(service, key):
    text = _run(_MAC, "-get" + key, service)
    if key == "proxybypassdomains":
        if text.startswith("There aren't any bypass domains set on "):
            return []
        return text.splitlines()
    fields = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        fields[name] = value.strip()
    enabled = fields.get("Auto Proxy Discovery" if key == "proxyautodiscovery" else "Enabled")
    if enabled not in ("Yes", "No", "On", "Off"):
        raise VPNError(f"无法读取 macOS 网络服务 {service} 的代理状态")
    state = enabled in ("Yes", "On")
    if key not in _MAC_PROXIES:
        return state
    auth = fields.get("Authenticated Proxy Enabled")
    if auth not in ("0", "1", "Yes", "No") or "Server" not in fields or not fields.get("Port", "").isdigit():
        raise VPNError(f"无法读取 macOS 网络服务 {service} 的代理地址")
    return dict(enabled=state, host=fields["Server"], port=int(fields["Port"]), auth=auth in ("1", "Yes"))


def _mac_write(service, key, old, new):
    if key == "proxybypassdomains":
        _run(_MAC, "-setproxybypassdomains", service, *(new or ["Empty"]))
    elif key in _MAC_PROXIES:
        if (old["host"], old["port"]) != (new["host"], new["port"]):
            if old["auth"] or new["auth"]:
                raise VPNError("保留原有认证代理，请使用虚拟网卡（TUN）")
            # Setting an endpoint implicitly enables it. Also disable it if
            # a system policy rejects clearing a previously empty endpoint.
            try:
                _run(_MAC, "-set" + key, service, new["host"], str(new["port"] or ""))
            finally:
                if not new["enabled"]:
                    _run(_MAC, "-set" + key + "state", service, "off")
            return
        _run(_MAC, "-set" + key + "state", service, "on" if new["enabled"] else "off")
    else:
        flag = "-setautoproxystate" if key == "autoproxyurl" else "-setproxyautodiscovery"
        _run(_MAC, flag, service, "on" if new else "off")


def _gnome_key(key):
    section, _, name = key.rpartition(".")
    return "org.gnome.system.proxy" + ("." + section if section else ""), name


def _read(backend, service, key):
    if backend == "mac":
        return _mac_read(service, key)
    if backend == "gnome":
        raw = _run("gsettings", "get", *_gnome_key(key))
        if raw in ("true", "false"):
            return raw == "true"
        try:
            return ast.literal_eval(raw.removeprefix("@as "))
        except (SyntaxError, ValueError):
            raise VPNError("GNOME 代理配置格式异常") from None
    if backend in ("kde5", "kde6"):
        raw = _run("kreadconfig" + backend[-1], *_KDE_OPTIONS, "--key", key, "--default", _KDE_MISSING)
        return None if raw == _KDE_MISSING else raw
    raise VPNError("无法识别原桌面代理类型")


def _write(backend, service, key, old, new):
    if backend == "mac":
        _mac_write(service, key, old, new)
    elif backend == "gnome":
        _run("gsettings", "set", *_gnome_key(key), repr(new))
    else:
        _run("kwriteconfig" + backend[-1], *_KDE_OPTIONS, "--key", key, "--delete" if new is None else new)
    if _read(backend, service, key) != new:
        raise VPNError("系统代理设置未生效，请检查写入权限后重试")


def _notify(backend):
    if backend in ("kde5", "kde6"):
        _run("dbus-send", "--session", "--type=signal", "/KIO/Scheduler",
             "org.kde.KIO.Scheduler.reparseSlaveConfiguration", "string:")


def _mac_plan(service, port, direct, enable):
    keys = ["autoproxyurl", "proxyautodiscovery", *_MAC_PROXIES]
    if enable:
        keys.insert(0, "proxybypassdomains")
    old = {key: _mac_read(service, key) for key in keys}
    new = dict(autoproxyurl=False, proxyautodiscovery=False)
    if enable:
        new["proxybypassdomains"] = _exceptions(direct, old["proxybypassdomains"])
    for name in _MAC_PROXIES:
        if enable and old[name]["auth"]:
            raise VPNError(f"{service} 配置了认证代理，请使用虚拟网卡（TUN）")
        new[name] = (dict(enabled=True, host="127.0.0.1", port=port, auth=False) if enable
                     else dict(old[name], enabled=False))
    return old, new


def _linux_plan(backend, port, direct, enable):
    target = {}
    if backend == "gnome":
        if enable:
            target["http.use-authentication"] = False
            for protocol in ("http", "https", "socks"):
                target[protocol + ".host"] = "127.0.0.1"
                target[protocol + ".port"] = port
            target["ftp.host"] = ""
            target["ignore-hosts"] = []
        target["mode"] = "manual" if enable else "none"
    else:
        if enable:
            server = f"http://127.0.0.1:{port}"
            target.update(httpProxy=server, httpsProxy=server, socksProxy=f"socks://127.0.0.1:{port}",
                          ftpProxy="", ReversedException="false", NoProxyFor="")
        target["ProxyType"] = "1" if enable else "0"
    source = {key: _read(backend, "", key) for key in target}
    if enable and backend == "gnome":
        if source["http.use-authentication"]:
            raise VPNError("GNOME 配置了认证代理，请使用虚拟网卡（TUN）")
        target["ignore-hosts"] = _exceptions(direct, source["ignore-hosts"])
    elif enable:
        if any("@" in (source[key] or "") for key in ("httpProxy", "httpsProxy", "socksProxy", "ftpProxy")):
            raise VPNError("KDE 配置了认证代理，请使用虚拟网卡（TUN）")
        # In reverse mode this list contains sites that must be proxied.
        reverse = (source["ReversedException"] or "").lower() in ("true", "1", "yes")
        prior = (source["NoProxyFor"] or "").split(",") if source["ProxyType"] != "4" and not reverse else []
        target["NoProxyFor"] = ",".join(_exceptions(direct, [value for value in prior if value]))
    return source, target


def prepare_proxy(port, direct, *, enable=True):
    """Return JSON-safe snapshots without changing desktop settings."""
    backend = _desktop()
    if not backend:
        if enable:
            raise VPNError("当前桌面缺少可用的系统代理接口，请使用虚拟网卡（TUN）")
        return {}, {}
    before = dict(backend=backend, services={})
    after = dict(backend=backend, services={})
    if backend == "mac":
        lines = _run(_MAC, "-listallnetworkservices").splitlines()
        for name in lines[1:]:  # First line describes the disabled-service marker.
            if name and not name.startswith("*"):
                old, new = _mac_plan(name, port, direct, enable)
                before["services"][name], after["services"][name] = old, new
        if not before["services"] and enable:
            raise VPNError("macOS 没有可用的网络服务")
    else:
        old, new = _linux_plan(backend, port, direct, enable)
        before["services"][""], after["services"][""] = old, new
    return before, after


def _fields(before, after):
    for service, fields in before["services"].items():
        for key, old in fields.items():
            yield service, key, old, after["services"][service][key]


def set_proxy(before, after):
    """Commit the prepared settings only if no other client changed them."""
    if not before:
        return
    backend = before["backend"]
    pending = []
    for service, key, old, new in _fields(before, after):
        actual = _read(backend, service, key)
        if actual == new:
            continue
        if actual != old:
            raise VPNError("系统代理已被其他程序修改，请重新启动代理")
        pending.append((service, key, old, new))
    try:
        for service, key, old, new in pending:
            _write(backend, service, key, old, new)
        if pending:
            _notify(backend)
    except VPNError:
        restore_proxy(before, after)
        raise


def restore_proxy(before, after):
    """Undo only settings still matching VPN-X, including after a partial write."""
    if not before:
        return
    backend = before["backend"]
    failures = []
    pending = []
    replaced = set()
    for service, key, old, new in _fields(before, after):
        if backend == "mac" and old == new:
            continue
        try:
            actual = _read(backend, service, key)
        except VPNError as error:
            failures.append(str(error))
            continue
        if actual == new and old != new:
            pending.append((service, key, old, new))
        elif actual != old and actual != new:
            replaced.add(key.split(".")[0])

    # A second local client may replace just the port while retaining 127.0.0.1.
    # Treat a desktop proxy's host, port and enable mode as linked settings.
    changed_proxy = replaced - {"ignore-hosts", "NoProxyFor"}
    for service, key, old, new in reversed(pending):
        if backend != "mac" and changed_proxy and (
                key in ("mode", "ProxyType", "ReversedException") or key.split(".")[0] in replaced):
            continue
        try:
            _write(backend, service, key, new, old)
        except VPNError as error:
            failures.append(str(error))
    if pending:
        _notify(backend)
    if failures:
        raise VPNError(f"系统代理尚未完全恢复，请重试。{failures[0]}")
