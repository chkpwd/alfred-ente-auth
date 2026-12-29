import logging
import os
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlparse

from src.models import (
    AlfredOutput,
    AlfredOutputItem,
    AlfredOutputItemIcon,
    TotpAccount,
    TotpAccounts,
)
from src.utils import (
    calculate_time_remaining,
    create_uuid_from_string,
    sanitize_service_name,
    str_to_bool,
)

logger = logging.getLogger(__name__)


def normalize_totp_secret(secret: str) -> str:
    """Strip whitespace and hyphens from Base32 TOTP secrets."""
    return "".join(secret.split()).replace("-", "")


def parse_ente_export(export_text: str) -> TotpAccounts:
    """Parses plaintext Ente export output of otpauth URIs and returns a TotpAccounts object."""
    accounts = TotpAccounts()
    import json

    for line in export_text.splitlines():
        line = line.strip()
        if line:
            line = line.replace("=sha1", "=SHA1")

            # Manually parse the otpauth URI without pyotp
            # https://github.com/pyauth/pyotp/issues/171
            parsed_uri = urlparse(line)
            if parsed_uri.scheme == "otpauth":
                path_items = unquote(parsed_uri.path).strip("/").split(":", 1)
                if len(path_items) == 2:
                    service_name, username = (
                        path_items[0].strip(),
                        path_items[1].strip(),
                    )
                else:
                    service_name, username = path_items[0].strip(":").strip(), ""

                query_params = parse_qs(parsed_uri.query)
                issuer = query_params.get("issuer", [""])[0].strip()
                if issuer:
                    if len(path_items) == 1:
                        label = path_items[0].strip(":").strip()
                        username = (
                            "" if label.casefold() == issuer.casefold() else label
                        )
                    service_name = issuer

                raw_secret = query_params.get("secret", [None])[0]
                secret = normalize_totp_secret(raw_secret) if raw_secret else ""
                period = query_params.get("period", [None])[0]
                code_display_str = query_params.get("codeDisplay", [None])[0]

                if not secret:
                    raise KeyError(
                        f"Unable to parse 'secret' parameter for '{service_name}'."
                    )

                pinned = False
                last_used_at = 0
                tap_count = 0
                icon_src = ""
                icon_id = ""
                if code_display_str:
                    try:
                        code_display = json.loads(code_display_str)
                        if code_display.get("trashed"):
                            logger.info(f"Skipping trashed account: {service_name}")
                            continue
                        pinned = code_display.get("pinned", False)
                        last_used_at = code_display.get("lastUsedAt", 0)
                        tap_count = code_display.get("tapCount", 0)
                        if isinstance(code_display.get("iconSrc"), str):
                            icon_src = code_display["iconSrc"].strip()
                        if isinstance(code_display.get("iconID"), str):
                            icon_id = code_display["iconID"].strip()
                    except Exception as e:
                        logger.warning(f"Failed to parse codeDisplay: {e}")

                if not period or period == "null":
                    logger.warning(
                        f"Unable to parse 'period' parameter for '{service_name} - {username}'. Will use default of 30 seconds."
                    )
                    parsed_period = 30
                else:
                    try:
                        parsed_period = int(period)
                        if parsed_period <= 0:
                            raise ValueError("period must be positive")
                    except ValueError:
                        logger.warning(
                            f"Value of 'period' parameter ('{period}') for '{service_name} - {username}' could not be cast to a positive int. Will use default of 30 seconds."
                        )
                        parsed_period = 30

                accounts.append(
                    TotpAccount(
                        service_name=service_name,
                        username=username,
                        secret=secret,
                        period=parsed_period,
                        pinned=pinned,
                        last_used_at=last_used_at,
                        tap_count=tap_count,
                        icon_src=icon_src,
                        icon_id=icon_id,
                    )
                )

    return accounts


def format_totp_result(
    accounts: TotpAccounts, uid_seed: str | None = None
) -> AlfredOutput:
    """Transforms a TotpAccounts object into an AlfredOutput object."""
    import pyotp

    current_time = datetime.now().timestamp()
    fraction = current_time % 1.0
    rerun = 1.0 - fraction
    if rerun < 0.1:
        rerun += 1.0
    rerun = round(rerun, 2)

    result = AlfredOutput([], rerun=rerun)

    username_in_title = str_to_bool(os.getenv("USERNAME_IN_TITLE", "False"))
    username_in_subtitle = str_to_bool(os.getenv("USERNAME_IN_SUBTITLE", "False"))

    try:
        for account in accounts:
            sanitized_service_name = sanitize_service_name(account.service_name)

            # Conditionally add username to title and subtitle
            title = (
                f"{account.service_name} - {account.username}"
                if account.username and username_in_title
                else account.service_name
            )
            # Pin icon is always appended to the title if pinned
            if account.pinned:
                title += " 📌"

            uid_base = (uid_seed or "") + account.service_name + account.username

            try:
                period = account.period if account.period and account.period > 0 else 30
                secret = normalize_totp_secret(account.secret)
                totp = pyotp.TOTP(secret, interval=period)
                current_totp = totp.now()
                next_totp = totp.at(datetime.now() + timedelta(seconds=period))
                time_remaining = calculate_time_remaining(period)
            except Exception as e:
                logger.warning(
                    "Unable to generate TOTP code for '%s': %s",
                    account.service_name,
                    e,
                )
                subtitle = "Unable to generate TOTP code (invalid secret)"
                if account.username and username_in_subtitle:
                    subtitle += f" - {account.username}"
                result.items.append(
                    AlfredOutputItem(
                        title=title,
                        subtitle=subtitle,
                        match=account.service_name,
                        icon=AlfredOutputItemIcon.from_account(
                            account, fallback_service_name=sanitized_service_name
                        ),
                        uid=create_uuid_from_string(uid_base),
                        valid=False,
                    )
                )
                continue

            subtitle = f"Current TOTP: {current_totp} | Next TOTP: {next_totp}, {time_remaining} seconds left"
            if account.username and username_in_subtitle:
                subtitle += f" - {account.username}"

            result.items.append(
                AlfredOutputItem(
                    title=title,
                    subtitle=subtitle,
                    arg=f"{current_totp},{next_totp}",
                    match=account.service_name,
                    icon=AlfredOutputItemIcon.from_account(
                        account, fallback_service_name=sanitized_service_name
                    ),
                    uid=create_uuid_from_string(uid_base),
                    variables={
                        "selected_service": account.service_name,
                        "selected_username": account.username,
                    },
                )
            )

        if not result.items:
            result.items = [AlfredOutputItem(title="No matching services found.")]

    except Exception as e:
        logging.exception(f"Error: {str(e)}")
        result.items = [
            AlfredOutputItem(title="Unexpected error in format_totp_result function.")
        ]
    return result
