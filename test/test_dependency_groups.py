import _bootstrap  # noqa: F401

import importlib.util


ROOT = _bootstrap.ROOT


def load_launch(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / "launch.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_runtime_variant_excludes_test_only_dependencies():
    launch = load_launch("launch_runtime_dependency_group_test")
    runtime_names = {
        launch._dep_base_name(dependency).lower()
        for dependency in launch.get_variant_packages("cpu")
    }

    assert "pytest" not in runtime_names
    assert "pytest-anyio" not in runtime_names


def test_default_development_environment_includes_test_group():
    launch = load_launch("launch_default_dependency_group_test")
    data = launch._load_pyproject()

    assert "pytest==9.1.1" in data["dependency-groups"]["test"]
    assert "test" in data["tool"]["uv"]["default-groups"]


def test_cuda_groups_use_matching_pytorch_indexes():
    launch = load_launch("launch_cuda_index_test")

    assert launch.get_variant_index_url("cuda13.0") == "https://download.pytorch.org/whl/cu130"
    assert launch.get_variant_index_url("cuda12.6") == "https://download.pytorch.org/whl/cu126"


def test_nvidia_cuda_variant_requires_turing_for_cuda13():
    launch = load_launch("launch_nvidia_variant_test")

    assert launch.select_nvidia_dependency_variant(13, (12, 0)) == "cuda13.0"
    assert launch.select_nvidia_dependency_variant(13, (8, 9)) == "cuda13.0"
    assert launch.select_nvidia_dependency_variant(13, (7, 5)) == "cuda13.0"
    assert launch.select_nvidia_dependency_variant(13, (7, 0)) == "cuda12.6"
    assert launch.select_nvidia_dependency_variant(13, (6, 1)) == "cuda12.6"
    assert launch.select_nvidia_dependency_variant(13, None) == "cuda12.6"
    assert launch.select_nvidia_dependency_variant(14, (7, 0)) == "cuda12.6"
    assert launch.select_nvidia_dependency_variant(12, (12, 0)) == "cuda12.6"
    assert launch.select_nvidia_dependency_variant(11, (7, 5)) is None
    assert launch.select_nvidia_dependency_variant(None, (7, 5)) is None

def test_geforce_10_series_forces_cuda126_by_model_name():
    launch = load_launch("launch_nvidia_10_series_test")

    ten_series_names = (
        "NVIDIA GeForce GTX 1080 Ti",
        "GeForce GTX 1080",
        "NVIDIA GeForce GTX 1070 Ti",
        "GeForce GTX 1060 6GB",
        "NVIDIA GeForce GTX 1050 Ti",
        "GeForce GT 1030",
    )
    for gpu_name in ten_series_names:
        assert launch.is_nvidia_10_series_gpu(gpu_name)
        assert launch.select_nvidia_dependency_variant(13, (9, 0), gpu_name) == "cuda12.6"


def test_10_series_match_does_not_capture_newer_geforce_models():
    launch = load_launch("launch_nvidia_non_10_series_test")

    for gpu_name in ("GeForce RTX 2060", "GeForce RTX 4090", "GeForce RTX 5090"):
        assert not launch.is_nvidia_10_series_gpu(gpu_name)
        assert launch.select_nvidia_dependency_variant(13, (7, 5), gpu_name) == "cuda13.0"


def test_rtx_50_series_requires_cuda13_driver():
    launch = load_launch("launch_nvidia_50_series_test")

    for gpu_name in (
        "NVIDIA GeForce RTX 5060 Laptop GPU",
        "GeForce RTX 5070 Ti",
        "NVIDIA GeForce RTX 5090",
    ):
        assert launch.is_nvidia_50_series_gpu(gpu_name)
        assert launch.select_nvidia_dependency_variant(12, (12, 0), gpu_name) is None
        assert launch.select_nvidia_dependency_variant(None, (12, 0), gpu_name) is None
        assert launch.select_nvidia_dependency_variant(13, None, gpu_name) == "cuda13.0"

    assert not launch.is_nvidia_50_series_gpu("NVIDIA GeForce RTX 4090")


def test_nvidia_compute_capability_matches_selected_gpu(monkeypatch):
    launch = load_launch("launch_nvidia_compute_capability_test")
    monkeypatch.setattr(
        launch.subprocess,
        "check_output",
        lambda *args, **kwargs: "NVIDIA GeForce GTX 1080 Ti, 6.1\nNVIDIA GeForce RTX 5090, 12.0\n",
    )

    assert launch.detect_nvidia_compute_capability("GeForce GTX 1080 Ti") == (6, 1)
    assert launch.detect_nvidia_compute_capability("NVIDIA GeForce RTX 5090") == (12, 0)
    assert launch.detect_nvidia_compute_capability("NVIDIA Unknown GPU") is None


def test_installed_cuda_12_runtime_preserves_cuda126_group(monkeypatch):
    launch = load_launch("launch_installed_cuda12_variant_test")
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("GPU", "CUDA 12.6"),
    )

    assert launch.get_requirements_file_from_env() == (
        "cuda12.6",
        "GPU",
        "CUDA 12.6",
    )


