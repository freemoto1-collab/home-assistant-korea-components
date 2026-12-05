class KepcoApiError(Exception):
    """Base exception for KEPCO API errors."""


class KepcoAuthError(KepcoApiError):
    """Exception for KEPCO authentication errors."""


class KepcoCustomerMismatchError(KepcoApiError):
    """Response belongs to a different customer number than the entry selected."""
