"""Hardware / performance on the worker screen (TASK-070).

* app/hwinfo.py == nts-worker/nts_worker/hwinfo.py byte for byte.
* Collectors on fake /proc · /sys · cgroup trees: the company PC (Windows + Docker Desktop / WSL2, i7-10700 8 cores /
  16 threads, Docker VM 15.5 GB, container limit 10 GB, RAM type not visible → left out), the server (Oracle ARM
  Neoverse-N1, 4 cores, 23 GB, plain Docker), a Linux host whose DMI is readable (DDR5), dmidecode fallback,
  unreadable DMI → left out, a VM's DMI ("Other", no speed) → left out, Windows without Docker (WMI, fake PowerShell),
  nvidia-smi, CPU use from two cgroup cpu.stat samples.
* Server: hello / heartbeat keep only whitelisted hw / hw_live keys (long strings cut, junk dropped, no secrets),
  GET /api/workers returns them for remote and local workers, sentence speed from finished tts_tasks rows.
NOT covered: real hardware (real DMI tables, a real PowerShell / WMI, a real nvidia-smi, Docker Desktop itself)."""
from __future__ import annotations

import json
import struct
from pathlib import Path

from app import hwinfo
from app.api import hw_fields as HF
from app.storage.db import jdump, utcnow
from tests.test_worker_monitor import STATUS, _ago, _book, _from, _info, _post, _queue, remote  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
GB = 2**30


def tree(base: Path, files: dict) -> Path:
    for rel, content in files.items():
        p = base / rel.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)
    return base


def no_run(cmd, timeout=10.0):
    return None


def x86_cpuinfo(n=16, cores=8, model="Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz") -> str:
    return "\n".join(f"processor\t: {i}\nvendor_id\t: GenuineIntel\nmodel name\t: {model}\ncpu MHz\t\t: 2904.000\n"
                     f"physical id\t: 0\nsiblings\t: {n}\ncore id\t\t: {i % cores}\ncpu cores\t: {cores}\n"
                     f"flags\t\t: fpu sse4_2 avx avx2\n" for i in range(n))


def arm_cpuinfo(n=4) -> str:
    return "\n".join(f"processor\t: {i}\nBogoMIPS\t: 50.00\nFeatures\t: fp asimd evtstrm aes\nCPU implementer\t: 0x41\n"
                     f"CPU architecture: 8\nCPU variant\t: 0x3\nCPU part\t: 0xd0c\nCPU revision\t: 1\n" for i in range(n))


def meminfo(total_kb: int, avail_kb: int) -> str:
    return f"MemTotal:       {total_kb} kB\nMemFree:        1000 kB\nMemAvailable:   {avail_kb} kB\n"


def company_pc(base: Path) -> Path:
    """Docker Desktop (WSL2) container on Windows: i7-10700, VM 15.5 GB, WORKER_MEM_LIMIT=10g, /sys/firmware hidden."""
    return tree(base, {
        "/proc/cpuinfo": x86_cpuinfo(),
        "/proc/sys/kernel/osrelease": "5.15.167.4-microsoft-standard-WSL2",
        "/proc/version": "Linux version 5.15.167.4-microsoft-standard-WSL2 (root@x) #1 SMP",
        "/.dockerenv": "",
        "/etc/os-release": 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n',
        "/proc/meminfo": meminfo(int(15.5 * 2**20), 12 * 2**20),
        "/sys/fs/cgroup/memory.max": str(10 * GB),
        "/sys/fs/cgroup/memory.current": str(3 * GB),
        "/sys/fs/cgroup/cpu.max": "max 100000",
        "/sys/fs/cgroup/cpu.stat": "usage_usec 1000000\nuser_usec 900000\nsystem_usec 100000\n",
        "/proc/loadavg": "7.90 7.50 6.00 9/400 1234",
    })


def oracle_arm(base: Path) -> Path:
    return tree(base, {
        "/proc/cpuinfo": arm_cpuinfo(),
        "/proc/sys/kernel/osrelease": "5.15.0-1066-oracle",
        "/proc/1/cgroup": "0::/\n",
        "/.dockerenv": "",
        "/proc/meminfo": meminfo(23 * 2**20, 18 * 2**20),
        "/sys/fs/cgroup/memory.max": "max",
        "/sys/fs/cgroup/memory.current": str(GB),
    })


