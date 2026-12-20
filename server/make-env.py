#!/usr/bin/env python3
"""Generate a local .env (mode 600) with random secrets for self-hosted Langfuse."""

import os
import secrets

postgres_password = secrets.token_hex(24)
minio_password = secrets.token_hex(24)
values = {
    "NEXTAUTH_URL": "http://localhost:3100",
    "NEXTAUTH_SECRET": secrets.token_hex(32),
    "SALT": secrets.token_hex(32),
    "ENCRYPTION_KEY": secrets.token_hex(32),
    "POSTGRES_PASSWORD": postgres_password,
    "DATABASE_URL": f"postgresql://postgres:{postgres_password}@postgres:5432/postgres",
    "CLICKHOUSE_PASSWORD": secrets.token_hex(24),
    "REDIS_AUTH": secrets.token_hex(24),
    "MINIO_ROOT_USER": "minio",
    "MINIO_ROOT_PASSWORD": minio_password,
    "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID": "minio",
    "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": minio_password,
    "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID": "minio",
    "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": minio_password,
    "LANGFUSE_S3_BATCH_EXPORT_ACCESS_KEY_ID": "minio",
    "LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY": minio_password,
    "LANGFUSE_S3_BATCH_EXPORT_ENABLED": "true",
    "TELEMETRY_ENABLED": "false",
    "LANGFUSE_IN_APP_AGENT_ENABLED": "false",
}
fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as stream:
    stream.write("\n".join(f"{key}={value}" for key, value in values.items()) + "\n")
print("Created .env with private local credentials.")
