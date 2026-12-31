"""Early AMD ROCm GPU selection and .env preloading before PyTorch initializes HIP.

This module intentionally uses only the Python standard library (plus optional
``python-dotenv``) and must NEVER import ``torch`` or ``manga_translator.utils``
at top level, because ``HIP_VISIBLE_DEVICES`` must be configured before PyTorch
loads and initializes the HIP runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Collection, Optional, Sequence, Union


GPU_VISIBLE_DEVICES_ENV_VARS = (
    "HIP_VISIBLE_DEVICES",
    "ROCR_VISIBLE_DEVICES",
    "CUDA_VISIBLE_DEVICES",
)

MIOPEN_CACHE_ENV_VARS = (
    "MIOPEN_USER_DB_PATH",
    "MIOPEN_CUSTOM_CACHE_DIR",
)

EARLY_ROCM_ENV_VARS = (
    *GPU_VISIBLE_DEVICES_ENV_VARS,
    "TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL",
    "MIOPEN_FIND_MODE",
    "MIOPEN_LOG_LEVEL",
    *MIOPEN_CACHE_ENV_VARS,
)

DEFAULT_ROCM_RUNTIME_ENV = {
    "TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL": "1",
    "MIOPEN_FIND_MODE": "FAST",
    "MIOPEN_LOG_LEVEL": "3",
}

ROCM_SDK_DEVICE_PREFIX = "rocm-sdk-device-"
ROCM_FALLBACK_DEVICE_PREFIXES = (
    "amd-torch-device-",
    "amd-torchvision-device-",
)

# AMD integrated GPU / APU GCN/RDNA targets where a discrete AMD GPU should be preferred
# when both are present in the same machine (e.g. Ryzen 7000/9000 gfx1036 + RX 7900 XT).
KNOWN_AMD_IGPU_ARCHS = frozenset({
    "gfx902",
    "gfx90c",
    "gfx1033",
    "gfx1035",
    "gfx1036",
    "gfx1103",
    "gfx1150",
    "gfx1151",
    "gfx1152",
    "gfx1153",
})

_AMD_PCI_VENDOR_ID = 0x1002
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
_CHIP_ARCH_RE = re.compile(r"^gfx[0-9a-f]+$")
_HIP_VERSION_RE = re.compile(r"""^\s*hip(?:\s*:[^=]+)?\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_GENERIC_RADEON_IGPU_NAMES = frozenset({
    "amd radeon(tm) graphics",
    "amd radeon graphics",
    "radeon(tm) graphics",
    "radeon graphics",
})

_PROBE_SUBPROCESS_ENV = "_MT_ROCM_PROBE_SUBPROCESS"
_PROBE_MARKER = "__MT_ROCM_DEVICES__="
_PROBE_CODE = f"""
import json
import torch

if not (getattr(torch.version, "hip", None) and torch.cuda.is_available()):
    print("\\n" + {_PROBE_MARKER!r} + "[]")
    raise SystemExit(0)

devices = []
for idx in range(torch.cuda.device_count()):
    try:
        props = torch.cuda.get_device_properties(idx)
        devices.append({{
            "index": idx,
            "name": str(getattr(props, "name", "") or ""),
            "arch": str(getattr(props, "gcnArchName", "") or ""),
            "is_integrated": bool(getattr(props, "is_integrated", 0)),
            "multi_processor_count": int(getattr(props, "multi_processor_count", 0) or 0),
            "total_memory": int(getattr(props, "total_memory", 0) or 0),
        }})
    except Exception:
        devices.append({{
            "index": idx,
            "name": "",
            "arch": "",
            "is_integrated": True,
            "multi_processor_count": 0,
            "total_memory": 0,
        }})
print("\\n" + {_PROBE_MARKER!r} + json.dumps(devices, ensure_ascii=True))
""".strip()

_CONFIGURED = False


@dataclass(frozen=True)
class RocmDeviceInfo:
    index: int
    name: str
    arch: str = ""
    is_integrated: bool = False
    multi_processor_count: int = 0
    total_memory: int = 0


def normalize_rocm_gfx_arch(raw_arch: Optional[str]) -> Optional[str]:
    """Normalize a gcnArchName like 'gfx1100:xnack-' to 'gfx1100'."""
    base = (raw_arch or "").strip().lower().split(":", 1)[0]
    return base if re.fullmatch(r"gfx[0-9a-z]+", base) else None