def test_rtx_50_update_variant_uses_driver_cuda_instead_of_installed_wheel(monkeypatch):
    launch = load_launch("launch_rtx50_update_variant_test")
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("GPU", "CUDA 12.6"),
    )
    detect_calls = []

    def detect_gpu(*, interactive=True):
        detect_calls.append(interactive)
        return "NVIDIA", "NVIDIA GeForce RTX 5090", 13, "13.0", "580.00", (12, 0)

    monkeypatch.setattr(launch, "detect_gpu", detect_gpu)

    assert launch.get_update_variant_info() == (
        "cuda13.0",
        "cuda12.6",
        "GPU",
        "CUDA 12.6",
    )
    assert detect_calls == [False]


def test_rtx_50_update_rejects_cuda126_when_driver_is_cuda12(monkeypatch):
    launch = load_launch("launch_rtx50_cuda12_update_variant_test")
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("GPU", "CUDA 12.6"),
    )
    monkeypatch.setattr(
        launch,
        "detect_gpu",
        lambda *, interactive=True: (
            "NVIDIA",
            "NVIDIA GeForce RTX 5060 Laptop GPU",
            12,
            "12.8",
            "573.24",
            (12, 0),
        ),
    )

    assert launch.get_update_variant_info()[0] is None


def test_torch_update_reenters_auto_selection_when_rtx50_driver_is_unsupported(monkeypatch):
    launch = load_launch("launch_rtx50_update_driver_warning_test")
    args = type("Args", (), {"requirements": "cuda12.6"})()
    prepared_variants = []

    monkeypatch.setattr(launch, "ensure_pytorch_runtime_ready", lambda: True)
    monkeypatch.setattr(
        launch,
        "get_update_variant_info",
        lambda: (None, "cuda12.6", "GPU", "CUDA 12.6"),
    )
    monkeypatch.setattr(
        launch,
        "prepare_environment",
        lambda current_args: prepared_variants.append(current_args.requirements),
    )

    assert launch.update_dependencies(args, select_cuda_variant=True)
    assert prepared_variants == ["auto"]


def test_update_dependencies_applies_driver_selected_cuda_variant(monkeypatch):
    launch = load_launch("launch_apply_driver_cuda_variant_test")
    args = type("Args", (), {"requirements": "auto"})()
    applied_variants = []

    monkeypatch.setattr(launch, "ensure_pytorch_runtime_ready", lambda: True)
    monkeypatch.setattr(
        launch,
        "get_update_variant_info",
        lambda: ("cuda13.0", "cuda12.6", "GPU", "CUDA 12.6"),
    )
    monkeypatch.setattr(
        launch,
        "prepare_environment",
        lambda current_args: applied_variants.append(current_args.requirements),
    )

    assert launch.update_dependencies(args, select_cuda_variant=True)
    assert applied_variants == ["cuda13.0"]


