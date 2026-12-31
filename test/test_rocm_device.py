import _bootstrap  # noqa: F401

import importlib.metadata
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from manga_translator import rocm_device


def _clear_rocm_env(monkeypatch):
    monkeypatch.setattr(rocm_device, "_CONFIGURED", False)
    for key in (
        *rocm_device.EARLY_ROCM_ENV_VARS,
        rocm_device._PROBE_SUBPROCESS_ENV,
        "MANGA_TRANSLATOR_ENV_PATH",
    ):
        # Set before del so pytest records teardown undo even when key was initially absent.
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)


def test_import_manga_translator_does_not_import_torch():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, manga_translator; "
                "print('torch_loaded=' + str('torch' in sys.modules))"
            ),
        ],
        cwd=_bootstrap.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "torch_loaded=False" in result.stdout


def test_select_preferred_picks_7900xt_over_gfx1036_igpu():
    devices = [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon(TM) Graphics",
            arch="gfx1036",
            is_integrated=True,
            multi_processor_count=1,
            total_memory=12483 * 1024 * 1024,
        ),
        rocm_device.RocmDeviceInfo(
            index=1,
            name="AMD Radeon RX 7900 XT",
            arch="gfx1100",
            is_integrated=False,
            multi_processor_count=42,
            total_memory=20464 * 1024 * 1024,
        ),
    ]
    preferred = rocm_device.select_preferred_rocm_device(devices, installed_chip_archs={"gfx1100"})
    assert preferred is not None
    assert preferred.index == 1
    assert preferred.arch == "gfx1100"


def test_select_preferred_not_fooled_by_larger_igpu_shared_memory():
    # 64GB RAM host where Ryzen 7000 iGPU reports 32GB shared memory > 8GB RX 7600 VRAM
    devices = [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon(TM) Graphics",
            arch="gfx1036",
            is_integrated=False,  # Even if driver misreports is_integrated=0
            multi_processor_count=1,
            total_memory=32768 * 1024 * 1024,
        ),
        rocm_device.RocmDeviceInfo(
            index=1,
            name="AMD Radeon RX 7600",
            arch="gfx1102",
            is_integrated=False,
            multi_processor_count=16,
            total_memory=8192 * 1024 * 1024,
        ),
    ]
    # Monolithic Linux ROCm (no split packages) should STILL pick the discrete GPU
    preferred = rocm_device.select_preferred_rocm_device(devices, installed_chip_archs=())
    assert preferred is not None
    assert preferred.index == 1


def test_select_preferred_discrete_beats_supported_igpu_when_both_installed():
    devices = [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon 780M Graphics",
            arch="gfx1103",
            is_integrated=True,
            multi_processor_count=6,
            total_memory=16384 * 1024 * 1024,
        ),
        rocm_device.RocmDeviceInfo(
            index=1,
            name="AMD Radeon RX 7600S",
            arch="gfx1102",
            is_integrated=False,
            multi_processor_count=14,
            total_memory=8192 * 1024 * 1024,
        ),
    ]
    preferred = rocm_device.select_preferred_rocm_device(
        devices, installed_chip_archs={"gfx1102", "gfx1103"}
    )
    assert preferred is not None
    assert preferred.index == 1


def test_select_preferred_respects_installed_arch_over_missing_tensile_arch():
    devices = [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon 780M Graphics",
            arch="gfx1103",
            is_integrated=True,
            multi_processor_count=6,
            total_memory=16384 * 1024 * 1024,
        ),
        rocm_device.RocmDeviceInfo(
            index=1,
            name="AMD Radeon RX 7600S",
            arch="gfx1102",
            is_integrated=False,
            multi_processor_count=14,
            total_memory=8192 * 1024 * 1024,
        ),
    ]
    preferred = rocm_device.select_preferred_rocm_device(
        devices, installed_chip_archs={"gfx1103"}
    )
    assert preferred is not None
    assert preferred.index == 0


def test_select_preferred_keeps_device_zero_on_identical_dual_dgpus():
    devices = [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon RX 7900 XT",
            arch="gfx1100",
            is_integrated=False,
            multi_processor_count=42,
            total_memory=20464 * 1024 * 1024,
        ),
        rocm_device.RocmDeviceInfo(
            index=1,
            name="AMD Radeon RX 7900 XT",
            arch="gfx1100",
            is_integrated=False,
            multi_processor_count=42,
            total_memory=20464 * 1024 * 1024,
        ),
    ]
    preferred = rocm_device.select_preferred_rocm_device(devices, installed_chip_archs={"gfx1100"})
    assert preferred is not None
    assert preferred.index == 0