def _get_default_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _get_default_dotenv_path() -> Optional[str]:
    configured = os.environ.get("MANGA_TRANSLATOR_ENV_PATH", "").strip()
    if configured:
        return configured
    return os.path.join(_get_default_app_dir(), ".env")


def _is_pure_ascii_path(path: Optional[str]) -> bool:
    return bool(path) and path.isascii()


def _windows_profile_has_non_ascii() -> bool:
    checked = [
        val.strip()
        for key in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME")
        if (val := os.environ.get(key)) and val.strip()
    ]
    if not checked:
        try:
            home = os.path.expanduser("~")
            if home:
                checked.append(home)
        except Exception:
            pass
    return any(not _is_pure_ascii_path(p) for p in checked)


def configure_windows_miopen_ascii_cache(
    *,
    app_dir: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """Redirect MIOpen FindDB/kernel cache to a pure-ASCII folder on non-ASCII Windows profiles.

    On Windows, MIOpen's default user cache under ``%USERPROFILE%`` silently fails to
    open/write SQLite DBs when the username contains non-ASCII characters (e.g. Chinese),
    forcing full kernel recompilation on every launch. Respects explicit user overrides.
    """
    if sys.platform != "win32":
        return None

    need_user_db = not (os.environ.get("MIOPEN_USER_DB_PATH") or "").strip()
    need_custom_cache = not (os.environ.get("MIOPEN_CUSTOM_CACHE_DIR") or "").strip()
    if not need_user_db and not need_custom_cache:
        return None

    if not _windows_profile_has_non_ascii():
        return None

    candidates: list[str] = []
    resolved_app_dir = app_dir or _get_default_app_dir()
    if resolved_app_dir:
        candidates.append(os.path.join(resolved_app_dir, "logs", "miopen_cache"))
    for env_key, subpath in (
        ("PUBLIC", ("manga-translator-ui", "miopen_cache")),
        ("ProgramData", ("manga-translator-ui", "miopen_cache")),
    ):
        root = (os.environ.get(env_key) or "").strip()
        if root:
            candidates.append(os.path.join(root, *subpath))
    sys_drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/")
    if sys_drive:
        candidates.append(os.path.join(sys_drive + os.sep, "miopen_cache"))

    for raw_base in candidates:
        abs_base = os.path.abspath(raw_base)
        if not _is_pure_ascii_path(abs_base):
            continue
        db_dir = os.path.join(abs_base, "db")
        cache_dir = os.path.join(abs_base, "cache")
        try:
            probe_dirs: list[str] = []
            if need_user_db:
                os.makedirs(db_dir, exist_ok=True)
                probe_dirs.append(db_dir)
            if need_custom_cache:
                os.makedirs(cache_dir, exist_ok=True)
                probe_dirs.append(cache_dir)
            for probe_dir in probe_dirs:
                with tempfile.NamedTemporaryFile(
                    dir=probe_dir, prefix=".miopen_probe_", delete=True
                ):
                    pass
        except OSError:
            continue

        applied: dict[str, str] = {}
        if need_user_db:
            os.environ["MIOPEN_USER_DB_PATH"] = db_dir
            applied["MIOPEN_USER_DB_PATH"] = db_dir
        if need_custom_cache:
            os.environ["MIOPEN_CUSTOM_CACHE_DIR"] = cache_dir
            applied["MIOPEN_CUSTOM_CACHE_DIR"] = cache_dir
        if applied and sys.stderr is not None:
            print(
                f"[INFO] Non-ASCII Windows profile detected; redirected MIOpen cache to {abs_base}",
                file=sys.stderr,
            )
        return applied

    return None


def preload_early_gpu_env_from_dotenv(env_path: Optional[str] = None) -> dict[str, str]:
    """Preload ROCm / GPU visibility env vars from .env before PyTorch loads.

    Existing process environment variables always take precedence (override=False).
    Empty values in .env are ignored so blank entries do not accidentally hide all GPUs.
    """
    target_path = env_path or _get_default_dotenv_path()
    if not target_path or not os.path.isfile(target_path):
        return {}

    try:
        from dotenv import dotenv_values
    except Exception:
        return {}

    try:
        raw_values = dotenv_values(target_path, encoding="utf-8-sig")
    except Exception:
        return {}

    loaded: dict[str, str] = {}
    for key in EARLY_ROCM_ENV_VARS:
        if key in os.environ:
            continue
        raw_val = raw_values.get(key)
        if raw_val is None:
            continue
        val = str(raw_val).strip()
        if not val:
            continue
        os.environ[key] = val
        loaded[key] = val
    return loaded


def load_guarded_dotenv(
    dotenv_path: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    override: bool = True,
) -> bool:
    """Load a .env file while protecting GPU visibility and ROCm runtime env vars.

    - Already-set ``GPU_VISIBLE_DEVICES_ENV_VARS`` (from shell, Win-Start.bat, or
      auto-selection) are never overwritten by later ``override=True`` reloads.
    - Blank values in ``.env`` for ``EARLY_ROCM_ENV_VARS`` are never applied, so
      ``HIP_VISIBLE_DEVICES=`` or ``CUDA_VISIBLE_DEVICES=`` cannot hide GPUs or
      revert ROCm runtime defaults.
    """
    try:
        from dotenv import load_dotenv
    except Exception:
        return False

    prev_gpu_visible = {
        key: os.environ[key]
        for key in GPU_VISIBLE_DEVICES_ENV_VARS
        if key in os.environ
    }
    prev_early_rocm = {
        key: os.environ[key]
        for key in EARLY_ROCM_ENV_VARS
        if key in os.environ
    }

    selected_path = dotenv_path or os.environ.get("MANGA_TRANSLATOR_ENV_PATH")
    if selected_path:
        loaded = bool(load_dotenv(selected_path, override=override, encoding="utf-8-sig"))
    else:
        loaded = bool(load_dotenv(override=override, encoding="utf-8-sig"))

    for key in GPU_VISIBLE_DEVICES_ENV_VARS:
        if key in prev_gpu_visible:
            os.environ[key] = prev_gpu_visible[key]
        elif key in os.environ and not os.environ[key].strip():
            os.environ.pop(key, None)

    for key in EARLY_ROCM_ENV_VARS:
        if key in GPU_VISIBLE_DEVICES_ENV_VARS:
            continue
        if key in os.environ and not os.environ[key].strip():
            if key in prev_early_rocm:
                os.environ[key] = prev_early_rocm[key]
            else:
                os.environ.pop(key, None)

    return loaded


def is_rocm_environment() -> bool:
    """Detect whether this Python environment has ROCm PyTorch without importing torch."""
    try:
        torch_version = (importlib.metadata.version("torch") or "").strip().lower()
    except importlib.metadata.PackageNotFoundError:
        torch_version = ""
    except Exception:
        torch_version = ""

    if torch_version:
        if "rocm" in torch_version:
            return True
        if "+cu" in torch_version or "+cpu" in torch_version:
            return False

    try:
        spec = importlib.util.find_spec("torch")
        if spec and spec.origin:
            version_py = Path(spec.origin).with_name("version.py")
            if version_py.is_file():
                text = version_py.read_text(encoding="utf-8", errors="ignore")
                if _HIP_VERSION_RE.search(text):
                    return True
                return False
    except Exception:
        pass

    try:
        return importlib.util.find_spec("_rocm_sdk_core") is not None
    except Exception:
        return False


def get_installed_rocm_chip_archs() -> frozenset[str]:
    """Return installed single-chip ROCm gfx targets (e.g. {'gfx1100'}), excluding family tags.

    Returns an empty frozenset on monolithic ROCm installs (e.g. Linux wheels) where
    split ``rocm-sdk-device-*`` / ``amd-torch-device-*`` packages are not used.
    """
    sdk_chips: set[str] = set()
    fallback_chips: set[str] = set()
    try:
        for dist in importlib.metadata.distributions():
            meta = getattr(dist, "metadata", None)
            if meta is None:
                continue
            raw_name = (meta.get("Name") or "").strip().lower().replace("_", "-")
            if not raw_name:
                continue
            if raw_name.startswith(ROCM_SDK_DEVICE_PREFIX):
                tag = raw_name[len(ROCM_SDK_DEVICE_PREFIX):]
                if _CHIP_ARCH_RE.fullmatch(tag):
                    sdk_chips.add(tag)
                continue
            for prefix in ROCM_FALLBACK_DEVICE_PREFIXES:
                if raw_name.startswith(prefix):
                    tag = raw_name[len(prefix):]
                    if _CHIP_ARCH_RE.fullmatch(tag):
                        fallback_chips.add(tag)
                    break
    except Exception:
        return frozenset()

    return frozenset(sdk_chips or fallback_chips)


def _count_windows_amd_gpus() -> Optional[int]:
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class LUID(ctypes.Structure):
            _fields_ = [
                ("LowPart", wintypes.DWORD),
                ("HighPart", wintypes.LONG),
            ]

        class DXGI_ADAPTER_DESC1(ctypes.Structure):
            _fields_ = [
                ("Description", wintypes.WCHAR * 128),
                ("VendorId", wintypes.UINT),
                ("DeviceId", wintypes.UINT),
                ("SubSysId", wintypes.UINT),
                ("Revision", wintypes.UINT),
                ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t),
                ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", LUID),
                ("Flags", wintypes.UINT),
            ]

        iid_factory1 = GUID(
            0x770AAE78,
            0xF26F,
            0x4DBA,
            (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
        )

        dxgi = ctypes.WinDLL("dxgi.dll")
        dxgi.CreateDXGIFactory1.argtypes = [
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long

        factory = ctypes.c_void_p()
        hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid_factory1), ctypes.byref(factory))
        if hr < 0 or not factory.value:
            return None

        vtable = ctypes.cast(
            factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        enum_adapters1 = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
        )(vtable[12])
        release_factory = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])

        seen_luids: set[tuple[int, int]] = set()
        fallback_count = 0
        try:
            idx = 0
            while True:
                adapter = ctypes.c_void_p()
                hr_adapter = enum_adapters1(factory, idx, ctypes.byref(adapter))
                if hr_adapter < 0 or not adapter.value:
                    break
                avt = ctypes.cast(
                    adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
                ).contents
                get_desc1 = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(DXGI_ADAPTER_DESC1)
                )(avt[10])
                release_adapter = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(avt[2])
                try:
                    desc = DXGI_ADAPTER_DESC1()
                    if get_desc1(adapter, ctypes.byref(desc)) >= 0:
                        is_software = bool(desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE)
                        if not is_software and desc.VendorId == _AMD_PCI_VENDOR_ID:
                            luid = (int(desc.AdapterLuid.HighPart), int(desc.AdapterLuid.LowPart))
                            if luid != (0, 0):
                                seen_luids.add(luid)
                            else:
                                fallback_count += 1
                finally:
                    release_adapter(adapter)
                idx += 1
        finally:
            release_factory(factory)

        return len(seen_luids) + fallback_count
    except Exception:
        return None


