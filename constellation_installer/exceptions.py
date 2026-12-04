"""Expected failures reported by integration and application code."""


class InstallerError(ValueError):
    """An expected installer failure."""


class ReplacementRequired(InstallerError):
    """Existing content differs and replacement has not been authorized."""


class GameVersionRequired(InstallerError):
    """The supported game version could not be determined."""


class GameSelectionRequired(InstallerError):
    """A unique game installation could not be selected."""


class PrefixSelectionRequired(InstallerError):
    """A unique initialized Proton prefix could not be selected."""


class AmethystConfigurationRequired(InstallerError):
    """A unique matching Amethyst configuration could not be selected."""


class SteamConfigurationRequired(InstallerError):
    """A unique Steam configuration could not be selected."""
