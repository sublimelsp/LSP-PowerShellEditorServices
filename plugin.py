from __future__ import annotations

import json
import os
import shutil
import sublime
import time
from pathlib import Path
from typing import Any, cast, final

from LSP.plugin import (
    LocationPicker,
    LspPlugin,
    OnPreStartContext,
    PluginStartError,
    Promise,
    command_handler,
    notification_handler,
)
from LSP.protocol import LSPAny, Location
from lsp_utils import (
    InstallDirectory,
    download_and_extract_github_asset,
    fetch_latest_github_release_tag,
)

REPOSITORY = "PowerShell/PowerShellEditorServices"
ASSET = "PowerShellEditorServices.zip"
# What previous releases extracted directly into the package storage.
LEGACY_DIRECTORIES = ("PowerShellEditorServices", "PSReadLine", "PSScriptAnalyzer", "docs")
LEGACY_FILES = ("LICENSE", "NOTICE.txt", "README.md", "SECURITY.md")


@final
class PowerShellEditorServices(LspPlugin):
    # ---- public API methods ----

    @classmethod
    def on_pre_start_async(cls, context: OnPreStartContext) -> None:
        configuration = context.configuration
        requested_version = str(configuration.root_settings.get("version", "latest"))
        server_version = cls.resolve_server_version(requested_version)
        storage_path = cls.plugin_storage_path
        install_dir = InstallDirectory(
            storage_path,
            "server",
            server_version,
            legacy_dirs=[storage_path / name for name in LEGACY_DIRECTORIES],
        )
        server_dir = install_dir.install(
            lambda path: download_and_extract_github_asset(
                REPOSITORY, f"v{server_version}", ASSET, path
            )
        )
        cls.remove_legacy_files()

        # find powershell executable
        powershell = configuration.settings.get("powershell_exe")
        if not powershell or not isinstance(powershell, str):
            powershell = "pwsh"
            if not shutil.which(powershell):
                if sublime.platform() == "windows":
                    powershell = "powershell.exe"
                else:
                    powershell = ""

        if not powershell:
            raise PluginStartError(f"PowerShell is required to run {cls.name}!")

        configuration.command = [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-File",
            str(server_dir / "PowerShellEditorServices" / "Start-EditorServices.ps1"),
            "-BundledModulesPath",
            str(server_dir),
            "-HostName",
            "SublimeText",
            "-HostProfileId",
            "SublimeText",
            "-HostVersion",
            f"{sublime.version()}.0.0",
            "-Stdio",
            "-LogLevel",
            "Error",
            "-LogPath",
            str(cls.log_path()),
            "-SessionDetailsPath",
            str(cls.session_details_file()),
        ]

    @classmethod
    def resolve_server_version(cls, requested_version: str) -> str:
        """Return the server version to use, checking for a new release at most once a week."""
        version = strip_v(requested_version)
        if version != "latest":
            return version
        next_update_check, latest_version = cls.load_metadata()
        if latest_version and int(time.time()) < next_update_check:
            return latest_version
        try:
            latest_version = strip_v(fetch_latest_github_release_tag(REPOSITORY))
        except Exception:
            if not latest_version:
                raise
            cls.save_metadata(False, latest_version)
            return latest_version
        cls.save_metadata(True, latest_version)
        return latest_version

    @command_handler("editor.action.showReferences")
    def on_show_references(self, arguments: list[LSPAny] | None) -> Promise[None]:
        if arguments:
            self._handle_show_references(cast("list[Location]", arguments[2]))
        return Promise.resolve(None)

    @command_handler("PowerShell.ShowCodeActionDocumentation")
    def on_show_code_action_documentation(self, arguments: list[LSPAny] | None) -> Promise[None]:
        if arguments:
            self._handle_show_rule_documentation(cast(str, arguments[0]))
        return Promise.resolve(None)

    @notification_handler("powerShell/executionStatusChanged")
    def on_execution_status_changed(self, params: Any) -> None:
        pass

    # ---- internal methods -----

    @classmethod
    def cleanup(cls):
        try:
            from package_control import events  # type: ignore

            if events.remove(cls.name):
                sublime.set_timeout_async(cls.remove_server_path, 1000)
        except ImportError:
            pass  # Package Control is not required.

    @classmethod
    def remove_server_path(cls):
        server_path = str(cls.plugin_storage_path)
        # Enable long path support on on Windows
        # to avoid errors when cleaning up paths with more than 256 chars.
        # see: https://stackoverflow.com/a/14076169/4643765
        # see: https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation
        if sublime.platform() == "windows":
            server_path = Rf"\\?\{server_path}"

        shutil.rmtree(server_path, ignore_errors=True)

    @classmethod
    def remove_legacy_files(cls) -> None:
        """Remove the files that previous releases extracted directly into the package storage."""
        for name in LEGACY_FILES:
            try:
                (cls.plugin_storage_path / name).unlink()
            except OSError:
                pass  # Already removed.

    @classmethod
    def log_path(cls) -> Path:
        return cls.plugin_storage_path / "logs"

    @classmethod
    def session_details_file(cls) -> Path:
        return cls.plugin_storage_path / "session.json"

    @classmethod
    def metadata_file(cls) -> Path:
        return cls.plugin_storage_path / "update.json"

    @classmethod
    def load_metadata(cls) -> tuple[int, str]:
        try:
            with open(cls.metadata_file()) as fobj:
                data = json.load(fobj)
                return int(data["timestamp"]), data["version"]
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return 0, ""

    @classmethod
    def save_metadata(cls, success: bool, version: str) -> None:
        next_run_delay = (7 * 24 * 60 * 60) if success else (6 * 60 * 60)
        os.makedirs(cls.plugin_storage_path, exist_ok=True)
        with open(cls.metadata_file(), "w") as fobj:
            json.dump(
                {
                    "timestamp": int(time.time()) + next_run_delay,
                    "version": version,
                },
                fp=fobj,
            )

    def _handle_show_references(self, references: list[Location]) -> None:
        session = self.weaksession()
        if not session:
            return
        view = sublime.active_window().active_view()
        if not view:
            return
        if len(references) == 1:
            args = {
                "location": references[0],
                "session_name": session.config.name,
            }
            window = view.window()
            if window:
                window.run_command("lsp_open_location", args)
        elif references:
            LocationPicker(view, session, references, side_by_side=False)
        else:
            sublime.status_message("No references found")

    def _handle_show_rule_documentation(self, rule_id: str) -> None:
        if not rule_id:
            return

        if rule_id.startswith("PS"):
            rule_id = rule_id[2:]

        sublime.run_command(
            "open_url",
            {
                "url": "https://docs.microsoft.com/powershell/utility-modules/psscriptanalyzer/rules/"
                + rule_id
            },
        )


def strip_v(version: str) -> str:
    return version[1:] if version.startswith("v") else version


def plugin_loaded():
    shutil.rmtree(PowerShellEditorServices.log_path(), ignore_errors=True)
    PowerShellEditorServices.register()


def plugin_unloaded():
    PowerShellEditorServices.cleanup()
    PowerShellEditorServices.unregister()