def test_get_installed_rocm_chip_archs_excludes_family_tags(monkeypatch):
    fake_dists = [
        SimpleNamespace(metadata=None),
        SimpleNamespace(metadata={"Name": "rocm-sdk-device-gfx1100"}),
        SimpleNamespace(metadata={"Name": "rocm_sdk_device_gfx110x"}),
        SimpleNamespace(metadata={"Name": "rocm-sdk-device-gfx12-0"}),
        SimpleNamespace(metadata={"Name": "rocm-sdk-device-gfx90a"}),
        SimpleNamespace(metadata={"Name": "amd-torch-device-gfx1102"}),
        SimpleNamespace(metadata={"Name": "torch"}),
    ]
    monkeypatch.setattr(importlib.metadata, "distributions", lambda: fake_dists)
    # rocm-sdk-device-* takes priority over fallback amd-torch-device-*
    assert rocm_device.get_installed_rocm_chip_archs() == frozenset({"gfx1100", "gfx90a"})


def test_configure_rocm_environment_sets_hip_visible_devices_for_dual_amd(monkeypatch, capsys, tmp_path):
    _clear_rocm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 2)
    monkeypatch.setattr(
        rocm_device,
        "probe_rocm_devices",
        lambda: [
            rocm_device.RocmDeviceInfo(0, "AMD Radeon(TM) Graphics", "gfx1036", True, 1, 12_000_000_000),
            rocm_device.RocmDeviceInfo(1, "AMD Radeon RX 7900 XT", "gfx1100", False, 42, 20_000_000_000),
        ],
    )
    monkeypatch.setattr(rocm_device, "get_installed_rocm_chip_archs", lambda: frozenset({"gfx1100"}))

    chosen = rocm_device.configure_rocm_environment(force=True, env_path=str(empty_env))
    assert chosen is not None
    assert chosen.index == 1
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"
    assert os.environ["MIOPEN_FIND_MODE"] == "FAST"
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "RX 7900 XT" in captured.err


def test_configure_rocm_environment_noop_when_dgpu_already_device_zero(monkeypatch, tmp_path):
    _clear_rocm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 2)
    monkeypatch.setattr(
        rocm_device,
        "probe_rocm_devices",
        lambda: [
            rocm_device.RocmDeviceInfo(0, "AMD Radeon RX 7900 XT", "gfx1100", False, 42, 20_000_000_000),
            rocm_device.RocmDeviceInfo(1, "AMD Radeon(TM) Graphics", "gfx1036", True, 1, 12_000_000_000),
        ],
    )
    monkeypatch.setattr(rocm_device, "get_installed_rocm_chip_archs", lambda: frozenset({"gfx1100"}))

    chosen = rocm_device.configure_rocm_environment(force=True, env_path=str(empty_env))
    assert chosen is None
    assert "HIP_VISIBLE_DEVICES" not in os.environ


def test_configure_rocm_environment_skips_probe_on_non_rocm_and_single_amd(monkeypatch, tmp_path):
    _clear_rocm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    called = {"count": 0, "probe": 0}

    def fail_count():
        called["count"] += 1
        return 2

    def fail_probe():
        called["probe"] += 1
        return []

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: False)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", fail_count)
    monkeypatch.setattr(rocm_device, "probe_rocm_devices", fail_probe)
    assert rocm_device.configure_rocm_environment(force=True, env_path=str(empty_env)) is None
    assert called == {"count": 0, "probe": 0}

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 1)
    assert rocm_device.configure_rocm_environment(force=True, env_path=str(empty_env)) is None
    assert called["probe"] == 0


