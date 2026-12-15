"""读取工程 XML。与压缩包无关。"""

import os
import xml.etree.ElementTree as ET


def _local_tag(tag):
    return tag.split("}")[-1] if "}" in tag else tag


def is_winexe_csproj(csproj_path):
    """判断 .csproj 的 OutputType 是否为 WinExe。"""
    try:
        root = ET.parse(csproj_path).getroot()
    except ET.ParseError:
        return False
    for el in root.iter():
        if _local_tag(el.tag) != "OutputType":
            continue
        if el.text and el.text.strip().lower() == "winexe":
            return True
    return False


def read_versions(csproj_path):
    """读取 <Version> 和 <FileVersion>。FileVersion 去掉半角空格。"""
    version = None
    file_version = None
    try:
        root = ET.parse(csproj_path).getroot()
    except ET.ParseError:
        return version, file_version
    for el in root.iter():
        if not el.text or not el.text.strip():
            continue
        tag = _local_tag(el.tag)
        if tag == "Version":
            version = el.text.strip()
        elif tag == "FileVersion":
            file_version = el.text.strip().replace(" ", "")
    return version, file_version


def read_app_name(csproj_path):
    """归档用的程序集基名。

    同时有 DistributionName 与 AssemblyName 时，用文档中最后一次出现的那个。
    值以 .exe 结尾则去掉后缀。
    """
    dist_val = asm_val = None
    dist_idx = asm_idx = -1
    try:
        root = ET.parse(csproj_path).getroot()
    except ET.ParseError:
        return None
    for i, el in enumerate(root.iter()):
        if not el.text or not el.text.strip():
            continue
        text = el.text.strip()
        tag = _local_tag(el.tag)
        if tag == "DistributionName":
            dist_val, dist_idx = text, i
        elif tag == "AssemblyName":
            asm_val, asm_idx = text, i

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