def test_update_runtime_only_selects_driver_cuda_for_torch_upgrade(monkeypatch):
    launch = load_launch("launch_runtime_cuda_detection_gate_test")
    args = type("Args", (), {"requirements": "auto"})()
    update_calls = []
    selective_calls = []

    monkeypatch.setattr(launch, "ensure_pytorch_runtime_ready", lambda: True)
    monkeypatch.setattr(launch, "cleanup_caches", lambda: None)
    monkeypatch.setattr(launch, "cleanup_runtime_dependencies", lambda _variant: True)
    monkeypatch.setattr(launch, "run_deps_with_retry", lambda task, *_: task())
    monkeypatch.setattr(
        launch,
        "update_dependencies",
        lambda current_args, **kwargs: update_calls.append(kwargs["select_cuda_variant"]) or True,
    )
    monkeypatch.setattr(
        launch,
        "update_dependencies_selective",
        lambda current_args, missing: selective_calls.append(missing) or True,
    )

    assert launch.update_runtime_dependencies(args, "cuda12.6", ["numpy==2.0"])
    assert selective_calls == [["numpy==2.0"]]
    assert update_calls == []

    assert launch.update_runtime_dependencies(args, "cuda12.6", ["torch==2.13.0"])
    assert update_calls == [True]


def test_cleanup_stale_torchaudio_uninstalls_and_verifies_removal(monkeypatch):
    launch = load_launch("launch_stale_torchaudio_cleanup_test")
    return_codes = iter((0, 1))
    checked_commands = []
    uninstall_commands = []

    def fake_subprocess_run(cmd, *_args, **_kwargs):
        checked_commands.append(cmd)
        return type("Result", (), {"returncode": next(return_codes)})()

    monkeypatch.setattr(launch, "find_uv", lambda: None)
    monkeypatch.setattr(launch.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        launch,
        "run",
        lambda command, *_args, **_kwargs: uninstall_commands.append(command) or "",
    )

    assert launch.cleanup_stale_torchaudio("cpu")
    assert len(checked_commands) == 2
    assert all("importlib.metadata" in " ".join(cmd) for cmd in checked_commands)
    assert len(uninstall_commands) == 1
    assert "-m pip uninstall torchaudio -y" in uninstall_commands[0]


def test_cleanup_stale_torchaudio_uses_uv_when_available(monkeypatch):
    launch = load_launch("launch_rocm_torchaudio_cleanup_test")
    return_codes = iter((0, 1))
    uninstall_commands = []

    def fake_subprocess_run(*_args, **_kwargs):
        return type("Result", (), {"returncode": next(return_codes)})()

    monkeypatch.setattr(launch, "find_uv", lambda: '"C:\\tools\\uv.exe"')
    monkeypatch.setattr(launch.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        launch,
        "run",
        lambda command, *_args, **_kwargs: uninstall_commands.append(command) or "",
    )

    assert launch.cleanup_stale_torchaudio("rocm10.2")
    assert len(uninstall_commands) == 1
    assert '"C:\\tools\\uv.exe" pip uninstall --python' in uninstall_commands[0]
    assert uninstall_commands[0].endswith(" torchaudio")


def test_full_update_cleans_stale_dependencies_when_everything_is_current(monkeypatch):
    launch = load_launch("launch_current_runtime_cleanup_test")
    args = type("Args", (), {"requirements": "auto"})()
    cleanup_calls = []

    monkeypatch.setattr(
        launch,
        "check_all_updates",
        lambda: (False, False, "v1", "v1", "cpu", []),
    )
    monkeypatch.setattr(
        launch,
        "cleanup_runtime_dependencies",
        lambda variant: cleanup_calls.append(variant) or True,
    )

    assert launch.run_full_update(args)
    assert cleanup_calls == ["cpu"]


def test_legacy_rocm_runtime_maps_to_rocm102_group(monkeypatch):
    launch = load_launch("launch_installed_rocm_variant_test")
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("ROCm", "ROCm 7.2.53211-158bd99533"),
    )

    assert launch.get_requirements_file_from_env() == (
        "rocm10.2",
        "ROCm",
        "ROCm 7.2.53211-158bd99533",
    )


def test_rocm_legacy_variant_aliases_normalize_to_rocm102():
    launch = load_launch("launch_rocm_alias_test")

    assert launch.normalize_variant("rocm10.2") == "rocm10.2"
    assert launch.normalize_variant("rocm7.2.1") == "rocm10.2"
    assert launch.normalize_variant("rocm") == "rocm10.2"
    assert launch.normalize_variant("amd") == "rocm10.2"


