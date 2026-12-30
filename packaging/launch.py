#!/usr/bin/env python
"""
漫画翻译器启动脚本
Manga Translator UI Launcher
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

# 项目配置
PYTHON_VERSION_MIN = (3, 12)
PYTHON_VERSION_MAX = (3, 12)  # 仅支持Python 3.12,不支持3.13+

# 路径配置
PATH_ROOT = Path(__file__).parent.parent
if str(PATH_ROOT) not in sys.path:
    sys.path.insert(0, str(PATH_ROOT))

from desktop_qt_ui.core.git_update_helpers import (
    GIT_MIRRORS as SHARED_GIT_MIRRORS,
)
from desktop_qt_ui.core.git_update_helpers import (
    SUPPORTED_BRANCHES as SHARED_SUPPORTED_BRANCHES,
)
from desktop_qt_ui.core.git_update_helpers import (
    current_branch as shared_current_branch,
)
from desktop_qt_ui.core.git_update_helpers import (
    fetch_origin,
    git_output,
    non_interactive_git_env,
    set_origin_url,
)
from desktop_qt_ui.core.git_update_helpers import (
    update_branch as shared_update_branch,
)

# 获取环境变量
python = sys.executable
AUTO_UPDATE_MODE = False
UPDATE_BRANCH_OVERRIDE = None

# Git路径配置 (优先使用便携版)
portable_git = PATH_ROOT / "PortableGit" / "cmd" / "git.exe"
if portable_git.exists():
    git = str(portable_git)
else:
    git = os.environ.get('GIT', "git")

index_url = os.environ.get('INDEX_URL', "")

# 备用镜像源列表（按优先级排序）
MIRROR_URLS = [
    "https://pypi.tuna.tsinghua.edu.cn/simple/",  # 清华源
    "https://mirrors.aliyun.com/pypi/simple/",     # 阿里云
    "https://pypi.douban.com/simple/",             # 豆瓣
    "https://pypi.org/simple/",                    # 官方源（作为最后备选）
]

# PyTorch 专用源回退列表。
# 说明：
# - primary source 来自 pyproject.toml 中 [[tool.uv.index]] 定义的 PyTorch 源
# - 这里补充官方源之外的镜像，安装 torch 相关包时按顺序回退
PYTORCH_INDEX_FALLBACKS = {
    "https://download.pytorch.org/whl/cpu": [
        "https://mirror.sjtu.edu.cn/pytorch-wheels/cpu/",
        "https://mirrors.aliyun.com/pytorch-wheels/cpu/",
    ],
    "https://download.pytorch.org/whl/cu130": [
        "https://mirrors.aliyun.com/pytorch-wheels/cu130/",
    ],
    "https://download.pytorch.org/whl/cu126": [
        "https://mirrors.aliyun.com/pytorch-wheels/cu126/",
    ],
}

# 对部分 PyTorch 源使用自定义尝试顺序。
# 例如 cu130/cu126 优先走国内镜像，失败后再回退官方源。
PYTORCH_INDEX_PRIORITY = {
    "https://download.pytorch.org/whl/cu130": [
        "https://mirrors.aliyun.com/pytorch-wheels/cu130/",
        "https://mirror.sjtu.edu.cn/pytorch-wheels/cu130/",
        "https://download.pytorch.org/whl/cu130",
    ],
    "https://download.pytorch.org/whl/cu126": [
        "https://mirrors.aliyun.com/pytorch-wheels/cu126/",
        "https://mirror.sjtu.edu.cn/pytorch-wheels/cu126/",
        "https://download.pytorch.org/whl/cu126",
    ],
}


PYTORCH_OFFICIAL_INDEX_HOST = "download.pytorch.org"


def normalize_index_url(url):
    """统一 index-url 格式，便于做去重和映射。"""
    return (url or "").strip().rstrip("/")


def is_official_pytorch_index_url(url):
    """Return whether *url* points to the official HTTPS PyTorch index."""
    try:
        parsed = urlparse(str(url or "").strip())
    except (TypeError, ValueError):
        return False
    return (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower() == PYTORCH_OFFICIAL_INDEX_HOST
    )


def build_trusted_host_args(urls):
    """根据 URL 列表构建 pip 的 trusted-host 参数。"""
    import urllib.parse

    hosts = []
    for url in urls:
        parsed = urllib.parse.urlparse(url or "")
        if parsed.hostname and parsed.hostname not in hosts:
            hosts.append(parsed.hostname)
    return "".join(f" --trusted-host {host}" for host in hosts)


def get_pytorch_index_candidates(primary_index_url):
    """返回 PyTorch 包安装时应尝试的专用源列表。"""
    normalized_primary = normalize_index_url(primary_index_url)
    candidates = []
    seen = set()

    def add(url):
        normalized = normalize_index_url(url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            candidates.append(normalized)

    preferred_urls = PYTORCH_INDEX_PRIORITY.get(normalized_primary)
    if preferred_urls:
        for preferred_url in preferred_urls:
            add(preferred_url)
        return candidates

    add(normalized_primary)
    for fallback_url in PYTORCH_INDEX_FALLBACKS.get(normalized_primary, []):
        add(fallback_url)
    return candidates


# ============================================================
# pyproject.toml dependency groups 读取
# 依赖声明在 pyproject.toml 中：公共依赖 + cpu/cuda13.0/cuda12.6/rocm10.2/metal 五个后端组
# ============================================================
PYPROJECT_FILE = PATH_ROOT / 'pyproject.toml'
DEP_VARIANTS = ('cpu', 'cuda13.0', 'cuda12.6', 'rocm10.2', 'metal')
LEGACY_VARIANT_ALIASES = {
    'rocm7.2.1': 'rocm10.2',
    'rocm': 'rocm10.2',
    'amd': 'rocm10.2',
}

_pyproject_cache = None


def normalize_variant(name):
    """校验并规范化依赖方案（兼容旧方案别名如 rocm7.2.1）。"""
    if not name:
        return None
    name = str(name).strip().lower()
    name = LEGACY_VARIANT_ALIASES.get(name, name)
    return name if name in DEP_VARIANTS else None


def _load_pyproject():
    global _pyproject_cache
    if _pyproject_cache is None:
        import tomllib
        with open(PYPROJECT_FILE, 'rb') as f:
            _pyproject_cache = tomllib.load(f)
    return _pyproject_cache


def _dep_base_name(dep):
    """从依赖串中取出包名（去掉版本约束/extras/@url）"""
    import re
    m = re.match(r'^\s*([A-Za-z0-9._-]+)', dep or '')
    return m.group(1) if m else (dep or '').strip()


def _marker_applies(marker):
    """Evaluate a PEP 508 marker in the current interpreter environment."""
    if not marker:
        return True
    try:
        from packaging.markers import Marker
        return Marker(marker).evaluate()
    except Exception:
        # packaging is a bootstrap dependency; keep a dependency rather than
        # silently dropping it if marker evaluation is temporarily unavailable.
        return True


def _dependency_applies(dep):
    """Return whether a dependency string applies to this platform."""
    try:
        from packaging.requirements import Requirement
        marker = Requirement(dep).marker
    except Exception:
        return True
    return marker is None or marker.evaluate()


def _resolve_platform_source(name, sources):
    """把 tool.uv.sources 中按平台区分的 url/git 来源转成 pip 可用的依赖串。

    仅处理 url/git 类型来源（如 pydensecrf）；index 类型来源（torch 等）返回 None，
    交给 PyTorch 专用源逻辑处理。
    """
    entries = sources.get(name)
    if not entries:
        return None
    if isinstance(entries, dict):
        entries = [entries]
    for entry in entries:
        marker = entry.get('marker')
        if not _marker_applies(marker):
            continue
        if 'url' in entry:
            return f"{name} @ {entry['url']}"
        if 'git' in entry:
            return f"{name} @ git+{entry['git']}"
    return None


def get_variant_packages(variant):
    """从 pyproject.toml 取出公共依赖和指定 dependency group 的依赖列表。

    返回公共依赖与指定后端依赖组的完整包列表。
    """
    variant = normalize_variant(variant)
    if variant is None:
        raise RuntimeError(f'未知的依赖方案: {variant}，可选: {", ".join(DEP_VARIANTS)}')
    data = _load_pyproject()
    project = data.get('project', {})
    sources = data.get('tool', {}).get('uv', {}).get('sources', {})
    source_names = {k.lower() for k in sources}

    deps = list(project.get('dependencies', []))
    deps += list(data.get('dependency-groups', {}).get(variant, []))

    packages = []
    for dep in deps:
        if not _dependency_applies(dep):
            continue
        base_name = _dep_base_name(dep)
        if base_name.lower() in source_names:
            resolved = _resolve_platform_source(base_name, sources)
            if resolved:
                packages.append(resolved)
                continue
        packages.append(dep)
    return packages


def get_variant_index_url(variant):
    """获取变体对应的 PyTorch 主源。"""
    variant = normalize_variant(variant)
    if variant is None:
        return None
    data = _load_pyproject()
    tool_uv = data.get('tool', {}).get('uv', {})
    indexes = {}
    for idx in tool_uv.get('index', []):
        if idx.get('name') and idx.get('url'):
            indexes[idx['name']] = idx['url']
    torch_sources = tool_uv.get('sources', {}).get('torch', [])
    if isinstance(torch_sources, dict):
        torch_sources = [torch_sources]
    for entry in torch_sources:
        if (entry.get('group') == variant
                and entry.get('index') in indexes
                and _marker_applies(entry.get('marker'))):
            return indexes[entry['index']]
    return None


def is_python_version_valid():
    """检查Python版本是否符合要求"""
    if sys.version_info < PYTHON_VERSION_MIN:
        print(f'错误: 需要 Python {PYTHON_VERSION_MIN[0]}.{PYTHON_VERSION_MIN[1]}+ ')
        print(f'当前版本: Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')
        return False
    if sys.version_info[:2] > PYTHON_VERSION_MAX:
        print(f'错误: 仅支持 Python {PYTHON_VERSION_MAX[0]}.{PYTHON_VERSION_MAX[1]},不支持更高版本')
        print(f'当前版本: Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')
        print(f'请使用 Python {PYTHON_VERSION_MAX[0]}.{PYTHON_VERSION_MAX[1]} 版本')
        return False
    return True


def run(command, desc=None, errdesc=None, custom_env=None, live=False, timeout=None, capture_output=True):
    """执行系统命令
    
    Args:
        command: 要执行的命令
        desc: 描述信息
        errdesc: 错误描述
        custom_env: 自定义环境变量
        live: 是否实时显示输出（不捕获）
        timeout: 超时时间（秒），None 表示无超时
        capture_output: 是否捕获输出，False 时丢弃输出避免死锁
    """
    if desc is not None:
        print(desc)

    env = os.environ if custom_env is None else custom_env

    if live:
        # 实时模式：直接显示输出
        result = subprocess.run(command, shell=True, env=env)
        if result.returncode != 0:
            raise RuntimeError(f"""{errdesc or '命令执行错误'}.
命令: {command}
错误代码: {result.returncode}""")
        return ""

    if not capture_output:
        # 不捕获输出模式：丢弃输出避免死锁
        result = subprocess.run(
            command, 
            shell=True, 
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout
        )
        if result.returncode != 0:
            raise RuntimeError(f"""{errdesc or '命令执行错误'}.
命令: {command}
错误代码: {result.returncode}""")
        return ""

    # 捕获输出模式：使用 Popen + communicate 避免死锁
    try:
        process = subprocess.Popen(
            command,
            shell=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        
        # communicate() 会同时读取 stdout 和 stderr，避免死锁
        stdout_bytes, stderr_bytes = process.communicate(timeout=timeout)
        
        # 解码输出
        try:
            stdout = stdout_bytes.decode('utf-8', errors='ignore')
        except:
            try:
                stdout = stdout_bytes.decode('gbk', errors='ignore')
            except:
                stdout = str(stdout_bytes)
        
        try:
            stderr = stderr_bytes.decode('utf-8', errors='ignore')
        except:
            try:
                stderr = stderr_bytes.decode('gbk', errors='ignore')
            except:
                stderr = str(stderr_bytes)
        
        if process.returncode != 0:
            message = f"""{errdesc or '命令执行错误'}.
命令: {command}
错误代码: {process.returncode}
stdout: {stdout if stdout else '<empty>'}
stderr: {stderr if stderr else '<empty>'}
"""
            raise RuntimeError(message)
        
        return stdout
        
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()  # 清理剩余输出
        raise RuntimeError(f"""{errdesc or '命令超时'}.
