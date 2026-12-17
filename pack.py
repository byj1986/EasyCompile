import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

from git_ops import PackBranch
from project_xml import (
    is_winexe_csproj,
    read_app_name,
    read_versions,
)


_YELLOW = "\033[33m"
_IMPORTANT = "\033[1;96m"
_RESET = "\033[0m"
_YELLOW_LEVELS = {"警告", "错误"}


def _stdout_is_console():
    isatty = getattr(sys.stdout, "isatty", None)
    return bool(isatty and isatty())


def _enable_windows_ansi():
    """让旧版控制台识别 ANSI 颜色。终端本身已支持时，失败也不影响输出。"""
    if sys.platform != "win32" or not _stdout_is_console():
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except OSError:
        pass


def _format_log(level, message, color):
    label = f"[{level}]"
    text = f"{label} {message}"
    if color and level == "重要信息":
        return f"{_IMPORTANT}{text}{_RESET}"
    if color and level in _YELLOW_LEVELS:
        label = f"{_YELLOW}{label}{_RESET}"
        return f"{label} {message}"
    return text


def _console_supports_ansi():
    if _stdout_is_console():
        _enable_windows_ansi()
        return True
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        return True
    except OSError:
        return False


def log(level, message):
    """按日志级别打印。level 取信息、重要信息、警告、错误。"""
    print(_format_log(level, message, _console_supports_ansi()))

# .sln 中 Project 行：取相对路径（第 2 个引号字段）
_SLN_PROJECT_RE = re.compile(
    r'^Project\("\{[^"]+\}"\)\s*=\s*"[^"]+"\s*,\s*"([^"]+)"\s*,\s*"\{[^"]+\}"',
    re.IGNORECASE,
)

# AssemblyName -> 发布用显示名（压缩包更名）
_ASSEMBLY_DISPLAY_NAMES = {
    "QCPInvesting": "QCPClient",
}

# Common/CommonModel.cs 中 Version_Detail 的 Prefix / Suffix
_VERSION_DETAIL_PREFIX_RE = re.compile(
    r"class\s+Version_Detail\b[\s\S]*?Prefix\s*=\s*\"([^\"]*)\"",
    re.MULTILINE,
)
_VERSION_DETAIL_SUFFIX_RE = re.compile(
    r"class\s+Version_Detail\b[\s\S]*?Suffix\s*=\s*\"([^\"]*)\"",
    re.MULTILINE,
)


def find_7z():
    for name in ("7z", "7z.exe"):
        path = shutil.which(name)
        if path:
            return path
    return None


# 查找解决方案时不进入这些目录
_SKIP_DIRS = {
    "build",
    ".git",
    ".vs",
    ".vscode",
    "bin",
    "obj",
    "bin-cursor",
    "obj-cursor",
}


def _pick_sln(candidates, prefer_name):
    """从候选 .sln 中选取一个：优先与 prefer_name 同名，否则取修改时间最新。"""
    if not candidates:
        return None
    if prefer_name:
        named = [
            p
            for p in candidates
            if os.path.splitext(os.path.basename(p))[0].lower() == prefer_name.lower()
        ]
        if named:
            return named[0] if len(named) == 1 else max(named, key=os.path.getmtime)
    return max(candidates, key=os.path.getmtime)


def _iter_search_dirs(start_dir):
    """按查找顺序产出目录：当前目录，再向下逐层。不向上查找，并跳过 _SKIP_DIRS。"""
    start = os.path.abspath(start_dir)
    yield start

    queue = [start]
    seen = {start}
    while queue:
        directory = queue.pop(0)
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        children = []
        for name in names:
            if name.lower() in _SKIP_DIRS:
                continue
            path = os.path.join(directory, name)
            if os.path.isdir(path) and path not in seen:
                children.append(path)
        children.sort(key=lambda p: os.path.basename(p).lower())
        for child in children:
            seen.add(child)
            yield child
            queue.append(child)


def find_slnf_csproj(start_dir):
    """逐层查找 .slnf，直到某个筛选器能解析出 WinExe。

    同一目录优先「目录名.slnf」，其余按文件名顺序。
    该层都得不到 WinExe 时继续查找后续目录。
    返回 (slnf 路径, csproj 路径)；全部都没有时返回 None。
    """
    for directory in _iter_search_dirs(start_dir):
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        prefer_name = os.path.basename(directory).lower()
        slnfs = sorted(
            (
                os.path.join(directory, name)
                for name in names
                if os.path.splitext(name)[1].lower() == ".slnf"
                and os.path.isfile(os.path.join(directory, name))
            ),
            key=lambda p: (
                0
                if os.path.splitext(os.path.basename(p))[0].lower() == prefer_name
                else 1,
                os.path.basename(p).lower(),
            ),
        )
        if not slnfs:
            continue
        for slnf in slnfs:
            csproj = csproj_from_slnf(slnf)
            if csproj:
                return slnf, csproj
    return None