def dmi17(size_mb: int | None, mem_type: int, speed: int, configured: int, *, kb=False, ext=False) -> bytes:
    """A DMI type 17 structure (SMBIOS 3.x length 0x54) followed by its strings."""
    b = bytearray(0x54)
    b[0], b[1] = 17, 0x54
    if size_mb is None:
        size = 0
    elif ext:
        size = 0x7FFF
        struct.pack_into("<I", b, 0x1C, size_mb)
    elif kb:
        size = 0x8000 | (size_mb * 1024)
    else:
        size = size_mb
    struct.pack_into("<H", b, 0x0C, size)
    b[0x12] = mem_type
    struct.pack_into("<H", b, 0x15, speed)
    struct.pack_into("<H", b, 0x20, configured)
    return bytes(b) + b"DIMM 0\x00Samsung\x00\x00"


# --------------------------------------------------------------------------------------------- copies
def test_server_and_worker_copies_are_identical():
    assert (ROOT / "app/hwinfo.py").read_bytes() == (ROOT.parent / "nts-worker/nts_worker/hwinfo.py").read_bytes()


# -------------------------------------------------------------------------------------- company PC
def test_company_pc_docker_desktop_wsl2(tmp_path):
    root = company_pc(tmp_path)
    hw = hwinfo.static(root=root, system="Linux", run=no_run)
    cpu, os_, mem = hw["cpu"], hw["os"], hw["mem"]
    assert cpu["model"] == "Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz"
    assert cpu["cores"] == 8 and cpu["threads"] == 16 and cpu["base_mhz"] == 2900 and "avx2" in cpu["simd"]
    assert os_["kind"] == "docker_desktop_wsl2" and os_["container"] is True and os_["vm_memory"] is True
    assert os_["kernel"].endswith("WSL2") and os_["distro"].startswith("Debian")
    assert mem["total_mb"] == int(15.5 * 1024) and mem["limit_mb"] == 10 * 1024
    assert "ram" not in hw and "manual" not in hw          # not detectable in a container → not reported at all
    assert hw["gpu"]["nvidia"] == []
    # everything the collector produces passes the server whitelist (an empty GPU list is simply left out)
    assert HF.clean_static(hw) == {k: v for k, v in hw.items() if k != "gpu"}