def test_dotenv_preload_precedence_and_blank_value_handling(monkeypatch, tmp_path):
    _clear_rocm_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HIP_VISIBLE_DEVICES=1\nMIOPEN_FIND_MODE=NORMAL\n",
        encoding="utf-8",
    )

    probe_called = False

    def fake_probe():
        nonlocal probe_called
        probe_called = True
        return []

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 2)
    monkeypatch.setattr(rocm_device, "probe_rocm_devices", fake_probe)

    assert rocm_device.configure_rocm_environment(force=True, env_path=str(env_file)) is None
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"
    assert os.environ["MIOPEN_FIND_MODE"] == "NORMAL"
    assert probe_called is False

    # Existing shell env var beats .env
    _clear_rocm_env(monkeypatch)
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    assert rocm_device.configure_rocm_environment(force=True, env_path=str(env_file)) is None
    assert os.environ["HIP_VISIBLE_DEVICES"] == "0"

    # Blank HIP_VISIBLE_DEVICES= in .env must NOT hide GPUs or block auto-selection
    _clear_rocm_env(monkeypatch)
    blank_env = tmp_path / ".env.blank"
    blank_env.write_text("HIP_VISIBLE_DEVICES=\n", encoding="utf-8")
    monkeypatch.setattr(
        rocm_device,
        "probe_rocm_devices",
        lambda: [
            rocm_device.RocmDeviceInfo(0, "AMD Radeon(TM) Graphics", "gfx1036", True, 1, 12_000_000_000),
            rocm_device.RocmDeviceInfo(1, "AMD Radeon RX 7900 XT", "gfx1100", False, 42, 20_000_000_000),
        ],
    )
    monkeypatch.setattr(rocm_device, "get_installed_rocm_chip_archs", lambda: frozenset({"gfx1100"}))

    chosen = rocm_device.configure_rocm_environment(force=True, env_path=str(blank_env))
    assert chosen is not None
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"


def test_probe_rocm_devices_guards_and_marker_parsing(monkeypatch):
    # Frozen executable guard: must never re-exec sys.executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("subprocess.run must not be called when sys.frozen is True"),
    )
    assert rocm_device.probe_rocm_devices() == []

    # Recursion guard
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setenv(rocm_device._PROBE_SUBPROCESS_ENV, "1")
    assert rocm_device.probe_rocm_devices() == []

    # Marker parsing ignores noisy stdout lines even without a preceding newline
    monkeypatch.delenv(rocm_device._PROBE_SUBPROCESS_ENV, raising=False)
    fake_stdout = (
        "some driver warning without newline"
        + rocm_device._PROBE_MARKER
        + '[{"index": 0, "name": "AMD Radeon(TM) Graphics", "arch": "gfx1036:xnack-", '
        '"is_integrated": true, "multi_processor_count": 1, "total_memory": 1234}]\n'
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=fake_stdout, stderr=""),
    )
    parsed = rocm_device.probe_rocm_devices()
    assert parsed == [
        rocm_device.RocmDeviceInfo(
            index=0,
            name="AMD Radeon(TM) Graphics",
            arch="gfx1036",
            is_integrated=True,
            multi_processor_count=1,
            total_memory=1234,
        )
    ]


def test_load_app_dotenv_preserves_gpu_visibility_and_ignores_blank_rocm_keys(monkeypatch, tmp_path):
    from manga_translator.utils.dotenv_utils import load_app_dotenv

    _clear_rocm_env(monkeypatch)
    monkeypatch.setenv("TEST_NORMAL_API_KEY", "")
    monkeypatch.delenv("TEST_NORMAL_API_KEY", raising=False)

    # 1) Auto-selected or shell HIP_VISIBLE_DEVICES survives override=True even when .env has blank or conflicting value
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeffHIP_VISIBLE_DEVICES=0\nCUDA_VISIBLE_DEVICES=\nMIOPEN_FIND_MODE=\nTEST_NORMAL_API_KEY=secret123\n",
        encoding="utf-8",
    )
    os.environ["HIP_VISIBLE_DEVICES"] = "1"
    os.environ["MIOPEN_FIND_MODE"] = "FAST"

    assert load_app_dotenv(env_file, override=True) is True
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"
    assert "CUDA_VISIBLE_DEVICES" not in os.environ
    assert os.environ["MIOPEN_FIND_MODE"] == "FAST"
    assert os.environ["TEST_NORMAL_API_KEY"] == "secret123"


