class Transient(Exception):
    """Worth trying again later: a network fault, a rate limit, a service that is restarting."""


class Blocked(Exception):
    """Nothing to retry until a person acts. `on` names what is missing."""

    def __init__(self, on, message):
        super().__init__(message)
        self.on = on


class Permanent(Exception):
    """Trying again would give the same result."""