命令: {command}
超时: {timeout}秒""")


def run_pip(args, desc=None):
    """使用pip安装包，支持多镜像源自动回退"""
    import urllib.parse
    
    def build_pip_command(pip_args, mirror_url=None):
        """构建pip命令"""
        index_url_line = f' --index-url {mirror_url}' if mirror_url else ''
        trusted_host_line = ''
        
        if mirror_url:
            parsed = urllib.parse.urlparse(mirror_url)
            if parsed.hostname:
                trusted_host_line += f' --trusted-host {parsed.hostname}'
            trusted_host_line += ' --trusted-host download.pytorch.org'
        
        return f'"{python}" -m pip {pip_args} --prefer-binary{index_url_line}{trusted_host_line} --disable-pip-version-check --no-warn-script-location'
    
    # 如果用户指定了 INDEX_URL，优先使用
    if index_url:
        mirrors_to_try = [index_url] + [m for m in MIRROR_URLS if m != index_url]
    else:
        mirrors_to_try = MIRROR_URLS.copy()
    
    last_error = None
    for i, mirror in enumerate(mirrors_to_try):
        try:
            mirror_name = urllib.parse.urlparse(mirror).hostname or mirror
            if i == 0:
                print(L(f"正在安装 {desc}...", f"Installing {desc}..."))
            else:
                print(L(f"尝试备用镜像源: {mirror_name}", f"Trying fallback mirror: {mirror_name}"))
            
            cmd = build_pip_command(args, mirror)
            result = subprocess.run(cmd, shell=True, env=os.environ)
            
            if result.returncode == 0:
                return ""
            else:
                last_error = f"返回码: {result.returncode}"
                print(L(f"镜像源 {mirror_name} 安装失败，{last_error}", f"Mirror {mirror_name} installation failed ({last_error})"))
                
        except Exception as e:
            last_error = str(e)
            print(L(f"镜像源 {mirror_name} 出错: {last_error}", f"Mirror {mirror_name} error: {last_error}"))
    
    raise RuntimeError(L(
        f"无法安装 {desc}，所有镜像源均失败。最后错误: {last_error}",
        f"Could not install {desc}; all mirrors failed. Last error: {last_error}",
    ))


# 需要从 PyTorch 源下载的包列表（包括 PyTorch 及其依赖）
PYTORCH_SOURCE_PACKAGES = [
    'torch', 'torchvision', 'torchaudio', 'xformers',
    # PyTorch 核心依赖
    'pytorch-triton', 'pytorch-triton-rocm', 'pytorch-triton-xpu',
    'torch-cuda80', 'torch-model-archiver', 'torch-tb-profiler',
    'torch-tensorrt', 'torchao', 'torchaudio', 'torchcodec',
    'torchcsprng', 'torchdata', 'torchmetrics', 'torchrec',
    'torchrec-cpu', 'torchserve', 'torchtext', 'torchvision',
    # NVIDIA CUDA 相关
    'nvidia-cublas-cu12', 'nvidia-cuda-cupti-cu12', 'nvidia-cuda-nvrtc-cu12',
    'nvidia-cuda-runtime-cu12', 'nvidia-cudnn-cu11', 'nvidia-cudnn-cu12',
    'nvidia-cudnn-cu13', 'nvidia-cufft-cu12', 'nvidia-cufile-cu12',
    'nvidia-curand-cu12', 'nvidia-cusolver-cu12', 'nvidia-cusparse-cu12',
    'nvidia-cusparselt-cu12', 'nvidia-nccl-cu12', 'nvidia-nvjitlink-cu12',
    'nvidia-nvshmem-cu12', 'nvidia-nvtx-cu12',
    # Intel oneAPI 相关
    'intel-cmplr-lib-rt', 'intel-cmplr-lib-ur', 'intel-cmplr-lic-rt',
    'intel-opencl-rt', 'intel-openmp', 'intel-pti', 'intel-sycl-rt',
    'oneccl', 'oneccl-devel', 'onemkl-sycl-blas', 'onemkl-sycl-dft',
    'onemkl-sycl-lapack', 'onemkl-sycl-rng', 'onemkl-sycl-sparse',
    # 其他 PyTorch 生态依赖
    'triton', 'triton-rocm', 'rocm', 'fbgemm-gpu', 'fbgemm-gpu-genai', 'flashinfer',
    'flashinfer-python', 'vllm', 'cuda-bindings', 'dpcpp-cpp-rt',
    'mpi-rt', 'tcmlib'
]

# 不应从 PyTorch 源下载的包（即使名字以 torch 开头）
PYTORCH_SOURCE_EXCLUDED = ['torchsummary', 'torchmetrics']


def is_pytorch_source_package(pkg_name):
    """检查是否是需要从 PyTorch 源下载的包"""
    pkg_lower = (pkg_name or '').lower()
    if pkg_lower in PYTORCH_SOURCE_EXCLUDED:
        return False
    for prefix in PYTORCH_SOURCE_PACKAGES:
        if pkg_lower.startswith(prefix):
            return True
    return False


def build_uninstall_command(packages, uv=None):
    """构建包卸载命令：优先使用 uv pip uninstall，兼容不含 pip 的 uv venv。"""
    if isinstance(packages, str):
        pkg_args = packages.strip()
    else:
        pkg_args = " ".join(packages)
    if uv is None:
        uv = find_uv()
    if uv:
        return f'{uv} pip uninstall --python "{python}" {pkg_args}'
    return f'"{python}" -m pip uninstall {pkg_args} -y'


def find_uv():
    """查找 uv 命令（返回可直接拼进命令行的字符串），找不到返回 None

    查找顺序: 打包目录自带 uv -> 系统 PATH -> 当前环境已安装的 uv 模块
    """
    for candidate in (PATH_ROOT / 'packaging' / 'uv.exe', PATH_ROOT / 'uv.exe'):
        if candidate.exists():
            return f'"{candidate}"'
    system_uv = shutil.which('uv')
    if system_uv:
        return f'"{system_uv}"'
    # 环境内 pip 安装过 uv 的情况（conda 旧环境兼容）
    try:
        import importlib.util
        if importlib.util.find_spec('uv') is not None:
            return f'"{python}" -m uv'
    except Exception:
        pass
    return None


def run_pip_packages_fallback(packages, primary_index_url, desc=None):
    """pip 逐包安装（未检测到 uv 时的回退路径），失败时从失败的包开始切换镜像重试"""
    import urllib.parse

    def build_pip_command(pip_args, index_source=None):
        index_url_line = f' --index-url {index_source}' if index_source else ''
        trusted_host_line = build_trusted_host_args([index_source, "https://download.pytorch.org"])
        return f'"{python}" -m pip {pip_args} --prefer-binary{index_url_line}{trusted_host_line} --disable-pip-version-check --no-warn-script-location'

    if index_url:
        mirrors_to_try = [index_url] + [m for m in MIRROR_URLS if m != index_url]
    else:
        mirrors_to_try = MIRROR_URLS.copy()

    total = len(packages)
    print(L(f"正在安装 {desc or '依赖'}... (共 {total} 个包)", f"Installing {desc or 'dependencies'}... ({total} packages)"))

    pkg_idx = 0
    while pkg_idx < total:
        pkg = packages[pkg_idx]
        pkg_display = pkg.split('==')[0].split('>=')[0].split('<=')[0].split('[')[0].split('@')[0].strip()
        print(L(f"[{pkg_idx + 1}/{total}] 安装 {pkg_display}...", f"[{pkg_idx + 1}/{total}] Installing {pkg_display}..."))

        use_primary = is_pytorch_source_package(pkg_display) and primary_index_url
        index_candidates = get_pytorch_index_candidates(primary_index_url) if use_primary else mirrors_to_try

        installed = False
        last_error = None
        for source_idx, current_index in enumerate(index_candidates):
            source_name = urllib.parse.urlparse(current_index).hostname or current_index
            if use_primary:
                print(L(f"    (使用 PyTorch 源: {current_index})", f"    (PyTorch index: {current_index})"))

            cmd = build_pip_command(f'install "{pkg}"', current_index)
            try:
                result = subprocess.run(cmd, shell=True, env=os.environ)
                if result.returncode == 0:
                    installed = True
                    break

                last_error = f"返回码: {result.returncode}"
                print(L(f"[失败] {pkg_display} 在 {source_name} 安装失败，{last_error}", f"[FAILED] Installing {pkg_display} from {source_name} failed ({last_error})"))
            except Exception as e:
                last_error = str(e)
                print(L(f"[错误] 安装 {pkg_display} 时出错: {e}", f"[ERROR] Installing {pkg_display} failed: {e}"))

            if source_idx + 1 < len(index_candidates):
                next_index = index_candidates[source_idx + 1]
                next_name = urllib.parse.urlparse(next_index).hostname or next_index
                print(L(f"[重试] 切换到镜像 {next_name}，从 {pkg_display} 重新开始...", f"[RETRY] Switching to mirror {next_name}; retrying {pkg_display}..."))

        if not installed:
            raise RuntimeError(L(f"无法安装 {pkg_display}，所有镜像源均失败。最后错误: {last_error}", f"Could not install {pkg_display}; all mirrors failed. Last error: {last_error}"))

        pkg_idx += 1

    print(L(f"[完成] {desc or '依赖'} 安装完成", f"[DONE] {desc or 'dependencies'} installed"))


def run_uv_packages(uv, packages, primary_index_url, desc=None):
    """使用 uv 批量安装包（快速路径）。

    PyTorch 相关包走 PyTorch 专用源（含镜像回退），其余包走 PyPI 镜像（含回退）。
    任一批次所有源都失败时抛异常，由调用方回退到 pip 逐包安装。
    """
    import urllib.parse

    # 缓存放到包目录所在磁盘：跨盘无法硬链接会退化成整份复制（慢且占双倍空间）
    os.environ.setdefault('UV_CACHE_DIR', str(PATH_ROOT / 'packaging' / 'uv_cache'))

    if primary_index_url:
        pytorch_pkgs = [p for p in packages if is_pytorch_source_package(_dep_base_name(p))]
    else:
        pytorch_pkgs = []
    normal_pkgs = [p for p in packages if p not in pytorch_pkgs]

    def uv_install(pkgs, install_index_url, find_links=None):
        quoted = ' '.join(f'"{p}"' for p in pkgs)
        cmd = f'{uv} pip install --python "{python}"'
        if find_links:
            cmd += f' --find-links {find_links}'
        if install_index_url:
            cmd += f' --index-url {install_index_url}'
        cmd += f' {quoted}'
        result = subprocess.run(cmd, shell=True, env=os.environ)
        return result.returncode == 0

    # 先装 PyTorch 相关包（按优先级回退：国内镜像优先，官方源兜底）
    # 官方源是标准 PEP 503 索引，直接当 --index-url 用；
    # 国内镜像是静态 wheel 目录，用 --find-links 解析，其余依赖走 PyPI 镜像
    if pytorch_pkgs:
        pypi_mirror = index_url or MIRROR_URLS[0]
        installed = False
        for candidate in get_pytorch_index_candidates(primary_index_url):
            if is_official_pytorch_index_url(candidate):
                print(f'[uv] 安装 PyTorch 相关包 ({len(pytorch_pkgs)} 个)，源: {candidate}')
                ok = uv_install(pytorch_pkgs, candidate)
            else:
                print(f'[uv] 安装 PyTorch 相关包 ({len(pytorch_pkgs)} 个)，镜像: {candidate} (find-links)')
                ok = uv_install(pytorch_pkgs, pypi_mirror, find_links=candidate)
            if ok:
                installed = True
                break
            print(f'[uv][失败] PyTorch 源 {candidate} 安装失败，尝试下一个源...')
        if not installed:
            raise RuntimeError('uv 安装 PyTorch 相关包失败（所有 PyTorch 源均失败）')

    # 再批量装其余包（走 PyPI 镜像，按顺序回退）
    if normal_pkgs:
        if index_url:
            mirrors_to_try = [index_url] + [m for m in MIRROR_URLS if m != index_url]
        else:
            mirrors_to_try = MIRROR_URLS.copy()
        installed = False
        for mirror in mirrors_to_try:
            mirror_name = urllib.parse.urlparse(mirror).hostname or mirror
            print(f'[uv] 批量安装 {len(normal_pkgs)} 个包，镜像: {mirror_name}')
            if uv_install(normal_pkgs, mirror):
                installed = True
                break
            print(f'[uv][失败] 镜像 {mirror_name} 安装失败，尝试下一个镜像...')
        if not installed:
            raise RuntimeError('uv 批量安装失败（所有镜像源均失败）')

    print(f'[完成] {desc or "依赖"} 安装完成 (uv)')


def run_pip_requirements(variant, desc=None, exclude_packages=None):
    """安装指定 dependency group 中的包，失败时从失败的包开始切换镜像重试

    Args:
        variant: 依赖方案 (cpu/gpu/amd/metal)
        desc: 描述信息
        exclude_packages: 需要排除的包名列表（小写），如 AMD 模式下跳过 PyTorch 生态包
    """
    # 从 pyproject.toml 读取包列表和 PyTorch 主源
    packages = get_variant_packages(variant)
    primary_index_url = get_variant_index_url(variant)
    if exclude_packages:
        excluded = {p.lower() for p in exclude_packages}
        packages = [p for p in packages if _dep_base_name(p).lower() not in excluded]

    run_pip_packages(packages, primary_index_url, desc or f'依赖方案 {variant}')


def run_pip_packages(packages, primary_index_url, desc=None):
    """安装包列表：检测到 uv 用 uv 批量安装（快），否则用 pip 逐包安装（兼容）"""
    if not packages:
        print(f"[警告] {desc or '依赖列表'} 中没有找到有效的依赖包")
        return
    uv = find_uv()
    if uv:
        run_uv_packages(uv, packages, primary_index_url, desc)
    else:
        print('[INFO] 未检测到 uv，使用 pip 逐包安装')
        run_pip_packages_fallback(packages, primary_index_url, desc)


def ensure_git_safe_directory():
    """确保当前目录在 Git safe.directory 列表中，解决所有权问题"""
    try:
        # 将项目根目录添加到 Git safe.directory
        subprocess.run(
            [git, 'config', '--global', '--add', 'safe.directory', str(PATH_ROOT)],
            capture_output=True,
            check=False
        )
    except Exception:
        pass  # 忽略错误，不影响后续操作


def restart_maintenance(action):
    """Restart into updated maintenance code while preserving auto-update flags."""
    if action not in {"install", "update"}:
        raise ValueError(f"Unsupported maintenance resume action: {action}")
    print(
        L(
            "代码更新完成，正在重新加载维护程序...",
            "Code updated. Reloading the maintenance program...",
        )
    )
    script_path = str(Path(__file__).resolve())
    command = [sys.executable, script_path, "--maintenance", f"--resume-{action}"]
    if AUTO_UPDATE_MODE:
        command.append("--auto-update")
    if UPDATE_BRANCH_OVERRIDE:
        command.extend(["--branch", UPDATE_BRANCH_OVERRIDE])
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        # os.execv may hand Windows an unquoted executable path. Popen receives
        # an argv sequence and therefore preserves bundled Python paths with spaces.
        try:
            subprocess.Popen(command, cwd=PATH_ROOT)
        except OSError as e:
            print(L(f'[错误] 无法重新加载维护程序: {e}',
                    f'[ERROR] Could not reload the maintenance program: {e}'))
            print(L('请重新运行安装/更新脚本，更新后的代码不会在当前进程中继续执行。',
                    'Run the install/update script again; the updated code will not continue in this process.'))
            raise SystemExit(1) from e
        raise SystemExit(0)
    try:
        os.execv(sys.executable, command)
    except OSError as e:
        print(L(f'[错误] 无法重新加载维护程序: {e}',
                f'[ERROR] Could not reload the maintenance program: {e}'))
        print(L('请重新运行安装/更新脚本，更新后的代码不会在当前进程中继续执行。',
                'Run the install/update script again; the updated code will not continue in this process.'))
        raise SystemExit(1) from e

def restart_desktop_ui():
    """Restart the desktop UI with the interpreter that completed maintenance."""
    command = [sys.executable, str(PATH_ROOT / "desktop_qt_ui" / "main.py")]
    kwargs = {"cwd": PATH_ROOT}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs["start_new_session"] = True

    print(L("正在重新启动桌面端...", "Restarting the desktop UI..."))
    sys.stdout.flush()
    try:
        subprocess.Popen(command, **kwargs)
        return True
    except OSError as exc:
        print(
            L(
                f"[错误] 更新完成，但无法重新启动桌面端: {exc}",
                f"[ERROR] Update finished, but the desktop UI could not restart: {exc}",
            )
        )
        return False


def detect_gpu(interactive=True):
    """检测GPU类型 - 使用多种方法以提高兼容性
    
    支持双显卡笔记本（如 NVIDIA 独显 + AMD 核显）：
    - 先列出所有检测到的显卡
    - 如果检测到多张显卡，让用户选择使用哪张
    - 每张显卡的类型和名称严格对应，不会张冠李戴
    """
    
    def classify_gpu_line(line):
        """对单行显卡名称进行分类，返回 GPU 类型或 None"""
        if not line:
            return None
        upper = line.upper()
        if any(kw in upper for kw in ["NVIDIA", "GEFORCE", "GTX", "RTX", "QUADRO", "TESLA"]):
            return "NVIDIA"
        if any(kw in upper for kw in ["AMD", "RADEON", "ATI"]):
            return "AMD"
        if any(kw in upper for kw in ["INTEL", "HD GRAPHICS", "UHD GRAPHICS", "IRIS", "ARC"]):
            return "Intel"
        return None
    
    def parse_all_gpus(output):
        """从多行输出中解析所有显卡，返回 [(type, name), ...] 列表"""
        if not output:
            return []
        results = []
        seen_names = set()
        for line in output.strip().split('\n'):
            line = line.strip()
            if not line or line.startswith('NAME') or line.startswith('---'):
                continue
            if 'REG_SZ' in line:
                line = line.split('REG_SZ', 1)[1].strip()
            gpu_type = classify_gpu_line(line)
            if gpu_type and line not in seen_names:
                results.append((gpu_type, line))
                seen_names.add(line)
        return results

    def normalize_gpu_name(gpu_name):
        """标准化显卡名称，用于跨检测方式去重。"""
        return ' '.join((gpu_name or '').strip().split()).upper()

    def add_gpu_results(all_gpus, gpu_results):
        """合并多种检测方式的结果，避免第一个 API 只返回核显。"""
        seen_names = {normalize_gpu_name(name) for _, name in all_gpus}
        for gpu_type, gpu_name in gpu_results:
            key = normalize_gpu_name(gpu_name)
            if key and key not in seen_names:
                all_gpus.append((gpu_type, gpu_name))
                seen_names.add(key)

    def is_integrated_gpu(gpu_type, gpu_name):
        """判断是否为核显/低性能显示适配器。"""
        upper = (gpu_name or '').upper()

        # 先排除常见独显标记，避免把 "Radeon RX ... Graphics" 误判为核显。
        discrete_markers = [
            ' RX ', 'RX ', 'RADEON PRO', 'PRO W', 'MI300', 'MI350',
            'GEFORCE', 'RTX', 'GTX', 'QUADRO', 'TESLA', 'ARC A', 'ARC B',
        ]
        if any(marker in upper for marker in discrete_markers):
            return False

        if gpu_type == 'AMD':
            return any(kw in upper for kw in [
                'RADEON(TM) GRAPHICS',
                'AMD RADEON(TM) GRAPHICS',
                'AMD RADEON GRAPHICS',
                'RADEON GRAPHICS',
            ])
        if gpu_type == 'Intel':
            return 'ARC' not in upper
        return 'BASIC DISPLAY ADAPTER' in upper
    
    def check_nvidia_cuda_version():
        """检查 NVIDIA CUDA 驱动版本"""
        try:
            # 尝试运行 nvidia-smi 获取驱动版本
            cmd = 'nvidia-smi --query-gpu=driver_version --format=csv,noheader'
            output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
            driver_version = output.strip().split('\n')[0].strip()
            
            # 尝试从nvidia-smi直接输出获取CUDA版本
            # nvidia-smi输出的第一行通常包含CUDA版本信息
            try:
                cmd_full = 'nvidia-smi'
                full_output = subprocess.check_output(cmd_full, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
                # 解析 "CUDA Version: X.Y" 格式
                import re
                # 兼容新旧 nvidia-smi 输出格式: "CUDA Version: 12.8" / "CUDA UMD Version: 13.3"
                cuda_match = re.search(r'CUDA (?:UMD )?Version:\s*(\d+\.\d+)', full_output)
                if cuda_match:
                    cuda_version = cuda_match.group(1)
                    cuda_major = int(cuda_version.split('.')[0])
                    return cuda_major, cuda_version, driver_version
            except:
                pass
            
            # 如果无法获取CUDA版本，返回驱动版本
            return None, None, driver_version
        except Exception:
            return None, None, None
    
    def prompt_user_choose_gpu(all_gpus, interactive=True):
        """选择多显卡中的计算设备；非交互模式直接采用默认设备。"""
        # 只有一张显卡，直接返回
        if len(all_gpus) <= 1:
            return all_gpus[0]
        
        options = []
        for gpu_type, gpu_name in all_gpus:
            options.append((gpu_type, gpu_name))

        def get_gpu_priority(gpu_info):
            gpu_type, gpu_name = gpu_info
            if gpu_type == 'NVIDIA':
                return 400
            if gpu_type == 'AMD':
                detected_gfx, _, has_torch = detect_amd_gfx_version(gpu_name)
                if has_torch:
                    return 350
                if not is_integrated_gpu(gpu_type, gpu_name):
                    return 250
                return 100
            if gpu_type == 'Intel':
                return 180 if not is_integrated_gpu(gpu_type, gpu_name) else 80
            return 0

        default_idx = 1
        max_priority = -1
        for idx, gpu_info in enumerate(options, 1):
            priority = get_gpu_priority(gpu_info)
            if priority > max_priority:
                max_priority = priority
                default_idx = idx
            
        # 检查是否配置了环境变量来跳过手动选择
        env_choice = os.environ.get('MANGAT_SELECTED_GPU')
        if env_choice:
            env_choice = env_choice.strip().upper()
            # 1. 尝试匹配序号 (如 "1", "2")
            if env_choice.isdigit():
                choice_idx = int(env_choice)
                if 1 <= choice_idx <= len(options):
                    selected = options[choice_idx - 1]
                    print(f"检测到环境变量 MANGAT_SELECTED_GPU={env_choice}，已自动选择显卡: {selected[1]}")
                    return selected
            # 2. 尝试匹配显卡类型 (如 "NVIDIA", "AMD")。同类型多卡时选优先级最高的。
            type_matches = [
                (gpu_type, gpu_name)
                for gpu_type, gpu_name in options
                if gpu_type.upper() == env_choice
            ]
            if type_matches:
                selected = max(type_matches, key=get_gpu_priority)
                print(f"检测到环境变量 MANGAT_SELECTED_GPU={env_choice}，已自动选择显卡: {selected[1]}")
                return selected
            # 3. 尝试模糊匹配显卡名称 (如 "4070", "780M")
            for gpu_type, gpu_name in options:
                if env_choice in gpu_name.upper():
                    print(f"检测到环境变量 MANGAT_SELECTED_GPU={env_choice}，已自动选择显卡: {gpu_name}")
                    return gpu_type, gpu_name
        
        # 多张显卡，提示用户选择
        if not interactive:
            # 自动更新不能阻塞等待输入；沿用同一套默认优先级。
            return options[default_idx - 1]

        print()
        print('=' * 55)
        print('检测到多张显卡')
        print('=' * 55)
        print()
        
        for idx, (gpu_type, gpu_name) in enumerate(options, 1):
            hint_parts = []
            if gpu_type == 'NVIDIA':
                hint_parts.append('CUDA')
            elif gpu_type == 'AMD':
                detected_gfx, _, has_torch = detect_amd_gfx_version(gpu_name)
                if has_torch:
                    hint_parts.append('ROCm 支持')
                else:
                    hint_parts.append('ROCm 未确认')
            elif gpu_type == 'Intel':
                hint_parts.append('支持有限')

            if is_integrated_gpu(gpu_type, gpu_name):
                hint_parts.append('核显/低性能')
            if idx == default_idx:
                hint_parts.append('推荐')

            hint = f" ({', '.join(hint_parts)})" if hint_parts else ''
            print(f'  [{idx}] {gpu_name}{hint}')
        
        print()
        print(f'  默认选择: [{default_idx}]')
        print()
        
        while True:
            choice = input(f'请选择要使用的显卡 (1-{len(options)}, 默认{default_idx}): ').strip()
            if choice == '':
                return options[default_idx - 1]
            try:
                choice_int = int(choice)
                if 1 <= choice_int <= len(options):
                    return options[choice_int - 1]
            except ValueError:
                pass
            print(f'无效输入，请输入 1 到 {len(options)} 之间的数字')
    
    try:
        if sys.platform == 'win32':
            # Windows 系统：尝试多种检测方式（优先使用无需安装的方法）
            all_gpus = []
            
            # 方法1: 尝试 PowerShell Get-CimInstance（Windows 8+，无需额外工具）
            try:
                cmd = 'powershell -NoProfile -Command "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name"'
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
                add_gpu_results(all_gpus, parse_all_gpus(output))
            except Exception:
                pass
            
            # 方法2: 尝试 wmic（经典方法，兼容老系统）
            try:
                cmd = 'wmic path win32_VideoController get name'
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
                add_gpu_results(all_gpus, parse_all_gpus(output))
            except Exception:
                pass
            
            # 方法3: 尝试 PowerShell Get-WmiObject（更老的 PowerShell）
            try:
                cmd = 'powershell -NoProfile -Command "Get-WmiObject Win32_VideoController | Select-Object -ExpandProperty Name"'
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
                add_gpu_results(all_gpus, parse_all_gpus(output))
            except Exception:
                pass
            
            # 方法4: 尝试读取注册表（最底层的方法）
            try:
                cmd = 'reg query "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}" /s /v DriverDesc'
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='gbk', errors='ignore')
                add_gpu_results(all_gpus, parse_all_gpus(output))
            except Exception:
                pass
            
            # 方法5: 尝试使用 wmi Python 库（需要额外安装，作为最后备选）
            if not all_gpus:
                try:
                    try:
                        import wmi
                    except ImportError:
                        try:
                            import subprocess as sp
                            print('正在安装 wmi 库以进行显卡检测...')
                            sp.run([python, '-m', 'pip', 'install', 'wmi', '--quiet'], check=True, timeout=30)
                            import wmi
                            print('wmi 库安装成功')
                        except Exception:
                            raise ImportError('wmi 库安装失败')
                    
                    c = wmi.WMI()
                    seen_names = set()
                    for gpu in c.Win32_VideoController():
                        gpu_type = classify_gpu_line(gpu.Name)
                        if gpu_type and gpu.Name not in seen_names:
                            all_gpus.append((gpu_type, gpu.Name))
                            seen_names.add(gpu.Name)
                except (ImportError, Exception):
                    pass
            
            # 处理检测结果
            if all_gpus:
                if len(all_gpus) > 1:
                    gpu_type, gpu_name = prompt_user_choose_gpu(all_gpus, interactive=interactive)
                else:
                    # 单张显卡：直接使用第一个
                    gpu_type, gpu_name = all_gpus[0]
                
                # 如果选择了 NVIDIA，补充驱动 CUDA 上限与显卡计算能力。
                if gpu_type == "NVIDIA":
                    cuda_major, cuda_version, driver_version = check_nvidia_cuda_version()
                    compute_capability = detect_nvidia_compute_capability(gpu_name)
                    return gpu_type, gpu_name, cuda_major, cuda_version, driver_version, compute_capability
                return gpu_type, gpu_name, None, None, None, None
                
        else:
            # macOS: 特殊处理 Apple Silicon
            if sys.platform == 'darwin':
                try:
                    # 检测是否是 Apple Silicon (M1/M2/M3/M4 等)
                    import platform
                    machine = platform.machine()
                    
                    if machine == 'arm64':
                        # Apple Silicon Mac，使用 system_profiler 获取芯片信息
                        try:
                            output = subprocess.check_output(
                                "system_profiler SPHardwareDataType | grep 'Chip'",
                                shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5
                            )
                            # 解析芯片名称，例如 "Chip: Apple M4 Pro"
                            chip_name = ""
                            for line in output.strip().split('\n'):
                                if 'Chip' in line:
                                    parts = line.split(':')
                                    if len(parts) >= 2:
                                        chip_name = parts[1].strip()
                                        break
                            
                            if chip_name and ('M1' in chip_name or 'M2' in chip_name or 
                                              'M3' in chip_name or 'M4' in chip_name or
                                              'Apple' in chip_name):
                                # Apple Silicon，支持 Metal
                                return "AppleSilicon", chip_name, None, None, None, None
                        except Exception:
                            pass
                        
                        # 如果无法获取具体芯片名称，但确定是 arm64，仍然返回 Apple Silicon
                        return "AppleSilicon", "Apple Silicon", None, None, None, None
                    
                    # Intel Mac，继续使用下面的通用检测逻辑
                except Exception:
                    pass
            
            # Linux 或 Intel Mac: 使用lspci或其他工具
            all_gpus = []
            try:
                output = subprocess.check_output("lspci | grep -i vga", shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='utf-8', errors='ignore')
                all_gpus = parse_all_gpus(output)
            except:
                pass
            
            # 尝试使用 lshw (Linux only) 作为补充
            if not all_gpus:
                try:
                    output = subprocess.check_output("lshw -C display 2>/dev/null | grep 'product:'", shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5, encoding='utf-8', errors='ignore')
                    all_gpus = parse_all_gpus(output)
                except:
                    pass
            
            if all_gpus:
                if len(all_gpus) > 1:
                    gpu_type, gpu_name = prompt_user_choose_gpu(all_gpus, interactive=interactive)
                else:
                    gpu_type, gpu_name = all_gpus[0]
                
                if gpu_type == "NVIDIA":
                    cuda_major, cuda_version, driver_version = check_nvidia_cuda_version()
                    compute_capability = detect_nvidia_compute_capability(gpu_name)
                    return gpu_type, gpu_name, cuda_major, cuda_version, driver_version, compute_capability
                return gpu_type, gpu_name, None, None, None, None
                
    except Exception:
        pass
    
    return "CPU", "", None, None, None, None


WINDOWS_ROCM_INDEX_URL = "https://stable.repo.amd.com/rocm/whl-next/"
WINDOWS_ROCM_TORCH_VERSION = "2.15.0+rocm10.2.0"
WINDOWS_ROCM_TORCHVISION_VERSION = "0.29.2+rocm10.2.0"
WINDOWS_ROCM_DRIVER_REQUIREMENT = "Windows 11 + AMD Adrenalin 26.11.2+"
WINDOWS_ROCM_DEFAULT_GFX_TARGETS = (
    "gfx1100", "gfx1101", "gfx1102", "gfx1103",
    "gfx1150", "gfx1151", "gfx1152", "gfx1153",
    "gfx1200", "gfx1201",
)
WINDOWS_ROCM_AVAILABLE_GFX_EXTRAS = frozenset({
    *WINDOWS_ROCM_DEFAULT_GFX_TARGETS,
    "gfx1010", "gfx1011", "gfx1012",
    "gfx1030", "gfx1031", "gfx1032", "gfx1033", "gfx1034", "gfx1035", "gfx1036",
    "gfx908", "gfx90a",
})
ROCM_GFX_FAMILY_PACKAGES = {
    "gfx1100": ("gfx110x",),
    "gfx1101": ("gfx110x",),
    "gfx1102": ("gfx110x",),
    "gfx1103": ("gfx110x",),
    "gfx1150": ("gfx115x",),
    "gfx1151": ("gfx115x",),
    "gfx1152": ("gfx115x",),
    "gfx1153": ("gfx115x",),
    "gfx1200": ("gfx12-0",),
    "gfx1201": ("gfx12-0",),
}
ROCM_DEVICE_PACKAGE_PREFIXES = (
    "amd-torch-device-",
    "amd-torchvision-device-",
    "rocm-sdk-device-",
)
ROCM_FAMILY_TAGS = frozenset(
    tag for tags in ROCM_GFX_FAMILY_PACKAGES.values() for tag in tags
)


def normalize_rocm_gfx_arch(raw_arch):
    """把 gcnArchName（如 'gfx1103:xnack-'）规范化为纯架构名（如 'gfx1103'）。"""
    import re
    base = (raw_arch or "").strip().lower().split(":", 1)[0]
    return base if re.fullmatch(r"gfx[0-9a-z]+", base) else None


def detect_local_rocm_gfx_archs():
    """在子进程中枚举本机全部可见 AMD ROCm GPU 的真实 gcnArchName 列表。

    临时清除 HIP/ROCR/CUDA 可见设备过滤变量，确保双 A 卡（独显 + 核显）
    同时被识别，避免误删另一张卡的架构包。检测失败或非 ROCm 环境返回空列表。
    """
    code = """