def _count_linux_amd_gpus() -> Optional[int]:
    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return None
    seen_devices: set[str] = set()
    try:
        for entry in drm_root.iterdir():
            if not re.fullmatch(r"(?:card|renderD)\d+", entry.name):
                continue
            device_dir = entry / "device"
            vendor_file = device_dir / "vendor"
            if not vendor_file.is_file():
                continue
            vendor = vendor_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
            if vendor == "0x1002":
                try:
                    canonical = str(device_dir.resolve())
                except Exception:
                    canonical = entry.name
                seen_devices.add(canonical)
    except Exception:
        return None
    return len(seen_devices)


def count_system_amd_gpus() -> Optional[int]:
    """Fast OS-level count of hardware AMD GPUs (no PyTorch/HIP initialization)."""
    if sys.platform == "win32":
        return _count_windows_amd_gpus()
    if sys.platform.startswith("linux"):
        return _count_linux_amd_gpus()
    return 0


def is_likely_amd_igpu(device: RocmDeviceInfo) -> bool:
    """Return True if the ROCm device is an integrated AMD GPU / APU."""
    if device.is_integrated:
        return True
    arch = normalize_rocm_gfx_arch(device.arch)
    if arch and arch in KNOWN_AMD_IGPU_ARCHS:
        return True
    normalized_name = " ".join((device.name or "").strip().lower().split())
    return normalized_name in _GENERIC_RADEON_IGPU_NAMES


