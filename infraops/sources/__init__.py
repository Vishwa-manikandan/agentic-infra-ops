"""Clients for the systems the app reads from and acts on."""


class SourceError(Exception):
    """A source could not be reached or refused the request. The message is shown to people."""