def test_no_hand_typed_values(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_HW_MEMORY", "DDR4 2933MT/s 32GB")
    hw = hwinfo.static(root=company_pc(tmp_path), system="Linux", run=no_run)
    assert "ram" not in hw and "DDR4" not in json.dumps(hw)
    assert not (ROOT.parent / "nts-worker/.env.example").read_text(encoding="utf-8").count("WORKER_HW_")


# ---------------------------------------------------------------------------------------- server
def test_oracle_arm_server(tmp_path):
    hw = hwinfo.static(root=oracle_arm(tmp_path), system="Linux", run=no_run)
    assert hw["cpu"]["model"] == "ARM Neoverse-N1" and hw["cpu"]["cores"] == 4 and hw["cpu"]["threads"] == 4
    assert "asimd" in hw["cpu"]["simd"]
    assert hw["os"]["kind"] == "docker" and hw["os"]["vm_memory"] is False
    assert hw["mem"] == {"total_mb": 23 * 1024}              # memory.max "max": no container limit
    assert "ram" not in hw                                  # /sys/firmware is hidden in a container


def test_arm_names():
    assert hwinfo.arm_name("0x41", "0xd0c") == "ARM Neoverse-N1"
    assert hwinfo.arm_name("0xc0", "0xac3") == "Ampere AmpereOne"
    assert hwinfo.arm_name("0x41", "0xfff") == "ARM part 0xfff"      # unknown part: the raw value
    assert hwinfo.arm_name("0x99", "0x001") == "ARM implementer 0x99 part 0x001"


def test_plain_linux_and_wsl2_without_docker(tmp_path):
    base = tree(tmp_path / "a", {"/proc/cpuinfo": x86_cpuinfo(4, 4, "AMD Ryzen 5 5600X 6-Core Processor"),
                                 "/proc/sys/kernel/osrelease": "6.8.0-45-generic",
                                 "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq": "4650000"})
    hw = hwinfo.static(root=base, system="Linux", run=no_run)
    assert hw["os"]["kind"] == "linux" and hw["os"]["container"] is False and hw["cpu"]["max_mhz"] == 4650
    base = tree(tmp_path / "b", {"/proc/cpuinfo": x86_cpuinfo(),
                                 "/proc/sys/kernel/osrelease": "5.15.167.4-microsoft-standard-WSL2"})
    hw = hwinfo.static(root=base, system="Linux", run=no_run)
    assert hw["os"]["kind"] == "wsl2" and hw["os"]["vm_memory"] is True


# ------------------------------------------------------------------------------------------- DMI
def test_dmi_raw_entries_ddr5(tmp_path):
    base = tree(tmp_path, {"/proc/cpuinfo": x86_cpuinfo(), "/proc/sys/kernel/osrelease": "6.8.0-generic",
                           "/sys/firmware/dmi/entries/17-0/raw": dmi17(16384, 0x22, 5600, 5200),
                           "/sys/firmware/dmi/entries/17-1/raw": dmi17(None, 0x02, 0, 0),        # empty slot
                           "/sys/firmware/dmi/entries/17-2/raw": dmi17(16384, 0x22, 5600, 5200, ext=True)})
    hw = hwinfo.static(root=base, system="Linux", run=no_run)
    assert hw["ram"] == {"source": "dmi", "modules": 2, "type": "DDR5", "speed_mts": 5600, "configured_mts": 5200,
                         "total_mb": 32768}


def test_dmi_units_and_types():
    assert hwinfo.dmi_type17(dmi17(8192, 0x1A, 2933, 2933)) == {"size_mb": 8192, "type": "DDR4", "speed_mts": 2933,
                                                               "configured_mts": 2933}
    assert hwinfo.dmi_type17(dmi17(4, 0x18, 1600, 1333, kb=True))["size_mb"] == 4
    assert hwinfo.dmi_type17(dmi17(None, 0x1A, 0, 0)) is None
    assert hwinfo.dmi_type17(b"\x10\x05") is None


def test_unreadable_dmi_falls_back_to_dmidecode_then_unknown(tmp_path):
    base = tree(tmp_path, {"/proc/cpuinfo": x86_cpuinfo(), "/proc/sys/kernel/osrelease": "6.8.0-generic"})
    out = ("Handle 0x0040, DMI type 17, 92 bytes\nMemory Device\n\tSize: 16 GB\n\tType: DDR4\n\tSpeed: 3200 MT/s\n"
           "\tConfigured Memory Speed: 2933 MT/s\n\nHandle 0x0041, DMI type 17, 92 bytes\nMemory Device\n"
           "\tSize: No Module Installed\n\tType: Unknown\n\nHandle 0x0042, DMI type 17, 92 bytes\nMemory Device\n"
           "\tSize: 16384 MB\n\tType: DDR4\n\tSpeed: 3200 MT/s\n\tConfigured Memory Speed: 2933 MT/s\n")
    calls = []

    def run(cmd, timeout=10.0):
        calls.append(cmd)
        return out if cmd[0] == "dmidecode" else None
    hw = hwinfo.static(root=base, system="Linux", run=run)
    assert ["dmidecode", "-t", "17"] in calls
    assert hw["ram"] == {"source": "dmidecode", "modules": 2, "type": "DDR4", "speed_mts": 3200,
                         "configured_mts": 2933, "total_mb": 32768}
    raw = tmp_path / "sys/firmware/dmi/entries/17-0/raw"   # present but not readable (no root) → quietly skipped
    raw.parent.mkdir(parents=True)
    raw.write_bytes(dmi17(8192, 0x1A, 2933, 2933))
    raw.chmod(0)
    try:
        hw = hwinfo.static(root=base, system="Linux", run=no_run)
        assert hw.get("ram", {}).get("source") in (None, "dmi")  # "dmi" only when the tests run as root
    finally:
        raw.chmod(0o600)


def test_vm_dmi_without_type_or_speed_is_left_out(tmp_path):
    base = tree(tmp_path, {"/proc/cpuinfo": x86_cpuinfo(), "/proc/sys/kernel/osrelease": "6.8.0-generic",
                           "/sys/firmware/dmi/entries/17-0/raw": dmi17(8192, 0x07, 0, 0)})   # 0x07 = "RAM" (VM)
    assert "ram" not in hwinfo.static(root=base, system="Linux", run=no_run)


# -------------------------------------------------------------------------------- Windows (no Docker)
def test_windows_wmi(tmp_path):
    wmi = {"cpu": [{"Name": "Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz", "NumberOfCores": 8,
                    "NumberOfLogicalProcessors": 16, "MaxClockSpeed": 2904, "CurrentClockSpeed": 2904}],
           "mem": [{"SMBIOSMemoryType": 26, "Speed": 2933, "ConfiguredClockSpeed": 2933, "Capacity": 16 * GB},
                   {"SMBIOSMemoryType": 26, "Speed": 2933, "ConfiguredClockSpeed": 2933, "Capacity": 16 * GB}],
           "os": {"Caption": "Microsoft Windows 11 Pro", "Version": "10.0.22631"}}
    seen = []

    def run(cmd, timeout=10.0):
        seen.append(cmd)
        return json.dumps(wmi) if cmd[0] == "powershell" else None
    hw = hwinfo.static(root=tmp_path, system="Windows", run=run)
    assert any("Win32_PhysicalMemory" in " ".join(c) for c in seen)
    assert hw["cpu"]["model"].startswith("Intel(R) Core(TM) i7-10700") and hw["cpu"]["cores"] == 8
    assert hw["cpu"]["threads"] == 16 and hw["cpu"]["base_mhz"] == 2900
    assert hw["ram"] == {"source": "wmi", "modules": 2, "type": "DDR4", "speed_mts": 2933, "configured_mts": 2933,
                         "total_mb": 32768}
    assert hw["os"]["kind"] == "windows" and hw["os"]["vm_memory"] is False
    wmi["mem"] = {"SMBIOSMemoryType": 34, "Speed": 5600, "ConfiguredClockSpeed": 4800, "Capacity": 32 * GB}  # one
    hw = hwinfo.static(root=tmp_path, system="Windows", run=run)
    assert hw["ram"]["type"] == "DDR5" and hw["ram"]["configured_mts"] == 4800 and hw["ram"]["modules"] == 1


def test_broken_powershell_output_is_ignored(tmp_path):
    hw = hwinfo.static(root=tmp_path, system="Windows", run=lambda cmd, timeout=10.0: "not json")
    assert "ram" not in hw and "model" in hw["cpu"]


# ------------------------------------------------------------------------------------------- NVIDIA
SMI = "0, NVIDIA GeForce RTX 3060, 560.94, 37, 5000, 12288, 61\n"


def test_nvidia_static_and_live(tmp_path):
    run = lambda cmd, timeout=10.0: SMI if cmd[0] == "nvidia-smi" else None   # noqa: E731
    hw = hwinfo.static(root=company_pc(tmp_path), system="Linux", run=run,
                       gpus=[{"index": 0, "name": "NVIDIA GeForce RTX 3060", "total_mb": 12288, "free_mb": 7000,
                              "capability": "8.6", "bf16": True}], cuda_version="12.8")
    assert hw["gpu"] == {"nvidia": [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "total_mb": 12288,
                                     "capability": "8.6", "bf16": True}], "cuda": "12.8", "driver": "560.94"}
    hw = hwinfo.static(root=company_pc(tmp_path), system="Linux", run=run)   # torch not loaded: nvidia-smi
    assert hw["gpu"]["nvidia"] == [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "total_mb": 12288}]
    lv = hwinfo.Live(root=tmp_path, system="Linux", run=run, nvidia=True, clock=iter([0.0, 6.0]).__next__)
    assert lv.sample()["gpu"] == [{"index": 0, "util_pct": 37, "used_mb": 5000, "total_mb": 12288, "temp_c": 61}]


