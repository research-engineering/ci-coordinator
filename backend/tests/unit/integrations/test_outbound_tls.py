from __future__ import annotations

import asyncio
import ssl
import sys
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha1
from pathlib import Path
from typing import cast

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from ci_coordinator.control_plane_identity import KeycloakUnavailable
from ci_coordinator.identity_admission import JwksFetchResponse
from ci_coordinator.integrations import outbound_tls
from ci_coordinator.integrations.github.app_http import _GitHubAppHttpClient, _HttpResponse
from ci_coordinator.integrations.github.app_transport import GitHubAppTransportFactory
from ci_coordinator.integrations.github.reviewer_attestation import GitHubReviewerProviderAdapter
from ci_coordinator.integrations.keycloak._http import _KeycloakHttpClient
from ci_coordinator.integrations.oidc_jwks import HttpxJwksTransport
from ci_coordinator.integrations.outbound_tls import outbound_tls_trust
from ci_coordinator.proposal_review import GitHubReviewerUnavailable

_AUTHORITY = "private interception authority"
_HOSTS = (
    "token.actions.githubusercontent.com",
    "api.github.com",
    "auth.example.test",
    "github.com",
)
_TOKEN = b'{"access_token":"reviewer-token","token_type":"bearer","expires_in":60,"scope":""}'


@dataclass(frozen=True)
class _PrivateAuthority:
    certificate: Path
    directory: Path
    server: ssl.SSLContext


@pytest.fixture(scope="module")
def authority(tmp_path_factory: pytest.TempPathFactory) -> _PrivateAuthority:
    """Issue one server certificate, without an authority key identifier, for every provider."""
    root = tmp_path_factory.mktemp("private-authority")
    now = datetime.now(UTC)
    authority_key, server_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, _AUTHORITY)])
    template = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(hours=1))
    )
    issued = (
        template.subject_name(name)
        .public_key(authority_key.public_key())
        .serial_number(1)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(authority_key, SHA256())
    )
    server = (
        template.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "server")]))
        .public_key(server_key.public_key())
        .serial_number(2)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host) for host in _HOSTS]), critical=False
        )
        .sign(authority_key, SHA256())
    )
    certificate = root / "authority.pem"
    certificate.write_bytes(issued.public_bytes(Encoding.PEM))
    directory = root / "directory"
    directory.mkdir()
    (directory / f"{_openssl_name_hash(_AUTHORITY)}.0").write_bytes(certificate.read_bytes())
    chain = root / "server.pem"
    chain.write_bytes(
        server.public_bytes(Encoding.PEM)
        + server_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain)
    return _PrivateAuthority(certificate, directory, context)


def _openssl_name_hash(common_name: str) -> str:
    """Name a certificate file as OpenSSL looks it up in a directory."""
    value = common_name.lower().encode("ascii")
    attribute = b"\x06\x03\x55\x04\x03\x0c" + bytes((len(value),)) + value
    sequence = b"\x30" + bytes((len(attribute),)) + attribute
    digest = sha1(b"\x31" + bytes((len(sequence),)) + sequence, usedforsecurity=False).digest()
    return f"{int.from_bytes(digest[:4], 'little'):08x}"


def _accepts(client_context: ssl.SSLContext, authority: _PrivateAuthority) -> bool:
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=_HOSTS[0])
    server = authority.server.wrap_bio(to_server, to_client, server_side=True)
    finished: set[ssl.SSLObject] = set()
    while len(finished) < 2:
        for end in (client, server):
            try:
                end.do_handshake()
            except ssl.SSLWantReadError:
                continue
            except ssl.SSLCertVerificationError:
                return False
            finished.add(end)
    return True


@pytest.fixture
def build_trust(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], ssl.SSLContext]]:
    """Build the Linux trust on any platform and leave no cached context behind."""

    def build() -> ssl.SSLContext:
        outbound_tls_trust.cache_clear()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "linux")
            context = outbound_tls_trust()
        assert type(context) is ssl.SSLContext
        assert outbound_tls_trust() is context
        return context

    yield build
    outbound_tls_trust.cache_clear()


async def _connected(call: Awaitable[object], *, accepted: type, refused: type[Exception]) -> bool:
    try:
        return type(await call) is accepted
    except refused:
        return False


