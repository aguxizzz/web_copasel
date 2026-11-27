"""
Cliente de Cloudflare R2 (S3-compatible) para los PDFs de sector.

El bucket es PRIVADO: solo se accede con credenciales por la API S3. Los socios
nunca tocan R2 directamente; el backend baja el PDF de sector y les sirve su
página por /download-pdf.

Los PDFs de sector se cachean en disco local para no re-descargarlos de R2 en
cada request (son solo 4 por periodo).
"""
import os
import shutil
from pathlib import Path

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

R2_ENDPOINT = os.getenv("R2_ENDPOINT")
R2_BUCKET = os.getenv("R2_BUCKET")
R2_ACCESS_KEY = os.getenv("R2_ACCESS_KEY")
R2_SECRET_KEY = os.getenv("R2_SECRET_KEY")

# En Vercel el filesystem es de solo lectura salvo /tmp.
_DEFAULT_CACHE_DIR = "/tmp/boletas-cache" if os.getenv("VERCEL") else ".cache/boletas"
CACHE_DIR = Path(os.getenv("BOLETAS_CACHE_DIR", _DEFAULT_CACHE_DIR))

_client = None


def _get_client():
    """Crea (lazy) el cliente boto3 apuntando a R2."""
    global _client
    if _client is None:
        missing = [
            name for name, val in (
                ("R2_ENDPOINT", R2_ENDPOINT),
                ("R2_BUCKET", R2_BUCKET),
                ("R2_ACCESS_KEY", R2_ACCESS_KEY),
                ("R2_SECRET_KEY", R2_SECRET_KEY),
            ) if not val
        ]
        if missing:
            raise RuntimeError(
                f"Faltan variables de entorno de R2: {', '.join(missing)}"
            )
        _client = boto3.client(
            "s3",
            endpoint_url=R2_ENDPOINT,
            aws_access_key_id=R2_ACCESS_KEY,
            aws_secret_access_key=R2_SECRET_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _client


def _sector_key(periodo: str, sector: str) -> str:
    return f"boletas/{periodo}/{sector}.pdf"


def upload_sector_pdf(periodo: str, sector: str, data: bytes) -> None:
    """Sube (o reemplaza) el PDF de un sector para un periodo."""
    _get_client().put_object(
        Bucket=R2_BUCKET,
        Key=_sector_key(periodo, sector),
        Body=data,
        ContentType="application/pdf",
    )


# Sin concurrencia y en partes chicas: el upload a R2 no debe buffear mas de
# ~5MB a la vez (el default de boto3 son 10 partes de 8MB en paralelo = ~80MB).
_TRANSFER_CONFIG = TransferConfig(
    multipart_threshold=8 * 1024 * 1024,
    multipart_chunksize=5 * 1024 * 1024,
    max_concurrency=1,
    use_threads=False,
)


def upload_sector_pdf_file(periodo: str, sector: str, path) -> None:
    """
    Sube el PDF de un sector desde un archivo en disco, sin cargar los bytes en
    RAM (transferencia administrada de boto3, con concurrencia limitada para
    acotar el pico de memoria).
    """
    _get_client().upload_file(
        str(path),
        R2_BUCKET,
        _sector_key(periodo, sector),
        ExtraArgs={"ContentType": "application/pdf"},
        Config=_TRANSFER_CONFIG,
    )
    # Si se re-sube un periodo las paginas pueden moverse: con el PDF viejo en
    # cache, un socio descargaria la boleta de otro.
    _cache_path(periodo, sector).unlink(missing_ok=True)


def delete_periodo(periodo: str) -> None:
    """Borra de R2 (y de la cache local) todos los PDFs de sector de un periodo."""
    client = _get_client()
    prefix = f"boletas/{periodo}/"
    token = None
    while True:
        kwargs = {"Bucket": R2_BUCKET, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        page = client.list_objects_v2(**kwargs)
        keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
        if keys:
            # delete_objects acepta hasta 1000 claves, lo mismo que trae cada pagina.
            client.delete_objects(Bucket=R2_BUCKET, Delete={"Objects": keys})
        if not page.get("IsTruncated"):
            break
        token = page["NextContinuationToken"]
    shutil.rmtree(CACHE_DIR / periodo, ignore_errors=True)


def _cache_path(periodo: str, sector: str) -> Path:
    return CACHE_DIR / periodo / f"{sector}.pdf"


def get_sector_pdf_path(periodo: str, sector: str) -> Path:
    """
    Ruta local al PDF de sector, descargándolo de R2 a la cache si no está.
    """
    local = _cache_path(periodo, sector)
    if not local.is_file():
        local.parent.mkdir(parents=True, exist_ok=True)
        _get_client().download_file(
            R2_BUCKET, _sector_key(periodo, sector), str(local)
        )
    return local
