"""Shared Mihomo controller, routing and reversible desktop proxy sessions."""
from __future__ import annotations

from contextlib import ExitStack
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode, urlsplit

import requests
import yaml

from catalog import VPNError, atomic, direct_hosts, protect, url
from platform_paths import APP_DIR, ASSETS, USER_DATA, WINDOWS

if WINDOWS:
    import pywintypes
    import win32api
    from windows_runtime import PipeIO, attach_job, pipe_server_executable, win_proxy

    VERGE_HOME = Path(os.environ["APPDATA"]) / "io.github.clash-verge-rev.clash-verge-rev"
    CORE_ERRORS = (OSError, pywintypes.error)
else:
    import unix_proxy
    import unix_runtime

    CORE_ERRORS = (OSError,)

LEGACY_DATA = USER_DATA
DATA = APP_DIR if WINDOWS else ASSETS
ACTIVE = "VPN-X 出口"
NODE_PROVIDERS = ("vpnx-nodes-a", "vpnx-nodes-b")
HIDDEN = "vx-managed-session"
CREATE_NO_WINDOW = 0x08000000
INSTALLER_NAME = re.compile(r"Clash[. ]Verge_(\d+\.\d+\.\d+)_x64-setup\.exe", re.IGNORECASE)
LOCAL_DOMAINS = ("localhost", "local", "lan", "home.arpa")
LOCAL_NETWORKS = ("127.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16",
                  "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
GEO_ASSETS = ("geosite.dat", "Country.mmdb")


class ProxySetupError(VPNError):
    """A local network configuration failure that another node cannot fix."""


class Core:
    def __init__(self, *, pipe="", endpoint="", secret="", local_images=None):
        if pipe and not WINDOWS:
            raise VPNError("当前系统仅支持 Mihomo 本机 HTTP 接口")
        self.pipe, self.endpoint, self.secret = pipe, endpoint, secret or ""
        self.local_images = local_images

    def call(self, method, route, payload=None, timeout=8):
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
        headers = {"Authorization": "Bearer " + self.secret, "Content-Type": "application/json",
                   "Connection": "close"}
        try:
            if self.pipe:
                pipe = PipeIO(self.pipe, timeout)
                with pipe:
                    if self.local_images is not None and pipe_server_executable(pipe.handle) not in self.local_images:
                        raise VPNError("此控制接口属于其他目录的 Clash Verge")
                    headers.update(Host="localhost", **{"Content-Length": str(len(body))})
                    lines = [f"{method} {route} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items())]
                    pipe.send("\r\n".join(lines).encode("utf-8") + b"\r\n\r\n" + body)
                    with http.client.HTTPResponse(pipe, method=method) as response:
                        response.begin()
                        status = response.status
                        data = response.read(32 * 1024 * 1024)
            else:
                with requests.Session() as session:
                    session.trust_env = False
                    r = session.request(method, self.endpoint + route, data=body, headers=headers,
                                        timeout=timeout, allow_redirects=False)
                    status, data = r.status_code, r.content
        except (*CORE_ERRORS, requests.RequestException, http.client.HTTPException):
            raise VPNError("无法连接 Clash Verge / Mihomo 本机接口") from None
        if not 200 <= status < 300:
            raise VPNError(f"Mihomo {method} {route.split('?')[0].split('/')[1]}：HTTP {status}")
        try:
            return json.loads(data) if data else None
        except ValueError:
            raise VPNError("Mihomo 本机接口返回了无法解析的数据") from None

    def reload(self, config):
        # JSON is valid YAML. Payload avoids granting the core access to extra paths.
        payload = config if isinstance(config, str) else json.dumps(config, ensure_ascii=False)
        self.call("PUT", "/configs?force=true", {"payload": payload}, timeout=35)

    def proxies(self):
        return self.call("GET", "/proxies")["proxies"]

    def proxy_info(self, name):
        return self.call("GET", "/proxies/" + quote(name, safe=""))

    def select(self, group, node):
        self.call("PUT", "/proxies/" + quote(group, safe=""), {"name": node})

    def delay(self, node, address, *, provider=None):
        escaped = quote(node, safe="")
        route = f"/providers/proxies/{provider}/{escaped}" if provider else f"/proxies/{escaped}"
        action = "healthcheck" if provider else "delay"
        params = urlencode({"url": address, "timeout": 4500, "expected": "200-299"})
        delay = self.call("GET", f"{route}/{action}?{params}", timeout=6)["delay"]
        # Mihomo can return a positive API delay even when the response status did
        # not match expected. Verify the per-URL history from that same request.
        state = self.call("GET", route).get("extra", {}).get(address, {})
        if not state.get("alive") or not state.get("history") or state["history"][-1].get("delay") != delay:
            raise VPNError("测试地址未返回 HTTP 2xx")
        return delay


def managed_exe():
    return DATA / "clash" / ("clash-verge.exe" if WINDOWS else "mihomo")


def find_verge():
    exe = managed_exe()
    folder = DATA.resolve() / "clash"
    if not WINDOWS:
        if not exe.is_file() or exe.resolve().parent != folder or not os.access(exe, os.X_OK):
            raise VPNError("程序目录缺少可执行的 clash/mihomo，源码运行请先执行 python prepare_unix.py")
        return exe
    core = exe.with_name("verge-mihomo.exe")
    if (not exe.is_file() or not core.is_file()
            or any(p.resolve().parent != folder for p in (exe, core))):
        raise VPNError("程序目录缺少完整的 clash 文件夹，请将发布包完整解压")
    expected = installer_version(bundled_installer())
    if file_version(exe) != expected:
        raise VPNError(f"clash 目录中的 Clash Verge 版本应为 {expected}，请重新解压发布包")
    return exe


def file_version(exe):
    try:
        version = win32api.GetFileVersionInfo(str(exe), "\\")
    except pywintypes.error:
        return ""
    ms, ls = version["FileVersionMS"], version["FileVersionLS"]
    return f"{ms >> 16}.{ms & 65535}.{ls >> 16}"


def installer_version(package):
    match = INSTALLER_NAME.fullmatch(package.name)
    if not match:
        raise VPNError("内置安装包的名称应包含正式版本号和 x64")
    return match[1]


def ensure_verge(log):
    exe = find_verge()
    if WINDOWS:
        log(f"使用程序目录 clash 中的 Clash Verge {file_version(exe)}")
    else:
        log("使用程序目录 clash 中的 Mihomo 内核")
    return exe


def start_verge(exe):
    subprocess.Popen([str(exe)], cwd=exe.parent, creationflags=CREATE_NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def connect_verge(log, exe=None, *, home=None, restore_legacy=False):
    home = home or VERGE_HOME
    deadline = time.monotonic() + (26 if exe else 3)
    launched = False
    local_images = None if restore_legacy else {
        DATA.resolve() / "clash" / name for name in ("verge-mihomo.exe", "verge-mihomo-alpha.exe")
    }
    while True:
        try:
            runtime = (home / "clash-verge.yaml").read_text(encoding="utf-8-sig")
            doc = yaml.safe_load(runtime)
            address = doc.get("external-controller") or ""
            secret = doc.get("secret") or ""
            pipe = doc.get("external-controller-pipe")
            clients = [Core(pipe=p, secret=secret, local_images=local_images) for p in dict.fromkeys(
                [pipe, pipe.replace("-sidecar-release-", "-production-"),
                 pipe.replace("-production-", "-sidecar-release-")])] if isinstance(pipe, str) and pipe else []
            if restore_legacy and re.fullmatch(r"(?:127\.0\.0\.1|localhost):\d{1,5}", address) and secret:
                clients.append(Core(endpoint="http://" + address, secret=secret))
            for client in clients:
                try:
                    if client.call("GET", "/version", timeout=2).get("meta"):
                        log("已连接 Clash Verge 的 Mihomo 内核")
                        return client, runtime, doc
                except VPNError:
                    continue
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            pass
        if exe and not launched:
            log("启动 Clash Verge，等待内核就绪")
            start_verge(exe)
            launched = True
        if time.monotonic() >= deadline:
            raise VPNError("无法连接程序目录中的 Clash Verge。若其他位置的 Verge 正在运行，请先退出后重试")
        time.sleep(0.4)


def free_ports(count, *, mixed=False):
    # Mihomo closes its mixed TCP listener if binding the same UDP port
    # fails. Windows can reserve different ranges for the two protocols.
    ports = []
    with ExitStack() as sockets:
        for _ in range(count):
            for attempt in range(32):
                tcp = sockets.enter_context(socket.socket())
                # A consecutive run of OS-assigned ports may all be reserved for UDP.
                candidate = 0 if not attempt else 49152 + secrets.randbelow(16384)
                try:
                    tcp.bind(("127.0.0.1", candidate))
                    port = tcp.getsockname()[1]
                    if mixed:
                        udp = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                        udp.bind(("127.0.0.1", port))
                except OSError:
                    continue
                ports.append(port)
                break
            else:
                raise VPNError("未找到可用的本机监听端口")
    return ports


def _listener(name, port, group, credential):
    return {"name": name, "port": port, "listen": "127.0.0.1", "type": "mixed",
            "proxy": group, "users": [{"username": "vpnx", "password": credential}]}


class Bench:
    """Temporary loopback core; no TUN or system proxy changes."""
    def __init__(self, verge_exe, log, *, purpose="连接测试", with_geo=False, tun=False):
        self.exe = verge_exe.with_name("verge-mihomo.exe") if WINDOWS else verge_exe
        self.tun = tun
        self.log = log
        self.root = None
        self.process = None
        self.job = None
        self.lease = None
        self.purpose = purpose
        self.with_geo = with_geo
        if (not self.exe.is_file() or (not WINDOWS and self.exe != managed_exe())
                or self.exe.resolve().parent != DATA.resolve() / "clash"):
            raise VPNError("找不到程序目录 clash 中的 Mihomo 内核")

    def __enter__(self):
        self.root = tempfile.TemporaryDirectory(prefix="bench-", dir=DATA if WINDOWS else None)
        try:
            if self.with_geo:
                for name in GEO_ASSETS:
                    asset = self.exe.parent / "resources" / name
                    if asset.is_file():
                        shutil.copyfile(asset, Path(self.root.name) / name)
            control, = free_ports(1)
            secret = secrets.token_urlsafe(24)
            address = f"127.0.0.1:{control}"
            self.core = Core(endpoint="http://"+address, secret=secret)
            self.base = {"external-controller": address, "secret": secret,
                         "mode": "rule", "allow-lan": False, "log-level": "silent",
                         "unified-delay": False,
                         "tun": {"enable": False}, "rules": ["MATCH,DIRECT"]}
            path = Path(self.root.name) / "bench.json"
            path.write_text(json.dumps(self.base), encoding="utf-8")
            if WINDOWS:
                self.process = subprocess.Popen([str(self.exe), "-d", self.root.name, "-f", str(path)],
                                                creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.job = attach_job(self.process)
            else:
                if self.tun:
                    self.log("正在请求虚拟网卡权限，请确认系统授权提示")
                self.process, self.lease = unix_runtime.start_core(self.exe, path.parent, self.tun)
            deadline = time.monotonic() + (90 if self.tun else 9)
            while self.process.poll() is None and time.monotonic() < deadline:
                try:
                    self.core.call("GET", "/version", timeout=1)
                    self.log(f"{self.purpose}内核已在后台启动")
                    return self
                except VPNError:
                    time.sleep(0.2)
            if self.tun:
                raise VPNError("虚拟网卡内核启动失败，请确认系统授权或在代理设置中选择系统代理")
            raise VPNError(f"{self.purpose}内核启动失败")
        except Exception:
            self.__exit__(None, None, None)
            raise

    def configure(self, nodes):
        self.core.reload(dict(self.base, proxies=[n.config for n in nodes]))

    def __exit__(self, *_):
        if self.process:
            if not WINDOWS:
                unix_runtime.stop_core(self.process, Path(self.root.name), self.lease)
                self.lease = None
            elif self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=5)
            self.process = None
        if self.job:
            self.job.Close()
            self.job = None
        if self.root:
            self.root.cleanup()
            self.root = None


def proxy_bypass(previous, direct):
    domains, addresses = direct
    entries = ["<local>", "127.*", "10.*", "169.254.*", "192.168.*",
               *(f"172.{second}.*" for second in range(16, 32))]
    for name in (*LOCAL_DOMAINS, *domains):
        entries.extend((name, f"*.{name}"))
    entries.extend(f"[{ip}]" if ":" in ip else ip for ip in ("::1", *addresses))
    entries.extend(x.strip() for x in previous.split(";") if x.strip())
    return ";".join(dict((entry.casefold(), entry) for entry in entries).values())


def active_config(profiles, doc, settings, mixed, probe, token, *, geo, direct, use_providers=False):
    if not any(nodes for p in profiles for nodes in p.groups.values()):
        raise VPNError("没有包含节点的代理组")
    group_keys, proxies, groups = {}, {}, []
    if use_providers:
        selector = {"use": list(NODE_PROVIDERS)}
    else:
        for p in profiles:
            proxies.update((n.key, n.config) for n in p.nodes.values())
            for idx, (name, nodes) in enumerate(p.groups.items()):
                if nodes:
                    key = f"vx-g-{p.vendor.id}-{idx}"
                    group_keys[(p.vendor.id, name)] = key
                    groups.append({"name": key, "type": "select", "proxies": [n.key for n in nodes]})
        selector = {"proxies": list(group_keys.values())}
    groups += [{"name": ACTIVE, "type": "select", **selector},
               {"name": HIDDEN, "type": "select", "proxies": [ACTIVE], "hidden": True}]
    check_host = urlsplit(url(settings["check"])).hostname
    try:
        ip = ipaddress.ip_address(check_host)
        check_rule = f"IP-CIDR{ '6' if ip.version == 6 else ''},{ip}/{ip.max_prefixlen},{ACTIVE},no-resolve"
    except ValueError:
        check_rule = f"DOMAIN,{check_host.encode('idna').decode()},{ACTIVE}"
    tun = settings["network"] == "tun"
    domains, addresses = direct
    domains = list(dict.fromkeys((*LOCAL_DOMAINS, *domains)))
    networks = list(dict.fromkeys((*LOCAL_NETWORKS,
                                  *(str(ipaddress.ip_network(ip)) for ip in addresses))))
    direct_rules = [f"DOMAIN-SUFFIX,{host},DIRECT" for host in domains]
    direct_rules += [f"IP-CIDR{'6' if ':' in cidr else ''},{cidr},DIRECT,no-resolve" for cidr in networks]
    direct_rules.append("DOMAIN-SUFFIX,cn,DIRECT")
    if "geosite.dat" in geo:
        direct_rules.append("GEOSITE,cn,DIRECT")
    if "Country.mmdb" in geo:
        # Known destination IPs can use GEOIP without waiting for a DNS lookup on every proxy request.
        direct_rules.append("GEOIP,CN,DIRECT,no-resolve")
    dns_domains = [f"+.{host}" for host in domains]
    config = {
        "mode": settings["mode"], "allow-lan": False, "bind-address": "127.0.0.1",
        "unified-delay": False,
        "mixed-port": mixed, "log-level": "warning", "profile": {"store-selected": False},
        "geodata-mode": False, "geo-auto-update": False,
        "tun": {"enable": False, "stack": "mixed", "auto-route": True, "strict-route": True,
                "dns-mode": "native", "route-exclude-address": networks,
                "auto-detect-interface": True, "dns-hijack": ["any:53", "tcp://any:53"]},
        "dns": {"enable": tun, "enhanced-mode": "fake-ip", "fake-ip-range": "198.18.0.1/16",
                "fake-ip-filter": dns_domains,
                "nameserver-policy": dict.fromkeys(dns_domains, "system"),
                "direct-nameserver": ["system"],
                "nameserver": ["223.5.5.5", "1.1.1.1"]},
        "listeners": [_listener("vx-probe", probe, ACTIVE, token)],
        "proxy-groups": groups,
        "rules": [check_rule, *direct_rules, f"MATCH,{ACTIVE}"],
    }
    if use_providers:
        config["proxy-providers"] = {name: {"type": "file", "path": f"./{name}.json"}
                                     for name in NODE_PROVIDERS}
    else:
        config["proxies"] = list(proxies.values())
    for k in ("external-controller", "external-controller-pipe", "secret", "external-controller-cors"):
        if k in doc:
            config[k] = doc[k]
    return config, group_keys


class Ownership:
    def __init__(self, log, *, data_dir=None):
        self.log = log
        folder = data_dir if data_dir is not None else (DATA if WINDOWS else USER_DATA)
        self.journal = folder / ("restore.json.dpapi" if WINDOWS else "restore.json")
        self.core = None
        self.probe = None
        self.group_keys = {}
        self.session_id = None
        self.headless = None
        self.latest_provider = None
        self.selection = None

    def stop_headless(self):
        if self.headless:
            self.headless.__exit__(None, None, None)
            self.headless = None

    def prepare(self, exe, *, tun=None):
        if exe.resolve() != managed_exe().resolve():
            raise VPNError("只能使用程序目录 clash 中的内核")
        if not WINDOWS:
            # Subscription sync may change the network mode. Authorize only the
            # final TUN session, never a short-lived node test.
            if tun is None:
                return
            self.stop_headless()
            self.headless = Bench(exe, self.log, purpose="Mihomo", with_geo=True, tun=tun).__enter__()
            return
        if self.headless and self.headless.process.poll() is None:
            return
        self.stop_headless()
        try:
            self.headless = Bench(exe, self.log, purpose="Clash Verge", with_geo=True).__enter__()
            return
        except (*CORE_ERRORS, VPNError):
            self.log("后台内核启动失败，改用 Clash Verge 窗口")
        connect_verge(self.log, exe)

    def begin(self, exe, profiles, settings):
        if self.journal.exists():
            self.restore()
        self.prepare(exe, tun=not WINDOWS and settings["network"] == "tun")
        try:
            self._load_session(exe, profiles, settings)
        except Exception:
            if not WINDOWS and not self.journal.exists():
                self.stop_headless()
            raise

    def _load_session(self, exe, profiles, settings):
        if self.headless:
            self.core = self.headless.core
            doc = self.headless.base
            runtime = json.dumps(doc)
            geo_home = Path(self.headless.root.name)
        else:
            self.core, runtime, doc = connect_verge(self.log, exe)
            geo_home = VERGE_HOME
        live = self.core.call("GET", "/configs")
        existing = self.core.proxies()
        if HIDDEN in existing:
            raise VPNError("当前内核已经被其他 VPN-X 会话接管，请先恢复 Clash Verge")
        selected = {name: p["now"] for name, p in existing.items()
                    if p.get("type") == "Selector" and p.get("now") in p.get("all", [])}
        mixed, probe = free_ports(2, mixed=True)
        token = secrets.token_urlsafe(20)
        geo = {name for name in GEO_ASSETS if (geo_home / name).is_file()}
        if len(geo) != len(GEO_ASSETS) and settings["mode"] == "rule":
            self.log("未找到完整国内分流数据；请检查发布包的 clash/resources 目录")
        direct = direct_hosts(settings.get("direct_hosts", ""))
        config, self.group_keys = active_config(profiles, doc, settings, mixed, probe, token,
                                              geo=geo, direct=direct, use_providers=bool(self.headless))
        self.latest_provider = None
        self.selection = None
        if self.headless:
            primary, secondary = NODE_PROVIDERS
            atomic(geo_home / f"{primary}.json", self.provider_data(profiles, primary)[0])
            # Mihomo requires each named provider to start with at least one entry.
            atomic(geo_home / f"{secondary}.json", b'{"proxies":[{"name":"vx-unused","type":"direct"}]}')
            self.latest_provider = primary
        self.session_id = "vx-session-" + secrets.token_hex(12)
        config["proxy-groups"].append({"name": self.session_id, "type": "select",
                                       "hidden": True, "proxies": [ACTIVE]})
        if WINDOWS:
            before = win_proxy()
            after = ([3, f"127.0.0.1:{mixed}", proxy_bypass(before[2], direct), ""]
                     if settings["network"] == "system" else [1, "", "", ""])
            entry = {"runtime": runtime, "mode": live["mode"], "tun": live.get("tun", {}).get("enable", False),
                     "selected": selected, "before": before, "after": after, "marker": self.session_id,
                     "headless": bool(self.headless), "local_clash": True}
            atomic(self.journal, protect(json.dumps(entry).encode()).encode())
            self.log("已保存 Clash Verge 运行配置、已选节点和 Windows 代理设置")
        else:
            before, after = unix_proxy.prepare_proxy(mixed, direct, enable=settings["network"] == "system")
            # The Unix process is private and lease-bound. Only the desktop
            # settings are needed for recovery. atomic() creates a 0600 file.
            atomic(self.journal, json.dumps({"before": before, "after": after}).encode())
            self.log("已保存系统代理设置")
        self.before = before
        self.core.reload(config)
        if settings["mode"] == "rule":
            self.log("规则分流：本机、内网、国内域名/IP 和自定义例外直连")
        if settings["network"] == "system":
            self.log("系统代理将保留原有例外，并补充本机、常见内网和自定义地址")
        self.probe = f"http://vpnx:{token}@127.0.0.1:{probe}"
        self.mixed = mixed
        self.after = after
        self.network = settings["network"]
        self.mode = settings["mode"]
        self.log("已载入 VPN-X 配置，等待选定节点后验证网络")

    @staticmethod
    def provider_node(provider, key):
        return key if provider == NODE_PROVIDERS[0] else f"{key}-b"

    def provider_data(self, profiles, provider):
        nodes = {self.provider_node(provider, n.key): n.config for p in profiles for n in p.nodes.values()}
        return json.dumps({"proxies": [dict(config, name=name) for name, config in nodes.items()]},
                          ensure_ascii=False).encode(), nodes.keys()

    def refresh_nodes(self, profiles, current):
        # Update the other provider so the active outbound object and its connection pools stay live.
        active, selected_key = self.selection
        self.core.proxy_info(self.session_id)
        self.verify_exit(self.provider_node(active, current.node.key))
        if selected_key != current.node.key:
            raise VPNError("当前出口已在外部切换")
        primary, secondary = NODE_PROVIDERS
        provider = secondary if active == primary else primary
        path = Path(self.headless.root.name) / f"{provider}.json"
        route = f"/providers/proxies/{provider}"
        data, names = self.provider_data(profiles, provider)
        previous = path.read_bytes()
        if previous != data:
            atomic(path, data)
            try:
                self.core.call("PUT", route, timeout=15)
                loaded = self.core.call("GET", route)["proxies"]
                if {p["name"] for p in loaded} != names:
                    raise VPNError("内核未完整载入备用节点")
            except (VPNError, KeyError, TypeError):
                atomic(path, previous)
                self.core.call("PUT", route, timeout=15)
                raise VPNError("内核未能载入新节点，已恢复原节点列表") from None
        self.latest_provider = provider

    def verify_exit(self, name):
        if (self.core.proxy_info(ACTIVE).get("now") != name
                or (self.mode == "global" and self.core.proxy_info("GLOBAL").get("now") != ACTIVE)):
            raise VPNError("当前出口已在外部切换，请重新启动 VPN-X 会话")

    def select_node(self, candidate):
        provider = self.latest_provider
        if not self.selection or self.selection[1] != candidate.node.key:
            self.core.select(ACTIVE, self.provider_node(provider, candidate.node.key))
            self.selection = provider, candidate.node.key

    def choose(self, candidate):
        if not self.core or not self.session_id:
            raise VPNError("VPN-X 会话尚未启动")
        core = self.core
        if self.session_id not in core.proxies():
            raise VPNError("Clash Verge 已在外部切换配置，请重新启动 VPN-X 会话")
        if self.latest_provider:
            self.select_node(candidate)
        else:
            group = self.group_keys[(candidate.vendor.id, candidate.group)]
            core.select(group, candidate.node.key)
            core.select(ACTIVE, group)
        if self.mode == "global":
            core.select("GLOBAL", ACTIVE)

    def probe_candidate(self, candidate, address):
        if not self.core:
            raise VPNError("VPN-X 会话尚未启动")
        self.core.proxy_info(self.session_id or "")
        if self.latest_provider:
            provider = self.latest_provider
            if self.selection and self.selection[1] == candidate.node.key:
                provider = self.selection[0]
            return self.core.delay(self.provider_node(provider, candidate.node.key), address, provider=provider)
        group = self.group_keys.get((candidate.vendor.id, candidate.group))
        if not group or candidate.node.key not in self.core.proxy_info(group).get("all", []):
            raise VPNError("此节点尚未载入，重新启动代理后可使用")
        # Test the named outbound with the running core's own dialer. The request never
        # changes the selector and does not traverse a second process behind our TUN.
        return self.core.delay(candidate.node.key, address)

    def switch_loaded(self, current, candidate):
        if not self.core:
            raise VPNError("VPN-X 会话尚未启动")
        self.core.proxy_info(self.session_id or "")
        if self.latest_provider:
            self.verify_exit(self.provider_node(self.selection[0], current.node.key))
            self.select_node(candidate)
            return
        old_group = self.group_keys.get((current.vendor.id, current.group))
        group = self.group_keys.get((candidate.vendor.id, candidate.group))
        if not old_group or not group:
            raise VPNError("此节点尚未载入，重新启动代理后可使用")
        old = self.core.proxy_info(old_group)
        target = old if group == old_group else self.core.proxy_info(group)
        if candidate.node.key not in target.get("all", []):
            raise VPNError("此节点尚未载入，重新启动代理后可使用")
        if (self.core.proxy_info(ACTIVE).get("now") != old_group
                or old.get("now") != current.node.key
                or (self.mode == "global" and self.core.proxy_info("GLOBAL").get("now") != ACTIVE)):
            raise VPNError("当前出口已在外部切换，请重新启动 VPN-X 会话")
        if target.get("now") != candidate.node.key:
            self.core.select(group, candidate.node.key)
        if group != old_group:
            self.core.select(ACTIVE, group)

    def enable(self):
        try:
            self._enable_network()
        except VPNError as error:
            if WINDOWS:
                raise
            raise ProxySetupError(str(error)) from error

    def _enable_network(self):
        want_tun = self.network == "tun"
        if self.core.call("GET", "/configs").get("tun", {}).get("enable") != want_tun:
            self.core.call("PATCH", "/configs", {"tun": {"enable": want_tun}})
        actual = self.core.call("GET", "/configs")
        if (actual.get("mixed-port") != self.mixed or
                actual.get("tun", {}).get("enable") != want_tun or actual.get("mode") != self.mode):
            raise VPNError("Mihomo 未成功启用所选的代理模式或虚拟网卡")
        if WINDOWS:
            if win_proxy() != self.after:
                win_proxy(self.after)
        else:
            unix_proxy.set_proxy(self.before, self.after)

    def restore(self):
        if not self.journal.exists():
            return
        if WINDOWS:
            self._restore_windows()
        else:
            entry = json.loads(self.journal.read_bytes())
            unix_proxy.restore_proxy(entry["before"], entry["after"])
            self.stop_headless()
        self.journal.unlink()
        self.core = self.probe = self.session_id = None
        self.group_keys = {}
        self.latest_provider = self.selection = None
        self.log("已关闭 VPN-X 代理并恢复 Windows 代理设置" if WINDOWS else "已关闭 VPN-X 代理并恢复系统代理设置")

    def _restore_windows(self):
        entry = json.loads(protect(self.journal.read_bytes(), decode=True))
        # Restore our LAN setting even when the Verge process is no longer present.
        if win_proxy() == entry["after"]:
            win_proxy(entry["before"])
        if entry.get("headless"):
            # Our Windows job also terminates this process if VPN-X exits unexpectedly.
            self.stop_headless()
            client = None
        else:
            client, _, _ = connect_verge(self.log, home=Path(entry.get("home", VERGE_HOME)),
                                         restore_legacy=not entry.get("local_clash"))
        if client and entry["marker"] in client.proxies():
            baseline = yaml.safe_load(entry["runtime"])
            baseline["mode"] = entry["mode"]
            baseline.setdefault("tun", {})["enable"] = entry["tun"]
            client.reload(yaml.safe_dump(baseline, allow_unicode=True, sort_keys=False))
            available = client.proxies()
            for group, node in entry["selected"].items():
                if node in available.get(group, {}).get("all", []):
                    client.select(group, node)
            self.log("已恢复 Clash Verge 原配置和节点选择")
        elif client:
            self.log("Clash Verge 已载入其他配置；保留当前配置")


def bundled_installer():
    roots = [Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "installers",
             Path(sys.executable).parent / "installers"] if getattr(sys, "frozen", False) else [
                 Path(__file__).parent / "installers"]
    for root in roots:
        found = [(tuple(map(int, match[1].split("."))), path) for path in root.glob("*.exe")
                 if (match := INSTALLER_NAME.fullmatch(path.name))]
        if found:
            return max(found)[1]
    raise VPNError("未找到内置安装包。请将安装包放入 installers 目录")