def test_bom_dotenv_and_idempotency_and_headless_zero_gpu_count(monkeypatch, tmp_path):
    _clear_rocm_env(monkeypatch)
    bom_env = tmp_path / ".env.bom"
    bom_env.write_text("\ufeffHIP_VISIBLE_DEVICES=1\n", encoding="utf-8")

    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 2)
    monkeypatch.setattr(
        rocm_device,
        "probe_rocm_devices",
        lambda: pytest.fail("probe must not run when BOM .env sets HIP_VISIBLE_DEVICES"),
    )
    assert rocm_device.configure_rocm_environment(force=True, env_path=str(bom_env)) is None
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"

    # Idempotency when force=False
    _clear_rocm_env(monkeypatch)
    empty_env = tmp_path / ".env.empty"
    empty_env.write_text("", encoding="utf-8")
    probe_calls = 0

    def fake_probe():
        nonlocal probe_calls
        probe_calls += 1
        return [
            rocm_device.RocmDeviceInfo(0, "AMD Radeon(TM) Graphics", "gfx1036", True, 1, 12_000_000_000),
            rocm_device.RocmDeviceInfo(1, "AMD Radeon RX 7900 XT", "gfx1100", False, 42, 20_000_000_000),
        ]

    # Headless count == 0 must still fall through to HIP probe when ROCm is installed
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 0)
    monkeypatch.setattr(rocm_device, "probe_rocm_devices", fake_probe)
    monkeypatch.setattr(rocm_device, "get_installed_rocm_chip_archs", lambda: frozenset({"gfx1100"}))

    first = rocm_device.configure_rocm_environment(force=False, env_path=str(empty_env))
    second = rocm_device.configure_rocm_environment(force=False, env_path=str(empty_env))
    assert first is not None and first.index == 1
    assert second is None
    assert probe_calls == 1


def test_is_rocm_environment_detection(monkeypatch, tmp_path):
    monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "2.15.0+rocm10.2.0")
    assert rocm_device.is_rocm_environment() is True

    monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "2.13.0+cu130")
    assert rocm_device.is_rocm_environment() is False

    monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "2.13.0+cpu")
    assert rocm_device.is_rocm_environment() is False

    # Fallback to torch/version.py when dist-info is unavailable
    def missing_pkg(_pkg):
        raise importlib.metadata.PackageNotFoundError("torch")

    fake_torch_dir = tmp_path / "torch"
    fake_torch_dir.mkdir()
    (fake_torch_dir / "__init__.py").write_text("", encoding="utf-8")
    (fake_torch_dir / "version.py").write_text("hip: Optional[str] = '7.1.0'\n", encoding="utf-8")

    monkeypatch.setattr(importlib.metadata, "version", missing_pkg)
    monkeypatch.setattr(
        rocm_device.importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(origin=str(fake_torch_dir / "__init__.py")) if name == "torch" else None,
    )
    assert rocm_device.is_rocm_environment() is True


