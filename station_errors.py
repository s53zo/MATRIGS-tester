"""Station-wide failures for which changing the RF path cannot help."""


class AcquisitionError(RuntimeError):
    """The VNA cannot supply a verified new reading."""
