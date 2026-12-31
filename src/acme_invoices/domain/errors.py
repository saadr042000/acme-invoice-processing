"""Errors with messages that are safe to show and log."""


class InvoiceError(Exception):
    """Base class for expected failures."""


class SetupError(InvoiceError):
    """The system is not ready to run."""


class IngestionError(InvoiceError):
    """The document could not be read reliably."""


class ModelError(InvoiceError):
    """The language model was unavailable or gave no usable answer."""


class PaymentRefusedError(InvoiceError):
    """A payment was requested that the rules do not permit."""