async def _reach_every_provider(authority: _PrivateAuthority) -> tuple[list[bool], list[str]]:
    """Send one request of each client through a tunnel that ends at the private server."""
    served: list[str] = []

    async def intercept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await writer.start_tls(authority.server)
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").lower()
            served.append(head.partition("\r\nhost: ")[2].partition("\r\n")[0])
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(_TOKEN)}\r\n\r\n".encode()
                + _TOKEN
            )
            await writer.drain()
        except (OSError, EOFError):
            pass
        finally:
            writer.close()

    listener = await asyncio.start_server(intercept, "127.0.0.1", 0)
    proxy = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
    jwks = HttpxJwksTransport(
        timeout_seconds=5, maximum_response_bytes=1_024, outbound_proxy_url=proxy
    )
    app = _GitHubAppHttpClient(None, outbound_proxy_url=proxy)
    keycloak = _KeycloakHttpClient(
        client_id="client",
        client_secret="client-secret",
        redirect_uri="https://coordinator.example.test/callback",
        transport=None,
        outbound_proxy_url=proxy,
    )
    reviewer = GitHubReviewerProviderAdapter(
        client_id="Iv1.client",
        client_secret="client-secret",
        redirect_uri="https://coordinator.example.test/callback",
        transport_factory=cast(GitHubAppTransportFactory, object()),
        outbound_proxy_url=proxy,
    )
    try:
        connected = [
            type(await jwks.fetch()) is JwksFetchResponse,
            type(await app.exchange(method="GET", path="/app", headers=(), body=None))
            is _HttpResponse,
            await _connected(
                keycloak.get_document("https://auth.example.test/realm", maximum_bytes=1_024),
                accepted=bytes,
                refused=KeycloakUnavailable,
            ),
            await _connected(
                reviewer._exchange_code(code="code", code_verifier="v" * 43),
                accepted=str,
                refused=GitHubReviewerUnavailable,
            ),
        ]
    finally:
        for client in (jwks, app, keycloak):
            await client.aclose()
        listener.close()
        await listener.wait_closed()
    return connected, served


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_environment_cannot_add_a_certificate_authority_to_any_provider_client(
    monkeypatch: pytest.MonkeyPatch,
    authority: _PrivateAuthority,
    build_trust: Callable[[], ssl.SSLContext],
    variable: str,
) -> None:
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    location = authority.certificate if variable == "SSL_CERT_FILE" else authority.directory
    monkeypatch.setenv(variable, str(location))
    default = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    default.set_default_verify_paths()
    assert _accepts(default, authority), "the variable must reach the OpenSSL default store"

    assert not _accepts(build_trust(), authority)
    assert asyncio.run(_reach_every_provider(authority)) == ([False] * 4, [])


def test_every_provider_client_uses_the_first_existing_system_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authority: _PrivateAuthority,
    build_trust: Callable[[], ssl.SSLContext],
) -> None:
    other = tmp_path / "other.pem"
    other.write_text("not a certificate bundle", encoding="ascii")
    monkeypatch.setattr(
        outbound_tls,
        "_LINUX_CA_FILES",
        (str(tmp_path / "absent.pem"), str(authority.certificate), str(other)),
    )
    context = build_trust()

    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    assert asyncio.run(_reach_every_provider(authority)) == ([True] * 4, list(_HOSTS))


def test_absent_system_bundles_trust_no_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authority: _PrivateAuthority,
    build_trust: Callable[[], ssl.SSLContext],
) -> None:
    monkeypatch.setattr(outbound_tls, "_LINUX_CA_FILES", (str(tmp_path / "absent.pem"),))
    context = build_trust()

    assert context.cert_store_stats()["x509"] == 0
    assert asyncio.run(_reach_every_provider(authority)) == ([False] * 4, [])


@pytest.mark.parametrize("defect", ["empty", "malformed", "unreadable", "directory"])
def test_unusable_system_bundle_is_a_redacted_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authority: _PrivateAuthority,
    build_trust: Callable[[], ssl.SSLContext],
    defect: str,
) -> None:
    bundle = tmp_path / "bundle.pem"
    if defect == "directory":
        bundle.mkdir()
    else:
        bundle.write_text("" if defect == "empty" else "not a certificate", encoding="ascii")
    if defect == "unreadable":
        bundle.chmod(0)
    monkeypatch.setattr(outbound_tls, "_LINUX_CA_FILES", (str(bundle), str(authority.certificate)))
    with pytest.raises(ValueError, match="system certificate bundle is unusable") as caught:
        build_trust()

    assert type(caught.value) is ValueError
    assert caught.value.__suppress_context__


def test_other_platforms_keep_the_system_store(monkeypatch: pytest.MonkeyPatch) -> None:
    outbound_tls_trust.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "darwin")
        assert outbound_tls_trust() is True
    outbound_tls_trust.cache_clear()
