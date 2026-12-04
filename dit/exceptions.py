"""DIT custom exceptions."""


class DITError(Exception):
    """Base class for all DIT exceptions."""
    pass


class DeviceConflictError(DITError):
    """The same physical device is assigned to more than one slot."""
    pass


class InsufficientSpaceError(DITError):
    """Not enough free space on the target drive."""
    pass


class CopyFailedError(DITError):
    """File copy failed."""
    pass


class VerifyFailedError(DITError):
    """Verification mismatch."""
    pass


class InterruptedError(DITError):
    """Interrupted by the user."""
    pass


class CopyCancelled(DITError):
    """The user cancelled the job.

    Not an error: files already copied are kept, the job status is marked
    as cancelled, and the job can be resumed.
    """
