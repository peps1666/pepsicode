from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath


def _words(s: str) -> frozenset[str]:
    return frozenset(s.split())


_GIT_OPTIONS_WITH_VALUE = _words("-c -C --git-dir --work-tree --namespace --config-env --super-prefix")
_GIT_FLAG_OPTIONS = _words(
    "--bare --no-pager -p --paginate --no-replace-objects --literal-pathspecs "
    "--glob-pathspecs --noglob-pathspecs --icase-pathspecs --no-optional-locks"
)
_GIT_EQ_PREFIXES = ("--git-dir=", "--work-tree=", "--namespace=", "--config-env=", "--super-prefix=")
_DOCKER_READ_ONLY_SUBCOMMANDS = _words("ps images logs inspect version info stats")
_GH_MUTATING_SUBCOMMANDS = _words("create merge close delete edit comment review release api")
_NETWORK_OR_REMOTE_COMMANDS = _words("curl wget ssh scp sftp rsync ftp nc ncat netcat telnet")
_PRIVILEGE_OR_SYSTEM_COMMANDS = _words(
    "sudo su doas runas gsudo pkexec shutdown reboot poweroff halt csrutil dscl bcdedit icacls takeown taskkill killall pkill"
)
_DISK_DESTRUCTIVE_COMMANDS = _words("dd mkfs fdisk format diskpart diskutil shred wipefs")
_POWERSHELL_RISKY_CMDLETS = _words(
    "invoke-expression iex invoke-webrequest iwr invoke-restmethod irm set-executionpolicy "
    "stop-computer restart-computer clear-disk format-volume stop-process"
)
_EXTERNAL_REDIRECT_RE = re.compile(
    r"(?:^|\s)[0-9]*>{1,2}\s*(?:/etc/|/usr/|/bin/|/sbin/|/System/|C:\\Windows\\|\.\.[/\\])", re.I
)
_DANGEROUS_INTERPRETERS = _words("node python python3 pythonw bun bash sh zsh fish powershell pwsh")
_AUTO_FLAG_RISKS: dict[str, tuple[frozenset[str], str]] = {
    "start-process": (frozenset({"runas"}), "Start-Process -Verb RunAs elevates privileges"),
    "del": (frozenset({"/s", "/f"}), "{stem} with /s or /f can delete files irreversibly"),
    "erase": (frozenset({"/s", "/f"}), "{stem} with /s or /f can delete files irreversibly"),
    "kill": (frozenset({"-9", "-kill", "-sigkill"}), "kill -9 forcefully terminates processes"),
    "defaults": (frozenset({"write", "delete"}), "defaults modifies system preferences"),
    "launchctl": (frozenset({"unload", "bootout", "disable"}), "launchctl can disable system services"),
    "systemctl": (frozenset({"stop", "disable", "mask", "restart"}), "systemctl modifies system services"),
    "reg": (frozenset({"add", "delete", "import"}), "reg modifies the Windows registry"),
    "sc": (frozenset({"stop", "delete", "config"}), "sc modifies Windows services"),
    "net": (frozenset({"user", "localgroup"}), "net modifies local accounts or groups"),
    "cargo": (frozenset({"publish", "yank"}), "cargo publish/yank affects an external package registry"),
    "twine": (frozenset({"upload"}), "twine upload publishes packages externally"),
    "gem": (frozenset({"push"}), "gem push publishes packages externally"),
    "gh": (_GH_MUTATING_SUBCOMMANDS, "gh modifies external GitHub resources"),
}
for _s in ("npm", "pnpm", "yarn", "bun"):
    _AUTO_FLAG_RISKS[_s] = (
        frozenset({"publish", "unpublish"}),
        "{stem} publish/unpublish affects an external package registry",
    )
for _s in ("poetry", "uv"):
    _AUTO_FLAG_RISKS[_s] = (frozenset({"publish"}), "{stem} publish affects an external package registry")


def format_command_signature(command: str, args: list[str]) -> str:
    return " ".join([command, *args]).strip()


