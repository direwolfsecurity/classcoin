"""Node API encryption: off / tls / mtls, switched live with a reload."""
from __future__ import annotations

import ssl
import time
from pathlib import Path

import httpx
import pytest

import certs
from daemon_helpers import READ_KEY, Daemon, wait_for

HEADERS = {"Authorization": f"Bearer {READ_KEY}"}


@pytest.fixture(scope="module")
def tls_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("tls")
    certs.make_ca(folder)
    certs.make_server_cert(folder, ["127.0.0.1"], ["localhost"])
    certs.make_client_cert(folder, "rosenbank")
    return folder


def tls_context(tls_dir: Path, with_client_cert: bool = False) -> ssl.SSLContext:
    """What a careful client (like the bank) does: trust ONLY our classroom CA."""
    context = ssl.create_default_context(cafile=str(tls_dir / certs.CA_CERT))
    if with_client_cert:
        context.load_cert_chain(str(tls_dir / "client-rosenbank.crt"),
                                str(tls_dir / "client-rosenbank.key"))
    return context


def get_info(url: str, verify: ssl.SSLContext | bool = True) -> httpx.Response:
    return httpx.get(f"{url}/v1/info", headers=HEADERS, verify=verify, timeout=5)


def start(tmp_path: Path, mode: str, tls_dir: Path) -> Daemon:
    d = Daemon(tmp_path)
    d.extra_args = ["--tls-dir", str(tls_dir)]
    if mode != "":
        d.extra_args += ["--node-api-tls", mode]
    d.start()
    return d


# ---------- certs.py ----------

def test_keys_are_private(tls_dir: Path) -> None:
    for name in (certs.CA_KEY, certs.SERVER_KEY, "client-rosenbank.key"):
        assert (tls_dir / name).stat().st_mode & 0o077 == 0


def test_server_cert_is_signed_by_our_ca(tls_dir: Path) -> None:
    from cryptography import x509
    ca = x509.load_pem_x509_certificate((tls_dir / certs.CA_CERT).read_bytes())
    server = x509.load_pem_x509_certificate((tls_dir / certs.SERVER_CERT).read_bytes())
    server.verify_directly_issued_by(ca)    # raises if not


# ---------- The three modes ----------

def test_default_is_off_and_plaintext(tmp_path: Path, tls_dir: Path) -> None:
    """Off on purpose: the starting point of the MITM lab."""
    d = start(tmp_path, "", tls_dir)
    try:
        assert get_info(f"http://127.0.0.1:{d.api_port}").status_code == 200
        assert "NO encryption" in d.log()
    finally:
        d.stop()


def test_tls_mode(tmp_path: Path, tls_dir: Path) -> None:
    d = start(tmp_path, "tls", tls_dir)
    try:
        url = f"https://127.0.0.1:{d.api_port}"
        assert get_info(url, tls_context(tls_dir)).status_code == 200
        # A client that does not trust our CA refuses the connection.
        with pytest.raises(httpx.ConnectError):
            get_info(url, True)
        # Plain HTTP no longer works.
        with pytest.raises(httpx.HTTPError):
            get_info(f"http://127.0.0.1:{d.api_port}")
    finally:
        d.stop()


def test_mtls_mode_needs_a_client_cert(tmp_path: Path, tls_dir: Path) -> None:
    d = start(tmp_path, "mtls", tls_dir)
    try:
        url = f"https://127.0.0.1:{d.api_port}"
        assert get_info(url, tls_context(tls_dir, with_client_cert=True)).status_code == 200
        with pytest.raises(httpx.HTTPError):
            get_info(url, tls_context(tls_dir, with_client_cert=False))
    finally:
        d.stop()


def test_missing_cert_means_api_off_not_plaintext(tmp_path: Path) -> None:
    """Never quietly fall back to plain HTTP. That would be a downgrade attack."""
    d = start(tmp_path, "tls", tmp_path / "no-such-folder")
    try:
        assert "Node API stays OFF" in d.log()
        with pytest.raises(httpx.ConnectError):
            get_info(f"http://127.0.0.1:{d.api_port}")
        assert httpx.get(f"http://127.0.0.1:{d.web_port}/").status_code == 200
    finally:
        d.stop()


# ---------- Switching live ----------

def test_reload_switches_off_to_tls_and_back(tmp_path: Path, tls_dir: Path) -> None:
    config = tmp_path / "config.toml"
    root = Path(__file__).resolve().parent.parent
    base = (root / "server" / "config.toml").read_text()
    config.write_text(base)
    d = Daemon(tmp_path)
    d.extra_args = ["--config", str(config), "--tls-dir", str(tls_dir)]
    d.start()
    try:
        plain = f"http://127.0.0.1:{d.api_port}"
        secure = f"https://127.0.0.1:{d.api_port}"
        assert get_info(plain).status_code == 200

        config.write_text(base.replace('tls = "off"', 'tls = "tls"'))
        d.reload()
        wait_for(lambda: "with TLS" in d.log(), 10, "TLS after reload")
        assert get_info(secure, tls_context(tls_dir)).status_code == 200

        config.write_text(base)
        d.reload()
        wait_for(lambda: d.log().count("NO encryption") >= 2, 10, "plain after reload")
        time.sleep(0.2)
        assert get_info(plain).status_code == 200
        # The chain kept running the whole time.
        assert httpx.get(f"http://127.0.0.1:{d.web_port}/api/stats").status_code == 200
    finally:
        d.stop()