def test_detect_amd_gfx_version_and_windows_rocm_specs():
    launch = load_launch("launch_rocm_gfx_mapping_test")

    cases = [
        ("AMD Radeon 780M Graphics", "gfx1103", True),
        ("AMD Radeon 890M Graphics", "gfx1150", True),
        ("AMD Radeon 8060S Graphics", "gfx1151", True),
        ("AMD Radeon RX 7900 XTX", "gfx1100", True),
        ("AMD Radeon RX 7800 XT", "gfx1101", True),
        ("AMD Radeon RX 7700S", "gfx1102", True),
        ("AMD Radeon RX 9070 XT", "gfx1201", True),
        ("AMD Radeon RX 9060 XT", "gfx1200", True),
        ("AMD Radeon RX 9050", "gfx1200", True),
        ("AMD Radeon AI PRO R9600", "gfx1200", True),
        ("AMD Radeon RX 6800 XT", "gfx1030", False),
    ]
    for gpu_name, expected_gfx, expected_support in cases:
        gfx, _, has_torch = launch.detect_amd_gfx_version(gpu_name)
        assert gfx == expected_gfx, gpu_name
        assert has_torch is expected_support, gpu_name

    single_specs = launch.build_windows_rocm_install_specs("gfx1103")
    assert single_specs == [
        f"torch[device-gfx1103]=={launch.WINDOWS_ROCM_TORCH_VERSION}",
        f"torchvision[device-gfx1103]=={launch.WINDOWS_ROCM_TORCHVISION_VERSION}",
    ]

    fallback_specs = launch.build_windows_rocm_install_specs(None)
    assert "device-gfx1103" in fallback_specs[0]
    assert "device-gfx1201" in fallback_specs[0]
    assert "device-gfx1151" in fallback_specs[1]


def test_find_redundant_rocm_device_packages_keeps_single_and_dual_amd_gpus_with_families():
    launch = load_launch("launch_rocm_prune_logic_test")
    installed = [
        "torch",
        "rocm",
        "amd-torch-device-gfx1100",
        "amd-torch-device-gfx1102",
        "amd-torch-device-gfx1103",
        "amd-torch-device-gfx110x",
        "amd-torch-device-gfx1150",
        "amd-torch-device-gfx115x",
        "amd-torch-device-gfx1201",
        "amd-torch-device-gfx12-0",
        "amd-torchvision-device-gfx1102",
        "amd-torchvision-device-gfx1103",
        "amd-torchvision-device-gfx1201",
        "rocm-sdk-device-gfx1100",
        "rocm-sdk-device-gfx1102",
        "rocm-sdk-device-gfx1103",
        "rocm-sdk-device-gfx1150",
        "rocm-sdk-device-gfx1201",
    ]
    assert launch.has_multiple_rocm_device_packages(installed)

    # Single AMD GPU (780M gfx1103 with xnack suffix): keep gfx1103 + gfx110x only
    redundant_780m = launch.find_redundant_rocm_device_packages(installed, ["gfx1103:xnack-"])
    assert "amd-torch-device-gfx1103" not in redundant_780m
    assert "amd-torch-device-gfx110x" not in redundant_780m
    assert "amd-torchvision-device-gfx1103" not in redundant_780m
    assert "rocm-sdk-device-gfx1103" not in redundant_780m
    assert "amd-torch-device-gfx1100" in redundant_780m
    assert "amd-torch-device-gfx115x" in redundant_780m
    assert "amd-torch-device-gfx12-0" in redundant_780m
    assert "torch" not in redundant_780m

    # Dual AMD GPU across families (890M gfx1150 + RX 9070 XT gfx1201): keep both + both families
    redundant_dual = launch.find_redundant_rocm_device_packages(installed, ["gfx1150", "gfx1201"])
    for must_keep in (
        "amd-torch-device-gfx1150",
        "amd-torch-device-gfx115x",
        "rocm-sdk-device-gfx1150",
        "amd-torch-device-gfx1201",
        "amd-torch-device-gfx12-0",
        "amd-torchvision-device-gfx1201",
        "rocm-sdk-device-gfx1201",
    ):
        assert must_keep not in redundant_dual
    assert "amd-torch-device-gfx110x" in redundant_dual
    assert "amd-torch-device-gfx1103" in redundant_dual

    # Safety guards: empty detection or only unbundled arch -> delete nothing
    assert launch.find_redundant_rocm_device_packages(installed, []) == []
    assert launch.find_redundant_rocm_device_packages(installed, ["gfx1036"]) == []

    # Desktop Ryzen iGPU (gfx1036) + bundled dGPU (gfx1201) -> keep gfx1201 + gfx12-0 safely
    redundant_hybrid = launch.find_redundant_rocm_device_packages(installed, ["gfx1036", "gfx1201"])
    assert "amd-torch-device-gfx1201" not in redundant_hybrid
    assert "amd-torch-device-gfx12-0" not in redundant_hybrid
    assert "amd-torch-device-gfx1103" in redundant_hybrid

    # Experimental RDNA 2 single-chip install + unmapped family tag (e.g. gfx103x / gfx10-3):
    # must NOT be mistaken for multi-chip install and must never delete unknown family packages.
    rdna2_single = [
        "amd-torch-device-gfx1030",
        "rocm-sdk-device-gfx1030",
        "rocm-sdk-device-gfx103x",
        "rocm-sdk-device-gfx10-3",
    ]
    assert not launch.has_multiple_rocm_device_packages(rdna2_single)
    redundant_rdna2 = launch.find_redundant_rocm_device_packages(
        installed + rdna2_single, ["gfx1030"]
    )
    assert "amd-torch-device-gfx1030" not in redundant_rdna2
    assert "rocm-sdk-device-gfx103x" not in redundant_rdna2
    assert "rocm-sdk-device-gfx10-3" not in redundant_rdna2
    assert "amd-torch-device-gfx1103" in redundant_rdna2


