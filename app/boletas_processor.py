"""
Procesamiento de boletas: reemplaza al GitHub Action.

Recibe los PDFs de sector subidos por un trabajador, los guarda en R2 y registra
en la tabla `boletas` (ncon, periodo, sector, pagina, importe) leyendo cada
página. El avance se refleja en `boleta_jobs` para que el front haga polling.

Pensado para correr en background (FastAPI BackgroundTasks): las funciones son
síncronas y Starlette las ejecuta en el threadpool, sin bloquear el event loop.
"""
import gc
import io
import os
import re
import shutil

from pypdf import PdfReader, PdfWriter

from app import storage
from app.database import db_conn

# Mismos patrones que el script original.
AMOUNT_RE = re.compile(r"\$([0-9,]+\.[0-9]{2})")
SOCIO_RE = re.compile(r"N° Socio:\s*(\d{1,4})")

# pypdf returns the socio's data block with labels and values glued together:
#   "Socio: TERESCHUK ALBERTO CESAR N° Conexión:\nMedidor N°:\n29\n20500820-16391402/7Cuit:"
# is ncon 29, medidor "205008", CUIT 20-16391402-7. The CUIT always has the
# NN-NNNNNNNN/N shape, so whatever sits before it on that line is the medidor
# (sometimes followed by a date, which is kept: that's how the socios table has it).
SOCIO_BLOCK_RE = re.compile(
    r"Socio: (?P<nombre>[^\n]+?) N° Conexión:\nMedidor N°:\n(?P<ncon>\d+)\n"
    r"(?P<medidor>[^\n]*?)(?P<cuit>\d{2}-\d{8}/\d)Cuit:"
)
DOMICILIO_RE = re.compile(r"Domicilio:[ \t]*([^\n]*)")

# Campos que _update_job puede setear (whitelist; las claves NO vienen de input externo).
_JOB_FIELDS = {
    "estado", "total", "procesadas", "error", "socios_creados", "socios_sin_datos",
}


def _extract_ncon(text: str):
    m = SOCIO_RE.search(text or "")
    return int(m.group(1)) if m else None


def _extract_importe(text: str):
    """Último monto $ de la página (igual criterio que el script original)."""
    matches = AMOUNT_RE.findall(text or "")
    if not matches:
        return None
    try:
        return float(matches[-1].replace(",", ""))
    except ValueError:
        return None


def _extract_socio(text: str, ncon: int):
    """Socio data printed on the boleta, or None if the block isn't there.

    Returns a dict with nombre, cuit (0 when the PDF prints 00-00000000/0, same
    convention as /sync-socio), medidor and domicilio (None when empty). The PDF
    has no DNI. If the block's ncon doesn't match the page's "N° Socio" it's
    discarded: better no data than another socio's.
    """
    m = SOCIO_BLOCK_RE.search(text or "")
    if not m or int(m["ncon"]) != ncon:
        return None
    nombre = m["nombre"].strip()
    if not nombre:
        return None
    dom = DOMICILIO_RE.search(text)
    return {
        "nombre": nombre,
        "cuit": int(re.sub(r"\D", "", m["cuit"])),
        "medidor": m["medidor"].strip() or None,
        "domicilio": (dom.group(1).strip() or None) if dom else None,
    }


def extract_boleta_pdf(periodo: str, sector: str, pagina: int) -> bytes:
    """
    Devuelve los bytes de un PDF de una sola página: la boleta del socio,
    extraída del PDF de sector (descargado de R2 a la cache local).
    """
    path = storage.get_sector_pdf_path(periodo, sector)
    reader = PdfReader(str(path))
    writer = PdfWriter()
    writer.add_page(reader.pages[pagina - 1])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def create_job(job_id: str, periodo: str) -> None:
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO boleta_jobs (id, periodo, estado) VALUES (%s, %s, 'procesando')",
                (job_id, periodo),
            )
        conn.commit()


def _update_job(job_id: str, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in _JOB_FIELDS}
    if not fields:
        return
    sets = ", ".join(f"{k} = %s" for k in fields)
    params = list(fields.values()) + [job_id]
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE boleta_jobs SET {sets}, updated_at = now() WHERE id = %s",
                params,
            )
        conn.commit()


def get_job(job_id: str):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, periodo, estado, total, procesadas, error, "
                "socios_creados, socios_sin_datos "
                "FROM boleta_jobs WHERE id = %s",
                (job_id,),
            )
            return cur.fetchone()


# ---------------------------------------------------------------------------
# Persistencia de boletas
# ---------------------------------------------------------------------------

def _ensure_periodo(periodo: str) -> None:
    """Registra el periodo (como NO publicado) si no existe. Preserva el estado
    de publicacion si ya estaba, para no despublicar al re-procesar."""
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO boleta_periodos (periodo) VALUES (%s) "
                "ON CONFLICT (periodo) DO NOTHING",
                (periodo,),
            )
        conn.commit()