def test_dotenv_hip_visible_devices_loaded_before_torch_import(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("HIP_VISIBLE_DEVICES=1\n", encoding="utf-8")

    probe_env = os.environ.copy()
    for var in rocm_device.GPU_VISIBLE_DEVICES_ENV_VARS:
        probe_env.pop(var, None)
    probe_env["MANGA_TRANSLATOR_ENV_PATH"] = str(env_file)

    script = (
        "import os, sys\n"
        "seen = {}\n"
        "class TorchImportSpy:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'torch' and 'hip_at_torch_import' not in seen:\n"
        "            seen['hip_at_torch_import'] = os.environ.get('HIP_VISIBLE_DEVICES')\n"
        "        return None\n"
        "sys.meta_path.insert(0, TorchImportSpy())\n"
        "import manga_translator\n"
        "import torch\n"
        "print('hip_at_torch_import=' + str(seen.get('hip_at_torch_import')))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_bootstrap.ROOT,
        env=probe_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "hip_at_torch_import=1" in result.stdout


def test_windows_miopen_ascii_cache_noop_on_ascii_profile_or_non_windows(monkeypatch, tmp_path):
    _clear_rocm_env(monkeypatch)
    monkeypatch.setattr(rocm_device.sys, "platform", "win32")
    for var in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME"):
        monkeypatch.setenv(var, r"C:\Users\alice")

    assert rocm_device.configure_windows_miopen_ascii_cache(app_dir=str(tmp_path)) is None
    assert "MIOPEN_USER_DB_PATH" not in os.environ
    assert "MIOPEN_CUSTOM_CACHE_DIR" not in os.environ

    # Non-Windows never redirects even with non-ASCII HOME
    monkeypatch.setattr(rocm_device.sys, "platform", "linux")
    monkeypatch.setenv("HOME", "/home/张三")
    assert rocm_device.configure_windows_miopen_ascii_cache(app_dir=str(tmp_path)) is None


def test_windows_miopen_ascii_cache_redirects_to_ascii_app_dir_and_falls_back_to_public(
    monkeypatch, tmp_path, capsys
):
    _clear_rocm_env(monkeypatch)
    monkeypatch.setattr(rocm_device.sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\张三")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\张三\AppData\Local")
    monkeypatch.setenv("APPDATA", r"C:\Users\张三\AppData\Roaming")
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("PUBLIC", raising=False)
    monkeypatch.delenv("ProgramData", raising=False)
    monkeypatch.delenv("SystemDrive", raising=False)

    ascii_app = tmp_path / "mtu_app"
    ascii_app.mkdir()
    public_dir = tmp_path / "public_root"
    public_dir.mkdir()
    monkeypatch.setenv("PUBLIC", str(public_dir))

    # 1) Pure-ASCII app_dir takes priority when tmp_path itself is ASCII
    if str(ascii_app).isascii():
        applied = rocm_device.configure_windows_miopen_ascii_cache(app_dir=str(ascii_app))
        assert applied is not None
        expected_base = os.path.abspath(str(ascii_app / "logs" / "miopen_cache"))
        assert os.environ["MIOPEN_USER_DB_PATH"] == os.path.join(expected_base, "db")
        assert os.environ["MIOPEN_CUSTOM_CACHE_DIR"] == os.path.join(expected_base, "cache")
        assert os.path.isdir(os.environ["MIOPEN_USER_DB_PATH"])
        assert os.path.isdir(os.environ["MIOPEN_CUSTOM_CACHE_DIR"])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "redirected MIOpen cache" in captured.err

    # 2) Non-ASCII app_dir skips to pure-ASCII PUBLIC fallback
    _clear_rocm_env(monkeypatch)
    cn_app = tmp_path / "漫画翻译"
    cn_app.mkdir()
    if str(public_dir).isascii():
        applied = rocm_device.configure_windows_miopen_ascii_cache(app_dir=str(cn_app))
        assert applied is not None
        expected_pub = os.path.abspath(str(public_dir / "manga-translator-ui" / "miopen_cache"))
        assert os.environ["MIOPEN_USER_DB_PATH"] == os.path.join(expected_pub, "db")
        assert os.environ["MIOPEN_CUSTOM_CACHE_DIR"] == os.path.join(expected_pub, "cache")


def test_configure_rocm_environment_redirects_miopen_cache_only_on_rocm_and_respects_override(
    monkeypatch, tmp_path
):
    _clear_rocm_env(monkeypatch)
    monkeypatch.setattr(rocm_device.sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\张三")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\张三\AppData\Local")
    monkeypatch.setenv("APPDATA", r"C:\Users\张三\AppData\Roaming")
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("PUBLIC", raising=False)
    monkeypatch.delenv("ProgramData", raising=False)
    monkeypatch.delenv("SystemDrive", raising=False)

    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    ascii_app = tmp_path / "app_ascii"
    ascii_app.mkdir()
    monkeypatch.setattr(rocm_device, "_get_default_app_dir", lambda: str(ascii_app))

    # Non-ROCm must NOT redirect or create directories
    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: False)
    rocm_device.configure_rocm_environment(force=True, env_path=str(empty_env))
    assert "MIOPEN_USER_DB_PATH" not in os.environ
    assert not (ascii_app / "logs" / "miopen_cache").exists()

    # ROCm redirects even when user explicitly set HIP_VISIBLE_DEVICES in .env
    _clear_rocm_env(monkeypatch)
    hip_env = tmp_path / ".env.hip"
    hip_env.write_text("HIP_VISIBLE_DEVICES=1\n", encoding="utf-8")
    monkeypatch.setattr(rocm_device, "is_rocm_environment", lambda: True)
    monkeypatch.setattr(rocm_device, "count_system_amd_gpus", lambda: 1)
    rocm_device.configure_rocm_environment(force=True, env_path=str(hip_env))
    if str(ascii_app).isascii():
        assert os.environ["HIP_VISIBLE_DEVICES"] == "1"
        assert os.environ["MIOPEN_USER_DB_PATH"].endswith(os.path.join("miopen_cache", "db"))
        assert os.environ["MIOPEN_CUSTOM_CACHE_DIR"].endswith(os.path.join("miopen_cache", "cache"))

    # Explicit user MIOPEN_USER_DB_PATH in .env is never overwritten
    _clear_rocm_env(monkeypatch)
    custom_env = tmp_path / ".env.custom"
    custom_db = str(tmp_path / "my_db")
    custom_env.write_text(f"MIOPEN_USER_DB_PATH={custom_db}\n", encoding="utf-8")
    rocm_device.configure_rocm_environment(force=True, env_path=str(custom_env))
    assert os.environ["MIOPEN_USER_DB_PATH"] == custom_db
    if str(ascii_app).isascii():
        assert os.environ["MIOPEN_CUSTOM_CACHE_DIR"].endswith(os.path.join("miopen_cache", "cache"))