import torch
if not (getattr(torch.version, 'hip', None) and torch.cuda.is_available()):
    raise SystemExit(0)
archs = []
for idx in range(torch.cuda.device_count()):
    props = torch.cuda.get_device_properties(idx)
    arch = getattr(props, 'gcnArchName', '') or ''
    if arch:
        archs.append(arch)
print('\\n'.join(archs))
"""
    clean_env = os.environ.copy()
    for var in ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"):
        clean_env.pop(var, None)
    try:
        result = subprocess.run(
            [python, "-c", code],
            capture_output=True,
            text=True,
            timeout=PYTORCH_DETECTION_TIMEOUT,
            encoding="utf-8",
            errors="ignore",
            env=clean_env,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    archs = []
    for line in result.stdout.splitlines():
        normalized = normalize_rocm_gfx_arch(line)
        if normalized and normalized not in archs:
            archs.append(normalized)
    return sorted(archs)


def list_installed_rocm_device_packages():
    """返回当前环境中已安装的 ROCm 按架构拆分包名列表（小写规范化）。"""
    import importlib.metadata

    def _normalize_pkg_name(name):
        return (name or "").strip().lower().replace("_", "-")

    pkgs = []
    try:
        if os.path.abspath(python) == os.path.abspath(sys.executable):
            raw_names = [
                dist.metadata.get("Name") or ""
                for dist in importlib.metadata.distributions()
            ]
        else:
            res = subprocess.run(
                [
                    python,
                    "-c",
                    "import importlib.metadata as m; "
                    "print('\\n'.join((d.metadata.get('Name') or '') for d in m.distributions()))",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                encoding="utf-8",
                errors="ignore",
            )
            if res.returncode != 0:
                return []
            raw_names = res.stdout.splitlines()
        seen = set()
        for raw in raw_names:
            name = _normalize_pkg_name(raw)
            if name and name not in seen and name.startswith(ROCM_DEVICE_PACKAGE_PREFIXES):
                seen.add(name)
                pkgs.append(name)
    except Exception:
        return []
    return sorted(pkgs)


def is_rocm_single_chip_tag(tag):
    """判断 ROCm 设备包后缀是否为单芯片十六进制架构（排除 gfx110x/gfx12-0/gfx103x 等家族共享包）。"""
    import re
    return bool(re.fullmatch(r"gfx[0-9a-f]+", (tag or "").strip().lower()))


def has_multiple_rocm_device_packages(installed_packages=None):
    """判断是否安装了多套 AMD ROCm 单芯片架构包（常见于离线多架构便携包）。"""
    pkgs = (
        list_installed_rocm_device_packages()
        if installed_packages is None
        else installed_packages
    )
    chip_tags = set()
    for pkg in pkgs:
        norm = (pkg or "").strip().lower().replace("_", "-")
        for prefix in ROCM_DEVICE_PACKAGE_PREFIXES:
            if norm.startswith(prefix):
                tag = norm[len(prefix):]
                if tag and is_rocm_single_chip_tag(tag) and tag not in ROCM_FAMILY_TAGS:
                    chip_tags.add(tag)
                break
    return len(chip_tags) > 1


def find_redundant_rocm_device_packages(installed_packages, local_gfx_archs):
    """计算可安全卸载的非本机 AMD ROCm 架构包列表。

    安全守则：
    - local_gfx_archs 为空时绝不删除任何包；
    - 本机架构必须至少命中 1 个已安装的单芯片包，防止未知/未入包核显导致全删；
    - 始终保留本机全部可见 GPU 的单芯片包及其依赖的家族共享包（gfx110x/115x/12-0），
      且绝不删除未在已知家族映射表中的未知家族共享包（如实验性 gfx103x/gfx10-3）。
    """
    normalized_local = []
    for raw in local_gfx_archs or ():
        arch = normalize_rocm_gfx_arch(raw)
        if arch and arch not in normalized_local:
            normalized_local.append(arch)
    if not normalized_local:
        return []

    keep_tags = set(normalized_local)
    for arch in normalized_local:
        keep_tags.update(ROCM_GFX_FAMILY_PACKAGES.get(arch, ()))

    matched_local_chip = False
    candidates = []
    for pkg in installed_packages or ():
        norm = (pkg or "").strip().lower().replace("_", "-")
        matched_prefix = None
        for prefix in ROCM_DEVICE_PACKAGE_PREFIXES:
            if norm.startswith(prefix):
                matched_prefix = prefix
                break
        if matched_prefix is None:
            continue
        tag = norm[len(matched_prefix):]
        if tag in normalized_local:
            matched_local_chip = True
        if tag not in keep_tags and (is_rocm_single_chip_tag(tag) or tag in ROCM_FAMILY_TAGS):
            candidates.append(norm)

    if not matched_local_chip:
        return []
    return sorted(set(candidates))


def prune_unused_rocm_device_packages(*, interactive=True, quiet_if_none=False):
    """按本机全部可见 AMD GPU 安全卸载冗余的 ROCm 10.2 架构包以释放磁盘空间。"""
    if sys.platform != "win32":
        if not quiet_if_none:
            print(L(
                "[信息] 仅 Windows 多架构便携包需要清理非本机 AMD 架构包。",
                "[INFO] Pruning unused AMD architecture packages is only needed on Windows portable builds.",
            ))
        return True

    installed_device_pkgs = list_installed_rocm_device_packages()
    if not has_multiple_rocm_device_packages(installed_device_pkgs):
        if not quiet_if_none:
            print(L(
                "[信息] 当前环境未检测到多余的 AMD ROCm 架构包，无需清理。",
                "[INFO] No redundant AMD ROCm architecture packages were found.",
            ))
        return True

    local_archs = detect_local_rocm_gfx_archs()
    if not local_archs:
        if not quiet_if_none:
            print(L(
                "[跳过] 未通过 ROCm 检测到可用的本机 AMD GPU，为防止误删已跳过清理。",
                "[SKIP] No active local AMD ROCm GPU detected; skipping cleanup to avoid breaking the runtime.",
            ))
        return True

    redundant = find_redundant_rocm_device_packages(installed_device_pkgs, local_archs)
    if not redundant:
        if not quiet_if_none:
            print(L(
                "[信息] 当前没有可安全清理的冗余 AMD ROCm 架构包。",
                "[INFO] No redundant AMD ROCm architecture packages can be safely removed.",
            ))
        return True

    kept_families = sorted({
        fam for arch in local_archs for fam in ROCM_GFX_FAMILY_PACKAGES.get(arch, ())
    })
    kept_summary = ", ".join(local_archs + kept_families)
    print()
    print("=" * 50)
    print(L("检测到冗余的 AMD ROCm 多架构包", "Redundant AMD ROCm Architecture Packages Found"))
    print("=" * 50)
    print(L(f"本机检测到的 AMD GPU 架构（将保留）: {kept_summary}",
            f"Detected local AMD GPU arch(s) (will keep): {kept_summary}"))
    print(L(f"可安全卸载的非本机架构包数量: {len(redundant)} 个（约可释放 3~5 GB 磁盘空间）",
            f"Unused architecture packages to remove: {len(redundant)} (~3-5 GB disk space)"))
    print(L("提示: 如果该便携包需要在多台不同型号 AMD 显卡的电脑间移动使用，请选择 n 保留全部架构。",
            "Note: Choose 'n' if you move this portable folder across PCs with different AMD GPUs."))
    print()

    if not interactive:
        return True

    confirm = input(L(
        "是否清理这些非本机 AMD 架构包? (y/n, 默认n): ",
        "Remove these unused AMD architecture packages? (y/n, default n): ",
    )).strip().lower()
    if confirm not in ("y", "yes"):
        print(L("已保留全部 AMD 架构包。", "Kept all AMD architecture packages."))
        return True

    uninstall_cmd = build_uninstall_command(redundant)
    try:
        run(
            uninstall_cmd,
            L("正在卸载非本机 AMD ROCm 架构包...", "Uninstalling unused AMD ROCm architecture packages..."),
            L("卸载冗余 AMD 架构包失败", "Failed to uninstall unused AMD architecture packages"),
            live=True,
        )
        print(L("[OK] 冗余 AMD ROCm 架构包已清理完成。",
                "[OK] Unused AMD ROCm architecture packages removed."))
        return True
    except Exception as exc:
        print(L(f"[警告] 清理冗余 AMD 架构包时出错: {exc}",
                f"[WARNING] Failed to prune unused AMD architecture packages: {exc}"))
        return False


def build_windows_rocm_install_specs(amd_gfx_version=None):
    """构建 Windows ROCm 10.2 的 torch/torchvision 安装规格。

    识别到具体 Windows gfx 架构时只拉取单架构 device wheel，避免下载无关架构；
    无法识别具体架构时回退到消费级 RDNA 3/3.5/4 多架构集合。
    """
    gfx = (amd_gfx_version or "").strip().lower()
    if gfx in WINDOWS_ROCM_AVAILABLE_GFX_EXTRAS:
        extras = f"device-{gfx}"
    else:
        extras = ",".join(f"device-{target}" for target in WINDOWS_ROCM_DEFAULT_GFX_TARGETS)
    return [
        f"torch[{extras}]=={WINDOWS_ROCM_TORCH_VERSION}",
        f"torchvision[{extras}]=={WINDOWS_ROCM_TORCHVISION_VERSION}",
    ]


def detect_amd_gfx_version(gpu_name):
    """根据 AMD 显卡名称检测对应的 gfx 版本
    
    返回: (gfx_version, architecture_name, has_torch_support) 或 (None, None, False)
    """
    if not gpu_name:
        return None, None, False
    
    gpu_name_upper = gpu_name.upper()
    is_linux = sys.platform != 'win32'
    
    # AMD 显卡型号到 gfx 版本的映射（ROCm 10.2 + PyTorch 2.15/2.16）
    amd_gpu_mapping = {
        # RDNA 4 架构 (RX 9000 系列) - 支持
        'gfx1201': {
            'keywords': ['9070 XT', '9070 GRE', 'RX 9070', 'R9700'],
            'name': 'RDNA 4 (RX 9070 系列 / AI PRO R9700)',
            'has_torch': True
        },
        'gfx1200': {
            'keywords': ['9060 XT', 'RX 9060', 'RX 9050', 'R9600'],
            'name': 'RDNA 4 (RX 9060 / RX 9050 / AI PRO R9600)',
            'has_torch': True
        },

        # RDNA 3.5 APU (Strix Halo / Strix Point / Krackan Point) - 支持
        'gfx1151': {
            'keywords': ['STRIX HALO', '8060S', '8050S', '8040S'],
            'name': 'RDNA 3.5 Strix Halo (Radeon 8060S / 8050S / 8040S)',
            'has_torch': True
        },
        'gfx1150': {
            'keywords': ['890M', '880M'],
            'name': 'RDNA 3.5 Strix Point APU (Radeon 890M / 880M)',
            'has_torch': True
        },
        'gfx1152': {
            'keywords': ['860M', '840M'],
            'name': 'RDNA 3.5 Krackan Point APU (Radeon 860M / 840M)',
            'has_torch': True
        },
        'gfx1153': {
            'keywords': ['820M'],
            'name': 'RDNA 3.5 APU (Radeon 820M)',
            'has_torch': True
        },

        # RDNA 3 架构 (RX 7000 / PRO W7000 / Radeon 780M 等) - 支持
        'gfx1100': {
            'keywords': ['7900 XTX', '7900 XT', '7900 GRE', '7900M', 'W7900', 'W7800'],
            'name': 'RDNA 3 (RX 7900 系列 / PRO W7900/W7800)',
            'has_torch': True
        },
        'gfx1101': {
            'keywords': ['7800 XT', '7700 XT', 'W7700'],
            'name': 'RDNA 3 (RX 7800 XT / RX 7700 XT / PRO W7700)',
            'has_torch': True
        },
        'gfx1102': {
            'keywords': ['7700S', '7600 XT', '7600S', '7600M', 'RX 7600', 'W7600', 'W7500', 'FRAMEWORK LAPTOP 16'],
            'name': 'RDNA 3 (RX 7600 / RX 7700S / PRO W7600/W7500)',
            'has_torch': True
        },
        'gfx1103': {
            'keywords': ['780M', '760M', '740M'],
            'name': 'RDNA 3 APU (Radeon 780M / 760M / 740M)',
            'has_torch': True
        },

        # CDNA 数据中心系列 - 仅 Linux 支持
        'gfx942': {
            'keywords': ['MI300A', 'MI300X'],
            'name': 'CDNA 3 (MI300A/MI300X)',
            'has_torch': is_linux
        },
        'gfx950': {
            'keywords': ['MI350X', 'MI355X'],
            'name': 'CDNA 4 (MI350X/MI355X)',
            'has_torch': is_linux
        },

        # RDNA 2 架构 (RX 6000 系列) - 索引存在实验性 wheel，未官方验证，允许强制安装
        'gfx1030': {
            'keywords': ['6950', '6900', '6800'],
            'name': 'RDNA 2 (RX 6800/6900 系列) - 实验性/未验证',
            'has_torch': False
        },
        'gfx1031': {
            'keywords': ['6750', '6700'],
            'name': 'RDNA 2 (RX 6700 系列) - 实验性/未验证',
            'has_torch': False
        },
        'gfx1032': {
            'keywords': ['6650', '6600'],
            'name': 'RDNA 2 (RX 6600 系列) - 实验性/未验证',
            'has_torch': False
        },
        'gfx1034': {
            'keywords': ['6500', '6400'],
            'name': 'RDNA 2 (RX 6500/6400 系列) - 实验性/未验证',
            'has_torch': False
        },

        # RDNA 1 架构 (RX 5000 系列) - 实验性/未验证
        'gfx1010': {
            'keywords': ['5700', '5600'],
            'name': 'RDNA 1 (RX 5700/5600 系列) - 实验性/未验证',
            'has_torch': False
        },
        'gfx1012': {
            'keywords': ['5500'],
            'name': 'RDNA 1 (RX 5500 系列) - 实验性/未验证',
            'has_torch': False
        },

        # Vega 架构 - 不支持
        'gfx90X-dcgpu': {
            'keywords': ['VEGA', 'RADEON VII', 'MI25', 'MI50', 'MI60'],
            'name': 'Vega (Radeon VII / MI50/60) - 不支持 PyTorch',
            'has_torch': False
        },
    }
    
    # 尝试匹配
    for gfx_version, info in amd_gpu_mapping.items():
        for keyword in info['keywords']:
            if keyword in gpu_name_upper:
                return gfx_version, info['name'], info.get('has_torch', False)
    
    return None, None, False


def print_supported_amd_gpu_types():
    """打印当前支持的 AMD 显卡类型"""
    print('当前支持的 AMD 显卡类型 (ROCm 10.2):')
    print('  - RDNA 4: RX 9070 / RX 9070 XT / AI PRO R9700 (gfx1201), RX 9060 / RX 9060 XT (gfx1200)')
    print('  - RDNA 3.5 APU: Strix Halo 8060S/8050S (gfx1151), Radeon 890M/880M (gfx1150), 860M/840M (gfx1152), 820M (gfx1153)')
    print('  - RDNA 3 独显: RX 7900 系列 (gfx1100), RX 7800/7700 XT (gfx1101), RX 7600 / RX 7700S (gfx1102)')
    print('  - RDNA 3 APU: Radeon 780M / 760M / 740M (gfx1103)')
    print('  - Linux 数据中心: MI300A / MI300X (gfx942), MI350X / MI355X (gfx950)')
    print(f'  ⚠️  Windows 版 ROCm 10.2 PyTorch 需要 {WINDOWS_ROCM_DRIVER_REQUIREMENT}')


def choose_when_amd_unsupported():
    """AMD 不支持时给用户选择，默认 CPU"""
    print()
    print('⚠️  当前显卡不在 AMD ROCm PyTorch 支持列表中。')
    print_supported_amd_gpu_types()
    print()
    print('请选择:')
    print('  [1] 使用 CPU 版本 (默认, 推荐)')
    print('  [2] 强制安装 AMD 版本 (实验性, 可能失败)')
    print('  [3] 退出安装')
    print()

    while True:
        choice = input('请选择 (1/2/3, 默认1): ').strip()
        if choice in ['', '1']:
            return 'cpu'
        elif choice == '2':
            return 'force_amd'
        elif choice == '3':
            return 'exit'
        else:
            print('无效输入,请输入 1, 2 或 3')


PYTORCH_DETECTION_TIMEOUT = 60
VC_REDIST_X64_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
PYTORCH_RUNTIME_BROKEN_MARKERS = ("安装损坏", "WinError 1114", "DLL")


def extract_rocm_version(torch_version):
    """从 torch.__version__ 提取真实的 ROCm 发行版本号（如 2.15.0+rocm10.2.0 -> 10.2.0）。"""
    import re
    match = re.search(r'\+rocm([0-9]+(?:\.[0-9]+)*)', str(torch_version or ''), re.IGNORECASE)
    return match.group(1) if match else None


def format_rocm_pytorch_detail(torch_version, hip_version):
    """区分 ROCm 发行版本与底层 HIP 版本，避免将 HIP 版本号误标为 ROCm 版本。"""
    rocm_ver = extract_rocm_version(torch_version)
    hip_ver = str(hip_version or '').strip()
    if rocm_ver and hip_ver and rocm_ver != hip_ver:
        return f"ROCm {rocm_ver} / HIP {hip_ver}"
    if rocm_ver:
        return f"ROCm {rocm_ver}"
    if hip_ver:
        return f"HIP {hip_ver}"
    return "ROCm"


def is_rocm102_version(version_text):
    """判断已安装的 PyTorch 版本字符串是否已属于 ROCm 10.2。"""
    rocm_ver = extract_rocm_version(version_text)
    return bool(rocm_ver and (rocm_ver == "10.2" or rocm_ver.startswith("10.2.")))


def detect_installed_pytorch_version():
    """检测当前安装的PyTorch版本类型(CPU/GPU/Metal)"""
    try:
        # 在子进程中检测，避免在主进程中加载 torch DLL
        # 这样可以在需要时卸载 torch
        code = """
