"""Interactive installer for pepsicode Python."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from pepsicode.atomic_io import atomic_write_text
from pepsicode.config import PEPSI_CODE_DIR, PEPSI_CODE_SETTINGS_PATH, load_effective_settings, save_mini_code_settings


def _read_input(prompt: str, default: str | None = None) -> str:
    try:
        return input(f"{prompt}{f' [{default}]' if default else ''}: ").strip() or default or ""
    except (EOFError, KeyboardInterrupt):
        print("\n\nInstallation cancelled.")
        sys.exit(0)


def _require_input(prompt: str, default: str | None = None) -> str:
    while not (value := _read_input(prompt, default)):
        print("This field cannot be empty. Please enter a value.")
    return value


def _mask_secret(secret: str | None) -> str:
    return "[saved]" if secret else "[not set]"


def _install_launcher_script() -> tuple[str, str, str] | None:
    if sys.platform == "win32":
        target_dir, cmd = PEPSI_CODE_DIR / "bin", "pepsicode.bat"
        py_exe = sys.executable.replace("/", "\\")
        script = f'@echo off\r\nREM pepsicode Python Launcher for Windows\r\n"{py_exe}" -m pepsicode.main %*\r\n'
    else:
        target_dir, cmd = Path.home() / ".local" / "bin", "pepsicode-py"
        label = "macOS\n# Works with bash, zsh, and other shells" if sys.platform == "darwin" else "Linux"
        script = f'#!/usr/bin/env bash\n# pepsicode Python Launcher for {label}\nset -euo pipefail\nexec "{sys.executable}" -m pepsicode.main "$@"\n'
    launcher_path = target_dir / cmd
    if ".." in str(target_dir) or "~" in str(target_dir):
        print("Warning: install path contains unsafe characters, skipping installation.")
        return None
    if (
        launcher_path.exists()
        and _read_input(f"Launcher {launcher_path} already exists, overwrite? (y/N)", "N").lower() != "y"
    ):
        print("Skipped launcher installation.")
        return str(launcher_path), cmd, str(target_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(launcher_path, script)
        if sys.platform != "win32":
            launcher_path.chmod(launcher_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        return str(launcher_path), cmd, str(target_dir)
    except OSError as e:
        print(
            f"\nWarning: failed to install launcher script: {e}\nYou can manually create a launcher script to invoke pepsicode."
        )
        return None


def _check_path_entry(target_dir: str) -> bool:
    return target_dir in os.environ.get("PATH", "").split(os.pathsep)


def main() -> None:
    print(
        f"{'=' * 60}\n  pepsicode Python Installer\n{'=' * 60}\n\nConfiguration will be written to {PEPSI_CODE_SETTINGS_PATH}\nConfiguration is stored in a separate directory and will not affect other local tool configs.\n"
    )
    try:
        settings = load_effective_settings()
    except Exception:
        settings = {}
    env = settings.get("env", {})
    print("Please enter configuration details:\n")
    model = _require_input("Model name", settings.get("model") or env.get("ANTHROPIC_MODEL", ""))
    base_url = _require_input("ANTHROPIC_BASE_URL", env.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"))
    saved_token = env.get("ANTHROPIC_AUTH_TOKEN", "")
    auth_token = _read_input(f"ANTHROPIC_AUTH_TOKEN {_mask_secret(saved_token)}", None) or saved_token
    if not auth_token:
        print("\nError: ANTHROPIC_AUTH_TOKEN cannot be empty.")
        sys.exit(1)
    print("\nSaving configuration...")
    try:
        save_mini_code_settings(
            {
                "model": model,
                "env": {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": auth_token, "ANTHROPIC_MODEL": model},
            }
        )
        print(f"Configuration saved to: {PEPSI_CODE_SETTINGS_PATH}")
    except OSError as e:
        print(f"\nError: failed to save configuration: {e}")
        sys.exit(1)
    print("\nInstalling launcher...")
    launcher_result = _install_launcher_script()
    if launcher_result:
        launcher_path, cmd, target_dir = launcher_result
        print(f"Launcher installed: {launcher_path}")
        if not _check_path_entry(target_dir):
            print(f"\nWarning: your PATH does not include {target_dir}\n")
            if sys.platform == "win32":
                print(
                    f"Add the following path to your system PATH:\n  {target_dir}\n\nHow to add to PATH on Windows:\n  1. Press Win+R and enter sysdm.cpl\n  2. Advanced -> Environment Variables\n  3. Find Path under User variables\n  4. Add: {target_dir}"
                )
            elif sys.platform == "darwin":
                print(
                    f'Add the following line to ~/.zshrc (macOS defaults to zsh):\n  export PATH="{target_dir}:$PATH"\n\nQuick add on macOS:\n  echo \'export PATH="{target_dir}:$PATH"\' >> ~/.zshrc\n  source ~/.zshrc'
                )
            else:
                print(
                    f'Add the following line to ~/.bashrc or ~/.zshrc:\n  export PATH="{target_dir}:$PATH"\n\nQuick add on Linux (bash):\n  echo \'export PATH="{target_dir}:$PATH"\' >> ~/.bashrc\n  source ~/.bashrc'
                )
        else:
            print(f"\nYou can now launch by typing `{cmd}` in any terminal.")
    cmd_line = f"Launch command: {launcher_result[1]}\n" if launcher_result else ""
    print(
        f"\n{'=' * 60}\n  Installation complete!\n{'=' * 60}\n\nConfiguration file: {PEPSI_CODE_SETTINGS_PATH}\n{cmd_line}\n"
        "How to launch on each platform:\n\n  Windows:\n    pepsicode.bat               (if added to PATH)\n    python -m pepsicode.main    (generic method)\n\n"
        "  macOS:\n    pepsicode-py                (if added to PATH)\n    python3 -m pepsicode.main   (generic method)\n\n"
        "  Linux:\n    pepsicode-py                (if added to PATH)\n    python3 -m pepsicode.main   (generic method)\n\nThanks for using pepsicode Python!\n"
    )


if __name__ == "__main__":
    main()