def test_detect_local_rocm_gfx_archs_clears_visibility_filters(monkeypatch):
    launch = load_launch("launch_rocm_detect_archs_test")
    seen_env = {}

    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("ROCR_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")

    def fake_run(_cmd, **kwargs):
        seen_env.update(kwargs.get("env") or {})
        return type("Result", (), {"returncode": 0, "stdout": "gfx1103:xnack-\ngfx1102\ngfx1103\n"})()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)

    assert launch.detect_local_rocm_gfx_archs() == ["gfx1102", "gfx1103"]
    assert "HIP_VISIBLE_DEVICES" not in seen_env
    assert "ROCR_VISIBLE_DEVICES" not in seen_env
    assert "CUDA_VISIBLE_DEVICES" not in seen_env


def test_prune_unused_rocm_device_packages_respects_user_confirmation(monkeypatch):
    launch = load_launch("launch_rocm_prune_confirm_test")
    monkeypatch.setattr(launch.sys, "platform", "win32")
    monkeypatch.setattr(
        launch,
        "list_installed_rocm_device_packages",
        lambda: [
            "amd-torch-device-gfx1103",
            "amd-torch-device-gfx110x",
            "amd-torch-device-gfx1201",
            "amd-torch-device-gfx12-0",
        ],
    )
    monkeypatch.setattr(launch, "detect_local_rocm_gfx_archs", lambda: ["gfx1103"])

    uninstall_cmds = []
    monkeypatch.setattr(launch, "run", lambda cmd, *_a, **_kw: uninstall_cmds.append(cmd) or "")

    # Default 'n' (blank input) must NOT uninstall
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    assert launch.prune_unused_rocm_device_packages(interactive=True)
    assert uninstall_cmds == []

    # Non-interactive must NOT uninstall
    assert launch.prune_unused_rocm_device_packages(interactive=False)
    assert uninstall_cmds == []

    # Confirmed 'y' uninstalls only unused packages
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    monkeypatch.setattr(launch, "find_uv", lambda: '"C:\\tools\\uv.exe"')
    assert launch.prune_unused_rocm_device_packages(interactive=True)
    assert len(uninstall_cmds) == 1
    assert '"C:\\tools\\uv.exe" pip uninstall --python' in uninstall_cmds[0]
    assert "amd-torch-device-gfx1201" in uninstall_cmds[0]
    assert "amd-torch-device-gfx12-0" in uninstall_cmds[0]
    assert "amd-torch-device-gfx1103" not in uninstall_cmds[0]
    assert "amd-torch-device-gfx110x" not in uninstall_cmds[0]


