"""Prepare the M5 exit run: a workspace whose API is reached only through a
local TLS proxy at https://localhost:8443.

Writes certificates, keys, an environment file and a synthetic local profile backed
by the tests' controlled stdio server into ORCHEO_M5_RUN, a new directory
outside the repository, and creates an empty database through
ORCHEO_M5_ADMIN_DSN.
"""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from cryptography.fernet import Fernet

REPO = Path(__file__).resolve().parents[3]
RUN = Path(os.environ["ORCHEO_M5_RUN"]).resolve()
ADMIN_DSN = os.environ.get("ORCHEO_M5_ADMIN_DSN", "postgresql://orcheo@localhost/postgres")
DATABASE = "orcheo_m5"


def openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def certificates(directory):
    directory.mkdir(parents=True, exist_ok=True)
    openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "7",
        "-keyout", str(directory / "ca.key"), "-out", str(directory / "ca.pem"),
        "-subj", "/CN=Orcheo M5 exit test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )
    openssl(
        "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(directory / "server.key"), "-out", str(directory / "server.csr"),
        "-subj", "/CN=localhost",
    )
    (directory / "server.ext").write_text(
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid\n"
        "subjectKeyIdentifier=hash\n"
    )
    openssl(
        "x509", "-req", "-in", str(directory / "server.csr"),
        "-CA", str(directory / "ca.pem"), "-CAkey", str(directory / "ca.key"),
        "-CAcreateserial", "-days", "7", "-out", str(directory / "server.pem"),
        "-extfile", str(directory / "server.ext"),
    )


def main():
    if RUN.exists():
        sys.exit(f"{RUN} exists; remove it to start over")
    for name in ("tls", "state", "exports", "test-exports"):
        (RUN / name).mkdir(parents=True)
    certificates(RUN / "tls")

    fake = REPO / "tests" / "fake_mcp.py"
    python = sys.executable
    profiles = {
        "profiles": {
            "sample": {
                "package": "sample",
                "synthetic": True,
                "artifacts": [str(fake)],
                "command": [python, str(fake), "sample", str(RUN / "exports"), "normal"],
                "testCommand": [python, str(fake), "sample", str(RUN / "test-exports"), "normal"],
                "timeout": 30,
                "contractTests": {
                    "sample.get_latest_release": [
                        {
                            "args": {"owner": "acme", "repo": "widget"},
                            "expect": {"tag_name": "v2.1.0", "body": "Improved search."},
                        },
                        {
                            "args": {"owner": "acme", "repo": "missing"},
                            "expectError": "MCP_TOOL_ERROR",
                        },
                    ]
                },
            }
        }
    }
    (RUN / "profiles.json").write_text(json.dumps(profiles, indent=2))

    operator, agent = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    env = {
        "ORCHEO_DSN": urlsplit(ADMIN_DSN)._replace(path=f"/{DATABASE}").geturl(),
        "ORCHEO_WORKSPACE": "m5exit",
        "ORCHEO_STATE_DIR": str(RUN / "state"),
        "ORCHEO_PROFILES": str(RUN / "profiles.json"),
        "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
        "ORCHEO_CREDENTIAL_KEY": Fernet.generate_key().decode(),
        "ORCHEO_PORT": "8745",
        "ORCHEO_PUBLIC_URL": "https://localhost:8443",
        "ORCHEO_TRUST_PROXY": "0",
        "ORCHEO_TOKEN": operator,
        "AGENT_TOKEN": agent,
        # Clients reach the API only through the proxy, and trust its CA.
        "ORCHEO_URL": "https://localhost:8443",
        "SSL_CERT_FILE": str(RUN / "tls" / "ca.pem"),
    }
    (RUN / "workspace.env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    (RUN / "workspace.env").chmod(0o600)

    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DATABASE}")
        conn.execute(f"CREATE DATABASE {DATABASE}")
    print(json.dumps({"run": str(RUN), "database": DATABASE}))


if __name__ == "__main__":
    main()
