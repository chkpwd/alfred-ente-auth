import json
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from src.constants import ICONS_FOLDER


# https://www.alfredapp.com/help/workflows/inputs/script-filter/json
@dataclass
class AlfredOutputItemIcon:
    """
    Class to represent a custom icon for an AlfredOutputItem object.

    See https://www.alfredapp.com/help/workflows/inputs/script-filter/json
    """

    path: str = "icon.png"
    type: str | None = None

    @classmethod
    def from_service(cls, service_name: str):
        """
        Creates an icon for the AlfredOutputItem based on the service name.

        Args:
            service_name (str): The name of the service.

        Returns:
            AlfredOutputItemIcon: An instance with the correct icon path.
        """
        icon_path = ICONS_FOLDER / f"{service_name}.svg"
        if icon_path.is_file():
            return cls(path=str(icon_path))
        return cls()

    @classmethod
    def from_account(
        cls,
        account: "TotpAccount",
        fallback_service_name: str | None = None,
    ) -> "AlfredOutputItemIcon":
        """
        Resolve the icon for a TOTP account using its cached icon filename first,
        falling back to the legacy `<service>.svg` lookup and then the default icon.
        """
        if account.icon_file:
            safe_name = Path(account.icon_file).name
            if safe_name == account.icon_file:
                icon_path = ICONS_FOLDER / safe_name
                if icon_path.is_file():
                    return cls(path=str(icon_path))

        service = (
            fallback_service_name
            if fallback_service_name is not None
            else account.service_name
        )
        if service:
            return cls.from_service(service)
        return cls()

    def to_dict(self):
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class AlfredOutputItem:
    """
    Class to represent an item in an AlfredOutput object.

    See https://www.alfredapp.com/help/workflows/inputs/script-filter/json
    """

    title: str
    uid: str | None = None
    subtitle: str | None = None
    match: str | None = None
    arg: str | list[str] | None = None
    icon: AlfredOutputItemIcon | None = None
    variables: dict[str, Any] | None = None
    valid: bool | None = None

    def __post_init__(self):
        # Automatically fetch an icon based on the title if no icon is provided
        if self.icon is None:
            self.icon = AlfredOutputItemIcon.from_service(self.title)

    def to_dict(self):
        result = {k: v for k, v in asdict(self).items() if v is not None}
        if self.icon is not None:
            result["icon"] = self.icon.to_dict()
        return result


@dataclass
class AlfredOutput:
    """
    Class to represent structured output to an Alfred session.

    See https://www.alfredapp.com/help/workflows/inputs/script-filter/json
    """

    items: list[AlfredOutputItem]
    rerun: float | None = None
    variables: dict[str, Any] = field(default_factory=dict)
    skipknowledge: bool = True

    def to_dict(self):
        result = {
            k: v
            for k, v in {
                "items": [item.to_dict() for item in self.items],
                "rerun": self.rerun,
                "variables": self.variables,
            }.items()
            if v
        }
        if self.skipknowledge:
            result["skipknowledge"] = True
        return result

    def to_json(self):
        return json.dumps(self.to_dict(), separators=(",", ":"))

    def print_json(self):
        sys.stdout.write(self.to_json())


@dataclass
class TotpAccount:
    """Class to represent a TOTP account imported from Ente or stored locally."""

    service_name: str
    username: str
    secret: str
    period: int = 30
    pinned: bool = False
    last_used_at: int = 0
    tap_count: int = 0
    icon_src: str = ""
    icon_id: str = ""
    icon_file: str = ""


_TOTP_ACCOUNT_FIELDS = frozenset(f.name for f in fields(TotpAccount))


def _account_from_mapping(item: dict[str, Any]) -> TotpAccount:
    if not isinstance(item, dict):
        raise TypeError("Expected account mapping")
    filtered = {k: v for k, v in item.items() if k in _TOTP_ACCOUNT_FIELDS}
    return TotpAccount(**filtered)


def _accounts_from_older_format(data: dict[str, Any]) -> list[TotpAccount]:
    """Read accounts saved by releases before v2.2.3, which grouped them by service name."""
    accounts: list[TotpAccount] = []
    for service_name, entries in data.items():
        if isinstance(entries, dict):
            # v2.0.0 to v2.2.2: {service: {"username": ..., "secret": ..., "period": ...}}
            filtered = {
                k: v
                for k, v in entries.items()
                if k in _TOTP_ACCOUNT_FIELDS and k != "service_name"
            }
            accounts.append(TotpAccount(service_name=service_name, **filtered))
        elif isinstance(entries, list):
            # Before v2.0.0: {service: [[username, secret], ...]}
            accounts.extend(TotpAccount(service_name, *entry) for entry in entries)
        else:
            raise TypeError("Unsupported legacy account entry")
    return accounts


class TotpAccounts(list[TotpAccount]):
    """Class to represent a collection of TOTP accounts."""

    def to_json(self) -> str:
        json_data = [asdict(i) for i in self]
        return json.dumps(json_data, separators=(",", ":"))

    @classmethod
    def from_json(cls, json_str: str) -> "TotpAccounts":
        try:
            data = json.loads(json_str)
            if isinstance(data, dict):
                return cls(_accounts_from_older_format(data))
            if isinstance(data, list):
                return cls([_account_from_mapping(i) for i in data])
            raise TypeError("Expected list or dict of accounts")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            raise ValueError(
                "Stored accounts use an unrecognized format. Run 'ente import' to refresh them."
            ) from e


@dataclass
class ImportResult:
    """Class to represent the result of a parsed Ente export."""

    count: int
    accounts: TotpAccounts
