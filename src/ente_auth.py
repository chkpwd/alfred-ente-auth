import logging
import os
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_ENTE_BINARY_PATHS = (
    Path("/opt/homebrew/bin/ente"),
    Path("/usr/local/bin/ente"),
    Path("~/.local/opt/ente-cli/bin/ente"),
)


class EnteAuth:
    def __init__(self):
        env_path = (os.getenv("ENTE_AUTH_BINARY_PATH") or "").strip()

        if env_path:
            ente_auth_binary_path_env = Path(env_path).expanduser()

            if self.check_ente_binary(ente_auth_binary_path_env):
                self.ente_auth_binary_path = ente_auth_binary_path_env
            else:
                raise OSError(
                    f"Ente CLI binary (v0.4+) was not found at '{ente_auth_binary_path_env}' or is not executable. Please check the path is correct."
                )
        else:
            self.ente_auth_binary_path = self._find_ente_path()

    def _find_ente_path(self) -> Path:
        """Returns the path to an executable ente v0.4+ binary if it can be found."""
        candidates: list[Path] = []
        which_path = shutil.which("ente")
        if which_path:
            candidates.append(Path(which_path))

        for default_path in DEFAULT_ENTE_BINARY_PATHS:
            expanded = default_path.expanduser()
            if expanded not in candidates:
                candidates.append(expanded)

        for candidate in candidates:
            if self.check_ente_binary(candidate):
                return candidate

        raise OSError(
            "'ente' binary (v0.4+) not found. Please ensure Ente CLI v0.4+ is installed."
        )

    def export_ente_auth_accounts(self, account: str | None = None) -> str:
        """
        Execute `ente auth export` and return plaintext otpauth:// URIs from stdout.

        Never writes plaintext secrets to disk.
        """
        cmd = [
            str(self.ente_auth_binary_path),
            "auth",
            "export",
            "--no-input",
            "--plaintext",
            "--output",
            "-",
        ]
        if account:
            cmd.extend(["--account", account])

        logger.debug("Exporting Ente Auth accounts via Ente CLI.")
        try:
            result = subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            message = stderr or f"Ente CLI export failed with exit code {e.returncode}."
            logger.error("Export failed: %s", message)
            raise RuntimeError(message) from e

        return result.stdout

    @staticmethod
    def check_ente_binary(path: Path) -> bool:
        """Check if the ente binary exists, is executable, and supports `--version` (v0.4+)."""
        try:
            subprocess.run(
                [str(path), "--version"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except (subprocess.CalledProcessError, OSError):
            logger.error(
                "Ente CLI binary (v0.4+) not usable at %s. Please check Ente CLI is installed and the path is correct.",
                path,
            )
            return False
