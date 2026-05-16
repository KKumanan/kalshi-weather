"""Domain-specific errors for the Nimbus bot."""


class NimbusError(Exception):
    """Base class for recoverable bot errors."""


class StationMappingError(NimbusError):
    """Raised when a Kalshi market cannot be mapped to a station entry."""


class NOAAError(NimbusError):
    """Base class for NOAA / api.weather.gov failures."""


class NOAAHTTPError(NOAAError):
    """Non-success HTTP response from NOAA."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class NOAAValidationError(NOAAError):
    """Response body missing required fields or failed schema checks."""


class NOAATimeoutError(NOAAError):
    """Request timed out talking to NOAA."""


class NOAAConnectionError(NOAAError):
    """Network-level failure reaching NOAA (after retries exhausted)."""


class METARError(NimbusError):
    """Base class for METAR / tgftp.nws.noaa.gov failures."""


class METARHTTPError(METARError):
    """Non-success HTTP response from the METAR distribution endpoint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class METARValidationError(METARError):
    """METAR body missing temperature, unparsable, or failed validation."""


class METARTimeoutError(METARError):
    """Request timed out talking to tgftp.nws.noaa.gov."""


class METARConnectionError(METARError):
    """Network-level failure reaching tgftp (after retries exhausted)."""


class ModelError(NimbusError):
    """Invalid inputs or unsupported configuration for model math."""


class ConfigError(NimbusError):
    """Missing or invalid environment / filesystem configuration."""


class KalshiRestError(NimbusError):
    """Kalshi Trade API request failed after mapping from SDK errors."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class KalshiWsError(NimbusError):
    """Kalshi WebSocket session or protocol error."""
