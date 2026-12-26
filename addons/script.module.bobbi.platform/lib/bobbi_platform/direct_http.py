"""An explicit HTTP-only opener for direct local and registered server requests."""
from urllib.request import HTTPDefaultErrorHandler, HTTPErrorProcessor, OpenerDirector, UnknownHandler


def build_opener(http, redirects):
    """Keep urllib's status handling, without ambient proxies or other schemes.

    urllib.request.build_opener also constructs an HTTPS context. For a local
    control call or a plain HTTP origin this can load the entire trust store
    just to send a request to a literal loopback address.
    """
    opener = OpenerDirector()
    for handler in (http, redirects, HTTPDefaultErrorHandler(), HTTPErrorProcessor(), UnknownHandler()):
        opener.add_handler(handler)
    return opener
