"""Every error a rule can reasonably expect. Anything else is a bug and is logged with a traceback."""


class MatterError(Exception):
    """Base of everything that can go wrong while talking to devices or the outside world."""


class LinkError(MatterError):
    """No connection to matterjs-server, a lost one, or an error answer."""


class DeviceError(MatterError):
    """A command was refused before it was sent (value out of range, ...)."""


class NotifyError(MatterError):
    """No notification channel could deliver a message."""


class SetupError(Exception):
    """The config or a rule file is wrong. Fatal at start, harmless on reload (the old rules keep running)."""


# Failures that clear up by themselves: a command may be retried later.
TRANSIENT = (LinkError, OSError, TimeoutError)