class PeriodoViejo(Exception):
    """Se intento publicar un periodo anterior al ultimo publicado."""

    def __init__(self, ultimo: str):
        super().__init__(ultimo)
        self.ultimo = ultimo


def publicar_periodo(periodo: str) -> bool:
    """Publica el periodo. False si no existe; PeriodoViejo si hay uno publicado mas nuevo.

    Publicar uno viejo no cambiaria lo que ven los socios (se sirve el mas nuevo),
    pero si cerraria el aviso de "importe en preparacion", que mira la ultima fecha
    de publicacion. Re-publicar el mas nuevo si se permite.
    """
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM boleta_periodos WHERE periodo = %s), "
                "(SELECT MAX(periodo) FROM boleta_periodos WHERE publicado AND periodo > %s)",
                (periodo, periodo),
            )
            existe, mas_nuevo = cur.fetchone()
            if not existe:
                return False
            if mas_nuevo:
                raise PeriodoViejo(mas_nuevo)
            cur.execute(
                "UPDATE boleta_periodos SET publicado = TRUE, publicado_at = now() "
                "WHERE periodo = %s",
                (periodo,),
            )
            updated = cur.rowcount
        conn.commit()
    return updated > 0


def despublicar_periodo(periodo: str) -> bool:
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE boleta_periodos SET publicado = FALSE, publicado_at = NULL "
                "WHERE periodo = %s",
                (periodo,),
            )
            updated = cur.rowcount
        conn.commit()
    return updated > 0


def borrar_borrador(periodo: str) -> str:
    """Borra un periodo en borrador: sus boletas, sus jobs y sus PDFs en R2.

    Devuelve "ok", "no_existe", "publicado" o "procesando". Los publicados no se
    borran nunca: son el historial y lo que permite volver atras.
    """
    with db_conn() as conn:
        with conn.cursor() as cur:
            # FOR UPDATE: que nadie lo publique mientras lo estamos borrando.
            cur.execute(
                "SELECT publicado FROM boleta_periodos WHERE periodo = %s FOR UPDATE",
                (periodo,),
            )
            row = cur.fetchone()
            if row is None:
                return "no_existe"
            if row[0]:
                return "publicado"
            cur.execute(
                "SELECT 1 FROM boleta_jobs WHERE periodo = %s AND estado = 'procesando'",
                (periodo,),
            )
            if cur.fetchone():
                return "procesando"
            cur.execute("DELETE FROM boletas WHERE periodo = %s", (periodo,))
            cur.execute("DELETE FROM boleta_jobs WHERE periodo = %s", (periodo,))
            cur.execute("DELETE FROM boleta_periodos WHERE periodo = %s", (periodo,))
            # R2 antes del commit: si falla, el rollback deja el borrador entero
            # en vez de filas apuntando a PDFs que ya no existen.
            storage.delete_periodo(periodo)
        conn.commit()
    return "ok"


def listar_periodos():
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.periodo, p.publicado, p.publicado_at, COUNT(b.ncon) AS boletas
                FROM boleta_periodos p
                LEFT JOIN boletas b ON b.periodo = p.periodo
                GROUP BY p.periodo, p.publicado, p.publicado_at
                ORDER BY p.periodo DESC
                """
            )
            return cur.fetchall()


def _upsert_boletas(rows) -> None:
    if not rows:
        return
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO boletas (ncon, periodo, sector, pagina, importe)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (ncon, periodo) DO UPDATE SET
                    sector  = EXCLUDED.sector,
                    pagina  = EXCLUDED.pagina,
                    importe = EXCLUDED.importe,
                    created_at = now()
                """,
                rows,
            )
        conn.commit()


# ---------------------------------------------------------------------------
# Socios from the boletas
# ---------------------------------------------------------------------------

def _mismo_titular(a: str | None, b: str) -> bool:
    """Same name ignoring case and repeated spaces (the table has 'BAR  DELIA  ESTHER')."""
    return " ".join((a or "").upper().split()) == " ".join(b.upper().split())


def _puede_actualizar_socios(periodo: str) -> bool:
    """False if a newer period is already published: re-uploading an old month
    must not overwrite socios with stale data. Missing socios are created anyway."""
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT NOT EXISTS (SELECT 1 FROM boleta_periodos "
                "WHERE publicado AND periodo > %s)",
                (periodo,),
            )
            return cur.fetchone()[0]