# ------------------------------------------------------------------------------------------------ live
def test_live_cpu_percent_from_cgroup_and_memory(tmp_path):
    root = company_pc(tmp_path)
    t = iter([100.0, 102.0, 110.0, 130.0])
    lv = hwinfo.Live(root=root, system="Linux", run=no_run, clock=lambda: next(t), cpus=8.0, nvidia=False)
    a = lv.sample()
    assert "cpu_pct" not in a and a["cpu_scope"] == "container" and a["load"] == [7.9, 7.5, 6.0]
    assert a["limit_mb"] == 10240 and a["used_mb"] == 3072 and a["avail_mb"] == 10240 - 3072
    assert a["total_mb"] == int(15.5 * 1024) and a["host_avail_mb"] == 12 * 1024
    assert a["cpu_mhz"] == 2904
    # 2 s later: reused (too close for a CPU percentage)
    (root / "sys/fs/cgroup/cpu.stat").write_text("usage_usec 9000000\n")
    assert lv.sample() is a
    # 10 s after the first: 8 CPU-seconds used in 10 s on 8 CPUs = 0.8 CPU = 10 %
    b = lv.sample()
    assert b["cpu_busy"] == 0.8 and b["cpu_pct"] == 10.0
    (root / "sys/fs/cgroup/cpu.stat").write_text("usage_usec 169000000\n")
    c = lv.sample()                                   # 160 CPU-s in 20 s = 8 CPUs busy = 100 %
    assert c["cpu_pct"] == 100.0 and c["cpu_busy"] == 8.0


