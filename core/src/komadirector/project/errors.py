"""Errors raised when opening or saving a project."""


class ProjectError(Exception):
    """Base class for project errors."""


class ProjectChangedError(ProjectError):
    """The request was made for another project opening, or an older revision, than the open one.

    Raised where the expected opening (`X-Project-Opening`, or the opening an assistant grant was
    authorized for) is compared with the open one under the core's lock.
    """


class DiscardNotConfirmedError(ProjectError):
    """A Close or New would discard an untitled project with content the user has not confirmed (HTTP 409).

    The request must name the revision the user saw when they chose to discard (`X-Project-Revision`);
    a missing one, or one the project has moved past (a late import), is refused and nothing is
    discarded, so the UI can show the project again and ask once more.
    """


class JobsNotConfirmedError(ProjectError):
    """A Save as names the jobs it may cancel, and one the user has not seen is unfinished (HTTP 409).

    Nothing was cancelled or saved, so the UI can show the jobs of now and ask once more.
    """


class ProjectNotFoundError(ProjectError):
    """The folder has no project.json."""


class CorruptProjectError(ProjectError):
    """project.json cannot be parsed or does not match the format."""


class ProjectWriteError(ProjectError):
    """project.json could not be written (read-only folder, disk full, file locked)."""


class UnopenableProjectError(ProjectError):
    """A change would save a project that the core itself refuses to open (HTTP 500); nothing was written.

    The last guard against a defect of the core, not an answer to bad input: no operation should reach it.
    """


class UnsupportedVersionError(ProjectError):
    """project.json was written by a newer program, or no migration path exists."""

    def __init__(self, version: int, supported: int) -> None:
        super().__init__(
            f"project format version {version} is not supported (this build reads up to {supported})"
        )
        self.version = version
        self.supported = supported
