#!/usr/bin/env python3
"""Explicit restore of one encrypted pg_dump archive to a TEST database only.

Required environment:
  RESTORE_DATABASE_URL (target TEST PostgreSQL)
  BACKUP_S3_ENDPOINT, BACKUP_S3_BUCKET
  BACKUP_S3_ACCESS_KEY_ID, BACKUP_S3_SECRET_ACCESS_KEY
  BACKUP_FERNET_KEY
  BACKUP_OBJECT_KEY
  RESTORE_TARGET_IS_NON_PRODUCTION=true
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import boto3
from botocore.config import Config
from cryptography.fernet import Fernet


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Variable obligatoire absente: {name}")
    return value


def main() -> int:
    if os.getenv("RESTORE_TARGET_IS_NON_PRODUCTION", "").lower() != "true":
        raise RuntimeError("Restauration bloquée: cible non explicitement marquée comme base de test.")
    target = required("RESTORE_DATABASE_URL")
    if target.startswith("postgres://"):
        target = "postgresql://" + target[len("postgres://"):]
    parsed = urlsplit(target)
    if parsed.scheme not in ("postgresql", "postgres") or not parsed.hostname or not parsed.path.strip("/"):
        raise RuntimeError("RESTORE_DATABASE_URL est invalide.")
    pg_env = os.environ.copy()
    query = parse_qs(parsed.query)
    pg_env.update({
        "PGHOST": parsed.hostname or "",
        "PGPORT": str(parsed.port or 5432),
        "PGUSER": unquote(parsed.username or ""),
        "PGPASSWORD": unquote(parsed.password or ""),
        "PGDATABASE": parsed.path.lstrip("/"),
        "PGSSLMODE": query.get("sslmode", ["require"])[0],
    })
    bucket, key = required("BACKUP_S3_BUCKET"), required("BACKUP_OBJECT_KEY")
    s3 = boto3.client(
        "s3",
        endpoint_url=required("BACKUP_S3_ENDPOINT"),
        region_name=os.getenv("BACKUP_S3_REGION", "auto").strip() or "auto",
        aws_access_key_id=required("BACKUP_S3_ACCESS_KEY_ID"),
        aws_secret_access_key=required("BACKUP_S3_SECRET_ACCESS_KEY"),
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
    )
    encrypted = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    archive = Fernet(required("BACKUP_FERNET_KEY").encode("ascii")).decrypt(encrypted)
    with tempfile.TemporaryDirectory(prefix="manageink-restore-test-") as temp:
        path = Path(temp) / "restore.dump"
        path.write_bytes(archive)
        command = [
            "pg_restore",
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-acl",
            "--exit-on-error",
            "--no-password",
            "--host", pg_env["PGHOST"],
            "--port", pg_env["PGPORT"],
            "--username", pg_env["PGUSER"],
            "--dbname", pg_env["PGDATABASE"],
            str(path),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=7200, env=pg_env)
        except subprocess.CalledProcessError as exc:
            details = (exc.stderr or "").strip().splitlines()
            raise RuntimeError("pg_restore a échoué: " + (details[-1][:240] if details else "erreur PostgreSQL")) from None
        except FileNotFoundError as exc:
            raise RuntimeError("pg_restore est absent. Utilisez Dockerfile.backup.") from exc
    print("Restauration de test terminée.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc)[:400], file=sys.stderr)
        raise SystemExit(1)