def select_preferred_rocm_device(
    devices: Sequence[RocmDeviceInfo],
    installed_chip_archs: Collection[str] = (),
) -> Optional[RocmDeviceInfo]:
    """Pick the preferred ROCm GPU among multiple visible AMD devices.

    Priority:
      1. Architecture covered by installed ROCm device packages (when split packages exist)
      2. Discrete AMD GPU over integrated AMD iGPU/APU
      3. Higher compute unit count (multi_processor_count)
      4. Larger reported memory (total_memory)
      5. Lower original HIP device index (preserve device 0 on ties)
    """
    if not devices:
        return None

    normalized_installed = frozenset(
        arch
        for raw in installed_chip_archs
        if (arch := normalize_rocm_gfx_arch(raw))
    )

    def _rank_key(dev: RocmDeviceInfo) -> tuple[int, int, int, int, int]:
        arch = normalize_rocm_gfx_arch(dev.arch)
        arch_supported = (
            1 if (not normalized_installed or (arch in normalized_installed)) else 0
        )
        is_discrete = 0 if is_likely_amd_igpu(dev) else 1
        return (
            arch_supported,
            is_discrete,
            int(dev.multi_processor_count),
            int(dev.total_memory),
            -int(dev.index),
        )

    return max(devices, key=_rank_key)


