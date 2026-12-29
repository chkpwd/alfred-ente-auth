import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


class EnteAuth:
    def __init__(self):
        env_path = os.getenv("ENTE_AUTH_BINARY_PATH")

        if env_path:
            self.ente_auth_binary_path = Path(env_path).expanduser()
        else:
            self.ente_auth_binary_path = self._find_ente_path()

        self.uses_legacy_cli = self._is_legacy_cli()

    def _find_ente_path(self) -> str:
        """Returns the path to the ente binary if it can be found."""
        result = subprocess.run(
            ["which", "ente"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if result.returncode != 0:
            raise OSError("'ente' binary not found. Please ensure it's installed.")

        return result.stdout.decode("utf-8").strip()

    def create_ente_export_dir(self, path: Path) -> None:
        if not path.exists():
            os.makedirs(path, mode=0o700)
        try:
            os.chmod(path, 0o700)
            logger.info(f"Ente folder created/secured at: {path}")
        except Exception as e:
            logger.warning(f"Could not secure export directory: {e}")

    def export_ente_auth_accounts(self, export_path: Path, overwrite: bool) -> None:
        """
        Execute Ente export command.

        Handles removing an old export file if it exists and overwrite is True, and creating the export directory if it doesn't exist.
        """
        export_path = export_path.expanduser()

        if export_path.exists() and overwrite:
            logger.debug("Ente auth export file found. Overwrite is true. Deleting...")
            self.delete_ente_export(export_path)
        elif export_path.exists() and not overwrite:
            logger.info("Export file already exists. Skipping export.")
            return

        logger.debug("Ente auth export file not found. Exporting...")
        if self.uses_legacy_cli:
            # Writes to the export directory saved in the CLI when the account was added
            result = self._run_export("export")

            # When export directory doesn't exist, Ente CLI still returns rc0 but prints an error to stderr.
            # If this happens, we'll create the path and retry.
            if "error: path does not exist" in result.stderr:
                export_dir = export_path.parent
                logger.info(f"Export directory does not exist. Creating: {export_dir}")
                self.create_ente_export_dir(Path(export_dir))
                logger.info("Retrying export...")
                self.export_ente_auth_accounts(export_path, overwrite)
        else:
            if not export_path.parent.exists():
                self.create_ente_export_dir(export_path.parent)
            self._run_export(
                "auth", "export", "--plaintext", "--no-input", "--output", export_path
            )

        if not export_path.exists():
            raise OSError(
                "Export appeared to succeed, but the export file was not found."
            )

    def _run_export(self, *args: str | Path) -> subprocess.CompletedProcess[str]:
        """Runs an Ente export command, raising an error with the CLI's own message if it fails."""
        result = subprocess.run(
            [self.ente_auth_binary_path, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            raise OSError(
                result.stderr.strip()
                or f"Ente CLI export failed with exit code {result.returncode}."
            )
        return result

    def delete_ente_export(self, export_path: Path) -> None:
        try:
            export_path.unlink()
            logger.info("Ente export file deleted")
        except OSError as e:
            logger.error("Error during removal", e)
            raise e

    def _is_legacy_cli(self) -> bool:
        """
        Whether this is the original Ente CLI (v0.3.0 and earlier) rather than its rewrite (v0.4+).

        The rewrite replaced the "version" command with "--version" and changed how exports work.
        "version" is tried first because the original CLI sets up its Keychain entry before
        rejecting "--version".
        """
        if self._succeeds("version"):
            return True
        if self._succeeds("--version"):
            return False
        raise OSError(
            f"Ente binary was not found at '{self.ente_auth_binary_path}' or is not executable. Please check the path is correct."
        )

    def _succeeds(self, arg: str) -> bool:
        try:
            result = subprocess.run(
                [self.ente_auth_binary_path, arg],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return False
        return result.returncode == 0