import re
import sys
try:
    import torch
    # 检查 AMD ROCm
    if hasattr(torch.version, 'hip') and torch.version.hip:
        hip_ver = str(torch.version.hip).strip()
        match = re.search(r'\\+rocm([0-9]+(?:\\.[0-9]+)*)', str(getattr(torch, '__version__', '')), re.IGNORECASE)
        rocm_ver = match.group(1) if match else None
        if rocm_ver and hip_ver and rocm_ver != hip_ver:
            detail = f"ROCm {rocm_ver} / HIP {hip_ver}"
        elif rocm_ver:
            detail = f"ROCm {rocm_ver}"
        else:
            detail = f"HIP {hip_ver}"
        print(f"AMD|{detail}")
    # 检查 NVIDIA CUDA
    elif torch.cuda.is_available():
        cuda_version = torch.version.cuda
        if cuda_version:
            print(f"GPU|CUDA {cuda_version}")
        else:
            print("GPU|Unknown CUDA")
    # 检查 Apple Silicon Metal (MPS)
    elif hasattr(torch.backends, 'mps') and torch.backends.mps.is_available():
        print("Metal|MPS")
    else:
        print("CPU|CPU-only")
except (ImportError, AttributeError):
    print("None|未安装")
except OSError as e:
    print(f"None|安装损坏: {e}")
"""
        result = subprocess.run(
            [python, '-c', code],
            capture_output=True,
            text=True,
            timeout=PYTORCH_DETECTION_TIMEOUT,
            encoding='utf-8',
            errors='ignore'
        )
        
        if result.returncode == 0:
            output = result.stdout.strip()
            if '|' in output:
                pytorch_type, detail = output.split('|', 1)
                # 兼容旧版/外部检测器使用的 ROCm 标签；内部统一使用 AMD。
                if pytorch_type == 'ROCm':
                    pytorch_type = 'AMD'
                # 子进程输出 "None|未安装" 是字符串，转成真正的 None（未安装不算版本不匹配）
                if pytorch_type == 'None':
                    return None, detail
                return pytorch_type, detail

        detail = result.stderr.strip() or f"检测进程退出码 {result.returncode}"
        return None, f"检测失败: {detail}"
    except subprocess.TimeoutExpired:
        return None, f"检测超时（超过 {PYTORCH_DETECTION_TIMEOUT} 秒）"
    except Exception as e:
        return None, f"检测失败: {e}"


def dependency_variant_from_pytorch(pytorch_type, detail):
    """把已安装 PyTorch 类型映射到精确 dependency group。"""
    if pytorch_type == "GPU":
        return 'cuda12.6' if "CUDA 12." in (detail or "") else 'cuda13.0'
    if pytorch_type == "Metal":
        return 'metal'
    if pytorch_type in ("AMD", "ROCm"):
        return 'rocm10.2'
    if pytorch_type == "CPU":
        return 'cpu'
    return None


def get_requirements_file_from_env():
    """从当前虚拟环境检测应该使用哪个依赖方案。"""
    pytorch_type, detail = detect_installed_pytorch_version()
    variant = dependency_variant_from_pytorch(pytorch_type, detail)
    return variant, pytorch_type if variant else None, detail


def get_update_variant_info():
    """Return the dependency variant the current hardware should use for updates.

    The installed torch build is not authoritative: an older CUDA wheel can be
    installed on a driver that now supports a newer CUDA runtime.  Keep the
    installed variant only when hardware detection cannot determine a safer
    target, or when the backend is not NVIDIA.
    """
    installed_variant, pytorch_type, detail = get_requirements_file_from_env()
    target_variant = installed_variant

    if pytorch_type == "GPU":
        gpu_type, gpu_name, cuda_major, _, _, compute_capability = detect_gpu(
            interactive=False
        )
        if gpu_type == "NVIDIA":
            detected_variant = select_nvidia_dependency_variant(
                cuda_major, compute_capability, gpu_name
            )
            if detected_variant is not None:
                target_variant = detected_variant
            elif is_nvidia_50_series_gpu(gpu_name):
                # 50 系不能继续使用已安装的 cu126；交回自动安装流程提示升级驱动。
                target_variant = None

    return target_variant, installed_variant, pytorch_type, detail


def repair_broken_pytorch_runtime(pytorch_type, detail, *, allow_reinstall=True):
    """Prompt for the Windows VC++ runtime, then recheck a broken torch install.

    Returns ``(type, detail, remove_broken)``. A genuinely missing torch install
    does not trigger this flow.  Callers that must require VC++ first can set
    ``allow_reinstall=False`` to stop instead of removing the broken package.
    """
    detail = detail or ""
    if sys.platform != "win32" or pytorch_type is not None or not any(
            marker.lower() in detail.lower() for marker in PYTORCH_RUNTIME_BROKEN_MARKERS):
        return pytorch_type, detail, False

    print("\n" + "=" * 50)
    print(L("[错误] PyTorch DLL 无法加载", "[ERROR] PyTorch DLL could not be loaded"))
    print("=" * 50)
    print(L(f"检测详情: {detail}", f"Detection details: {detail}"))
    print(L(
        "请安装或修复 Microsoft Visual C++ 2015-2022 Redistributable (x64)：",
        "Please install or repair Microsoft Visual C++ 2015-2022 Redistributable (x64):",
    ))
    print(f"  {VC_REDIST_X64_URL}")
    print(L("请安装 x64 版本，不要安装 x86 版本。",
            "Install the x64 version, not the x86 version."))

    choice = input(L("是否打开微软官方下载地址? (Y/n): ",
                     "Open the official Microsoft download URL? (Y/n): ")).strip().lower()
    if choice in ("", "y", "yes"):
        try:
            os.startfile(VC_REDIST_X64_URL)
        except Exception as e:
            print(L(f"[警告] 无法自动打开浏览器: {e}",
                    f"[WARNING] Could not open the browser automatically: {e}"))

    input(L(
        "安装/修复完成后按回车重新检测（如安装程序要求，请先重启电脑）...",
        "After installation or repair, press Enter to check again "
        "(restart Windows first if requested)...",
    ))
    detected_type, detected_detail = detect_installed_pytorch_version()
    if detected_type is not None:
        print(L(f"[OK] PyTorch 已恢复: {detected_type} ({detected_detail})",
                f"[OK] PyTorch is working: {detected_type} ({detected_detail})"))
        return detected_type, detected_detail, False

    print(L(f"[错误] PyTorch 仍无法加载: {detected_detail}",
            f"[ERROR] PyTorch still could not be loaded: {detected_detail}"))
    if allow_reinstall:
        print(L("将删除当前环境中损坏的 PyTorch，随后重新安装所选版本。",
                "The broken PyTorch installation will be removed, then the selected build will be reinstalled."))
        return None, detected_detail, True

    print(L(
        "请先安装或修复上面的 VC++ 运行库；本次操作已停止。",
        "Install or repair the VC++ runtime above first; this operation has been stopped.",
    ))
    return None, detected_detail, False

def detect_nvidia_compute_capability(gpu_name=None):
    """用 nvidia-smi 获取指定 NVIDIA 显卡的计算能力。"""
    try:
        output = subprocess.check_output(
            [
                'nvidia-smi',
                '--query-gpu=name,compute_cap',
                '--format=csv,noheader,nounits',
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
            encoding='utf-8',
            errors='ignore',
        )
    except Exception:
        return None

    detected = []
    for line in output.splitlines():
        try:
            name, value = line.rsplit(',', 1)
            major, minor = value.strip().split('.', 1)
            detected.append((name.strip(), (int(major), int(minor))))
        except (ValueError, TypeError):
            continue

    if not detected:
        return None
    if not gpu_name:
        return detected[0][1] if len(detected) == 1 else None

    def normalize_name(value):
        normalized = ' '.join((value or '').upper().split())
        return normalized.removeprefix('NVIDIA ')

    selected_name = normalize_name(gpu_name)
    for detected_name, capability in detected:
        candidate = normalize_name(detected_name)
        if candidate == selected_name or candidate in selected_name or selected_name in candidate:
            return capability
    return None


def is_nvidia_10_series_gpu(gpu_name):
    """识别常见 GeForce 10 系 Pascal 显卡，避免依赖计算能力查询。"""
    import re

    normalized = ' '.join((gpu_name or '').upper().split())
    return re.search(r'\b(?:GTX|GT)\s*10\d{2}\b', normalized) is not None


def is_nvidia_50_series_gpu(gpu_name):
    """识别 GeForce RTX 50 系；该架构不支持项目的 CUDA 12.6 构建。"""
    import re

    normalized = ' '.join((gpu_name or '').upper().split())
    return re.search(r'\bRTX\s*50\d{2}\b', normalized) is not None


def select_nvidia_dependency_variant(cuda_major, compute_capability=None, gpu_name=None):
    """根据驱动 CUDA 上限和 GPU 架构选择 NVIDIA 依赖组。

    GeForce 10 系显卡显式强制使用 cuda12.6。RTX 50 系必须使用 cuda13.0；
    驱动尚未支持 CUDA 13 时返回 None，要求用户先升级驱动。其余显卡中，
    只有计算能力 7.5 及以上的 Turing 或更新架构才能使用 cuda13.0。
    """
    if is_nvidia_50_series_gpu(gpu_name):
        return 'cuda13.0' if cuda_major is not None and cuda_major >= 13 else None
    if cuda_major is None or cuda_major < 12:
        return None
    if cuda_major == 12 or is_nvidia_10_series_gpu(gpu_name):
        return 'cuda12.6'
    if compute_capability is not None and compute_capability >= (7, 5):
        return 'cuda13.0'
    return 'cuda12.6'


def ensure_pytorch_runtime_ready():
    """Ensure a broken Windows PyTorch runtime is repaired before continuing.

    A missing PyTorch package is a normal first-install state and is allowed to
    continue to hardware/variant selection.  A package that is present but
    cannot load its DLLs is different: it requires the VC++ runtime first.
    Returns ``False`` when the user has not repaired the runtime yet.
    """
    pytorch_type, detail = detect_installed_pytorch_version()
    if sys.platform != "win32" or pytorch_type is not None or not any(
            marker.lower() in (detail or "").lower()
            for marker in PYTORCH_RUNTIME_BROKEN_MARKERS):
        return True

    # Do not silently remove a working-but-unloadable torch installation.  Give
    # the user a chance to install the Microsoft runtime and stop if it still
    # cannot be loaded; the caller can be retried after a reboot.
    repaired_type, _, _ = repair_broken_pytorch_runtime(
        pytorch_type, detail, allow_reinstall=False
    )
    if repaired_type is not None:
        return True

    print(L(
        "[错误] PyTorch 运行时未修复，本次安装/更新已停止。请安装上面的 VC++ 运行库后重新运行。",
        "[ERROR] The PyTorch runtime is still unavailable; this install/update was stopped. "
        "Install the VC++ runtime above and run the operation again.",
    ))
    return False


def _build_package_installed_check_command(package_name):
    """构建不依赖 pip 的子进程包存在性检查命令。"""
    code = (
        "import importlib.metadata, sys\n"
        "try:\n"
        f"    importlib.metadata.distribution({package_name!r})\n"
        "except importlib.metadata.PackageNotFoundError:\n"
        "    sys.exit(1)\n"
    )
    return [python, '-c', code]


def cleanup_stale_torchaudio(requirements_file):
    """Remove an obsolete torchaudio installation (not required by any backend)."""
    _ = requirements_file

    check_command = _build_package_installed_check_command('torchaudio')
    try:
        installed = subprocess.run(check_command, capture_output=True, text=True, check=False)
    except OSError as exc:
        print(f'无法检查残留的 torchaudio: {exc}')
        return False
    if installed.returncode != 0:
        return True

    print('检测到残留的 torchaudio，正在卸载...')
    try:
        run(
            build_uninstall_command('torchaudio'),
            "卸载残留 torchaudio",
            "无法卸载 torchaudio",
            live=True,
        )
    except (OSError, RuntimeError) as exc:
        print(f'卸载残留的 torchaudio 失败: {exc}')
        return False

    try:
        remaining = subprocess.run(check_command, capture_output=True, text=True, check=False)
    except OSError as exc:
        print(f'无法确认 torchaudio 是否已卸载: {exc}')
        return False
    if remaining.returncode == 0:
        print('卸载命令完成后仍检测到 torchaudio，请关闭占用该环境的 Python 进程后重试。')
        return False
    return True


def prepare_environment(args):
    """准备运行环境
    
    返回: (use_amd_pytorch, amd_gfx_version) - 是否使用AMD PyTorch及其gfx版本
    """

    # A broken torch DLL must be fixed before GPU detection and variant
    # selection; otherwise the launcher would incorrectly treat it as absent.
    if not ensure_pytorch_runtime_ready():
        raise RuntimeError(L(
            "PyTorch DLL 无法加载，请先安装 VC++ 运行库后重试。",
            "PyTorch DLL could not be loaded; install the VC++ runtime and retry.",
        ))
    
    # 确保 packaging 已安装 (需要 < 25.0 版本)
    try:
        import packaging.utils
        import packaging.version

        import packaging
        # 检查是否有 packaging.requirements (在 25.0 中已移除)
        try:
            from packaging.requirements import Requirement  # noqa: F401
        except (ImportError, AttributeError):
            # packaging 版本过高,需要降级
            print('检测到 packaging 版本不兼容,正在安装兼容版本...')
            run_pip("install 'packaging<25.0'", "packaging")
            import packaging.utils
            import packaging.version

            import packaging
            print('✓ packaging 安装成功')
    except (ModuleNotFoundError, ImportError):
        print('正在安装 packaging 模块...')
        run_pip("install 'packaging<25.0'", "packaging")
        try:
            import packaging.utils
            import packaging.version  # noqa: F401

            import packaging  # noqa: F401
            print('✓ packaging 安装成功')
        except (ModuleNotFoundError, ImportError):
            print('✗ 警告: packaging 安装失败')

    print('\n正在检查依赖...\n')
    
    # 将 packaging 目录添加到 Python 路径，以便导入 build_utils
    packaging_dir = PATH_ROOT / 'packaging'
    if str(packaging_dir) not in sys.path:
        sys.path.insert(0, str(packaging_dir))
    
    # 导入依赖检查工具
    try:
        from build_utils.package_checker import check_reqs
        check_variant_deps = lambda v: check_reqs(get_variant_packages(v))
        print('✓ 依赖检查工具加载成功')
    except ImportError as e:
        print('✗ 警告: 无法导入依赖检查工具')
        print(f'   原因: {e}')
        print('   将跳过增量检查,强制重新安装所有依赖')
        check_variant_deps = lambda v: False

    # 检测 GPU 并选择对应的依赖方案
    gpu_type, gpu_name, cuda_major, cuda_version, driver_version, compute_capability = detect_gpu()
    print(f'\n检测到的计算设备: {gpu_type}')
    if gpu_name:
        print(f'显卡型号: {gpu_name}')
    if compute_capability:
        print(f'计算能力: {compute_capability[0]}.{compute_capability[1]}')
    if cuda_version:
        print(f'CUDA 版本: {cuda_version}')
        if driver_version:
            print(f'驱动版本: {driver_version}')
    print()
    
    # 根据 GPU 类型选择 dependency group
    use_amd_pytorch = False  # 初始化AMD PyTorch标志
    amd_gfx_version = None    # 初始化gfx版本
    
    if args.requirements != 'auto':
        # 用户手动指定,尊重用户选择
        requirements_file = normalize_variant(args.requirements)
        if requirements_file is None:
            print(f'错误: 无效的依赖方案 "{args.requirements}"，可选: {", ".join(DEP_VARIANTS)}')
            return False, None
        # 如果手动指定了 amd/rocm 方案，需要检测 gfx 版本并安装 AMD PyTorch
        if requirements_file == 'rocm10.2':
            use_amd_pytorch = True
            detected_installed_amd = False
            already_on_rocm102 = False
            # 尝试从环境中检测已安装的 AMD PyTorch 版本（在子进程中检测）
            try:
                code = """