def probe_rocm_devices(timeout: float = 20.0) -> list[RocmDeviceInfo]:
    """Enumerate HIP devices in an isolated subprocess without initializing HIP in parent."""
    if getattr(sys, "frozen", False):
        return []
    if os.environ.get(_PROBE_SUBPROCESS_ENV) == "1":
        return []

    probe_env = os.environ.copy()
    probe_env[_PROBE_SUBPROCESS_ENV] = "1"
    for var in GPU_VISIBLE_DEVICES_ENV_VARS:
        probe_env.pop(var, None)

    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "encoding": "utf-8",
        "errors": "ignore",
        "env": probe_env,
    }
    if sys.platform == "win32":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window

    try:
        result = subprocess.run([sys.executable, "-c", _PROBE_CODE], **kwargs)
    except Exception:
        return []

    if result.returncode != 0:
        return []

    payload = None
    for line in result.stdout.splitlines():
        if _PROBE_MARKER in line:
            payload = line.split(_PROBE_MARKER, 1)[1]
    if not payload:
        return []

    try:
        raw_devices = json.loads(payload)
    except Exception:
        return []
    if not isinstance(raw_devices, list):
        return []

    devices: list[RocmDeviceInfo] = []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        try:
            devices.append(
                RocmDeviceInfo(
                    index=int(item["index"]),
                    name=str(item.get("name") or ""),
                    arch=normalize_rocm_gfx_arch(item.get("arch")) or "",
                    is_integrated=bool(item.get("is_integrated", False)),
                    multi_processor_count=int(item.get("multi_processor_count") or 0),
                    total_memory=int(item.get("total_memory") or 0),
                )
            )
        except Exception:
            continue
    return devices


def configure_rocm_environment(
    *,
    force: bool = False,
    env_path: Optional[str] = None,
) -> Optional[RocmDeviceInfo]:
    """Configure ROCm runtime env vars and prefer a discrete AMD GPU on dual-AMD hosts.

    Must be called before ``import torch``. Safe and near-zero-cost on NVIDIA, CPU,
    macOS, and single-AMD-GPU hosts.
    """
    global _CONFIGURED
    if os.environ.get(_PROBE_SUBPROCESS_ENV) == "1":
        return None
    if _CONFIGURED and not force:
        return None
    _CONFIGURED = True

    preload_early_gpu_env_from_dotenv(env_path=env_path)
    for key, default_val in DEFAULT_ROCM_RUNTIME_ENV.items():
        os.environ.setdefault(key, default_val)

    if not is_rocm_environment():
        return None

    configure_windows_miopen_ascii_cache()

    # Respect explicit user override from shell, Win-Start.bat, or .env.
    if any(var in os.environ for var in GPU_VISIBLE_DEVICES_ENV_VARS):
        return None

    amd_gpu_count = count_system_amd_gpus()
    # Only fast-skip when OS explicitly confirms exactly 1 AMD GPU; if 0 (e.g. headless
    # Docker/WSL2/Session-0) or None, fall through to HIP probe since ROCm is installed.
    if amd_gpu_count == 1:
        return None

    devices = probe_rocm_devices()
    if len(devices) < 2:
        return None

    installed_archs = get_installed_rocm_chip_archs()
    preferred = select_preferred_rocm_device(devices, installed_archs)
    if preferred is None or preferred.index == 0:
        return None

    os.environ["HIP_VISIBLE_DEVICES"] = str(preferred.index)
    default_dev = next((d for d in devices if d.index == 0), devices[0])
    if sys.stderr is not None:
        print(
            f"[INFO] ROCm multi-GPU detected: auto-selected GPU #{preferred.index} "
            f"({preferred.name or 'AMD GPU'}, {preferred.arch or 'unknown'}) over "
            f"GPU #{default_dev.index} ({default_dev.name or 'AMD GPU'}, {default_dev.arch or 'unknown'}). "
            f"Set HIP_VISIBLE_DEVICES to override.",
            file=sys.stderr,
        )
    return preferred
