#!/usr/bin/env python3
"""
网络层 Claude 出口守卫（SOCKS5）

按 policies.yaml 账号区域策略决定是否 enforce（active_account 优先）。
链路: Clash(Claude规则) → :GUARD → (按账号 expected_country 检测) → :PASS → VLESS
检测只走 PASS，避免环路。Claude / Anthropic 看不到本进程逻辑。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

import paths as app_paths

HOOK_DIR = app_paths.APP_DIR  # 兼容旧名：程序目录
ENV_FILE = app_paths.env_file()
CACHE_FILE = app_paths.cache_dir() / "proxy-ok.json"
LOG_FILE = app_paths.cache_dir() / "proxy.log"
VERGE_DIR = (
    Path.home()
    / "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev"
)
PROFILES_YAML = VERGE_DIR / "profiles.yaml"
VERGE_YAML = VERGE_DIR / "verge.yaml"

# 模拟 Claude 普通请求的目标（须命中 Clash 🟣 Claude → 本地出口守卫）
PREFLIGHT_URL = "https://claude.ai/cdn-cgi/trace"
PREFLIGHT_HOSTS = (
    "claude.ai",
    "www.claude.ai",
    "api.anthropic.com",
    "anthropic.com",
)

_ingress_lock = threading.Lock()
_ingress_seq = 0
_ingress_recent: list[tuple[int, float, str, int]] = []  # seq, ts, host, port
_INGRESS_KEEP = 300
_preflight_lock = threading.Lock()
_preflight_until = 0.0


def begin_preflight_window(sec: float = 8.0) -> None:
    """自测窗口：用于标记 PREFLIGHT_HIT；真实流量仍正常转发。"""
    global _preflight_until
    with _preflight_lock:
        _preflight_until = max(_preflight_until, time.time() + float(sec))


def in_preflight_window() -> bool:
    with _preflight_lock:
        return time.time() < _preflight_until


def is_preflight_dest(host: str) -> bool:
    return _host_matches(host or "", PREFLIGHT_HOSTS)


def _load_policy_mod():
    path = HOOK_DIR / "claude-exit-guard-policy.py"
    spec = importlib.util.spec_from_file_location("claude_exit_guard_policy", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


policy_mod = _load_policy_mod()


def _load_events_mod():
    path = HOOK_DIR / "claude-exit-guard-events.py"
    spec = importlib.util.spec_from_file_location("claude_exit_guard_events", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


events_mod = _load_events_mod()


def _parse_meta_from_detail(detail: str) -> tuple[str, str]:
    """从 detail 文本尽量抽出 exit_ip / country。"""
    ip = ""
    country = ""
    m = re.search(r"\bip=([0-9a-fA-F:.]+)\b", detail or "")
    if m:
        ip = m.group(1)
    m = re.search(r"\b(?:loc|cc|country)=([A-Za-z]{2})\b", detail or "")
    if m:
        country = m.group(1).upper()
    return ip, country


def emit_event(action: str, dest: str, detail: str, pol: dict | None = None) -> None:
    try:
        pol = pol or {}
        exit_ip, country = _parse_meta_from_detail(detail)
        events_mod.append_event(
            action=action,
            dest=dest,
            exit_ip=exit_ip,
            country=country,
            account=pol.get("account_id") or pol.get("account") or "",
            detail=detail,
        )
    except Exception:
        pass



def load_env() -> dict[str, str]:
    cfg = {
        "ENABLED": "1",
        "EXPECTED_COUNTRY": "TW",
        "PROFILE_UID": "9iVUcOHbBnvq",
        "GUARD_PORT": "17999",
        "PASS_PORT": "17998",
        "PROXY_NAME": "东京中转-彰化落地",
        "CLASH_SOCK": "/tmp/verge/verge-mihomo.sock",
        "FAIL_CLOSED": "1",
        "FAIL_CLOSED_KILL_CLAUDE": "1",
        "CACHE_TTL_SEC": "15",
        "NOTIFY": "1",
        "BIND": "127.0.0.1",
    }
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip("'\"")
    for k in list(cfg):
        if k in os.environ:
            cfg[k] = os.environ[k]
    return cfg


def set_env_value(key: str, value: str) -> None:
    """更新 claude-exit-guard.env 中某一项（保留注释与其它键）。"""
    key = key.strip()
    value = str(value).strip()
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    found = False
    for line in lines:
        raw = line
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            out.append(raw)
            continue
        k, _v = s.split("=", 1)
        if k.strip() == key:
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(raw)
    if not found:
        out.append(f"{key}={value}")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")


def truthy(v: str) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def notify(title: str, body: str) -> None:
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification {json.dumps(body)} with title {json.dumps(title)}'],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        pass


def current_profile_uid() -> str | None:
    try:
        text = PROFILES_YAML.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("current:"):
            return line.split(":", 1)[1].strip()
    return None


def _http_dechunk(body: bytes) -> bytes:
    """解码 Transfer-Encoding: chunked；非分块则原样返回。"""
    if not body:
        return body
    # 粗判：首行是十六进制长度
    first = body.split(b"\r\n", 1)[0]
    try:
        int(first.split(b";")[0], 16)
    except ValueError:
        return body
    out = bytearray()
    i = 0
    while i < len(body):
        j = body.find(b"\r\n", i)
        if j < 0:
            break
        try:
            size = int(body[i:j].split(b";")[0], 16)
        except ValueError:
            return body
        i = j + 2
        if size == 0:
            break
        out += body[i : i + size]
        i += size + 2  # data + trailing CRLF
    return bytes(out)


def clash_api(cfg: dict[str, str], path: str, timeout: float = 4.0):
    sock_path = cfg["CLASH_SOCK"]
    req = (f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n").encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall(req)
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except socket.timeout:
                break
            if not b:
                break
            chunks.append(b)
    raw = b"".join(chunks)
    if b"\r\n\r\n" not in raw:
        raise RuntimeError("clash api empty")
    head, body = raw.split(b"\r\n\r\n", 1)
    if b"transfer-encoding: chunked" in head.lower():
        body = _http_dechunk(body)
    return json.loads(body.decode() or "null")


def socks5_connect(host: str, port: int, dest_host: str, dest_port: int, timeout: float = 10.0) -> socket.socket:
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    s.sendall(b"\x05\x01\x00")
    resp = s.recv(2)
    if resp != b"\x05\x00":
        s.close()
        raise RuntimeError("socks auth failed")
    req = b"\x05\x01\x00"
    try:
        socket.inet_aton(dest_host)
        req += b"\x01" + socket.inet_aton(dest_host)
    except OSError:
        hb = dest_host.encode()
        req += b"\x03" + bytes([len(hb)]) + hb
    req += struct.pack("!H", dest_port)
    s.sendall(req)
    hdr = s.recv(4)
    if len(hdr) < 4 or hdr[1] != 0:
        s.close()
        raise RuntimeError(f"socks connect failed: {hdr!r}")
    atyp = hdr[3]
    if atyp == 1:
        s.recv(4 + 2)
    elif atyp == 3:
        n = s.recv(1)[0]
        s.recv(n + 2)
    elif atyp == 4:
        s.recv(16 + 2)
    return s


def parse_cf_trace(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def http_via_socks(cfg: dict[str, str], url: str, timeout: float = 8.0) -> str:
    """Minimal HTTPS GET via PASS socks using curl (reliable TLS)."""
    pass_port = int(cfg["PASS_PORT"])
    proc = subprocess.run(
        [
            "curl",
            "-sS",
            "-m",
            str(int(timeout)),
            "--socks5-hostname",
            f"127.0.0.1:{pass_port}",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=timeout + 2,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"curl exit {proc.returncode}")
    return proc.stdout


def geo_country(ip: str) -> str:
    url = f"http://ip-api.com/json/{urllib.parse.quote(ip)}?fields=status,countryCode"
    req = urllib.request.Request(url, headers={"User-Agent": "claude-exit-guard-proxy/1.0"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode())
    if data.get("status") != "success":
        raise RuntimeError("geo fail")
    return (data.get("countryCode") or "").upper()


def dns_config_ok() -> bool:
    base = Path.home() / "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev"
    blob = ""
    for name in ("profiles/9iVUcOHbBnvq.yaml", "dns_config.yaml"):
        p = base / name
        if p.exists():
            blob += p.read_text(encoding="utf-8", errors="replace")
    return "168.95." in blob and ("Claude" in blob or "🟣" in blob)


_cache_lock = threading.Lock()
_cache_cond = threading.Condition(_cache_lock)
_check_inflight = False
_last_notify_fail = 0.0
# DNS(:53) 经守卫时不写 events（太吵）；缓存放宽，避免拖垮出口探测
_DNS_CACHE_GRACE_SEC = 120.0
# 失败短缓存：避免单飞结束后 waiters 各自再打一遍出口探测（惊群）
_FAIL_CACHE_SEC = 3.0
_fail_cache: dict[str, tuple[float, str]] = {}
_last_preflight_notify = 0.0
# 限制并发 handler，防止 CLOSE_WAIT / ensure_ok 等待把 fd 打满
_CONN_LIMIT = 64
_conn_sem = threading.BoundedSemaphore(_CONN_LIMIT)


def note_ingress(host: str, port: int) -> int:
    """守卫 SOCKS 收到 CONNECT 时记账（含 DENY），供前置路径自测。"""
    global _ingress_seq
    host_l = (host or "").strip().lower().rstrip(".")
    with _ingress_lock:
        _ingress_seq += 1
        seq = _ingress_seq
        _ingress_recent.append((seq, time.time(), host_l, int(port)))
        if len(_ingress_recent) > _INGRESS_KEEP:
            del _ingress_recent[: len(_ingress_recent) - _INGRESS_KEEP]
        return seq


def ingress_seq() -> int:
    with _ingress_lock:
        return _ingress_seq


def _host_matches(host: str, hosts: tuple[str, ...]) -> bool:
    h = (host or "").lower().rstrip(".")
    for w in hosts:
        w = w.lower().rstrip(".")
        if h == w or h.endswith("." + w):
            return True
    return False


def find_ingress_since(
    seq0: int, t0: float, hosts: tuple[str, ...] | None = None, grace: float = 0.2
) -> tuple[int, float, str, int] | None:
    """同进程：返回 seq>seq0 且 ts>=t0-grace 的首个匹配 CONNECT。"""
    want = tuple(h.lower().rstrip(".") for h in (hosts or PREFLIGHT_HOSTS))
    with _ingress_lock:
        for seq, ts, host, port in _ingress_recent:
            if seq <= seq0 or ts < t0 - grace:
                continue
            if _host_matches(host, want):
                return seq, ts, host, port
    return None


def find_log_hit_since(
    t0: float, hosts: tuple[str, ...] | None = None, grace: float = 1.0
) -> str | None:
    """跨进程：从 proxy.log 找 t0 之后命中 Claude 目标的 ALLOW/DENY。"""
    want = tuple(h.lower().rstrip(".") for h in (hosts or PREFLIGHT_HOSTS))
    try:
        if not LOG_FILE.exists():
            return None
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    # 只扫尾部
    for line in lines[-80:]:
        # 2026-11-16 16:02:01 ALLOW claude.ai:443 ...
        m = re.match(
            r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(ALLOW|DENY|ERR|PREFLIGHT_HIT)\s+(\S+)",
            line,
        )
        if not m:
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if ts < t0 - grace:
            continue
        dest = m.group(3)
        host = dest.split(":", 1)[0]
        if _host_matches(host, want):
            return f"{m.group(2)} {dest}"
    return None


def _port_up(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _trace_ip_via_socks(cfg: dict[str, str], url: str, timeout: float = 8.0) -> tuple[str, str]:
    text = http_via_socks(cfg, url, timeout=timeout)
    trace = parse_cf_trace(text)
    return (trace.get("ip") or "").strip(), (trace.get("loc") or "").upper()


def stun_mapped_ip_via_socks5_udp(
    socks_host: str,
    socks_port: int,
    stun_host: str = "stun.l.google.com",
    stun_port: int = 19302,
    timeout: float = 5.0,
) -> str:
    """经 SOCKS5 UDP ASSOCIATE 做一次 STUN，返回 mapped 公网 IP（模拟 WebRTC UDP 出口）。"""
    # TCP 控制连接
    ctrl = socket.create_connection((socks_host, socks_port), timeout=timeout)
    ctrl.settimeout(timeout)
    try:
        ctrl.sendall(b"\x05\x01\x00")
        if ctrl.recv(2) != b"\x05\x00":
            raise RuntimeError("socks auth failed")
        # UDP ASSOCIATE 0.0.0.0:0
        ctrl.sendall(b"\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00")
        hdr = ctrl.recv(4)
        if len(hdr) < 4 or hdr[1] != 0:
            raise RuntimeError(f"udp associate failed: {hdr!r}")
        atyp = hdr[3]
        if atyp == 1:
            addr_b = ctrl.recv(4)
            port_b = ctrl.recv(2)
            relay_host = socket.inet_ntoa(addr_b)
            relay_port = struct.unpack("!H", port_b)[0]
        elif atyp == 3:
            n = ctrl.recv(1)[0]
            host_b = ctrl.recv(n)
            port_b = ctrl.recv(2)
            relay_host = host_b.decode()
            relay_port = struct.unpack("!H", port_b)[0]
        else:
            raise RuntimeError(f"udp associate atyp={atyp}")
        if relay_host in {"0.0.0.0", "::"}:
            relay_host = socks_host

        # 解析 STUN 服务器
        stun_ip = socket.gethostbyname(stun_host)
        # Binding Request
        txid = os.urandom(12)
        req = b"\x00\x01\x00\x00" + b"\x21\x12\xa4\x42" + txid
        # SOCKS UDP 封装: RSV RSV FRAG ATYP ADDR PORT + payload
        udp_pkt = (
            b"\x00\x00\x00\x01"
            + socket.inet_aton(stun_ip)
            + struct.pack("!H", stun_port)
            + req
        )
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.settimeout(timeout)
        try:
            udp.sendto(udp_pkt, (relay_host, relay_port))
            data, _ = udp.recvfrom(2048)
        finally:
            udp.close()
    finally:
        try:
            ctrl.close()
        except OSError:
            pass

    # 去掉 SOCKS UDP 头
    if len(data) < 10 or data[0:3] != b"\x00\x00\x00":
        # 有的实现直接回 STUN
        stun = data
    else:
        atyp = data[3]
        if atyp == 1:
            stun = data[10:]
        elif atyp == 3:
            n = data[4]
            stun = data[4 + 1 + n + 2 :]
        else:
            raise RuntimeError("bad socks udp reply")

    if len(stun) < 20:
        raise RuntimeError("short stun reply")
    # 解析 XOR-MAPPED-ADDRESS / MAPPED-ADDRESS
    magic = 0x2112A442
    i = 20
    mapped = ""
    while i + 4 <= len(stun):
        atype = struct.unpack("!H", stun[i : i + 2])[0]
        alen = struct.unpack("!H", stun[i + 2 : i + 4])[0]
        val = stun[i + 4 : i + 4 + alen]
        i += 4 + alen
        if atype == 0x0020 and len(val) >= 8 and val[1] == 1:  # XOR-MAPPED IPv4
            xip = bytes(a ^ b for a, b in zip(val[4:8], struct.pack("!I", magic)))
            mapped = socket.inet_ntoa(xip)
            break
        if atype == 0x0001 and len(val) >= 8 and val[1] == 1:  # MAPPED IPv4
            mapped = socket.inet_ntoa(val[4:8])
            break
    if not mapped:
        raise RuntimeError("stun no mapped address")
    return mapped


def _yaml_bool(path: Path, key: str) -> bool | None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or ":" not in s:
                continue
            k, v = s.split(":", 1)
            if k.strip() != key:
                continue
            val = v.strip().split("#", 1)[0].strip().lower()
            if val in {"true", "yes", "1", "on"}:
                return True
            if val in {"false", "no", "0", "off"}:
                return False
            return None
    except OSError:
        return None
    return None


def clash_process_alive() -> bool:
    # 优先看内核；UI 进程名在服务模式/重启瞬间可能短暂对不上
    for pat in ("-x", "verge-mihomo"), ("-f", "clash-verge|Clash Verge"):
        try:
            r = subprocess.run(
                ["pgrep", pat[0], pat[1]],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if r.returncode == 0 and bool((r.stdout or "").strip()):
                return True
        except Exception:
            pass
    return False


def diagnose_clash_env(cfg: dict[str, str], pol: dict | None = None) -> list[str]:
    """静态前置依赖诊断（进程 / 代理开关 / 规则模式 / 配置）。不证明流量是否进守卫。"""
    pol = pol or {}
    problems: list[str] = []
    api_ok = False
    mode = ""
    tun_live: bool | None = None
    try:
        clash_api(cfg, "/version", timeout=2)
        api_ok = True
        conf = clash_api(cfg, "/configs", timeout=2)
        if isinstance(conf, dict):
            mode = str(conf.get("mode") or "").strip().lower()
            tun_live = bool((conf.get("tun") or {}).get("enable"))
    except Exception as e:
        problems.append(f"Clash API 不可用 ({e})")

    # API 已通说明内核在跑，不再因 pgrep 抖动误报「未运行」（否则会硬拒 Claude）
    if not api_ok and not clash_process_alive():
        problems.append("Clash Verge 进程未运行")
    elif not api_ok:
        problems.append("Clash Verge 已开但核心未就绪")

    sysproxy = _yaml_bool(VERGE_YAML, "enable_system_proxy")
    tun_flag = _yaml_bool(VERGE_YAML, "enable_tun_mode")
    if sysproxy is False and tun_flag is False:
        problems.append("系统代理与 TUN 均未开启")
    elif tun_flag is True and tun_live is False:
        problems.append("TUN 已勾选但未生效")
    elif sysproxy is None and tun_flag is None and api_ok:
        problems.append(f"无法读取 {VERGE_YAML.name} 代理开关")

    if api_ok:
        if not mode:
            problems.append("无法读取 Clash 模式")
        elif mode != "rule":
            problems.append(f"Clash 模式={mode}（需要 rule）")

    want = (pol.get("want_clash_profile") or "").strip()
    current = (pol.get("clash_current") or current_profile_uid() or "").strip()
    if want:
        if not current:
            problems.append(f"无法读取当前 Clash 配置（需要 {want}）")
        elif want != current:
            want_name = want
            cur_name = pol.get("profile_name") or current
            try:
                _, catalog = policy_mod.list_clash_profiles()
                for c in catalog:
                    if c.get("uid") == want:
                        want_name = c.get("name") or want
                    if c.get("uid") == current:
                        cur_name = c.get("name") or current
            except Exception:
                pass
            problems.append(f"配置不匹配 当前={cur_name} 需要={want_name}")
    elif pol.get("clash_mismatch"):
        problems.append(
            f"配置不匹配 clash={pol.get('clash_current')} want={pol.get('want_clash_profile')}"
        )

    guard_port = int(cfg.get("GUARD_PORT") or 17999)
    if not _port_up(guard_port):
        problems.append(f"守卫端口 127.0.0.1:{guard_port} 未监听")

    return problems


def _proxy_env_for_preflight(cfg: dict[str, str], mixed_port: int | None) -> dict[str, str]:
    """普通进程环境：去掉直连守卫/pass 的代理，避免自测假阳性。"""
    env = os.environ.copy()
    guard = str(cfg.get("GUARD_PORT") or "17999")
    pass_p = str(cfg.get("PASS_PORT") or "17998")
    banned_ports = {guard, pass_p}
    for k in list(env):
        ku = k.upper()
        if "PROXY" not in ku:
            continue
        val = str(env.get(k) or "")
        if any(f":{p}" in val for p in banned_ports):
            env.pop(k, None)
    # 不主动注入 mixed-port；优先走 TUN。系统代理场景由调用方用 curl -x。
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)
    return env


def _run_claude_like_request(
    cfg: dict[str, str], *, via_mixed: int | None, timeout: float = 5.0
) -> tuple[int, str]:
    """子进程发起类 Claude HTTPS（不直连 GUARD/PASS）。"""
    url = PREFLIGHT_URL
    cmd = [
        "curl",
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "--connect-timeout",
        "3",
        "--max-time",
        str(max(3, int(timeout))),
        "-A",
        "Claude-Exit-Guard-Preflight/1.0",
        url,
    ]
    if via_mixed:
        cmd[1:1] = ["-x", f"http://127.0.0.1:{via_mixed}"]
    env = _proxy_env_for_preflight(cfg, via_mixed)
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 2,
            env=env,
        )
        out = ((r.stdout or "") + " " + (r.stderr or "")).strip()
        return r.returncode, out[:200]
    except Exception as e:
        return 99, str(e)[:200]


def run_preflight(cfg: dict[str, str], pol: dict | None = None) -> tuple[bool, str]:
    """
    前置依赖自测：用普通进程模拟 Claude 请求，断言流量进入守卫 SOCKS。
    若未进入 → 守卫会被绕过，强制告警。
    """
    pol = pol or policy_mod.resolve_policy()
    hints = diagnose_clash_env(cfg, pol)

    if not _port_up(int(cfg.get("GUARD_PORT") or 17999)):
        msg = "强制告警: 守卫未监听，前置环境无法接入"
        if hints:
            msg += " | " + "；".join(hints)
        return False, msg

    mixed: int | None = None
    try:
        conf = clash_api(cfg, "/configs", timeout=2)
        if isinstance(conf, dict) and conf.get("mixed-port"):
            mixed = int(conf["mixed-port"])
    except Exception:
        mixed = 7897 if _port_up(7897) else None

    # 窗口内打 PREFLIGHT_HIT；真实 Claude 连接照常转发
    begin_preflight_window(8.0)
    seq0 = ingress_seq()
    t0 = time.time()
    attempts: list[str] = []

    def _any_hit(since_seq: int, since_t: float) -> str | None:
        mem = find_ingress_since(since_seq, since_t)
        if mem:
            _seq, _ts, host, port = mem
            return f"{host}:{port}"
        log_hit = find_log_hit_since(since_t)
        if log_hit:
            return log_hit
        return None

    # 1) 无显式代理：模拟 TUN / 已透明接管的普通进程
    rc, detail = _run_claude_like_request(cfg, via_mixed=None, timeout=5.0)
    attempts.append(f"direct/TUN rc={rc} {detail}")
    hit = _any_hit(seq0, t0)
    if hit:
        return True, f"preflight ok path=TUN/default hit={hit}"

    # 2) 经 Clash mixed-port：模拟开了系统代理的普通进程
    if mixed:
        seq1 = ingress_seq()
        t1 = time.time()
        rc2, detail2 = _run_claude_like_request(cfg, via_mixed=mixed, timeout=5.0)
        attempts.append(f"mixed:{mixed} rc={rc2} {detail2}")
        hit = _any_hit(seq1, t1) or _any_hit(seq0, t0)
        if hit:
            return True, f"preflight ok path=system-proxy:{mixed} hit={hit}"

    # 再等一瞬，防止慢 CONNECT / 日志落盘
    deadline = time.time() + 1.5
    while time.time() < deadline:
        hit = _any_hit(seq0, t0)
        if hit:
            return True, f"preflight ok hit={hit} (delayed)"
        time.sleep(0.08)

    # rc=28 = curl 超时：常见是守卫拥堵 / 落地超时，未必真绕过
    timed_out = any(
        ("rc=28" in a) or ("SSL connection" in a) or ("timed out" in a.lower())
        for a in attempts
    )
    if timed_out:
        head = "强制告警: 模拟 Claude 探测超时未记到守卫 HIT（可能拥堵/链路超时，未必真绕过）"
    else:
        head = "强制告警: 模拟 Claude 请求未进入守卫端口（程序可被绕过）"
    parts = [
        head,
        f"probe={PREFLIGHT_URL}",
    ]
    if hints:
        parts.append("诊断: " + "；".join(hints))
    parts.append("尝试: " + " | ".join(attempts))
    return False, " · ".join(parts)


def force_alert(detail: str, *, throttle_sec: float = 45.0) -> None:
    """前置失败强制通知（独立节流）。"""
    global _last_preflight_notify
    now = time.time()
    if now - _last_preflight_notify < throttle_sec:
        return
    _last_preflight_notify = now
    notify("Claude 出口守卫 · 强制告警", detail[:160])


def run_inner_check(cfg: dict[str, str], pol: dict) -> tuple[bool, str]:
    """
    检测不得走 GUARD_PORT，只走 PASS_PORT / Clash API，防环路。
    四项（有 expected_ip 时须全部相等）：
      Cloudflare 出口、Claude 出口、DNS(DoH) 出口、WebRTC/UDP(STUN) 出口
    """
    acct = pol.get("account_id") or pol.get("account") or "-"
    expect_cc = (pol.get("expected_country") or "").upper() or None
    expect_ip = (pol.get("expected_ip") or "").strip() or None
    if pol.get("clash_mismatch"):
        return (
            False,
            f"clash_mismatch account={acct} "
            f"clash={pol.get('clash_current')} want={pol.get('want_clash_profile')} "
            f"(切到账号对应 Clash 配置后再请求)",
        )

    env_problems = diagnose_clash_env(cfg, pol)
    # 出口检测前先拦明显坏掉的前置（进程/模式/配置）；路径是否进守卫由 preflight 专测
    hard = [
        p
        for p in env_problems
        if ("未运行" in p)
        or ("API 不可用" in p)
        or ("核心未就绪" in p)
        or ("模式=" in p)
        or ("配置不匹配" in p)
        or ("均未开启" in p)
    ]
    if hard:
        return False, "强制告警: " + "；".join(hard)

    try:
        clash_api(cfg, "/version")
    except Exception as e:
        return False, f"clash down: {e}"

    pass_port = int(cfg["PASS_PORT"])
    if not _port_up(pass_port):
        return False, f"pass socks 127.0.0.1:{pass_port} DOWN（当前 Clash 配置可能无 claude-pass listener）"

    proxy_name = pol.get("proxy_name") or cfg.get("PROXY_NAME") or "东京中转-彰化落地"
    try:
        name = urllib.parse.quote(str(proxy_name))
        delay = clash_api(
            cfg,
            f"/proxies/{name}/delay?url={urllib.parse.quote('https://www.gstatic.com/generate_204')}&timeout=5000",
            timeout=8,
        )
        if not isinstance(delay, dict) or not delay.get("delay"):
            return False, f"node delay fail: {delay}"
    except Exception as e:
        return False, f"node delay fail: {e}"

    if pol.get("check_dns", True) and not dns_config_ok():
        return False, "dns config not Claude/CHT"

    # 1) Cloudflare 出口
    try:
        cf_ip, cf_loc = _trace_ip_via_socks(
            cfg, "https://www.cloudflare.com/cdn-cgi/trace", timeout=8
        )
    except Exception as e:
        return False, f"cloudflare exit fail: {e}"
    if not cf_ip:
        return False, "cloudflare exit empty"

    # 2) Claude AI 出口
    try:
        claude_ip, claude_loc = _trace_ip_via_socks(
            cfg, "https://claude.ai/cdn-cgi/trace", timeout=8
        )
    except Exception as e:
        return False, f"claude exit fail: {e}"
    if not claude_ip:
        return False, "claude exit empty"

    # 3) DNS 路径出口（DoH/CF DNS 经同一 pass，出口须一致）
    try:
        dns_ip, dns_loc = _trace_ip_via_socks(
            cfg, "https://1.1.1.1/cdn-cgi/trace", timeout=8
        )
    except Exception as e:
        return False, f"dns path exit fail: {e}"
    if not dns_ip:
        return False, "dns path exit empty"

    # 4) WebRTC/UDP：跟随 CHECK_UDP / policy.check_udp（默认开）
    check_udp = pol.get("check_udp")
    if check_udp is None:
        check_udp = truthy(cfg.get("CHECK_UDP", "1"))
    else:
        check_udp = bool(check_udp)

    # UDP/STUN：仍检查，但失败只告警不硬拒。硬拒会在
    #「DNS/流量误走守卫 + STUN 超时」时形成死锁，拖垮整机联网。
    udp_ip = ""
    udp_soft_warn = ""
    if check_udp:
        stun_err: Exception | None = None
        for stun_host in ("stun.l.google.com", "stun.cloudflare.com"):
            try:
                udp_ip = stun_mapped_ip_via_socks5_udp(
                    "127.0.0.1", pass_port, stun_host=stun_host, timeout=3
                )
                stun_err = None
                break
            except Exception as e:
                stun_err = e
        if stun_err is not None or not udp_ip:
            # STUN 失败只告警：不因 UDP 探测超时硬拒 TCP（避免拖垮 Claude）
            udp_soft_warn = f"webrtc/udp stun soft-fail: {stun_err or 'empty'}"
            log(f"WARN {udp_soft_warn}")

    results = {
        "cloudflare": cf_ip,
        "claude": claude_ip,
        "dns": dns_ip,
    }
    if check_udp and udp_ip:
        results["udp"] = udp_ip

    if expect_ip:
        bad = [k for k, v in results.items() if v != expect_ip]
        if bad:
            detail = " ".join(f"{k}={results[k]}" for k in results)
            return False, f"exit mismatch want={expect_ip} bad={','.join(bad)} {detail}"
    else:
        # 无固定 IP：已启用的出口项须彼此一致，且国家符合
        ips = set(results.values())
        if len(ips) != 1:
            detail = " ".join(f"{k}={results[k]}" for k in results)
            return False, f"exit inconsistent {detail}"
        if expect_cc:
            loc = cf_loc or claude_loc or dns_loc
            if not loc:
                try:
                    loc = geo_country(cf_ip)
                except Exception as ge:
                    return False, f"geo failed: {ge}"
            if loc != expect_cc:
                return False, f"country={loc} want={expect_cc} ip={cf_ip}"
        elif not expect_cc:
            expect_cc = (cfg.get("EXPECTED_COUNTRY") or "TW").upper()
            loc = cf_loc or geo_country(cf_ip)
            if loc != expect_cc:
                return False, f"country={loc} want={expect_cc} ip={cf_ip}"

    if not check_udp:
        udp_part = "udp=skip"
    elif udp_ip:
        udp_part = f"udp={udp_ip}"
    else:
        udp_part = "udp=soft-fail"
    return True, (
        f"ok ip={cf_ip} cf={cf_ip} claude={claude_ip} dns={dns_ip} {udp_part} "
        f"loc={cf_loc or claude_loc or '-'} delay={delay.get('delay')}ms "
        f"profile={pol.get('profile_name')}"
    )


def _read_ok_cache(cache_key: str, ttl: float) -> tuple[bool, str] | None:
    """命中正缓存则返回 (True, detail)；否则 None。"""
    try:
        if not CACHE_FILE.exists():
            return None
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if (
            data.get("ok")
            and data.get("key") == cache_key
            and time.time() - float(data.get("ts", 0)) <= ttl
        ):
            return True, data.get("detail") or "cached"
    except Exception:
        return None
    return None


def _read_fail_cache(cache_key: str) -> tuple[bool, str] | None:
    item = _fail_cache.get(cache_key)
    if not item:
        return None
    ts, detail = item
    if time.time() - float(ts) > _FAIL_CACHE_SEC:
        _fail_cache.pop(cache_key, None)
        return None
    return False, detail or "cached-fail"


def _set_fail_cache(cache_key: str, detail: str) -> None:
    _fail_cache[cache_key] = (time.time(), detail)
    # 防止无限增长
    if len(_fail_cache) > 32:
        oldest = sorted(_fail_cache.items(), key=lambda kv: kv[1][0])
        for k, _ in oldest[: max(0, len(_fail_cache) - 16)]:
            _fail_cache.pop(k, None)


def ensure_ok(cfg: dict[str, str], *, dest_port: int | None = None) -> tuple[bool, str]:
    # env ENABLED 仍可作紧急总闸（与 policies.enabled 叠加）
    if not truthy(cfg.get("ENABLED", "1")):
        return True, "bypass:env ENABLED=0"

    pol = policy_mod.resolve_policy()
    if not pol.get("enforce"):
        return True, (
            f"bypass:mode={pol.get('mode')} account={pol.get('account_id') or pol.get('account') or '-'}"
            f" profile={pol.get('profile_name') or pol.get('profile_uid')}"
        )

    ttl = float(pol.get("cache_ttl_sec") or cfg.get("CACHE_TTL_SEC") or 15)
    # 按账号区域缓存；换账号 / 换期望国立即失效
    cache_key = (
        f"acct={pol.get('account_id') or '-'}:"
        f"expect={pol.get('expected_country')}:"
        f"ip={pol.get('expected_ip') or '-'}:"
        f"profile={pol.get('profile_uid')}"
    )

    # DNS(:53) 只跟随已有正缓存；绝不新开出口探测 / 不因失败缓存拒 DNS。
    # 否则 Clash 经守卫的 DNS 会在冷启动/超时窗口踩踏，污染 fail-cache，误伤 Claude CONNECT。
    if dest_port == 53:
        with _cache_cond:
            hit = _read_ok_cache(cache_key, max(ttl, _DNS_CACHE_GRACE_SEC))
            if hit is not None:
                return hit
        return True, "dns-skip-check"

    global _check_inflight
    with _cache_cond:
        hit = _read_ok_cache(cache_key, ttl)
        if hit is not None:
            return hit
        fail = _read_fail_cache(cache_key)
        if fail is not None:
            return fail
        # 单飞：并发连接共用一次探测，避免 curl 踩踏拖垮守卫
        while _check_inflight:
            _cache_cond.wait(timeout=12.0)
            hit = _read_ok_cache(cache_key, ttl)
            if hit is not None:
                return hit
            fail = _read_fail_cache(cache_key)
            if fail is not None:
                return fail
            if not _check_inflight:
                break
        _check_inflight = True

    try:
        ok, detail = run_inner_check(cfg, pol)
        if ok:
            detail = (
                f"{detail} account={pol.get('account_id') or '-'} "
                f"region={pol.get('region') or '-'} "
                f"expect={pol.get('expected_country') or '-'} "
                f"want_ip={pol.get('expected_ip') or '-'}"
            )
        with _cache_cond:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            if ok:
                _fail_cache.pop(cache_key, None)
                CACHE_FILE.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "ts": time.time(),
                            "detail": detail,
                            "key": cache_key,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            else:
                _set_fail_cache(cache_key, detail)
                if CACHE_FILE.exists():
                    try:
                        CACHE_FILE.unlink()
                    except OSError:
                        pass
    finally:
        with _cache_cond:
            _check_inflight = False
            _cache_cond.notify_all()

    notify_on = pol.get("notify", True) if "notify" in pol else truthy(cfg.get("NOTIFY", "1"))
    if not ok and notify_on:
        global _last_notify_fail
        now = time.time()
        if now - _last_notify_fail > 60:
            _last_notify_fail = now
            notify("Claude 出口守卫", detail[:120])
    return ok, detail


def _close_sock(s: socket.socket | None) -> None:
    if s is None:
        return
    try:
        s.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        s.close()
    except Exception:
        pass


def pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                break
            for s in r:
                other = b if s is a else a
                data = s.recv(65536)
                if not data:
                    return
                other.sendall(data)
    except Exception:
        pass
    finally:
        _close_sock(a)
        _close_sock(b)


def recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("eof")
        buf += chunk
    return buf


def handle_client(conn: socket.socket, cfg: dict[str, str]) -> None:
    """SOCKS CONNECT handler。未交给 pipe 的路径必须关闭 socket，否则 CLOSE_WAIT 堆积。"""
    upstream: socket.socket | None = None
    piped = False
    acquired = _conn_sem.acquire(blocking=False)
    if not acquired:
        # 过载：直接掐掉，避免再堆 CLOSE_WAIT / 拖死 accept
        _close_sock(conn)
        return
    try:
        conn.settimeout(30)
        data = recv_exact(conn, 2)
        if data[0] != 5:
            return
        nmethods = data[1]
        recv_exact(conn, nmethods)
        conn.sendall(b"\x05\x00")

        hdr = recv_exact(conn, 4)
        cmd, atyp = hdr[1], hdr[3]
        if cmd != 1:  # CONNECT only (TCP MVP)
            conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            return

        if atyp == 1:
            addr = socket.inet_ntoa(recv_exact(conn, 4))
        elif atyp == 3:
            ln = recv_exact(conn, 1)[0]
            addr = recv_exact(conn, ln).decode()
        elif atyp == 4:
            addr = socket.inet_ntop(socket.AF_INET6, recv_exact(conn, 16))
        else:
            conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        port = struct.unpack("!H", recv_exact(conn, 2))[0]
        note_ingress(addr, port)
        dest = f"{addr}:{port}"

        # 环境自测窗口：只打标证明「进了守卫」。
        # 绝不能在握手阶段因 HIT 就 close——否则会把真实 Claude 流量掐断。
        if in_preflight_window() and is_preflight_dest(addr):
            log(f"PREFLIGHT_HIT {dest}")

        ok, detail = ensure_ok(cfg, dest_port=port)
        pol = None
        try:
            pol = policy_mod.resolve_policy()
        except Exception:
            pol = {}
        if not ok:
            log(f"DENY {dest} {detail}")
            # :53 不刷 DENY 事件（与 ALLOW 一样降噪）
            if port != 53:
                emit_event("DENY", dest, detail, pol)
            try:
                conn.sendall(b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00")  # not allowed
            except Exception:
                pass
            return

        upstream = socks5_connect("127.0.0.1", int(cfg["PASS_PORT"]), addr, port, timeout=15)
        conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        # :53 DNS 不刷 events/日志（否则每分钟上百条，拖垮面板与探测）
        if port != 53:
            log(f"ALLOW {dest} {detail}")
            emit_event("ALLOW", dest, detail, pol)
        piped = True
        # 同步 pipe：两端关闭都在 pipe.finally；此处不再二次 close
        pipe(conn, upstream)
        conn = None
        upstream = None
    except Exception as e:
        log(f"ERR {e}")
    finally:
        if not piped:
            _close_sock(conn)
            _close_sock(upstream)
        _conn_sem.release()


class GuardServer:
    """可启停的 SOCKS 守卫（菜单栏同进程后台线程）。"""

    def __init__(self, cfg: dict[str, str] | None = None):
        self.cfg = cfg or load_env()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def listening(self) -> bool:
        """监听 socket 是否仍可用（休眠后 thread 可能还在但口已废）。"""
        sock = self._sock
        if sock is None or not self.running:
            return False
        try:
            sock.getsockname()
            return True
        except OSError:
            return False

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="claude-exit-guard", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self._thread = None
        self._sock = None

    def restart(self, cfg: dict[str, str] | None = None, timeout: float = 2.0) -> None:
        """热切换配置（如 GUARD_PORT）后重新监听。"""
        self.stop(timeout=timeout)
        self.cfg = cfg or load_env()
        self.start()

    def ensure_listening(self) -> bool:
        """若未监听则重启；供休眠唤醒/巡检调用。"""
        if self.listening():
            return True
        try:
            self.restart(self.cfg or load_env())
            # 等绑定完成
            for _ in range(20):
                if self.listening():
                    return True
                time.sleep(0.05)
        except Exception as e:
            log(f"ensure_listening failed: {e}")
        return self.listening()

    def _open_listen_sock(self, bind: str, port: int) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # 休眠唤醒后旧连接残留时，REUSEADDR 仍可能短暂 bind 失败，交给外层重试
        sock.bind((bind, port))
        sock.listen(128)
        sock.settimeout(0.5)
        return sock

    def _run(self) -> None:
        """接受循环；socket 因休眠/系统回收断开后自动重新 bind，直到 stop。"""
        while not self._stop.is_set():
            cfg = self.cfg
            bind = cfg.get("BIND", "127.0.0.1")
            port = int(cfg["GUARD_PORT"])
            sock = None
            try:
                # bind 重试：唤醒瞬间端口可能尚未释放
                last_err: Exception | None = None
                for attempt in range(30):
                    if self._stop.is_set():
                        return
                    try:
                        sock = self._open_listen_sock(bind, port)
                        last_err = None
                        break
                    except OSError as e:
                        last_err = e
                        time.sleep(0.2)
                if sock is None:
                    log(f"listen bind failed {bind}:{port}: {last_err}")
                    time.sleep(1.0)
                    continue
                self._sock = sock
                log(
                    f"listen {bind}:{port} pass={cfg['PASS_PORT']} "
                    f"enabled={cfg.get('ENABLED')} profile={cfg.get('PROFILE_UID')}"
                )
                while not self._stop.is_set():
                    try:
                        conn, _ = sock.accept()
                    except socket.timeout:
                        continue
                    except OSError as e:
                        # 休眠/网卡回收常见：重启监听循环
                        log(f"accept ended, will rebind: {e}")
                        break
                    threading.Thread(
                        target=handle_client, args=(conn, cfg), daemon=True
                    ).start()
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    if self._sock is sock:
                        self._sock = None
            if not self._stop.is_set():
                time.sleep(0.3)


def serve(cfg: dict[str, str]) -> None:
    """CLI 常驻：阻塞直到中断。"""
    server = GuardServer(cfg)
    server.start()
    try:
        while server.running:
            time.sleep(0.5)
    finally:
        server.stop()


def main() -> int:
    cfg = load_env()
    if "--check-once" in sys.argv:
        ok, detail = ensure_ok(cfg)
        print(("OK" if ok else "FAIL"), detail)
        return 0 if ok else 2
    if "--preflight" in sys.argv:
        pol = policy_mod.resolve_policy()
        ok, detail = run_preflight(cfg, pol)
        print(("OK" if ok else "FAIL"), detail)
        if not ok:
            force_alert(detail, throttle_sec=0)
            try:
                emit_event("DENY", "local:preflight", detail, pol)
            except Exception:
                pass
        return 0 if ok else 2
    try:
        serve(cfg)
    except KeyboardInterrupt:
        return 0
    except Exception:
        log(traceback.format_exc())
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

