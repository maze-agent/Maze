"""HTTP routing for Maze cluster endpoints and artifact transfers."""

import ipaddress
import os
from urllib.parse import urlsplit

import requests


def cluster_http_session(url: str) -> requests.Session:
    session = requests.Session()
    host = urlsplit(url).hostname or ""
    try:
        address = ipaddress.ip_address(host)
        internal = address.is_private or address.is_loopback or address.is_link_local
    except ValueError:
        internal = host == "localhost" or host.endswith(".localhost")
    if internal:
        session.trust_env = False
        # Proxy bypass must not disable a configured CA bundle for private HTTPS.
        session.verify = (
            os.environ.get("REQUESTS_CA_BUNDLE")
            or os.environ.get("CURL_CA_BUNDLE")
            or True
        )
    return session