def test_live_cpu_quota_and_v1_and_system(tmp_path):
    root = tree(tmp_path / "q", {"/sys/fs/cgroup/cpu.max": "400000 100000", "/sys/fs/cgroup/cpu.stat": "usage_usec 0\n"})
    assert hwinfo.Live(root=root, system="Linux", run=no_run, nvidia=False).cpus() == 4.0
    root = tree(tmp_path / "v1", {"/sys/fs/cgroup/cpuacct/cpuacct.usage": "5000000000"})
    assert hwinfo.Live(root=root, system="Linux", run=no_run, nvidia=False).cpu_seconds() == (5.0, "container")
    root = tree(tmp_path / "sys", {"/proc/stat": "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 1 2 3 4\n"})
    used, scope = hwinfo.Live(root=root, system="Linux", run=no_run, nvidia=False).cpu_seconds()
    assert scope == "system" and used > 0


def test_collectors_never_raise_on_an_empty_tree(tmp_path):
    hw = hwinfo.static(root=tmp_path, system="Linux", run=no_run)
    assert "ram" not in hw and hw["os"]["kind"] == "linux"
    assert isinstance(hwinfo.Live(root=tmp_path, system="Linux", run=no_run, nvidia=False).sample(), dict)


# --------------------------------------------------------------------------------- server whitelist
def test_whitelist_cuts_and_drops():
    bad = {"cpu": {"model": "x" * 500, "cores": "8", "threads": 16, "secret": "tok"}, "token": "abc",
           "os": {"kind": "docker", "container": "yes", "vm_memory": True},
           "ram": {"source": "dmi", "type": "DDR4 " + "y" * 400, "text": "typed"},
           "gpu": {"nvidia": [{"name": "g", "index": 0, "junk": 1}] * 20, "cuda": {"x": 1}},
           "manual": {"memory": "DDR4", "path": "/home/me/.ssh"}}
    out = HF.clean_static(bad)
    assert out["cpu"] == {"model": "x" * 80, "threads": 16} and "token" not in out
    assert out["os"] == {"kind": "docker", "vm_memory": True} and out["ram"] == {"source": "dmi", "type": "DDR4 " + "y" * 25}
    assert len(out["gpu"]["nvidia"]) == 8 and out["gpu"]["nvidia"][0] == {"name": "g", "index": 0}
    assert "cuda" not in out["gpu"] and "manual" not in out
    assert HF.clean_live({"cpu_pct": 12.5, "load": [1, "x", 2], "gpu": "no", "note": "z"}) == {
        "cpu_pct": 12.5, "load": [1, 2]}
    assert HF.clean_static("text") is None and HF.clean_live(None) is None