def _sync_socios(socios: dict, actualizar: bool) -> int:
    """Creates the socios missing from the table and, if `actualizar`, refreshes
    the existing ones. Returns how many were created.

    socios: dict[ncon -> dict from _extract_socio].
    Same holder: only the fields the PDF carries are overwritten (an empty
    medidor doesn't erase the stored one). Different name means the connection
    changed hands: everything comes from the PDF and the DNI goes back to 0,
    since the stored one belonged to the previous holder.
    """
    if not socios:
        return 0
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ncon, nombre, cuit, medidor, domicilio FROM socios "
                "WHERE ncon = ANY(%s)",
                (list(socios),),
            )
            existentes = {r[0]: r[1:] for r in cur.fetchall()}

            nuevos = [
                (ncon, s["nombre"], s["cuit"], s["medidor"], s["domicilio"])
                for ncon, s in socios.items() if ncon not in existentes
            ]
            if nuevos:
                # DNI 0 = "missing", the same placeholder /sync-socio uses.
                cur.executemany(
                    "INSERT INTO socios (ncon, nombre, dni, cuit, medidor, domicilio) "
                    "VALUES (%s, %s, 0, %s, %s, %s) ON CONFLICT (ncon) DO NOTHING",
                    nuevos,
                )

            cambios = []
            for ncon, actual in (existentes.items() if actualizar else ()):
                s = socios[ncon]
                mismo = _mismo_titular(actual[0], s["nombre"])
                if mismo:
                    nuevo = (
                        s["nombre"],
                        s["cuit"] or actual[1],
                        s["medidor"] or actual[2],
                        s["domicilio"] or actual[3],
                    )
                else:
                    nuevo = (s["nombre"], s["cuit"], s["medidor"], s["domicilio"])
                if nuevo != actual:
                    cambios.append((*nuevo, not mismo, ncon))
            if cambios:
                cur.executemany(
                    "UPDATE socios SET nombre = %s, cuit = %s, medidor = %s, "
                    "domicilio = %s, dni = CASE WHEN %s THEN 0 ELSE dni END "
                    "WHERE ncon = %s",
                    cambios,
                )
        conn.commit()
    return len(nuevos)


def _contar_socios_sin_datos(periodo: str) -> int:
    """Boletas of the period whose ncon still has no socios row: those socios
    get 404 on /login. Happens when the page had no readable data block."""
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM boletas b WHERE b.periodo = %s "
                "AND NOT EXISTS (SELECT 1 FROM socios s WHERE s.ncon = b.ncon)",
                (periodo,),
            )
            return cur.fetchone()[0]


# ---------------------------------------------------------------------------
# Proceso principal (corre en background)
# ---------------------------------------------------------------------------

def process_period(
    job_id: str, periodo: str, sector_paths: dict, tmp_dir: str | None = None
) -> None:
    """
    sector_paths: dict[sector_name -> ruta del PDF en disco].

    Sube cada PDF de sector a R2 y registra la boleta de cada socio. Esta
    pensado para correr en 512MB de RAM: los PDFs nunca se cargan enteros en
    memoria. Procesa un sector a la vez leyendo de disco con pypdf (mucho mas
    liviano que pdfplumber/pdfminer), sube a R2 por streaming y borra cada
    temporal al terminar.

    Along the way it creates/updates socios from each page's data block, so a
    new member can log in as soon as their first boleta is uploaded.
    """
    try:
        # Checked before _ensure_periodo, which doesn't touch publication anyway.
        actualizar = _puede_actualizar_socios(periodo)
        creados = 0

        # Conteo total de paginas para el progreso.
        total = 0
        for path in sector_paths.values():
            with open(path, "rb") as fh:
                total += len(PdfReader(fh).pages)
        _update_job(job_id, total=total)

        procesadas = 0
        for sector in list(sector_paths.keys()):
            path = sector_paths.pop(sector)

            # Persistir el PDF de sector en R2 (privado), por streaming.
            storage.upload_sector_pdf_file(periodo, sector, path)

            rows = []
            socios = {}
            reader = PdfReader(path)
            for i, page in enumerate(reader.pages, start=1):
                text = page.extract_text() or ""
                ncon = _extract_ncon(text)
                if ncon is not None:
                    rows.append((ncon, periodo, sector, i, _extract_importe(text)))
                    socio = _extract_socio(text, ncon)
                    if socio:
                        socios[ncon] = socio
                procesadas += 1
                if procesadas % 25 == 0:
                    _update_job(job_id, procesadas=procesadas)

            # Persistir por sector (no acumular todas las filas hasta el final).
            _upsert_boletas(rows)
            creados += _sync_socios(socios, actualizar)
            del reader, rows, socios
            os.remove(path)  # liberar el disco del sector ya procesado
            gc.collect()  # devolver la memoria del sector antes del siguiente

        _ensure_periodo(periodo)  # queda como borrador hasta que el admin publique
        _update_job(
            job_id, procesadas=procesadas, estado="listo", socios_creados=creados,
            socios_sin_datos=_contar_socios_sin_datos(periodo),
        )
    except Exception as e:  # noqa: BLE001 - se registra en el job para el front
        _update_job(job_id, estado="error", error=str(e))
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