def _command_stem(command: str) -> str:
    cleaned = command.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    path_cls = PureWindowsPath if ("\\" in cleaned or (len(cleaned) >= 2 and cleaned[1] == ":")) else PurePosixPath
    name = path_cls(cleaned).name.lower()
    for suffix in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _tokenize_segment(segment: str) -> list[str]:
    text = segment.strip()
    if not text:
        return []
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for ch in text:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                current.append(ch)
        elif ch in {"'", '"'}:
            quote = ch
        elif ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _split_shell_segments(snippet: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    i, length = 0, len(snippet)
    while i < length:
        ch = snippet[i]
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            i += 1
        elif ch in {"'", '"'}:
            quote = ch
            current.append(ch)
            i += 1
        elif snippet[i : i + 2] in {"&&", "||"}:
            if seg := "".join(current).strip():
                segments.append(seg)
            current, i = [], i + 2
        elif ch in {";", "|", "&", "\n", "\r"}:
            if seg := "".join(current).strip():
                segments.append(seg)
            current, i = [], i + 1
        else:
            current.append(ch)
            i += 1
    if tail := "".join(current).strip():
        segments.append(tail)
    return segments


def _unwrap_cmd_payload(payload: str) -> str:
    text = payload.strip()
    return text[1:-1].strip() if len(text) >= 4 and text.startswith('""') and text.endswith('""') else text


def _extract_shell_payload(stem: str, args: list[str]) -> tuple[str | None, str | None]:
    lowered = [arg.lower() for arg in args]
    if stem == "cmd":
        for idx, flag in enumerate(lowered):
            if flag in {"/c", "/k"}:
                raw = " ".join(args[idx + 1 :]).strip()
                return (_unwrap_cmd_payload(raw) if raw else None), None
    elif stem in {"bash", "sh", "zsh", "fish"}:
        for idx, flag in enumerate(lowered):
            if flag in {"-c", "-lc", "-ec", "-xc"} or (
                flag.startswith("-") and not flag.startswith("--") and "c" in flag[1:]
            ):
                return (args[idx + 1] if idx + 1 < len(args) else None), None
    elif stem in {"powershell", "pwsh"}:
        for idx, flag in enumerate(lowered):
            if flag in {"-encodedcommand", "-enc", "-ec"}:
                return None, "encoded PowerShell command cannot be auto-approved"
            if flag in {"-command", "-c"}:
                return (" ".join(args[idx + 1 :]).strip() or None), None
    return None, None


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token in _GIT_OPTIONS_WITH_VALUE:
            idx += 2
        elif (
            token in _GIT_FLAG_OPTIONS
            or token.startswith(_GIT_EQ_PREFIXES)
            or (token.startswith(("-c", "-C")) and len(token) > 2)
        ):
            idx += 1
        else:
            return token.lower(), args[idx + 1 :]
    return "", []


def _classify_auto_single(command: str, args: list[str], *, depth: int) -> str | None:
    if depth > 3:
        return f"deeply nested shell command requires approval ({format_command_signature(command, args)})"
    stem = _command_stem(command)
    if not stem:
        return None
    normalized_args = [arg.strip() for arg in args if arg.strip()]
    lower_args = [arg.lower() for arg in normalized_args]
    lower_set = set(lower_args)
    signature = format_command_signature(command, normalized_args)

    if stem in {"cmd", "bash", "sh", "zsh", "fish", "powershell", "pwsh"}:
        payload, immediate_risk = _extract_shell_payload(stem, normalized_args)
        if immediate_risk:
            return f"{immediate_risk} ({signature})"
        if payload:
            if _EXTERNAL_REDIRECT_RE.search(payload):
                return f"shell redirection targets a system or external path ({signature})"
            for segment in _split_shell_segments(payload):
                if (tokens := _tokenize_segment(segment)) and (
                    risk := _classify_auto_single(tokens[0], tokens[1:], depth=depth + 1)
                ):
                    return risk
        return None

    if stem in _POWERSHELL_RISKY_CMDLETS:
        return f"{stem} performs a high-risk network, system, or arbitrary-evaluation action ({signature})"
    if stem in {"remove-item", "ri"} and any(
        flag.startswith(("-r", "-fo")) or flag in {"-recurse", "-force"} for flag in lower_args
    ):
        return f"recursive or forced Remove-Item can delete files irreversibly ({signature})"

    if stem == "git":
        sub, sub_args = _git_subcommand(normalized_args)
        sub_lower = [arg.lower() for arg in sub_args]
        if sub == "push":
            return f"git push modifies a remote repository ({signature})"
        if sub == "reset" and "--hard" in sub_lower:
            return f"git reset --hard can discard local changes ({signature})"
        if sub == "clean" and not any(flag in {"-n", "--dry-run"} for flag in sub_lower):
            return f"git clean can delete untracked files ({signature})"
        if sub == "checkout" and "--" in sub_args:
            return f"git checkout -- can overwrite working tree files ({signature})"
        if sub == "restore" and any(arg == "-s" or arg.startswith("--source") for arg in sub_lower):
            return f"git restore --source can overwrite local files ({signature})"
        if sub == "branch" and "-D" in sub_args:
            return f"git branch -D force-deletes a branch ({signature})"
        if sub == "config" and any(flag in {"--global", "--system"} for flag in sub_lower):
            return f"git config --global/--system modifies configuration outside the repository ({signature})"
        if sub == "remote" and any(action in {"set-url", "remove", "rm"} for action in sub_lower):
            return f"git remote {sub_args[0] if sub_args else ''} changes repository remote configuration ({signature})"
        return None

    if stem == "rm":
        combined = "".join(a[1:] for a in normalized_args if a.startswith("-") and not a.startswith("--")).lower()
        has_rf = ("r" in combined or "--recursive" in lower_set) and ("f" in combined or "--force" in lower_set)
        targets = [arg for arg in normalized_args if not arg.startswith("-")]
        if has_rf or any(t in {"/", "/*", "~", ".."} or t.startswith(("../", "..\\")) for t in targets):
            return f"rm can irreversibly delete files ({signature})"
        return None
    if stem in {"rmdir", "rd"} and any(f in {"/s", "-r", "--recursive"} or f.startswith("/s") for f in lower_args):
        return f"{stem} /s recursively deletes directories ({signature})"
    if stem in _DISK_DESTRUCTIVE_COMMANDS or stem.startswith("mkfs."):
        return f"{stem} can modify or destroy disk data ({signature})"
    if stem == "chmod" and (
        "777" in normalized_args or any(arg.endswith("777") for arg in normalized_args) or "-R" in normalized_args
    ):
        return f"chmod {signature} makes broad permission changes"
    if stem == "chown":
        return f"chown changes file ownership ({signature})"
    if stem in _PRIVILEGE_OR_SYSTEM_COMMANDS:
        return f"{stem} performs privileged or system-level actions ({signature})"
    if stem in _NETWORK_OR_REMOTE_COMMANDS:
        return f"{stem} accesses external network or remote hosts ({signature})"
    if (rule := _AUTO_FLAG_RISKS.get(stem)) and (rule[0] & lower_set):
        return f"{rule[1].format(stem=stem)} ({signature})"
    if stem in {"docker", "podman"}:
        sub = next((arg for arg in lower_args if not arg.startswith("-")), "")
        if sub not in _DOCKER_READ_ONLY_SUBCOMMANDS:
            return f"{stem} {sub or 'command'} affects containers or host daemon state ({signature})"
    return None


def classify_auto_command_risk(command: str, args: list[str]) -> str | None:
    return _classify_auto_single(command, args, depth=0)


def classify_dangerous_command(command: str, args: list[str]) -> str | None:
    normalized_args = [arg.strip() for arg in args if arg.strip()]
    signature = format_command_signature(command, normalized_args)
    if command == "git":
        if "reset" in normalized_args and "--hard" in normalized_args:
            return f"git reset --hard can discard local changes ({signature})"
        if "clean" in normalized_args:
            return f"git clean can delete untracked files ({signature})"
        if "checkout" in normalized_args and "--" in normalized_args:
            return f"git checkout -- can overwrite working tree files ({signature})"
        if "push" in normalized_args and any(arg in {"--force", "-f"} for arg in normalized_args):
            return f"git push --force rewrites remote history ({signature})"
        if "restore" in normalized_args and any(arg.startswith("--source") for arg in normalized_args):
            return f"git restore --source can overwrite local files ({signature})"
    if command == "npm" and "publish" in normalized_args:
        return f"npm publish affects a registry outside this machine ({signature})"
    if command == "rm":
        combined = "".join(arg for arg in normalized_args if arg.startswith("-")).lower()
        if "r" in combined and "f" in combined:
            return f"rm -rf can cause catastrophic data loss ({signature})"
    if command in {"dd", "mkfs", "mkfs.ext4", "mkfs.vfat", "fdisk", "format"}:
        return f"{command} can modify or destroy disk partitions ({signature})"
    if command == "chmod" and ("777" in normalized_args or any(arg.endswith("777") for arg in normalized_args)):
        return f"chmod 777 opens permissions to all users ({signature})"
    if command in _DANGEROUS_INTERPRETERS:
        return f"{command} can execute arbitrary local code ({signature})"
    if command == "diskutil":
        return f"diskutil can erase or partition disks ({signature})"
    if command == "csrutil":
        return f"csrutil modifies System Integrity Protection ({signature})"
    if command == "defaults" and "write" in normalized_args:
        return f"defaults write modifies system preferences ({signature})"
    if command == "launchctl" and any(arg in {"unload", "bootout", "disable"} for arg in normalized_args):
        return f"launchctl can disable system services ({signature})"
    if command == "dscl":
        return f"dscl can modify directory services and user accounts ({signature})"
    return None
