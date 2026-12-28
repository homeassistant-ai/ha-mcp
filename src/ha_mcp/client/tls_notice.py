"""Log that a connection does not verify Home Assistant's certificate."""

import logging

from ..config import component_disabled_tls_verification


def log_unverified_tls(logger: logging.Logger, connection: str, base_url: str) -> None:
    """Warn that ``connection`` to ``base_url`` skips TLS verification.

    Only a debug line for the address the component derived: verification is
    always off there, whatever ``HA_VERIFY_SSL`` says.
    """
    chosen_by_component = component_disabled_tls_verification(base_url)
    logger.log(
        logging.DEBUG if chosen_by_component else logging.WARNING,
        "TLS verification disabled for %s. Connections to %s will accept "
        "self-signed and mismatched certificates.",
        connection,
        base_url,
    )
