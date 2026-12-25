"""One explicit certificate trust for every outbound provider client."""

from __future__ import annotations

import ssl
import sys
from functools import cache
from typing import Final

# The first existing file is the whole trust. The runtime image contains the first path.
_LINUX_CA_FILES: Final = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # Fedora, RHEL
    "/etc/pki/tls/cert.pem",  # Earlier Fedora and RHEL
    "/etc/ssl/ca-bundle.pem",  # SUSE
    "/etc/ssl/cert.pem",  # Alpine
)


@cache
def outbound_tls_trust() -> ssl.SSLContext | bool:
    """Return the ``verify`` value that all provider clients share.

    On Linux the default store of the HTTP client also reads SSL_CERT_FILE and SSL_CERT_DIR, so
    the environment could add a certificate authority. The explicit context reads neither, and
    without a known file it refuses every server. A file that exists but cannot be used raises
    ValueError, which composition reports as invalid configuration. Other platforms do not read
    these variables.
    """
    if sys.platform != "linux":
        return True
    # ssl.create_default_context would also refuse chains without an authority key identifier.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    for path in _LINUX_CA_FILES:
        try:
            context.load_verify_locations(cafile=path)
        except FileNotFoundError:
            continue
        except OSError:  # Also ssl.SSLError, for a file without a certificate.
            raise ValueError("the system certificate bundle is unusable") from None
        break
    return context
