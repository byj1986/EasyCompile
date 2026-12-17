"""编译前的 git 分支切换与更新。"""

import shutil
import subprocess
import sys


def _log(level, message):
    from pack import log

    log(level, message)


def _run_git(repo, args):
    """执行 git，不把成功时的 stdout/stderr 打到终端。"""
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_text(repo, args):
    result = _run_git(repo, args)
    return result.returncode, (result.stdout or "").strip()


def _log_git_failure(message, result):
    _log("错误", message)
    text = ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
    for line in text.splitlines():
        line = line.strip()
        if line:
            _log("错误", line)


def _git_root(start_dir):
    code, path = _git_text(start_dir, ["rev-parse", "--show-toplevel"])
    if code != 0 or not path:
        return None
    return path


def _current_branch(repo):
    code, name = _git_text(repo, ["branch", "--show-current"])
    if code == 0 and name:
        return name
    return None


def _head_sha(repo):
    code, sha = _git_text(repo, ["rev-parse", "HEAD"])
    if code == 0 and sha:
        return sha
    return None


def _read_pack_branch(repo):
    code, value = _git_text(repo, ["config", "--local", "--get", "pack.branch"])
    if code != 0 or not value:
        return None
    return value


def _log_head_commit(repo):
    """打印当前 HEAD 的提交时间、完整提交号、作者和说明。"""
    code, text = _git_text(
        repo,
        ["log", "-1", "--pretty=format:%ci%x1f%H%x1f%an%x1f%s"],
    )
    parts = text.split("\x1f") if text else []
    if code != 0 or len(parts) < 4:
        _log("警告", "无法读取最后一条提交")
        return
    commit_time, commit_id, author, comment = parts[:4]
    _log("信息", f"最后提交：{commit_time} {commit_id} {author} {comment}")


def _has_tracked_changes(repo):
    unstaged = _run_git(repo, ["diff", "--quiet"])
    staged = _run_git(repo, ["diff", "--cached", "--quiet"])
    return unstaged.returncode != 0 or staged.returncode != 0


class PackBranch:
    """编译前切到 pack.branch 并 pull；结束时切回进入时的分支。"""

    def __init__(self):
        self.repo = None
        self.previous = None

    def activate(self, start_dir):
        if shutil.which("git") is None:
            _log("警告", "未找到git命令，无法操作相关命令")
            return
        repo = _git_root(start_dir)
        if not repo:
            _log("警告", "无法找到pack.branch，将使用当前工作区。")
            return
        current = _current_branch(repo)
        sha = _head_sha(repo)
        label = current or (sha[:12] if sha else "当前工作区")
        pack_branch = _read_pack_branch(repo)
        if not pack_branch:
            _log("警告", f"无法找到pack.branch，将使用{label}。")
            return
        self.repo = repo
        return_ref = current or sha
        _log("信息", f"当前分支 {label}")
        if current != pack_branch and _has_tracked_changes(repo):
            _log("错误", f"工作区有未提交改动，无法切换到 {pack_branch}")
            sys.exit(1)
        _log("信息", f"git checkout {pack_branch}")
        result = _run_git(repo, ["checkout", pack_branch])
        if result.returncode != 0:
            _log_git_failure("git checkout 失败", result)
            sys.exit(result.returncode)
        if current != pack_branch and return_ref:
            self.previous = return_ref
        _log("信息", "git pull")
        result = _run_git(repo, ["pull"])
        if result.returncode != 0:
            _log_git_failure("git pull 失败", result)
            sys.exit(result.returncode)
        _log_head_commit(repo)

    def restore(self):
        if not self.repo or not self.previous:
            return
        previous = self.previous
        self.previous = None
        _log("信息", f"切回{previous}分支")
        result = _run_git(self.repo, ["checkout", previous])
        if result.returncode != 0:
            _log_git_failure("切回失败", result)
            sys.exit(result.returncode)