def test_build_uninstall_command_prefers_uv_and_falls_back_to_pip(monkeypatch):
    launch = load_launch("launch_uninstall_cmd_test")

    monkeypatch.setattr(launch, "find_uv", lambda: '"D:\\uv.exe"')
    uv_cmd = launch.build_uninstall_command(["torch", "torchvision"])
    assert uv_cmd == f'"D:\\uv.exe" pip uninstall --python "{launch.python}" torch torchvision'

    monkeypatch.setattr(launch, "find_uv", lambda: None)
    pip_cmd = launch.build_uninstall_command("torch torchvision")
    assert pip_cmd == f'"{launch.python}" -m pip uninstall torch torchvision -y'


def _stub_package_checker(monkeypatch):
    import sys
    import types

    build_utils_mod = types.ModuleType("build_utils")
    checker_mod = types.ModuleType("build_utils.package_checker")
    checker_mod.check_reqs = lambda _pkgs: True
    build_utils_mod.package_checker = checker_mod
    monkeypatch.setitem(sys.modules, "build_utils", build_utils_mod)
    monkeypatch.setitem(sys.modules, "build_utils.package_checker", checker_mod)


def test_prepare_environment_skips_update_prompt_when_rocm102_already_installed(monkeypatch):
    launch = load_launch("launch_rocm102_skip_prompt_test")
    args = type("Args", (), {"requirements": "rocm10.2"})()

    _stub_package_checker(monkeypatch)
    monkeypatch.setattr(launch, "ensure_pytorch_runtime_ready", lambda: True)
    monkeypatch.setattr(
        launch,
        "detect_gpu",
        lambda: ("AMD", "AMD Radeon 780M Graphics", None, None, None, None),
    )
    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda *a, **kw: type(
            "Result",
            (),
            {"returncode": 0, "stdout": "installed|2.15.0+rocm10.2.0 (HIP 7.17.26434)\n", "stderr": ""},
        )(),
    )
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("AMD", "ROCm 10.2.0 / HIP 7.17.26434"),
    )
    monkeypatch.setattr(launch, "cleanup_stale_torchaudio", lambda _v: True)

    def fail_input(_prompt=""):
        raise AssertionError("Should not prompt when ROCm 10.2 is already installed")

    monkeypatch.setattr("builtins.input", fail_input)

    use_amd, gfx = launch.prepare_environment(args)
    assert (use_amd, gfx) == (False, None)


def test_prepare_environment_prompts_upgrade_when_legacy_rocm_installed(monkeypatch):
    launch = load_launch("launch_rocm_legacy_prompt_test")
    args = type("Args", (), {"requirements": "rocm10.2"})()
    prompts = []

    _stub_package_checker(monkeypatch)
    monkeypatch.setattr(launch, "ensure_pytorch_runtime_ready", lambda: True)
    monkeypatch.setattr(
        launch,
        "detect_gpu",
        lambda: ("AMD", "AMD Radeon 780M Graphics", None, None, None, None),
    )
    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda *a, **kw: type(
            "Result",
            (),
            {"returncode": 0, "stdout": "installed|2.9.1+rocm7.2.1 (HIP 7.2.53211)\n", "stderr": ""},
        )(),
    )
    monkeypatch.setattr(
        launch,
        "detect_installed_pytorch_version",
        lambda: ("AMD", "ROCm 7.2.1 / HIP 7.2.53211"),
    )
    monkeypatch.setattr(launch, "cleanup_stale_torchaudio", lambda _v: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": prompts.append(prompt) or "n")

    use_amd, gfx = launch.prepare_environment(args)
    assert (use_amd, gfx) == (False, None)
    assert len(prompts) == 1
    assert "ROCm 10.2" in prompts[0]