def csproj_from_slnf(slnf_path):
    """用 .slnf 所在目录拼上 projects 中的路径，按出现顺序返回第一个 WinExe .csproj。"""
    slnf_dir = os.path.dirname(os.path.abspath(slnf_path))
    try:
        with open(slnf_path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    projects = (data.get("solution") or {}).get("projects") or []
    for rel in projects:
        if not isinstance(rel, str) or not rel.lower().endswith(".csproj"):
            continue
        rel_norm = rel.replace("\\", os.sep).replace("/", os.sep)
        path = os.path.normpath(os.path.join(slnf_dir, rel_norm))
        if os.path.isfile(path) and is_winexe_csproj(path):
            return path
    return None


def find_sln_file(start_dir):
    """逐层查找 .sln，遇到第一个含 .sln 的目录即停。

    顺序与 find_slnf_csproj 相同：当前目录 → 向下逐层（跳过 _SKIP_DIRS）。不向上查找。
    同一目录有多个时优先与该目录同名（如 QCP.Client.FOMM.sln），否则取修改时间最新。
    """
    for directory in _iter_search_dirs(start_dir):
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        slns = [
            os.path.join(directory, name)
            for name in names
            if os.path.splitext(name)[1].lower() == ".sln"
            and os.path.isfile(os.path.join(directory, name))
        ]
        if slns:
            return _pick_sln(slns, os.path.basename(directory))
    return None


def iter_sln_csproj_paths(sln_path):
    """按 .sln 中出现顺序产出指向 .csproj 的绝对路径（跳过解决方案文件夹等非项目条目）。"""
    sln_dir = os.path.dirname(os.path.abspath(sln_path))
    with open(sln_path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            m = _SLN_PROJECT_RE.match(line.strip())
            if not m:
                continue
            rel = m.group(1).replace("\\", os.sep).replace("/", os.sep)
            if not rel.lower().endswith(".csproj"):
                continue
            yield os.path.normpath(os.path.join(sln_dir, rel))


def find_exe_csproj(solution_dir, sln_path=None):
    """查找 WinExe 的 .csproj。

    解析已选定的 .sln，按其中项目出现顺序取第一个 WinExe。
    该 .sln 中没有 WinExe 时直接失败，不改用同目录的其他解决方案，也不再扫描目录。
    没有 .sln 时才回退为目录内递归查找，多个时取修改时间最新的。
    """
    if sln_path is None:
        sln_path = find_sln_file(solution_dir)
    if sln_path:
        log("信息", f"解决方案 {sln_path}")
        for path in iter_sln_csproj_paths(sln_path):
            if os.path.isfile(path) and is_winexe_csproj(path):
                return path
        log("错误", f"什么都没找到：{sln_path} 中没有 WinExe 项目")
        sys.exit(1)

    candidates = []
    for root, dirs, files in os.walk(solution_dir):
        dirs[:] = [d for d in dirs if d.lower() not in _SKIP_DIRS]
        for f in files:
            if f.endswith(".csproj"):
                path = os.path.join(root, f)
                if is_winexe_csproj(path):
                    candidates.append(path)
    if not candidates:
        log("错误", "什么都没找到：没有可用的 .slnf、.sln 或 WinExe 项目")
        sys.exit(1)
    return max(candidates, key=os.path.getmtime)


def map_display_name(app_name):
    """将 AssemblyName / 归档基名映射为发布用显示名。"""
    if not app_name:
        return None
    return _ASSEMBLY_DISPLAY_NAMES.get(app_name, app_name)


def _read_common_model_text(csproj_path):
    """读取主项目 Common/CommonModel.cs。文件不存在或读失败时返回 None。"""
    common_model = os.path.join(
        os.path.dirname(os.path.abspath(csproj_path)), "Common", "CommonModel.cs"
    )
    if not os.path.isfile(common_model):
        return None
    try:
        with open(common_model, encoding="utf-8-sig", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_version_detail(csproj_path):
    """从主项目下 Common/CommonModel.cs 读取 Version_Detail.Prefix / Suffix。

    返回 (prefix, suffix)；文件不存在或解析失败时返回 (None, None)。
    """
    text = _read_common_model_text(csproj_path)
    if not text:
        return None, None
    prefix_m = _VERSION_DETAIL_PREFIX_RE.search(text)
    suffix_m = _VERSION_DETAIL_SUFFIX_RE.search(text)
    if not prefix_m:
        return None, None
    prefix = prefix_m.group(1)
    suffix = suffix_m.group(1) if suffix_m else ""
    return prefix, suffix


def build_release_archive_stem(display_name, prefix, suffix, version, file_version):
    """发布压缩包主文件名（无扩展名）。

    例：QCPClient-TOMM-V1.0.4.0patch6
    （Prefix 形如 'TOMM-'，FileVersion 去空格后小写。）
    """
    fv = (file_version or "").lower()
    return f"{display_name}-{prefix}V{version}{fv}{suffix or ''}"


def rename_archive(archive_path, new_stem):
    """将压缩包更名为 new_stem + 原扩展名；成功返回新路径，否则返回原路径。"""
    if not archive_path or not new_stem:
        return archive_path
    directory = os.path.dirname(archive_path)
    ext = os.path.splitext(archive_path)[1]
    new_path = os.path.join(directory, new_stem + ext)
    if os.path.abspath(archive_path) == os.path.abspath(new_path):
        return archive_path
    if os.path.exists(new_path):
        os.remove(new_path)
    os.rename(archive_path, new_path)
    log("信息", f"更名 {os.path.basename(archive_path)} -> {os.path.basename(new_path)}")
    return new_path


def open_build_folder(build_dir):
    """Windows 下用资源管理器打开 build 目录。"""
    if sys.platform == "win32" and hasattr(os, "startfile"):
        folder = os.path.abspath(build_dir)
        try:
            os.startfile(folder)
        except OSError as e:
            log("警告", f"无法打开资源管理器: {e}")


def prepare_build_dir(build_dir):
    if os.path.exists(build_dir):
        log("信息", f"清理 {build_dir}")
        shutil.rmtree(build_dir)
    os.makedirs(build_dir)
    log("信息", f"创建 {build_dir}")


def run_restore(csproj_file):
    """强制还原并跳过 HTTP 缓存，让 1.0.* 重新向源要最新版本。

    不传 -s。-s 会替换 NuGet.Config 里的全部源，nuget.org 上的固定版本包会失去来源。
    --no-http-cache 作用于这次还原的全部请求，不能按单个源地址开关。
    已写死版本的包仍用全局包缓存里的那一版，不会跟着浮动。
    """
    cmd = [
        "dotnet",
        "restore",
        csproj_file,
        "--force",
        "--no-http-cache",
    ]
    log("信息", f"还原 {os.path.basename(csproj_file)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        log("错误", "还原失败")
        sys.exit(result.returncode)


def print_package_versions(output_dir):
    """打印输出目录里 QCP.Wpf.*.dll 的 FileVersion。读不到则跳过。"""
    dlls = sorted(
        glob.glob(os.path.join(output_dir, "QCP.Wpf.*.dll")),
        key=lambda path: os.path.basename(path).lower(),
    )
    if not dlls:
        return
    quoted = ", ".join("'" + path.replace("'", "''") + "'" for path in dlls)
    command = (
        f"@({quoted}) | ForEach-Object {{ "
        "$item = Get-Item -LiteralPath $_; "
        "if ($item.VersionInfo.FileVersion) { "
        "Write-Output ($item.BaseName + ' ' + $item.VersionInfo.FileVersion.Trim()) } }"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        return
    log("重要信息", "包版本 " + "; ".join(lines))


def run_build(csproj_file, output_dir):
    cmd = [
        "dotnet",
        "build",
        csproj_file,
        "--no-restore",
        "-p:WarningLevel=0",
        "-p:CopyPackResources=true",
        "-c",
        "Debug",
        "-o",
        output_dir,
    ]
    log("信息", f"编译 {os.path.basename(csproj_file)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        log("错误", "编译失败")
        sys.exit(result.returncode)


def delete_pdb(output_dir):
    pdbs = glob.glob(os.path.join(output_dir, "*.pdb"))
    for pdb in pdbs:
        os.remove(pdb)


def create_archive(output_dir, app_name, version_tag, build_dir, archive_format):
    """archive_format: 'zip' 或 '7z'。仅当为 7z 且 PATH 中存在 7z 时使用 7z，否则一律 zip。

    返回生成的压缩包绝对路径。
    """
    seven_z = find_7z() if archive_format == "7z" else None
    if archive_format == "7z" and seven_z:
        archive_name = f"{app_name}-V{version_tag}.7z"
        archive_path = os.path.abspath(os.path.join(build_dir, archive_name))
        log("信息", f"打包 {archive_path} (7z)")
        # 在 output_dir 下执行，使包内路径与 zip 一致（相对输出目录的根）
        cmd = [seven_z, "a", "-t7z", "-y", "-r", archive_path, "*"]
        result = subprocess.run(cmd, cwd=output_dir)
        if result.returncode != 0:
            log("错误", "7z 打包失败")
            sys.exit(result.returncode)
    else:
        if archive_format == "7z" and not seven_z:
            log("警告", "打包格式为 7z，但未在 PATH 中找到 7z / 7z.exe，改用 zip 打包。")
        zip_name = f"{app_name}-V{version_tag}.zip"
        archive_path = os.path.abspath(os.path.join(build_dir, zip_name))
        log("信息", f"打包 {archive_path} (zip)")
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in glob.glob(os.path.join(output_dir, "**"), recursive=True):
                if os.path.isfile(file_path):
                    arcname = os.path.relpath(file_path, output_dir)
                    zf.write(file_path, arcname)
    log("信息", "打包完成")
    return archive_path


def _archive_format_type(value):
    v = value.lower()
    if v not in ("zip", "7z"):
        raise argparse.ArgumentTypeError("须为 zip 或 7z")
    return v


def main():
    parser = argparse.ArgumentParser(description="C# 项目编译打包工具")
    parser.add_argument("-c", action="store_true", help="仅编译，不打包")
    parser.add_argument(
        "-f",
        "--format",
        dest="archive_format",
        type=_archive_format_type,
        default="zip",
        metavar="FMT",
        help="打包格式：zip（默认）；7z（若 PATH 中有 7z 则用 7z，否则回退为 zip）",
    )
    parser.add_argument(
        "-d",
        "--solution-dir",
        dest="solution_dir",
        default=None,
        help="解决方案目录路径，默认为当前工作目录",
    )
    args = parser.parse_args()

    solution_dir = args.solution_dir or os.getcwd()
    log("信息", f"项目目录 {solution_dir}")

    found = find_slnf_csproj(solution_dir)
    if found:
        slnf_path, csproj_file = found
        log("信息", f"解决方案筛选 {slnf_path}")
        log("信息", f"项目文件 {csproj_file}")
    else:
        log("信息", "未从 .slnf 得到 WinExe，改用 .sln")
        sln_path = find_sln_file(solution_dir)
        csproj_file = find_exe_csproj(solution_dir, sln_path=sln_path)
        log("信息", f"项目文件 {csproj_file}")

    session = PackBranch()
    try:
        session.activate(os.path.dirname(os.path.abspath(csproj_file)))
        version, file_version = read_versions(csproj_file)
        app_name = read_app_name(csproj_file)
        if version:
            version_tag = f"{version}-{file_version}" if file_version else version
        else:
            version_tag = os.path.splitext(os.path.basename(csproj_file))[0]
            log("警告", "未找到 <Version>，使用项目名作为文件夹名")
        log("信息", f"版本 {version_tag}")

        # 输出到 csproj 所在目录的上一级（与常见「code/*.sln + code/Project/」布局同级）
        csproj_dir = os.path.dirname(os.path.abspath(csproj_file))
        build_root = os.path.dirname(csproj_dir) or csproj_dir
        build_dir = os.path.join(build_root, "build")
        output_dir = os.path.join(build_dir, version_tag)

        run_restore(csproj_file)
        prepare_build_dir(build_dir)
        run_build(csproj_file, output_dir)
        delete_pdb(output_dir)
        print_package_versions(output_dir)

        log("信息", "编译完成")

        if args.c:
            log("信息", "跳过打包")
            return

        archive_path = create_archive(
            output_dir, app_name, version_tag, build_dir, args.archive_format
        )

        # 打包后再更名：{Display}-{Prefix}V{Version}{fileversion小写}{Suffix}
        display_name = map_display_name(app_name)
        prefix, suffix = read_version_detail(csproj_file)
        if display_name and version and prefix is not None:
            release_stem = build_release_archive_stem(
                display_name, prefix, suffix, version, file_version
            )
            archive_path = rename_archive(archive_path, release_stem)
        else:
            reasons = []
            if not display_name:
                reasons.append("无应用名")
            if not version:
                reasons.append("无 <Version>")
            if prefix is None:
                reasons.append("未解析 Common/CommonModel.cs 的 Version_Detail.Prefix")
            log("警告", f"跳过压缩包更名（{'; '.join(reasons)}）")

        open_build_folder(build_dir)
    finally:
        session.restore()


if __name__ == "__main__":
    main()
