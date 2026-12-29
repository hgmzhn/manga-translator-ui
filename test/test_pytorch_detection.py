import _bootstrap  # noqa: F401

import importlib.util
import subprocess


ROOT = _bootstrap.ROOT


def load_launch(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / "launch.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_pytorch_detection_allows_slow_portable_import(monkeypatch):
    launch = load_launch("launch_pytorch_timeout_test")
    seen = {}

    def fake_run(*args, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(args[0], 0, stdout="CPU|CPU-only\n", stderr="")

    monkeypatch.setattr(launch.subprocess, "run", fake_run)

    assert launch.detect_installed_pytorch_version() == ("CPU", "CPU-only")
    assert seen["timeout"] == 60


def test_pytorch_detection_normalizes_legacy_rocm_label(monkeypatch):
    launch = load_launch("launch_pytorch_rocm_label_test")

    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout="ROCm|ROCm 7.2.53211-158bd99533\n", stderr=""
        ),
    )

    assert launch.detect_installed_pytorch_version() == (
        "AMD",
        "ROCm 7.2.53211-158bd99533",
    )


def test_pytorch_detection_reports_timeout(monkeypatch):
    launch = load_launch("launch_pytorch_timeout_error_test")

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(launch.subprocess, "run", fake_run)

    pytorch_type, detail = launch.detect_installed_pytorch_version()
    assert pytorch_type is None
    assert "60 秒" in detail


def test_official_pytorch_index_url_requires_exact_https_hostname():
    launch = load_launch("launch_pytorch_index_url_test")

    assert launch.is_official_pytorch_index_url("https://download.pytorch.org/whl/cu130")
    assert not launch.is_official_pytorch_index_url("http://download.pytorch.org/whl/cu130")
    assert not launch.is_official_pytorch_index_url(
        "https://download.pytorch.org.evil.example/whl/cu130"
    )
    assert not launch.is_official_pytorch_index_url(
        "https://evil.example/download.pytorch.org/whl/cu130"
    )
    assert not launch.is_official_pytorch_index_url(
        "https://download.pytorch.org@evil.example/whl/cu130"
    )


def test_rocm_version_formatting_distinguishes_rocm_and_hip():
    launch = load_launch("launch_rocm_format_test")

    assert launch.extract_rocm_version("2.15.0+rocm10.2.0") == "10.2.0"
    assert launch.extract_rocm_version("2.15.0+rocm10.2.0 (HIP 7.17.26434)") == "10.2.0"
    assert launch.extract_rocm_version("2.9.1+rocm7.2.1") == "7.2.1"
    assert launch.extract_rocm_version("2.15.0+cpu") is None

    assert (
        launch.format_rocm_pytorch_detail("2.15.0+rocm10.2.0", "7.17.26434")
        == "ROCm 10.2.0 / HIP 7.17.26434"
    )
    assert launch.format_rocm_pytorch_detail("2.15.0", "7.17.26434") == "HIP 7.17.26434"
    assert launch.format_rocm_pytorch_detail("2.15.0+rocm10.2.0", "10.2.0") == "ROCm 10.2.0"

    assert launch.is_rocm102_version("2.15.0+rocm10.2.0 (HIP 7.17.26434)")
    assert launch.is_rocm102_version("2.15.0+rocm10.2")
    assert not launch.is_rocm102_version("2.9.1+rocm7.2.1 (HIP 7.2.53211)")
    assert not launch.is_rocm102_version("2.16.0+rocm10.20.0 (HIP 8.0)")


def test_detect_torch_type_script_prefers_rocm_version_from_torch_version(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "detect_torch_type_rocm_test", ROOT / "packaging" / "detect_torch_type.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    fake_torch = type(
        "FakeTorch",
        (),
        {
            "__version__": "2.15.0+rocm10.2.0",
            "version": type("V", (), {"hip": "7.17.26434", "cuda": None})(),
            "cuda": type("C", (), {"is_available": staticmethod(lambda: True)})(),
            "backends": type("B", (), {"mps": type("M", (), {"is_available": staticmethod(lambda: False)})()})(),
        },
    )()
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    assert module.detect_torch_type() == ("AMD", "rocm10.2.0")
    assert module.get_dependency_group() == "rocm10.2"

    fake_torch_hip_only = type(
        "FakeTorchHipOnly",
        (),
        {
            "__version__": "2.15.0",
            "version": type("V", (), {"hip": "7.17.26434", "cuda": None})(),
            "cuda": type("C", (), {"is_available": staticmethod(lambda: True)})(),
            "backends": type("B", (), {"mps": type("M", (), {"is_available": staticmethod(lambda: False)})()})(),
        },
    )()
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch_hip_only)

    assert module.detect_torch_type() == ("AMD", "hip7.17.26434")
    assert module.get_dependency_group() == "rocm10.2"