def _hw_company(tmp_path) -> dict:
    hw = hwinfo.static(root=company_pc(tmp_path), system="Linux",
                       run=no_run)
    hw["cpu"].update(use_threads=8, use_threads_set=8)
    return hw


def test_hello_heartbeat_store_hw_and_workers_api_returns_it(ctx, remote, engine, tmp_path):
    hw = _hw_company(tmp_path)
    a = _from("203.0.113.7")
    _post(a, "hello", {"worker_id": "office", "protocol": 2,
                       "status": {**STATUS, "name": "office-pc", "hw": {**hw, "token": remote.worker_token,
                                                                         "cpu": {**hw["cpu"], "x": "y" * 999}}}})
    i = _info(ctx, "office")
    assert i["hw"]["cpu"]["cores"] == 8 and "token" not in i["hw"] and "x" not in i["hw"]["cpu"]
    assert remote.worker_token not in json.dumps(i)
    live = {"cpu_pct": 93.5, "cpu_busy": 7.48, "cpu_scope": "container", "cpu_avail": 8, "load": [7.9, 7.5, 6.0],
            "avail_mb": 7000, "used_mb": 3240, "limit_mb": 10240, "total_mb": 15872, "host_avail_mb": 11000}
    _post(a, "heartbeat", {"worker_id": "office", "tasks": [], "status": {"hw_live": {**live, "note": "z" * 99}}})
    i = _info(ctx, "office")
    assert i["hw_live"] == live and i["hw"]["cpu"]["cores"] == 8        # hello's fixed facts are kept
    engine.heartbeat(engine._worker_info())                               # local worker of this server
    d = a.get("/api/workers").json()
    w = next(x for x in d["workers"] if x["worker_id"] == "office")
    assert "ram" not in w["hw"] and w["hw"]["os"]["kind"] == "docker_desktop_wsl2"
    assert w["hw_live"]["cpu_pct"] == 93.5 and w["speed"] is None
    loc = next(x for x in d["workers"] if x["kind"] != "remote")
    assert loc["hw"]["cpu"]["threads"] and loc["hw"]["os"]["kind"] and "avail_mb" in loc["hw_live"]
    assert loc["speed"] is None


def test_sentence_speed_from_finished_tasks(ctx, remote):
    _book(ctx)
    ids = _queue(ctx, 25)
    a = _from("203.0.113.7")
    _post(a, "hello", {"worker_id": "office", "protocol": 2, "status": {**STATUS, "rtf": 7.6}})
    sr = 24000
    with ctx.db.tx():
        for n, tid in enumerate(ids):
            old = n >= 22                                               # 3 tasks finished two hours ago
            # 1 sentence of 3 s audio in 22.8 s (RTF 7.6); the old ones were slower (RTF 10)
            meta = {"lengths": [3 * sr], "sample_rate": sr, "wall_ms": 30000 if old else 22800, "worker_id": "office"}
            ctx.db.execute("UPDATE tts_tasks SET state='done', worker_id='office', done_at=?, result_meta=? WHERE id=?",
                           (_ago(7200 + n if old else 60 + n), jdump(meta), tid))
    w = next(x for x in a.get("/api/workers").json()["workers"] if x["worker_id"] == "office")
    sp = w["speed"]
    assert sp["recent_tasks"] == 20 and sp["recent_sentences"] == 20          # newest 20 only
    assert sp["ms_per_sentence"] == 22800 and sp["rtf_recent"] == 7.6 and sp["audio_s_per_sentence"] == 3.0
    assert sp["sentences_per_h"] == round(3_600_000 / 22800) and sp["audio_min_per_h"] == round(60 / 7.6, 1)
    assert sp["last_hour_sentences"] == 22 and sp["last_hour_audio_s"] == 66 and sp["last_hour_busy_s"] == 502
    assert w["rtf"] == 7.6
