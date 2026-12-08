#!/usr/bin/env python3
"""Encrypted PostgreSQL backup to an S3-compatible object store.

Required environment:
  DATABASE_URL
  BACKUP_S3_ENDPOINT, BACKUP_S3_BUCKET
  BACKUP_S3_ACCESS_KEY_ID, BACKUP_S3_SECRET_ACCESS_KEY
  BACKUP_FERNET_KEY (Fernet key; keep it outside the database)
Optional:
  BACKUP_S3_REGION (default: auto), BACKUP_S3_PREFIX (default: manageink/postgres)
  BACKUP_RETENTION_DAYS (default: 30)
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import boto3
from botocore.config import Config
from cryptography.fernet import Fernet, InvalidToken


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Variable obligatoire absente: {name}")
    return value


def normalize_database_url(value: str) -> str:
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://"):]
    if value.startswith("postgresql+psycopg://"):
        value = "postgresql://" + value[len("postgresql+psycopg://"):]
    if not value.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("DATABASE_URL ne pointe pas vers PostgreSQL.")
    parsed = urlsplit(value)
    if not parsed.hostname or not parsed.path.strip("/"):
        raise RuntimeError("DATABASE_URL est incomplet.")
    return value


def make_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=required("BACKUP_S3_ENDPOINT"),
        region_name=os.getenv("BACKUP_S3_REGION", "auto").strip() or "auto",
        aws_access_key_id=required("BACKUP_S3_ACCESS_KEY_ID"),
        aws_secret_access_key=required("BACKUP_S3_SECRET_ACCESS_KEY"),
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
    )


def main() -> int:
    database_url = normalize_database_url(required("DATABASE_URL"))
    parsed = urlsplit(database_url)
    query = parse_qs(parsed.query)
    pg_env = os.environ.copy()
    pg_env.update({
        "PGHOST": parsed.hostname or "",
        "PGPORT": str(parsed.port or 5432),
        "PGUSER": unquote(parsed.username or ""),
        "PGPASSWORD": unquote(parsed.password or ""),
        "PGDATABASE": parsed.path.lstrip("/"),
        "PGSSLMODE": query.get("sslmode", ["require"])[0],
    })
    bucket = required("BACKUP_S3_BUCKET")
    prefix = os.getenv("BACKUP_S3_PREFIX", "manageink/postgres").strip().strip("/") or "manageink/postgres"
    retention_days = max(7, min(int(os.getenv("BACKUP_RETENTION_DAYS", "30")), 365))
    fernet_key = required("BACKUP_FERNET_KEY").encode("ascii")
    cipher = Fernet(fernet_key)
    s3 = make_s3_client()

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    object_key = f"{prefix}/manageink-postgres-{stamp}.dump.fernet"

    with tempfile.TemporaryDirectory(prefix="manageink-backup-") as temp:
        dump_path = Path(temp) / "database.dump"
        command = [
            "pg_dump",
            "--format=custom",
            "--compress=6",
            "--no-owner",
            "--no-acl",
            "--file", str(dump_path),
            "--no-password",
            "--host", pg_env["PGHOST"],
            "--port", pg_env["PGPORT"],
            "--username", pg_env["PGUSER"],
            "--dbname", pg_env["PGDATABASE"],
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=7200, env=pg_env)
        except FileNotFoundError as exc:
            raise RuntimeError("pg_dump est absent. Utilisez Dockerfile.backup.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Export PostgreSQL interrompu après 2 heures.") from exc
        except subprocess.CalledProcessError as exc:
            # Avoid printing the command or the database URL (it contains credentials).
            message = (exc.stderr or "").strip().splitlines()
            raise RuntimeError("pg_dump a échoué: " + (message[-1][:240] if message else "erreur PostgreSQL")) from None

        dump_bytes = dump_path.read_bytes()
        if not dump_bytes:
            raise RuntimeError("pg_dump a produit un fichier vide.")
        plaintext_sha256 = hashlib.sha256(dump_bytes).hexdigest()
        encrypted = cipher.encrypt(dump_bytes)
        encrypted_sha256 = hashlib.sha256(encrypted).hexdigest()

        s3.put_object(
            Bucket=bucket,
            Key=object_key,
            Body=encrypted,
            ContentType="application/octet-stream",
            Metadata={
                "format": "pg_dump-custom",
                "encrypted": "fernet",
                "plaintext-sha256": plaintext_sha256,
                "encrypted-sha256": encrypted_sha256,
                "created-at": now.isoformat(),
            },
        )

    head = s3.head_object(Bucket=bucket, Key=object_key)
    if int(head.get("ContentLength", -1)) <= 0 or head.get("Metadata", {}).get("encrypted-sha256") != encrypted_sha256:
        raise RuntimeError("La vérification de la sauvegarde distante a échoué.")

    cutoff = now - timedelta(days=retention_days)
    paginator = s3.get_paginator("list_objects_v2")
    removed = 0
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix + "/"):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            modified = item.get("LastModified")
            if key.endswith(".dump.fernet") and key != object_key and modified and modified.replace(tzinfo=timezone.utc) < cutoff:
                s3.delete_object(Bucket=bucket, Key=key)
                removed += 1

    print(json.dumps({
        "status": "ok",
        "backup_key": object_key,
        "encrypted_bytes": len(encrypted),
        "sha256": encrypted_sha256,
        "retention_days": retention_days,
        "old_backups_removed": removed,
        "created_at": now.isoformat(),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, InvalidToken) as exc:
        # Never log environment variable values or connection strings.
        print(json.dumps({"status": "error", "message": str(exc)[:400]}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