import sys
try:
    import torch
    if hasattr(torch.version, 'hip') and torch.version.hip:
        print(f"installed|{torch.__version__} (HIP {torch.version.hip})")
    else:
        print("not_amd|")
except:
    print("not_installed|")
"""
                result = subprocess.run(
                    [python, '-c', code],
                    capture_output=True,
                    text=True,
                    timeout=PYTORCH_DETECTION_TIMEOUT,
                    encoding='utf-8',
                    errors='ignore'
                )
                
                if result.returncode == 0:
                    output = result.stdout.strip()
                    if output.startswith('installed|'):
                        detected_installed_amd = True
                        rocm_version = output.split('|', 1)[1]
                        # 已安装 AMD ROCm PyTorch，获取版本信息
                        print('\n检测到已安装 AMD ROCm PyTorch')
                        print(f'当前版本: {rocm_version}')
                        print()
                        
                        if is_rocm102_version(rocm_version):
                            print('✓ 当前已是 AMD ROCm 10.2 PyTorch，无需重复安装。')
                            already_on_rocm102 = True
                            use_amd_pytorch = False
                        else:
                            # 仅旧版 ROCm（如 7.2.1）才询问是否更新到 ROCm 10.2
                            update_choice = input('是否更新到 AMD ROCm 10.2 PyTorch? (y/n, 默认n): ').strip().lower()
                            if update_choice in ['y', 'yes']:
                                # 自动检测 gfx 版本
                                detected_gfx, arch_name, has_torch = detect_amd_gfx_version(gpu_name) if gpu_name else (None, None, False)

                                if detected_gfx and has_torch:
                                    print(f'\n自动识别架构: {arch_name}')
                                    print(f'对应 gfx 版本: {detected_gfx}')
                                    print('✓ 使用自动检测到的 gfx 版本')
                                    amd_gfx_version = detected_gfx
                                elif detected_gfx and not has_torch:
                                    print(f'\n⚠️  警告: {detected_gfx} 不在官方验证的 AMD ROCm PyTorch 支持列表中')
                                    user_action = choose_when_amd_unsupported()
                                    if user_action == 'exit':
                                        print('已取消安装，请确认显卡型号和驱动版本后重试。')
                                        sys.exit(0)
                                    elif user_action == 'force_amd':
                                        print('⚠️  已选择强制安装 AMD 版本，兼容性无法保证。')
                                        use_amd_pytorch = True
                                        amd_gfx_version = detected_gfx
                                    else:
                                        requirements_file = 'cpu'
                                        use_amd_pytorch = False
                                else:
                                    print('\n⚠️  无法自动检测到受支持的 AMD gfx 版本')
                                    user_action = choose_when_amd_unsupported()
                                    if user_action == 'exit':
                                        print('已取消安装，请确认显卡型号和驱动版本后重试。')
                                        sys.exit(0)
                                    elif user_action == 'force_amd':
                                        print('⚠️  已选择强制安装 AMD 版本，兼容性无法保证。')
                                        use_amd_pytorch = True
                                    else:
                                        requirements_file = 'cpu'
                                        use_amd_pytorch = False
                            else:
                                use_amd_pytorch = False
            except Exception:
                # 检测失败，继续
                pass
            
            if not use_amd_pytorch:
                # 未安装或非 AMD PyTorch
                if requirements_file == 'rocm10.2':
                    if already_on_rocm102:
                        pass
                    elif detected_installed_amd:
                        print('\n检测到已安装 AMD ROCm PyTorch，本次不更新。')
                    else:
                        print('\n未检测到 AMD ROCm PyTorch')
                        print('[INFO] 手动指定了 rocm10.2 方案，但未安装 AMD PyTorch')
                        print('[INFO] 如需安装 AMD PyTorch，请运行安装流程重新选择')
                else:
                    print(f'\n✓ 使用: {requirements_file} (CPU版本)')
                use_amd_pytorch = False
        else:
            pass  # 不是AMD，use_amd_pytorch已在开头初始化为False
    else:
        # 自动选择
        if gpu_type == "NVIDIA":
            print('=' * 50)
            print(L('检测到 NVIDIA GPU', 'NVIDIA GPU detected'))
            print('=' * 50)
            print()
            
            # 50 系不支持项目的 CUDA 12.6 构建；未升级驱动时必须先提示，不能回退 cu126。
            is_50_series = is_nvidia_50_series_gpu(gpu_name)
            if is_50_series and cuda_major is None:
                cuda_major = 0  # 进入“不支持”分支，避免未知版本回退 CUDA 12.6。
            if cuda_major is not None:
                selected_variant = select_nvidia_dependency_variant(cuda_major, compute_capability, gpu_name)
                if selected_variant is None:
                    if is_50_series:
                        print(L('⚠️  RTX 50 系列必须使用 CUDA 13.0',
                                '⚠️  RTX 50-series GPUs require CUDA 13.0'))
                        print(L(f'   当前驱动支持的 CUDA 版本: {cuda_version or "无法检测"}',
                                f'   CUDA version supported by the current driver: {cuda_version or "unknown"}'))
                        print(L('   当前驱动不支持，请先更新 NVIDIA 驱动',
                                '   The current driver does not support it; update the NVIDIA driver first'))
                    else:
                        print(L('⚠️  警告: 检测到 CUDA 版本低于 12.0',
                                '⚠️  Warning: detected CUDA version is below 12.0'))
                        print(L(f'   当前 CUDA 版本: {cuda_version}',
                                f'   Current CUDA version: {cuda_version}'))
                        print(L('   NVIDIA GPU 版本最低需要: CUDA 12.x',
                                '   NVIDIA GPU support requires CUDA 12.x or newer'))
                    print()
                    print(L('请选择:', 'Choose an option:'))
                    print(L('  [1] 更新 NVIDIA 驱动后重新运行安装',
                            '  [1] Update the NVIDIA driver, then rerun installation'))
                    print(L('  [2] 使用 CPU 版本', '  [2] Use the CPU build'))
                    print()

                    while True:
                        choice = input(L('请选择 (1/2, 默认2): ',
                                         'Select (1/2, default 2): ')).strip()
                        if choice == '1':
                            print(L('\n请访问 NVIDIA 官网下载最新驱动:',
                                    '\nDownload the latest driver from NVIDIA:'))
                            print('https://www.nvidia.com/Download/index.aspx')
                            print(L('\n安装驱动后请重新运行此脚本',
                                    '\nRerun this script after installing the driver'))
                            sys.exit(0)
                        elif choice in ['', '2']:
                            requirements_file = 'cpu'
                            print(L(f'✓ 使用: {requirements_file} (CPU版本)',
                                    f'✓ Using: {requirements_file} (CPU build)'))
                            break
                        else:
                            print(L('无效输入,请输入 1 或 2',
                                    'Invalid input; enter 1 or 2'))
                else:
                    runtime_name = 'CUDA 13.0' if selected_variant == 'cuda13.0' else 'CUDA 12.6'
                    print(L(f'✓ 检测到驱动支持 CUDA {cuda_version}',
                            f'✓ Driver supports CUDA {cuda_version}'))
                    if cuda_major >= 13 and selected_variant == 'cuda12.6':
                        if is_nvidia_10_series_gpu(gpu_name):
                            print(L('⚠️  检测到 GeForce 10 系显卡，为兼容性强制使用 CUDA 12.6',
                                    '⚠️  GeForce 10-series GPU detected; forcing CUDA 12.6 for compatibility'))
                        elif compute_capability is None:
                            print(L('⚠️  无法确认显卡计算能力，为兼容性强制使用 CUDA 12.6',
                                    '⚠️  GPU compute capability is unknown; forcing CUDA 12.6 for compatibility'))
                        else:
                            capability = f'{compute_capability[0]}.{compute_capability[1]}'
                            print(L(f'⚠️  显卡计算能力 {capability} 不受 CUDA 13.0 支持，强制使用 CUDA 12.6',
                                    f'⚠️  Compute capability {capability} is unsupported by CUDA 13.0; forcing CUDA 12.6'))
                    print(L(f'✓ 将使用 {runtime_name} 依赖方案: {selected_variant}',
                            f'✓ Dependency variant: {selected_variant} ({runtime_name})'))
                    print()
                    print(L('如果不确定,可以选择 CPU 版本(速度较慢但兼容性好)',
                            'If uncertain, choose the slower but more compatible CPU build'))
                    print()

                    while True:
                        choice = input(L(f'使用 {runtime_name} 版本? (y/n, 默认y): ',
                                         f'Use the {runtime_name} build? (y/n, default y): ')).strip().lower()
                        if choice in ['', 'y', 'yes']:
                            requirements_file = selected_variant
                            print(L(f'✓ 使用: {requirements_file} (NVIDIA {runtime_name})',
                                    f'✓ Using: {requirements_file} (NVIDIA {runtime_name})'))
                            break
                        elif choice in ['n', 'no']:
                            requirements_file = 'cpu'
                            print(L(f'✓ 使用: {requirements_file} (CPU版本)',
                                    f'✓ Using: {requirements_file} (CPU build)'))
                            break
                        else:
                            print(L('无效输入,请输入 y 或 n',
                                    'Invalid input; enter y or n'))
            else:
                # 无法确认驱动/架构是否支持 CUDA 13 时，保守使用兼容性更好的 12.6。
                print(L('⚠️  无法检测 CUDA 版本 (可能未安装 nvidia-smi)',
                        '⚠️  Could not detect the CUDA version (nvidia-smi may be unavailable)'))
                print(L('⚠️  无法确认 CUDA 13.0 兼容性，将强制使用 CUDA 12.6',
                        '⚠️  CUDA 13.0 compatibility is unknown; forcing CUDA 12.6'))
                print()
                print(L('如果 CUDA 12.6 仍不可用，请更新 NVIDIA 驱动或选择 CPU 版本',
                        'If CUDA 12.6 is unavailable, update the NVIDIA driver or choose the CPU build'))
                print()

                while True:
                    choice = input(L('使用 CUDA 12.6 GPU 版本? (y/n, 默认y): ',
                                     'Use the CUDA 12.6 GPU build? (y/n, default y): ')).strip().lower()
                    if choice in ['', 'y', 'yes']:
                        requirements_file = 'cuda12.6'
                        print(L(f'✓ 使用: {requirements_file} (NVIDIA CUDA 12.6)',
                                f'✓ Using: {requirements_file} (NVIDIA CUDA 12.6)'))
                        break
                    elif choice in ['n', 'no']:
                        requirements_file = 'cpu'
                        print(L(f'✓ 使用: {requirements_file} (CPU版本)',
                                f'✓ Using: {requirements_file} (CPU build)'))
                        break
                    else:
                        print(L('无效输入,请输入 y 或 n',
                                'Invalid input; enter y or n'))
                    
        elif gpu_type == "AMD":
            # 检测 AMD GPU 的 gfx 版本
            detected_gfx, arch_name, has_torch = detect_amd_gfx_version(gpu_name)
            
            print('=' * 50)
            print('检测到 AMD GPU')
            print('=' * 50)
            print()
            
            if detected_gfx:
                print(f'自动识别架构: {arch_name}')
                print(f'对应 gfx 版本: {detected_gfx}')
                if not has_torch:
                    print('⚠️  该显卡不支持 AMD ROCm PyTorch')
                    print('⚠️  建议使用 CPU 版本')
            else:
                print('⚠️  无法自动识别 AMD GPU 架构')
            
            print()
            print('AMD GPU 支持选项:')
            print('  [1] AMD ROCm 10.2 GPU 版本 (实验性,需要兼容的 AMD 显卡)')
            print('  [2] CPU 版本 (兼容性好)')
            print(f'  ⚠️ Windows 版 ROCm 10.2 PyTorch 需要 {WINDOWS_ROCM_DRIVER_REQUIREMENT}')
            print()
            
            if detected_gfx and has_torch:
                print(f'建议: 选择 [1] 并使用检测到的 {detected_gfx}')
            else:
                print('建议: 选择 [2] CPU 版本')
            print()

            # 检测到不支持时：展示支持型号并给出选择（默认 CPU）
            if not (detected_gfx and has_torch):
                user_action = choose_when_amd_unsupported()
                if user_action == 'exit':
                    print('已取消安装，请确认显卡型号和驱动版本后重试。')
                    sys.exit(0)
                elif user_action == 'force_amd':
                    requirements_file = 'rocm10.2'
                    use_amd_pytorch = True
                    amd_gfx_version = detected_gfx
                    print('⚠️  已选择强制安装 AMD 版本，兼容性无法保证。')
                    print(f'✓ 使用: {requirements_file} (AMD 强制安装)')
                else:
                    requirements_file = 'cpu'
                    use_amd_pytorch = False
                    print(f'✓ 使用: {requirements_file} (CPU版本)')
            else:
                while True:
                    choice = input('请选择 (1/2, 默认1): ').strip()
                    if choice in ['', '1']:
                        amd_gfx_version = detected_gfx
                        requirements_file = 'rocm10.2'  # 使用专用的 AMD ROCm 10.2 依赖方案
                        use_amd_pytorch = True
                        print(f'✓ 自动识别并使用: {amd_gfx_version}')
                        print(f'✓ 将使用 AMD ROCm 10.2 PyTorch ({amd_gfx_version})')
                        print(f'✓ 依赖方案: {requirements_file}')
                        break
                    elif choice == '2':
                        requirements_file = 'cpu'
                        print(f'✓ 使用: {requirements_file} (CPU版本)')
                        break
                    else:
                        print('无效输入,请输入 1 或 2')
                    
        elif gpu_type == "AppleSilicon":
            # Apple Silicon Mac，使用 Metal 加速
            print('=' * 50)
            print('检测到 Apple Silicon')
            print('=' * 50)
            print()
            if gpu_name:
                print(f'芯片型号: {gpu_name}')
            print()
            print('✓ Apple Silicon 支持 Metal 加速')
            print('✓ 将使用 Metal 版本以获得最佳性能')
            print()
            requirements_file = 'metal'
            print(f'✓ 使用: {requirements_file} (Apple Metal)')
                    
        elif gpu_type == "CPU":
            # 自动检测失败,让用户手动选择
            print('=' * 50)
            print('⚠️  无法自动检测显卡类型')
            print('=' * 50)
            print()
            print('请手动选择安装版本:')
            print('  [1] NVIDIA GPU 版本 (CUDA) - 需要 NVIDIA 显卡')
            print('  [2] AMD GPU 版本 (ROCm) - 需要兼容的 AMD 显卡')
            print('  [3] CPU 版本 - 兼容所有电脑')
            print()
            
            while True:
                choice = input('请选择 (1/2/3, 默认3): ').strip()
                if choice == '1':
                    requirements_file = 'cuda13.0'
                    print(f'✓ 使用: {requirements_file} (NVIDIA CUDA)')
                    break
                elif choice == '2':
                    # AMD GPU（纯自动检测）
                    print()
                    print_supported_amd_gpu_types()
                    print()

                    detected_gfx, arch_name, has_torch = detect_amd_gfx_version(gpu_name) if gpu_name else (None, None, False)
                    if detected_gfx and has_torch:
                        amd_gfx_version = detected_gfx
                        requirements_file = 'rocm10.2'
                        use_amd_pytorch = True
                        print(f'✓ 自动识别架构: {arch_name}')
                        print(f'✓ 将使用 AMD ROCm 10.2 PyTorch ({amd_gfx_version})')
                        print(f'✓ 依赖方案: {requirements_file}')
                        break
                    else:
                        user_action = choose_when_amd_unsupported()
                        if user_action == 'exit':
                            print('已取消安装，请确认显卡型号和驱动版本后重试。')
                            sys.exit(0)
                        elif user_action == 'force_amd':
                            requirements_file = 'rocm10.2'
                            use_amd_pytorch = True
                            amd_gfx_version = detected_gfx
                            print('⚠️  已选择强制安装 AMD 版本，兼容性无法保证。')
                            print(f'✓ 使用: {requirements_file} (AMD 强制安装)')
                        else:
                            requirements_file = 'cpu'
                            use_amd_pytorch = False
                            print(f'✓ 使用: {requirements_file} (CPU版本)')
                        break
                elif choice in ['', '3']:
                    requirements_file = 'cpu'
                    print(f'✓ 使用: {requirements_file} (CPU版本)')
                    break
                else:
                    print('无效输入,请输入 1, 2 或 3')
                    
        else:
            # Intel GPU - 在 Windows 上支持有限,推荐使用 CPU 版本
            print('=' * 50)
            print('检测到 Intel GPU')
            print('=' * 50)
            print()
            print('⚠️  Intel GPU 在 PyTorch 上的支持有限')
            print('推荐使用 CPU 版本以获得最佳兼容性')
            print()
            print('请选择:')
            print('  [1] NVIDIA GPU 版本 (如果有独立显卡)')
            print('  [2] CPU 版本 (推荐)')
            print()
            
            while True:
                choice = input('请选择 (1/2, 默认2): ').strip()
                if choice == '1':
                    requirements_file = 'cuda13.0'
                    print(f'✓ 使用: {requirements_file} (NVIDIA CUDA)')
                    break
                elif choice in ['', '2']:
                    requirements_file = 'cpu'
                    print(f'✓ 使用: {requirements_file} (CPU版本)')
                    break
                else:
                    print('无效输入,请输入 1 或 2')
    
    # 选择对应的 PyTorch 版本（根据 pyproject.toml 中 dependency group 的版本）
    # Windows AMD 使用固定 Radeon URL；Linux AMD 使用 pyproject.toml 中的 ROCm 索引。
    # 这样可以避免版本冲突和 DLL 损坏问题
    
    windows_amd_install = use_amd_pytorch and sys.platform == 'win32'

    # 检查是否需要卸载不匹配的 PyTorch 版本
    need_reinstall = False
    
    if not need_reinstall:
        # 检测当前安装的 PyTorch 精确运行时，CUDA 12.6 与 CUDA 13.0 也必须区分。
        installed_pytorch_type, installed_detail = detect_installed_pytorch_version()
        installed_variant = dependency_variant_from_pytorch(
            installed_pytorch_type, installed_detail
        )

        if installed_variant is not None and installed_variant != requirements_file:
            print('\n' + '=' * 50)
            print('⚠️  警告: 检测到 PyTorch 版本不匹配')
            print('=' * 50)
            print(f'当前安装: {installed_variant} ({installed_detail})')
            print(f'目标版本: {requirements_file}')
            print()
            print('不同版本的 PyTorch 会导致 DLL 冲突和加载失败')
            print('将卸载旧版本后重新安装目标依赖方案')
            print()
            need_reinstall = True
    
    # 如果需要重装 PyTorch，先卸载
    if need_reinstall or use_amd_pytorch:
        print('正在卸载现有的 PyTorch...')
        print('[提示] 请确保没有其他 Python 进程正在运行')
        uninstall_pkgs = "torch torchvision torchaudio"
        if windows_amd_install or requirements_file == 'rocm10.2':
            uninstall_pkgs += " rocm rocm-sdk-core rocm-sdk-devel rocm-sdk-libraries rocm-sdk-libraries-custom"
        
        # 尝试多次卸载，处理文件占用问题
        uninstall_cmd = build_uninstall_command(uninstall_pkgs)
        max_retries = 3
        for retry in range(max_retries):
            try:
                run(uninstall_cmd, "卸载 PyTorch", "无法卸载 PyTorch", live=True)
                break
            except Exception as e:
                if retry < max_retries - 1:
                    print(f'卸载失败（尝试 {retry + 1}/{max_retries}），可能有文件被占用')
                    print('请关闭所有使用 PyTorch 的程序，然后按回车继续...')
                    input()
                else:
                    print('警告: PyTorch 卸载失败，将尝试强制覆盖安装')
                    print(f'错误: {e}')
        
        # 强制清理 pip 缓存，避免使用缓存的错误版本（无 pip 的 uv venv 静默跳过）
        try:
            subprocess.run(
                f'"{python}" -m pip cache purge',
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            pass
    
    # Windows AMD 通过 AMD 官方 ROCm 10.2 whl-next 索引按 GPU gfx 架构安装对应 device wheel。
    # Linux AMD 的 ROCm 依赖由 rocm10.2 dependency group 统一交给 uv/pip 处理。
    if windows_amd_install:
        rocm_specs = build_windows_rocm_install_specs(amd_gfx_version)
        print('\n' + '=' * 50)
        print('正在安装 AMD ROCm 10.2 PyTorch')
        print('=' * 50)
        if amd_gfx_version and amd_gfx_version.lower() in WINDOWS_ROCM_AVAILABLE_GFX_EXTRAS:
            print(f'目标架构: {amd_gfx_version}（单架构按需安装）')
        else:
            print('目标架构: RDNA 3 / 3.5 / 4 消费级全架构集合')
        print(f'PyTorch 版本: {WINDOWS_ROCM_TORCH_VERSION} / torchvision {WINDOWS_ROCM_TORCHVISION_VERSION}')
        print(f'索引源: {WINDOWS_ROCM_INDEX_URL}')
        print(f'⚠️  前置要求: Windows 版 ROCm 10.2 PyTorch 必须安装 {WINDOWS_ROCM_DRIVER_REQUIREMENT}')
        print()

        quoted_specs = " ".join(f'"{spec}"' for spec in rocm_specs)
        extra_indexes = []
        for candidate in ([index_url] if index_url else []) + ["https://pypi.org/simple/"] + MIRROR_URLS:
            normalized = normalize_index_url(candidate)
            if normalized and normalized not in extra_indexes:
                extra_indexes.append(normalized)

        uv = find_uv()
        installed_rocm = False
        last_rocm_error = None
        if uv:
            os.environ.setdefault('UV_CACHE_DIR', str(PATH_ROOT / 'packaging' / 'uv_cache'))
            for extra_idx in extra_indexes[:2]:
                install_cmd = (
                    f'{uv} pip install --python "{python}"'
                    f' --index-url "{WINDOWS_ROCM_INDEX_URL}"'
                    f' --extra-index-url "{extra_idx}"'
                    f' --index-strategy unsafe-best-match'
                    f' {quoted_specs}'
                )
                try:
                    run(install_cmd, "正在安装 AMD ROCm 10.2 PyTorch (uv)", "AMD ROCm 10.2 PyTorch 安装失败", live=True)
                    installed_rocm = True
                    break
                except Exception as exc:
                    last_rocm_error = exc
                    print(f'[警告] 使用额外索引 {extra_idx} 安装失败，尝试回退...')
        else:
            for extra_idx in extra_indexes[:2]:
                trusted = build_trusted_host_args([WINDOWS_ROCM_INDEX_URL, extra_idx])
                install_cmd = (
                    f'"{python}" -m pip install --no-cache-dir'
                    f' --index-url "{WINDOWS_ROCM_INDEX_URL}"'
                    f' --extra-index-url "{extra_idx}"'
                    f'{trusted} {quoted_specs}'
                )
                try:
                    run(install_cmd, "正在安装 AMD ROCm 10.2 PyTorch (pip)", "AMD ROCm 10.2 PyTorch 安装失败", live=True)
                    installed_rocm = True
                    break
                except Exception as exc:
                    last_rocm_error = exc
                    print(f'[警告] 使用额外索引 {extra_idx} 安装失败，尝试回退...')

        if installed_rocm:
            print('\n✓ AMD ROCm 10.2 PyTorch 安装完成')
            print('\n⚠️  注意:')
            print(f'  - Windows 版 ROCm 10.2 需要 {WINDOWS_ROCM_DRIVER_REQUIREMENT}')
            print('  - 首次运行部分模型可能需要 MIOpen 内核预热（后续运行会复用缓存）')
            print('  - 如果遇到兼容性问题，可随时切回 CPU 版本')
        else:
            print(f'\n✗ AMD ROCm 10.2 PyTorch 安装失败: {last_rocm_error}')
            print('\n建议:')
            print('  1. 检查网络连接（ROCm 索引源为 https://stable.repo.amd.com/rocm/whl-next/）')
            print('  2. 确认 Python 版本为 3.12 且系统已安装最新 AMD Adrenalin 驱动')
            print('  3. 如果仍有问题,请使用 CPU 版本重新安装')
            return False, None

    # 检查并安装其他依赖
    if not PYPROJECT_FILE.exists():
        print(f'警告: 未找到 {PYPROJECT_FILE}')
        return False, None

    print(f'\n正在检查依赖方案: {requirements_file}')
    if not check_variant_deps(requirements_file) or need_reinstall:
        if need_reinstall:
            print('强制重新安装所有依赖...')
            # 只有 Windows AMD 用户才会在前面单独安装 PyTorch，其他平台从 dependency group 安装。
            if windows_amd_install:
                print('跳过依赖方案中的 PyTorch（AMD ROCm 已单独安装）')
                pytorch_related = ['torch', 'torchvision', 'torchaudio', 'xformers', 'rocm', 'triton-rocm']
                run_pip_requirements(requirements_file, f"{requirements_file} 方案依赖（跳过PyTorch）", exclude_packages=pytorch_related)
            else:
                run_pip_requirements(requirements_file, f"{requirements_file} 方案依赖")
        else:
            print('发现缺失依赖,正在安装...')
            # 使用逐个包安装，失败时从失败的包开始切换镜像重试
            run_pip_requirements(requirements_file, f"{requirements_file} 方案依赖")
    else:
        print('依赖已满足 ✓')

    # 旧版本残留会因 ABI 不匹配导致 transformers 加载 libtorchaudio.pyd 失败，
    # 所有后端（包括 ROCm 10.2）均不再需要 torchaudio，必须清理并确认卸载成功。
    if not cleanup_stale_torchaudio(requirements_file):
        raise RuntimeError('无法卸载残留的 torchaudio')



    # 返回 AMD PyTorch 相关信息
    return use_amd_pytorch, amd_gfx_version


# ============================================================
# Git 镜像源 / 分支 / 版本(tag) 管理
# ============================================================
GIT_MIRRORS = list(SHARED_GIT_MIRRORS)

SUPPORTED_BRANCHES = list(SHARED_SUPPORTED_BRANCHES)

# 维护菜单语言配置（持久化在 packaging/maintenance_config.json）
MAINT_CONFIG_FILE = PATH_ROOT / 'packaging' / 'maintenance_config.json'
LANG = 'zh'


def load_maint_config():
    try:
        import json
        with open(MAINT_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_maint_config(**updates):
    try:
        import json
        cfg = load_maint_config()
        cfg.update(updates)
        with open(MAINT_CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def L(zh, en):
    """双语文案：按当前语言返回中文或英文"""
    return zh if LANG == 'zh' else en


def _detect_system_language():
    """检测系统语言：中文环境返回 zh，其他返回 en"""
    lang = ''
    try:
        import locale
        try:
            import ctypes
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            lang = locale.windows_locale.get(lcid, '')
        except Exception:
            pass
        if not lang:
            lang = (locale.getlocale()[0] or '')
    except Exception:
        pass
    if not lang:
        lang = os.environ.get('LANG', '')
    lang = lang.lower()
    return 'zh' if ('zh' in lang or 'chinese' in lang) else 'en'


def init_language():
    """首次运行按系统语言自动选择并保存，之后从配置文件读取（菜单可随时切换）"""
    global LANG
    lang = load_maint_config().get('language')
    if lang in ('zh', 'en'):
        LANG = lang
        return
    LANG = _detect_system_language()
    save_maint_config(language=LANG)


def switch_language():
    """中英文互切并持久化"""
    global LANG
    LANG = 'en' if LANG == 'zh' else 'zh'
    save_maint_config(language=LANG)
    print(L('[OK] 已切换为中文', '[OK] Language switched to English'))



def _git_output(cmd_args, timeout=15):
    """Execute a Git read command through the shared helper."""
    return git_output(PATH_ROOT, cmd_args, timeout=timeout, executable=git)


def get_remote_url():
    """获取当前 origin 远程地址"""
    return _git_output(["config", "--get", "remote.origin.url"]) or ""


def get_mirror_display_name(url=None):
    """把远程地址转成可读的镜像源名称"""
    url = (url if url is not None else get_remote_url()).strip()
    normalized = url.removesuffix(".git")
    for zh_name, en_name, mirror_url in GIT_MIRRORS:
        if normalized == mirror_url.removesuffix(".git"):
            return L(zh_name, en_name)
    return url or L("未配置", "not configured")


def get_current_branch():
    """返回 (分支名或tag名, 是否游离状态)"""
    return shared_current_branch(PATH_ROOT, executable=git)


def get_update_branch():
    """获取更新分支，自动模式可显式指定 main 或 beta。"""
    if UPDATE_BRANCH_OVERRIDE in SUPPORTED_BRANCHES:
        return UPDATE_BRANCH_OVERRIDE
    return shared_update_branch(
        PATH_ROOT,
        executable=git,
        supported_branches=tuple(SUPPORTED_BRANCHES),
    )


def switch_mirror():
    """切换 git 镜像源，返回是否切换成功"""
    current = get_remote_url().removesuffix('.git')
    print()
    print("=" * 40)
    print(L("切换镜像源", "Switch Mirror"))
    print("=" * 40)
    for i, (zh_name, en_name, url) in enumerate(GIT_MIRRORS, 1):
        mark = L('  (当前)', '  (current)') if url.removesuffix('.git') == current else ''
        print(f"[{i}] {L(zh_name, en_name)}: {url}{mark}")
    print(L(f"[{len(GIT_MIRRORS) + 1}] 手动输入仓库地址",
            f"[{len(GIT_MIRRORS) + 1}] Enter repository URL manually"))
    print()
    choice = input(L(f"请选择 (1-{len(GIT_MIRRORS) + 1}, 回车取消): ",
                     f"Select (1-{len(GIT_MIRRORS) + 1}, Enter to cancel): ")).strip()
    if not choice:
        print(L("已取消", "Cancelled"))
        return False
    if not choice.isdigit():
        print(L("无效选项", "Invalid option"))
        return False
    idx = int(choice)
    if 1 <= idx <= len(GIT_MIRRORS):
        new_url = GIT_MIRRORS[idx - 1][2]
    elif idx == len(GIT_MIRRORS) + 1:
        new_url = input(L("请输入仓库地址: ", "Repository URL: ")).strip()
        if not new_url:
            print(L("已取消", "Cancelled"))
            return False
    else:
        print(L("无效选项", "Invalid option"))
        return False
    if set_origin_url(PATH_ROOT, new_url, executable=git):
        print(L(f"[OK] 镜像源已切换为: {get_mirror_display_name(new_url)}",
                f"[OK] Mirror switched to: {get_mirror_display_name(new_url)}"))
        return True
    print(L("[错误] 切换镜像源失败", "[ERROR] Failed to switch mirror"))
    return False


def _run_git_fetch(fetch_args=None, *, capture_output=False, timeout=300):
    """Fetch origin without opening Git Credential Manager or terminal prompts."""
    return subprocess.run(
        [git, 'fetch', 'origin'] + (fetch_args or []),
        capture_output=capture_output,
        check=False,
        timeout=timeout,
        env=non_interactive_git_env(),
    )


def git_fetch_with_mirror_prompt(fetch_args=None, desc=None):
    """git fetch，失败时推荐切换到另一条线路并重试"""
    while True:
        print((desc or L('获取远程更新', 'Fetching remote updates')) + '...')
        try:
            result = _run_git_fetch(fetch_args, timeout=300)
            if result.returncode == 0:
                return True
        except Exception:
            pass
        print(L("[错误] 同步失败（网络问题或当前镜像源不可用）",
                "[ERROR] Sync failed (network issue or current mirror unavailable)"))
        print(L(f"当前镜像源: {get_mirror_display_name()}",
                f"Current mirror: {get_mirror_display_name()}"))
        # 直接推荐另一条可用线路；其余线路仍可从菜单手动选择。
        current = get_remote_url().removesuffix('.git')
        suggestion = None
        for zh_name, en_name, url in GIT_MIRRORS:
            if url.removesuffix('.git') != current:
                suggestion = (L(zh_name, en_name), url)
                break
        if suggestion:
            choice = input(L(f"是否切换到 {suggestion[0]} 并重试? (y/n, 默认y): ",
                             f"Switch to {suggestion[0]} and retry? (y/n, default y): ")).strip().lower()
            if choice in ['', 'y', 'yes']:
                subprocess.run([git, 'remote', 'set-url', 'origin', suggestion[1]], capture_output=True)
                print(L(f"[OK] 已切换到 {suggestion[0]}", f"[OK] Switched to {suggestion[0]}"))
                continue
        else:
            choice = input(L("是否切换镜像源并重试? (y/n, 默认y): ",
                             "Switch mirror and retry? (y/n, default y): ")).strip().lower()
            if choice in ['', 'y', 'yes']:
                if switch_mirror():
                    continue
        return False


def switch_branch():
    """切换分支 (main/beta)，切换后强制同步到远程"""
    branch, detached = get_current_branch()
    print()
    print("=" * 40)
    print(L("切换分支", "Switch Branch"))
    print("=" * 40)
    note = L(" (tag/游离状态)", " (tag/detached)") if detached else ""
    print(L(f"当前: {branch}{note}", f"Current: {branch}{note}"))
    print()
    for i, b in enumerate(SUPPORTED_BRANCHES, 1):
        desc = L('稳定版', 'stable') if b == 'main' else L('测试版', 'beta/testing')
        mark = L('  (当前)', '  (current)') if (not detached and b == branch) else ''
        print(f"[{i}] {b} ({desc}){mark}")
    print()
    choice = input(L(f"请选择 (1-{len(SUPPORTED_BRANCHES)}, 回车取消): ",
                     f"Select (1-{len(SUPPORTED_BRANCHES)}, Enter to cancel): ")).strip()
    if not choice or not choice.isdigit() or not (1 <= int(choice) <= len(SUPPORTED_BRANCHES)):
        print(L("已取消", "Cancelled"))
        return False
    target = SUPPORTED_BRANCHES[int(choice) - 1]
    if not detached and target == branch:
        print(L(f"[信息] 已在 {target} 分支", f"[INFO] Already on branch {target}"))
        return False
    print()
    print(L(f"[警告] 切换到 {target} 分支将强制同步远程代码，本地修改将被覆盖",
            f"[WARNING] Switching to {target} will force-sync remote code; local changes will be overwritten"))
    confirm = input(L("是否继续? (y/n): ", "Continue? (y/n): ")).strip().lower()
    if confirm not in ['y', 'yes']:
        print(L("已取消", "Cancelled"))
        return False
    if not git_fetch_with_mirror_prompt():
        return False
    result = subprocess.run([git, 'checkout', '-f', '-B', target, f'origin/{target}'], check=False)
    if result.returncode == 0:
        print(L(f"[OK] 已切换到 {target} 分支", f"[OK] Switched to branch {target}"))
        print(L("[提示] 建议执行一次 [更新] 以同步依赖", "[HINT] Run [Update] once to sync dependencies"))
        return True
    print(L("[错误] 切换分支失败", "[ERROR] Failed to switch branch"))
    return False


def switch_version_by_tag():
    """按 tag 切换版本（切换后处于游离状态）"""
    print()
    print("=" * 40)
    print(L("切换版本 (按 tag)", "Switch Version (by tag)"))
    print("=" * 40)
    if not git_fetch_with_mirror_prompt(['--tags', '--force'], L('获取版本列表', 'Fetching version list')):
        return False
    tags_out = _git_output(['tag', '--sort=-creatordate'])
    if not tags_out:
        print(L("[信息] 仓库中没有任何版本 tag", "[INFO] No version tags found in the repository"))
        return False
    tags = [t for t in tags_out.split('\n') if t.strip()][:20]
    current_tag = _git_output(['describe', '--tags', '--exact-match'])
    print()
    for i, tag in enumerate(tags, 1):
        mark = L('  (当前)', '  (current)') if tag == current_tag else ''
        print(f"[{i}] {tag}{mark}")
    print()
    choice = input(L("请选择序号或直接输入 tag 名 (回车取消): ",
                     "Select a number or type a tag name (Enter to cancel): ")).strip()
    if not choice:
        print(L("已取消", "Cancelled"))
        return False
    if choice.isdigit() and 1 <= int(choice) <= len(tags):
        target_tag = tags[int(choice) - 1]
    else:
        target_tag = choice
    if target_tag == current_tag:
        print(L(f"[信息] 已在版本 {target_tag}", f"[INFO] Already at version {target_tag}"))
        return False
    print()
    print(L(f"[警告] 切换到版本 {target_tag} 将覆盖本地修改，并进入游离状态",
            f"[WARNING] Switching to {target_tag} will overwrite local changes and enter detached state"))
    confirm = input(L("是否继续? (y/n): ", "Continue? (y/n): ")).strip().lower()
    if confirm not in ['y', 'yes']:
        print(L("已取消", "Cancelled"))
        return False
    result = subprocess.run([git, 'checkout', '-f', target_tag], check=False)
    if result.returncode == 0:
        print(L(f"[OK] 已切换到版本 {target_tag}", f"[OK] Switched to version {target_tag}"))
        print(L("[提示] 建议执行一次 [更新] 以同步该版本的依赖",
                "[HINT] Run [Update] once to sync this version's dependencies"))
        print(L("[提示] 如需回到最新代码，请使用 [切换分支]",
                "[HINT] To return to the latest code, use [Switch branch]"))
        return True
    print(L(f"[错误] 切换版本失败，请确认 tag 名称: {target_tag}",
            f"[ERROR] Failed to switch version, please check the tag name: {target_tag}"))
    return False


def check_version_info():
    """检查版本信息（基于当前分支/镜像源）"""
    ensure_git_safe_directory()  # 确保 safe.directory 已配置
    print()
    print(L("正在检查版本...", "Checking version..."))
    print("=" * 40)

    branch, detached = get_current_branch()
    update_branch = get_update_branch()

    # 获取当前版本
    version_file = PATH_ROOT / "packaging" / "VERSION"
    try:
        if version_file.exists():
            current_version = version_file.read_text(encoding='utf-8').strip()
        else:
            current_version = "unknown"
    except Exception:
        current_version = "unknown"

    note = L(" (tag/游离状态)", " (tag/detached)") if detached else ""
    print(L(f"当前分支 - {branch}{note}", f"Branch  - {branch}{note}"))
    print(L(f"镜像源   - {get_mirror_display_name()}", f"Mirror  - {get_mirror_display_name()}"))

    fetch_ok = False
    current_commit = _git_output(["rev-parse", "HEAD"]) or "unknown"
    fetch_ok = fetch_origin(
        PATH_ROOT,
        update_branch,
        timeout=30,
        executable=git,
    )

    # 只有本次 fetch 成功，后续远程版本/提交对比才可信；
    # 否则避免拿旧的 origin/* 引用误报“已是最新”。
    remote_version = "unknown"
    remote_commit = "unknown"
    behind = None
    if fetch_ok:
        remote_version = _git_output(
            ["show", f"origin/{update_branch}:packaging/VERSION"]
        ) or "unknown"
        remote_commit = _git_output(["rev-parse", f"origin/{update_branch}"]) or "unknown"
        behind = _git_output(["rev-list", "--count", f"HEAD..origin/{update_branch}"])

    print(L(f"当前版本 - {current_version}", f"Local   - {current_version}"))
    print(
        L(
            f"远程版本 - {remote_version} (origin/{update_branch})",
            f"Remote  - {remote_version} (origin/{update_branch})",
        )
    )
    print(L(f"当前提交 - {current_commit}", f"Local commit  - {current_commit}"))
    print(L(f"远程提交 - {remote_commit}", f"Remote commit - {remote_commit}"))

    if not fetch_ok or remote_version == "unknown":
        print()
        print(L("[警告] 无法获取远程版本信息（网络或镜像源问题）",
                "[WARNING] Failed to get remote version (network or mirror issue)"))
        print(L("       可在菜单中使用 [切换镜像源] 后重试",
                "        Try [Switch mirror] in the menu and retry"))
    elif current_version == remote_version and behind in (None, '0'):
        print()
        print(L("[信息] 当前已是最新版本", "[INFO] Already up to date"))
    else:
        print()
        if behind and behind != '0':
            print(L(f"[发现新版本] 当前落后远程 {behind} 个提交",
                    f"[NEW VERSION] {behind} commit(s) behind remote"))
        else:
            print(L("[发现新版本]", "[NEW VERSION available]"))

    print("=" * 40)
    return current_version, remote_version


def update_code_force(skip_confirm=False, target_branch=None):
    """强制更新代码（同步到远程分支），同步失败时提示切换镜像源重试

    Args:
        skip_confirm: 是否跳过确认提示（用于完整更新流程中）
        target_branch: 目标分支（默认当前分支，游离状态回落 main）
    """
    ensure_git_safe_directory()  # 确保 safe.directory 已配置
    branch = target_branch or get_update_branch()
    print()
    print("=" * 40)
    print(L(f"更新代码 (强制同步到 origin/{branch})", f"Updating code (force sync to origin/{branch})"))
    print("=" * 40)
    print()

    if not skip_confirm:
        print(L("[警告] 将强制同步到远程分支,本地修改将被覆盖",
                "[WARNING] This will force-sync to the remote branch; local changes will be overwritten"))
        confirm = input(L("是否继续更新? (y/n): ", "Continue? (y/n): ")).strip().lower()
        if confirm not in ['y', 'yes']:
            print(L("取消更新", "Update cancelled"))
            return False

    print()
    if not git_fetch_with_mirror_prompt():
        return False

    while True:
        print()
        print(L(f"正在强制同步到 origin/{branch}...", f"Force syncing to origin/{branch}..."))
        result = subprocess.run([git, 'checkout', '-f', '-B', branch, f'origin/{branch}'], check=False)
        if result.returncode == 0:
            print(L("[OK] 代码更新完成", "[OK] Code updated"))
            break
        print(L("[错误] 同步失败", "[ERROR] Sync failed"))
        print(L(f"当前镜像源: {get_mirror_display_name()}", f"Current mirror: {get_mirror_display_name()}"))
        choice = input(L("是否切换镜像源并重试? (y/n, 默认n): ",
                         "Switch mirror and retry? (y/n, default n): ")).strip().lower()
        if choice in ['y', 'yes']:
            if switch_mirror() and git_fetch_with_mirror_prompt():
                continue
        return False

    # 清理平台特定文件
    import platform
    import shutil

    if platform.system() == 'Windows':
        # Windows 环境清理 macOS 文件
        files_to_remove = [
            'Unix-Install-or-Update.sh',
            'Unix-Start.sh',
            'test',
            '.editorconfig',
            '.gitattributes',
            '.gitignore',
        ]
    elif platform.system() in ('Darwin', 'Linux'):
        # Linux/macOS 环境清理 Windows 启动文件和编辑器配置，保留仓库元数据和 Unix 脚本。
        files_to_remove = [
            'Win-Start.bat',
            'Win-Install-or-Update.bat',
            '.editorconfig',
        ]
    else:
        files_to_remove = []

    for file in files_to_remove:
        path = PATH_ROOT / file
        if path.exists():
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except Exception:
                pass  # 忽略删除失败

    return True


def update_dependencies(args, *, select_cuda_variant=False):
    """更新依赖"""
    print()
    print("=" * 40)
    print("更新/安装依赖")
    print("=" * 40)
    print()

    # Do this before selecting a hardware variant.  A DLL-load failure is not
    # the same as a missing torch package and must not fall through to GPU
    # selection.
    if not ensure_pytorch_runtime_ready():
        return False
    
    if select_cuda_variant:
        # 只有 Torch 核心包需要升级时，才按当前驱动重新选择 CUDA 方案。
        req_file, installed_variant, pytorch_type, detail = get_update_variant_info()
    else:
        req_file, pytorch_type, detail = get_requirements_file_from_env()
        installed_variant = req_file
    if req_file:
        args.requirements = req_file
        print(f"检测到 PyTorch 类型: {pytorch_type} ({detail})")
        if select_cuda_variant and installed_variant != req_file:
            print(f"检测到驱动支持的目标方案: {req_file}（当前 {installed_variant}）")
        else:
            print(f"使用: {req_file}")
    else:
        args.requirements = 'auto'
        print(f"未检测到可用的 PyTorch: {detail}")
        print("将进入依赖方案选择...")
    
    print()
    
    try:
        prepare_environment(args)
        print()
        print("[OK] 依赖更新完成")
        return True
    except Exception as e:
        print(f"[ERROR] 依赖更新失败: {e}")
        return False


def update_dependencies_selective(args, missing_packages):
    """只更新/安装缺失的依赖包
    
    正确处理 PyTorch 相关包需要从专门源下载的逻辑
    安装前会检查包是否已安装，避免重复安装
    """
    print()
    print("=" * 40)
    print("安装缺失依赖")
    print("=" * 40)
    print()
    
    if not missing_packages:
        print("[信息] 没有缺失的依赖包")
        return True
    
    # 导入依赖检查工具
    packaging_dir = PATH_ROOT / 'packaging'
    if str(packaging_dir) not in sys.path:
        sys.path.insert(0, str(packaging_dir))
    
    try:
        from build_utils.package_checker import _check_req
        from packaging.requirements import Requirement
        has_checker = True
    except ImportError:
        has_checker = False
        print("[警告] 无法导入依赖检查工具，将不进行安装前检查")
    
    # 从 pyproject.toml 读取 PyTorch 源
    primary_index_url = None
    req_file = getattr(args, 'requirements', None)
    try:
        primary_index_url = get_variant_index_url(req_file)
        if primary_index_url:
            print(f"检测到 PyTorch 源: {primary_index_url}")
    except Exception:
        pass
    
    # 安装前再过滤一遍已满足的包
    to_install = []
    skip_count = 0
    for pkg in missing_packages:
        if has_checker:
            try:
                if _check_req(Requirement(pkg)):
                    print(f"{_dep_base_name(pkg)} 已安装，跳过")
                    skip_count += 1
                    continue
            except Exception:
                pass
        to_install.append(pkg)

    if not to_install:
        print("[信息] 所有包均已满足，无需安装")
        return True

    print(f"共需要安装 {len(to_install)} 个包 (跳过 {skip_count} 个)")
    print()

    try:
        run_pip_packages(to_install, primary_index_url, "缺失依赖")
        print()
        print("=" * 40)
        print(f"安装完成: {len(to_install)} 个包")
        print("=" * 40)
        return True
    except Exception as e:
        print(f"[失败] 安装缺失依赖失败: {e}")
        return False


def check_all_updates():
    """检查所有更新（代码+依赖）并返回检查结果"""
    ensure_git_safe_directory()
    update_branch = get_update_branch()
    local_branch, detached = (
        get_current_branch()
        if UPDATE_BRANCH_OVERRIDE in SUPPORTED_BRANCHES
        else (update_branch, False)
    )
    print()
    print("=" * 40)
    print("正在检查所有更新...")
    print("=" * 40)
    print()
    
    # 1. 检查代码版本和提交
    print(f"[1/2] 检查代码版本... (分支: {update_branch}, 镜像: {get_mirror_display_name()})")
    version_file = PATH_ROOT / "packaging" / "VERSION"
    try:
        if version_file.exists():
            current_version = version_file.read_text(encoding='utf-8').strip()
        else:
            current_version = "unknown"
    except Exception:
        current_version = "unknown"
    
    fetch_ok = False
    try:
        fetch_result = _run_git_fetch(capture_output=True, timeout=10)
        fetch_ok = (fetch_result.returncode == 0)
    except Exception:
        fetch_ok = False

    # 获取远程版本
    remote_version = "unknown"
    if fetch_ok:
        try:
            result = subprocess.run(
                [git, 'show', f'origin/{update_branch}:packaging/VERSION'],
                capture_output=True,
                text=True,
                check=False,
                timeout=5
            )
            if result.returncode == 0:
                remote_version = result.stdout.strip()
        except Exception:
            remote_version = "unknown"
    
    # 获取本地和远程的 commit hash
    try:
        local_commit = subprocess.run(
            [git, 'rev-parse', 'HEAD'],
            capture_output=True,
            text=True,
            check=False,
            timeout=5
        ).stdout.strip()
    except Exception:
        local_commit = "unknown"
    
    remote_commit = "unknown"
    if fetch_ok:
        try:
            remote_commit = subprocess.run(
                [git, 'rev-parse', f'origin/{update_branch}'],
                capture_output=True,
                text=True,
                check=False,
                timeout=5
            ).stdout.strip()
        except Exception:
            remote_commit = "unknown"
    
    # 判断是否需要更新：跨分支切换、版本号不同 或 提交不同
    branch_differs = (
        not detached
        and local_branch in SUPPORTED_BRANCHES
        and update_branch in SUPPORTED_BRANCHES
        and local_branch != update_branch
    )
    version_differs = (current_version != remote_version and remote_version != "unknown")
    commit_differs = (local_commit != remote_commit and remote_commit != "unknown" and local_commit != "unknown")
    code_needs_update = (not fetch_ok) or branch_differs or version_differs or commit_differs
    
    print(f"  当前版本: {current_version}")
    print(f"  远程版本: {remote_version}")
    print(f"  本地提交: {local_commit[:8] if local_commit != 'unknown' else 'unknown'}")
    print(f"  远程提交: {remote_commit[:8] if remote_commit != 'unknown' else 'unknown'}")
    
    if not fetch_ok:
        print("  状态: [无法获取远程更新，请切换镜像源或检查网络后重试]")
    elif code_needs_update:
        if branch_differs:
            print(f"  状态: [需要更新 - 切换分支 ({local_branch} -> {update_branch})]")
        elif version_differs:
            print("  状态: [需要更新 - 版本不同]")
        else:
            print("  状态: [需要更新 - 有新提交]")
    else:
        print("  状态: [已是最新]")
    
    # 2. 检查依赖
    print()
    print("[2/2] 检查依赖...")
    
    # 更新检查只读取已安装方案；硬件 CUDA 检测延迟到 Torch 核心包确实需要升级时。
    req_file, pytorch_type, detail = get_requirements_file_from_env()
    if req_file:
        print(f"  检测到 PyTorch: {pytorch_type} ({detail})")
        print(f"  依赖方案: {req_file}")
    else:
        print(f"  未检测到可用的 PyTorch: {detail}")
        req_file = None

    # 检查依赖是否满足
    deps_needs_update = False
    missing_packages = []
    if req_file and PYPROJECT_FILE.exists():
        # 导入依赖检查工具
        packaging_dir = PATH_ROOT / 'packaging'
        if str(packaging_dir) not in sys.path:
            sys.path.insert(0, str(packaging_dir))

        print("  正在检查依赖完整性...")
        try:
            from build_utils.package_checker import get_missing_packages
            missing_packages = get_missing_packages(get_variant_packages(req_file))
            if missing_packages:
                deps_needs_update = True
                print(f"  状态: [有缺失依赖，共 {len(missing_packages)} 个]")
                # 显示缺失的包（最多显示10个）
                if len(missing_packages) <= 10:
                    for pkg in missing_packages:
                        pkg_name = pkg.split('==')[0].split('>=')[0].split('<=')[0].split('[')[0].strip()
                        print(f"    - {pkg_name}")
                else:
                    for pkg in missing_packages[:10]:
                        pkg_name = pkg.split('==')[0].split('>=')[0].split('<=')[0].split('[')[0].strip()
                        print(f"    - {pkg_name}")
                    print(f"    ... 还有 {len(missing_packages) - 10} 个包")
            else:
                print("  状态: [依赖完整]")
        except ImportError:
            print("  状态: [无法检查，建议更新]")
            deps_needs_update = True
    else:
        print("  状态: [需要安装]")
        deps_needs_update = True
    
    # 检查完成提示
    print()
    print("=" * 40)
    print("检查完成")
    print("=" * 40)
    
    # 汇总结果
    print()
    print("检查结果汇总:")
    print("=" * 40)
    print(f"代码: {'需要更新' if code_needs_update else '已是最新'}")
    print(f"依赖: {'需要更新/安装' if deps_needs_update else '已满足'}")
    print("=" * 40)
    
    return code_needs_update, deps_needs_update, current_version, remote_version, req_file, missing_packages


def cleanup_caches():
    """清理 uv/pip 下载缓存，释放磁盘空间（自动执行，不询问）"""
    print()
    print('正在清理下载缓存...')
    os.environ.setdefault('UV_CACHE_DIR', str(PATH_ROOT / 'packaging' / 'uv_cache'))
    uv = find_uv()
    if uv:
        subprocess.run(f'{uv} cache clean', shell=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(f'"{python}" -m pip cache purge', shell=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('[OK] 缓存已清理')


def run_deps_with_retry(task, action_label_zh, action_label_en):
    """执行依赖安装任务，失败时询问是否重试（安装/更新共用）

    Args:
        task: 无参函数，返回 False 或抛异常表示失败
        action_label_zh/en: 动作名称，用于提示文案
    Returns:
        bool: 是否最终成功
    """
    while True:
        try:
            ok = task()
        except Exception as e:
            print()
            print("=" * 40)
            print(L(f"[错误] 依赖安装失败: {e}", f"[ERROR] Dependency installation failed: {e}"))
            print("=" * 40)
            ok = False
        if ok is not False:
            return True
        print(L("已安装成功的包会被保留，重试只会安装剩余的包",
                "Already-installed packages are kept; retry only installs the rest"))
        choice = input(L("是否重试? (y/n, 默认y): ", "Retry? (y/n, default y): ")).strip().lower()
        if choice not in ['', 'y', 'yes']:
            print(L(f"已取消，请检查网络后重新运行 [{action_label_zh}]",
                    f"Cancelled. Please check your network and run [{action_label_en}] again"))
            return False


def install_dependencies(args):
    """Install the selected runtime dependency set after code is current."""
    print()
    print(L("[2/2] 安装依赖...", "[2/2] Installing dependencies..."))
    if not ensure_pytorch_runtime_ready():
        return False
    args.requirements = 'auto'

    def do_install():
        prepare_environment(args)
        return True

    print()
    if not run_deps_with_retry(do_install, "安装", "Install"):
        return False

    cleanup_caches()
    print()
    print("=" * 40)
    print(L("[完成] 安装完成", "[DONE] Installation complete"))
    print("=" * 40)
    return True


def update_runtime_dependencies(args, req_file, missing_packages, *, full_sync=False):
    """Apply dependency changes using the currently loaded launcher code."""
    print()
    print(L("[2/2] 更新依赖...", "[2/2] Updating dependencies..."))
    if not ensure_pytorch_runtime_ready():
        print(L("[错误] 请先安装/修复 VC++ 运行库后再更新依赖。",
                "[ERROR] Install/repair the VC++ runtime before updating dependencies."))
        return False
    if req_file:
        args.requirements = req_file

    torch_upgrade = any(
        _dep_base_name(pkg).lower() in {"torch", "torchvision", "torchaudio"}
        for pkg in missing_packages
    )

    def do_update_deps():
        if missing_packages and not torch_upgrade and not full_sync:
            print(L(f"只安装缺失的 {len(missing_packages)} 个包...",
                    f"Installing only the {len(missing_packages)} missing package(s)..."))
            return update_dependencies_selective(args, missing_packages)
        return update_dependencies(args, select_cuda_variant=torch_upgrade)

    if not run_deps_with_retry(do_update_deps, "更新", "Update"):
        print(L("[错误] 依赖更新失败，未完成本次更新",
                "[ERROR] Dependency update failed; this update was not completed"))
        return False

    if not cleanup_runtime_dependencies(req_file):
        return False

    cleanup_caches()
    print()
    print("=" * 40)
    print(L("[完成] 更新完成", "[DONE] Update complete"))
    print("=" * 40)
    return True


def cleanup_runtime_dependencies(req_file):
    """Apply removals that a missing-dependency check cannot discover."""
    if cleanup_stale_torchaudio(req_file):
        return True
    print(L("[错误] 依赖清理失败，更新未完成", "[ERROR] Dependency cleanup failed; update incomplete"))
    return False


def resume_updated_code(args, action):
    """Continue install/update after restarting into freshly synced code."""
    if action == 'install':
        print(L('已加载更新后的代码，继续安装。',
                'Updated code loaded; continuing installation.'))
        return install_dependencies(args)

    print(L('已加载更新后的代码，重新检查依赖。',
            'Updated code loaded; re-checking dependencies.'))
    code_needs_update, _, _, _, req_file, missing_packages = check_all_updates()
    if code_needs_update:
        print(L('[错误] 代码在重启后仍未与远程同步，已停止依赖更新',
                '[ERROR] Code is still not synchronized after restart; dependency update stopped'))
        return False
    # Code updates may remove dependencies without creating a "missing package".
    # Always run the full preparation path so managed environments are synced.
    return update_runtime_dependencies(args, req_file, missing_packages, full_sync=True)


def run_install(args):
    """安装：选择线路 → 同步代码 → 检测显卡并选择 CPU/GPU 版本 → 安装依赖"""
    print()
    print("=" * 40)
    print(L("安装", "Install"))
    print("=" * 40)
    print()

    # 选择线路（镜像源）
    current = get_remote_url().removesuffix('.git')
    default_idx = 1
    for i, (zh_name, en_name, url) in enumerate(GIT_MIRRORS, 1):
        if url.removesuffix('.git') == current:
            default_idx = i
            break
    print(L("请选择下载线路:", "Select download route:"))
    for i, (zh_name, en_name, url) in enumerate(GIT_MIRRORS, 1):
        mark = L('  (当前)', '  (current)') if i == default_idx else ''
        print(f"[{i}] {L(zh_name, en_name)}{mark}")
    print()
    choice = input(L(f"请选择 (1-{len(GIT_MIRRORS)}, 默认{default_idx}): ",
                     f"Select (1-{len(GIT_MIRRORS)}, default {default_idx}): ")).strip()
    if choice.isdigit() and 1 <= int(choice) <= len(GIT_MIRRORS):
        selected = GIT_MIRRORS[int(choice) - 1]
    else:
        selected = GIT_MIRRORS[default_idx - 1]
    if selected[2].removesuffix('.git') != current:
        subprocess.run([git, 'remote', 'set-url', 'origin', selected[2]], capture_output=True)
    print(L(f"✓ 使用线路: {selected[0]}", f"✓ Route: {selected[1]}"))

    # 同步代码到远程分支
    print()
    print(L("[1/2] 同步代码...", "[1/2] Syncing code..."))
    if update_code_force(skip_confirm=True):
        restart_maintenance('install')
        return
    else:
        print(L("[警告] 代码同步失败，将使用当前本地代码继续安装",
                "[WARNING] Code sync failed; continuing installation with current local code"))
    install_dependencies(args)


def run_full_update(args, automatic=False):
    """更新代码和依赖；桌面端自动更新时跳过二次确认。"""
    code_needs_update, deps_needs_update, _, _, req_file, missing_packages = check_all_updates()
    if not code_needs_update and not deps_needs_update:
        if not cleanup_runtime_dependencies(req_file):
            return False
        print()
        print(L("[信息] 代码和依赖都已是最新，已完成残留依赖清理",
                "[INFO] Code and dependencies are current; stale dependencies were cleaned"))
        if not automatic and normalize_variant(req_file) == 'rocm10.2':
            prune_unused_rocm_device_packages(interactive=True, quiet_if_none=True)
        return True




    print()
    if not automatic:
        confirm = input(L("是否继续更新? (y/n): ", "Continue update? (y/n): ")).strip().lower()
        if confirm not in ["y", "yes"]:
            print(L("取消更新", "Update cancelled"))
            return False
    else:
        print(L("桌面端已确认更新，开始同步代码和依赖。", "Desktop UI confirmed the update; syncing code and dependencies."))

    print()
    print("=" * 40)
    print(L("开始更新", "Starting update"))
    print("=" * 40)

    if code_needs_update:
        print()
        print(L("[1/2] 更新代码...", "[1/2] Updating code..."))
        if not update_code_force(skip_confirm=True):
            print(L("[错误] 代码更新失败，跳过依赖更新",
                    "[ERROR] Code update failed; skipping dependency update"))
            print()
            print("=" * 40)
            print(L("[失败] 更新未完成，请修复问题后重试",
                    "[FAILED] Update was not completed; fix the problem and retry"))
            print("=" * 40)
            return False
        else:
            restart_maintenance('update')
            return True
    else:
        print()
        print(L("[1/2] 代码已是最新，跳过", "[1/2] Code already up to date, skipping"))

    if deps_needs_update:
        if not update_runtime_dependencies(args, req_file, missing_packages):
            return False
    else:
        print()
        print(L("[2/2] 依赖已满足，跳过", "[2/2] Dependencies satisfied, skipping"))
        print()
        print("=" * 40)
        print(L("[完成] 更新完成", "[DONE] Update complete"))
        print("=" * 40)
    if not automatic and normalize_variant(req_file) == 'rocm10.2':
        prune_unused_rocm_device_packages(interactive=True, quiet_if_none=True)
    return True


def maintenance_menu(resume_action=None, automatic=False):
    """运行交互式维护菜单或桌面端确认后的自动更新。"""
    init_language()
    print()
    print("=" * 40)
    print(L("漫画翻译器 - 安装或更新", "Manga Translator UI - Install / Update"))
    print("=" * 40)

    # 创建一个简单的 args 对象用于依赖更新
    class Args:
        def __init__(self):
            self.requirements = 'auto'

    args = Args()

    if resume_action:
        if not resume_updated_code(args, resume_action):
            raise SystemExit(1)
        if automatic:
            if not restart_desktop_ui():
                raise SystemExit(1)
            return
        input(L("\n按回车键继续...", "\nPress Enter to continue..."))

    if automatic:
        if not run_full_update(args, automatic=True):
            raise SystemExit(1)
        if not restart_desktop_ui():
            raise SystemExit(1)
        return

    # 首次显示版本信息
    check_version_info()

    while True:
        branch, detached = get_current_branch()
        show_rocm_prune = (
            sys.platform == "win32" and has_multiple_rocm_device_packages()
        )
        print()
        note = L(" (tag/游离状态)", " (tag/detached)") if detached else ""
        print(L(f"当前分支: {branch}{note}    镜像源: {get_mirror_display_name()}",
                f"Branch: {branch}{note}    Mirror: {get_mirror_display_name()}"))
        print()
        print(L("请选择操作:", "Select an action:"))
        print(L("[1] 安装 (检测显卡, 选择 CPU/GPU 版本并安装依赖)",
                "[1] Install (detect GPU, choose CPU/GPU build, install dependencies)"))
        print(L("[2] 更新 (代码+依赖)", "[2] Update (code + dependencies)"))
        print(L("[3] 切换分支 (main/beta)", "[3] Switch branch (main/beta)"))
        print(L("[4] 切换版本 (按 tag)", "[4] Switch version (by tag)"))
        print(L("[5] 切换镜像源", "[5] Switch mirror"))
        print(L("[6] 重新检查版本", "[6] Re-check version"))
        print(L("[7] 切换语言 (中文/English)", "[7] Language (中文/English)"))
        print(L("[8] 退出", "[8] Exit"))
        if show_rocm_prune:
            print(L("[9] 清理非本机 AMD ROCm 架构包 (释放便携包磁盘空间)",
                    "[9] Prune unused AMD ROCm architecture packages (free disk space)"))
        print()

        max_choice = 9 if show_rocm_prune else 8
        choice = input(L(f"请选择 (1-{max_choice}): ", f"Select (1-{max_choice}): ")).strip()

        if choice == '1':
            run_install(args)
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        elif choice == '2':
            run_full_update(args)
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        elif choice == '3':
            switch_branch()
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        elif choice == '4':
            switch_version_by_tag()
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        elif choice == '5':
            switch_mirror()
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        elif choice == '6':
            check_version_info()

        elif choice == '7':
            switch_language()

        elif choice == '8':
            print()
            print(L("退出", "Exit"))
            break

        elif show_rocm_prune and choice == '9':
            prune_unused_rocm_device_packages(interactive=True, quiet_if_none=False)
            input(L("\n按回车键继续...", "\nPress Enter to continue..."))

        else:
            print(L("无效选项", "Invalid option"))


def main():
    """Run the install/update maintenance interface."""
    global AUTO_UPDATE_MODE, UPDATE_BRANCH_OVERRIDE
    if not is_python_version_valid():
        return 1

    parser = argparse.ArgumentParser(description='漫画翻译器安装/更新维护程序')
    parser.add_argument('--maintenance', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument("--auto-update", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--branch",
        choices=SUPPORTED_BRANCHES,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--prune-rocm-archs",
        action="store_true",
        help="按本机可见 AMD GPU 清理多余的 ROCm 10.2 架构包",
    )
    resume_group = parser.add_mutually_exclusive_group()
    resume_group.add_argument('--resume-install', action='store_true', help=argparse.SUPPRESS)
    resume_group.add_argument('--resume-update', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    AUTO_UPDATE_MODE = bool(args.auto_update)
    UPDATE_BRANCH_OVERRIDE = args.branch

    if args.prune_rocm_archs:
        init_language()
        os.chdir(PATH_ROOT)
        return 0 if prune_unused_rocm_device_packages(interactive=True, quiet_if_none=False) else 1

    resume_action = None
    if args.resume_install:
        resume_action = 'install'
    elif args.resume_update:
        resume_action = 'update'

    os.chdir(PATH_ROOT)
    maintenance_menu(resume_action=resume_action, automatic=AUTO_UPDATE_MODE)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
