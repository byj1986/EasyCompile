import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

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


def is_winexe_csproj(csproj_path):
    """判断 .csproj 的 OutputType 是否为 WinExe。"""
    try:
        tree = ET.parse(csproj_path)
        root_el = tree.getroot()
        for output_type in root_el.iter():
            if output_type.tag in (
                "OutputType",
                "{http://schemas.microsoft.com/developer/msbuild/2003}OutputType",
            ):
                if (
                    output_type.text
                    and output_type.text.strip().lower() == "winexe"
                ):
                    return True
    except ET.ParseError:
        return False
    return False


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
        print(f"[解决方案] {sln_path}")
        for path in iter_sln_csproj_paths(sln_path):
            if os.path.isfile(path) and is_winexe_csproj(path):
                return path
        print(f"[错误] 什么都没找到：{sln_path} 中没有 WinExe 项目")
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
        print("[错误] 什么都没找到：没有可用的 .slnf、.sln 或 WinExe 项目")
        sys.exit(1)
    return max(candidates, key=os.path.getmtime)


def read_versions(csproj_path):
    """读取 .csproj 中的 <Version> 和 <FileVersion>，返回 (version, file_version)。
    FileVersion 会先 strip，再去掉半角空格（如 'Patch 1' -> 'Patch1'），便于文件名等场景。"""
    version = None
    file_version = None
    try:
        tree = ET.parse(csproj_path)
        root_el = tree.getroot()
        for el in root_el.iter():
            tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
            if tag == "Version" and el.text and el.text.strip():
                version = el.text.strip()
            elif tag == "FileVersion" and el.text and el.text.strip():
                file_version = el.text.strip().replace(" ", "")
    except ET.ParseError:
        pass
    return version, file_version


def read_app_name(csproj_path):
    """从 .csproj 读取用于归档名的程序集基名。

    若同时存在 <DistributionName> 与 <AssemblyName>：比较二者在文档中**最后一次**
    出现的位置；若 DistributionName 在 AssemblyName 之后，则用 AssemblyName；
    否则用 DistributionName。仅存在其一则用该项。值若以 .exe 结尾则去掉后缀。
    """
    dist_val = asm_val = None
    dist_idx = asm_idx = -1
    try:
        tree = ET.parse(csproj_path)
        root_el = tree.getroot()
        for i, el in enumerate(root_el.iter()):
            tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
            if not el.text or not el.text.strip():
                continue
            text = el.text.strip()
            if tag == "DistributionName":
                dist_val, dist_idx = text, i
            elif tag == "AssemblyName":
                asm_val, asm_idx = text, i
    except ET.ParseError:
        pass

    if dist_val is None and asm_val is None:
        return None
    if dist_val is None:
        raw = asm_val
    elif asm_val is None:
        raw = dist_val
    elif dist_idx > asm_idx:
        raw = asm_val
    else:
        raw = dist_val

    if raw.lower().endswith(".exe"):
        return os.path.splitext(raw)[0]
    return raw


def map_display_name(app_name):
    """将 AssemblyName / 归档基名映射为发布用显示名。"""
    if not app_name:
        return None
    return _ASSEMBLY_DISPLAY_NAMES.get(app_name, app_name)


def read_version_detail(csproj_path):
    """从主项目下 Common/CommonModel.cs 读取 Version_Detail.Prefix / Suffix。

    返回 (prefix, suffix)；文件不存在或解析失败时返回 (None, None)。
    """
    common_model = os.path.join(
        os.path.dirname(os.path.abspath(csproj_path)), "Common", "CommonModel.cs"
    )
    if not os.path.isfile(common_model):
        return None, None
    try:
        with open(common_model, encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    except OSError:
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
    print(f"[更名] {os.path.basename(archive_path)} -> {os.path.basename(new_path)}")
    return new_path


def open_build_folder(build_dir):
    """Windows 下用资源管理器打开 build 目录。"""
    if sys.platform == "win32" and hasattr(os, "startfile"):
        folder = os.path.abspath(build_dir)
        try:
            os.startfile(folder)
            print(f"[打开] 资源管理器: {folder}")
        except OSError as e:
            print(f"[提示] 无法打开资源管理器: {e}")


def prepare_build_dir(build_dir):
    if os.path.exists(build_dir):
        print(f"[清理] {build_dir}")
        shutil.rmtree(build_dir)
    os.makedirs(build_dir)
    print(f"[创建] {build_dir}")


def run_build(csproj_file, output_dir):
    cmd = [
        "dotnet",
        "build",
        csproj_file,
        "-p:WarningLevel=0",
        "-p:CopyPackResources=true",
        "-c",
        "Debug",
        "-o",
        output_dir,
    ]
    print(f"[编译] {' '.join(cmd)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        print("[错误] 编译失败")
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
        print(f"[打包] {archive_path} (7z)")
        # 在 output_dir 下执行，使包内路径与 zip 一致（相对输出目录的根）
        cmd = [seven_z, "a", "-t7z", "-y", "-r", archive_path, "*"]
        result = subprocess.run(cmd, cwd=output_dir)
        if result.returncode != 0:
            print("[错误] 7z 打包失败")
            sys.exit(result.returncode)
    else:
        if archive_format == "7z" and not seven_z:
            print(
                "[提示] 打包格式为 7z，但未在 PATH 中找到 7z / 7z.exe，改用 zip 打包。"
            )
        zip_name = f"{app_name}-V{version_tag}.zip"
        archive_path = os.path.abspath(os.path.join(build_dir, zip_name))
        print(f"[打包] {archive_path} (zip)")
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in glob.glob(os.path.join(output_dir, "**"), recursive=True):
                if os.path.isfile(file_path):
                    arcname = os.path.relpath(file_path, output_dir)
                    zf.write(file_path, arcname)
    print("[打包完成]")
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
    print(f"[项目目录] {solution_dir}")

    found = find_slnf_csproj(solution_dir)
    if found:
        slnf_path, csproj_file = found
        print(f"[解决方案筛选] {slnf_path}")
        print(f"[项目文件] {csproj_file}")
    else:
        print("[提示] 未从 .slnf 得到 WinExe，改用 .sln")
        sln_path = find_sln_file(solution_dir)
        csproj_file = find_exe_csproj(solution_dir, sln_path=sln_path)
        print(f"[项目文件] {csproj_file}")

    version, file_version = read_versions(csproj_file)
    app_name = read_app_name(csproj_file)
    if version:
        version_tag = f"{version}-{file_version}" if file_version else version
    else:
        version_tag = os.path.splitext(os.path.basename(csproj_file))[0]
        print(f"[提示] 未找到 <Version>，使用项目名作为文件夹名")
    print(f"[版本] {version_tag}")

    # 输出到 csproj 所在目录的上一级（与常见「code/*.sln + code/Project/」布局同级）
    csproj_dir = os.path.dirname(os.path.abspath(csproj_file))
    build_root = os.path.dirname(csproj_dir) or csproj_dir
    build_dir = os.path.join(build_root, "build")
    output_dir = os.path.join(build_dir, version_tag)
    print(f"[输出根目录] {build_root}")

    prepare_build_dir(build_dir)
    run_build(csproj_file, output_dir)
    delete_pdb(output_dir)

    print("[编译完成]")

    if args.c:
        print("[跳过打包]")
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
        print(f"[提示] 跳过压缩包更名（{'; '.join(reasons)}）")

    open_build_folder(build_dir)


if __name__ == "__main__":
    main()
