"""
Aviso mensual de "el monto del mes siguiente se esta preparando".

El admin configura un dia del mes (ej. 27). Desde ese dia, el aviso queda activo
hasta que se publique un periodo: publicar es lo que indica que ya esta el monto
nuevo, sin depender de como se nombre el periodo.
"""
from datetime import datetime, timedelta, timezone

from app.database import db_conn

# Argentina no tiene horario de verano. Offset fijo para no depender de tzdata,
# que no siempre esta instalado en la imagen del deploy.
TZ_ARGENTINA = timezone(timedelta(hours=-3))

CLAVE_DIA = "dia_preparacion"


def inicio_ventana(ahora: datetime, dia: int) -> datetime:
    """Ultima vez que fue `dia` a las 00:00 (hora argentina), incluido hoy."""
    local = ahora.astimezone(TZ_ARGENTINA)
    inicio = local.replace(day=dia, hour=0, minute=0, second=0, microsecond=0)
    if local.day >= dia:
        return inicio
    # Todavia no llego el dia este mes: la ventana abrio el mes pasado.
    # `dia` va de 1 a 28, asi que existe en todos los meses.
    return (inicio.replace(day=1) - timedelta(days=1)).replace(day=dia)


def _periodo_siguiente(periodo: str) -> str:
    """'2026-10' -> '2026-11', '2026-12' -> '2027-01'."""
    anio, mes = map(int, periodo.split("-"))
    return f"{anio + mes // 12}-{mes % 12 + 1:02d}"


def calcular_estado(
    ahora: datetime,
    dia: int | None,
    ultima_publicacion: datetime | None,
    ultimo_periodo: str | None = None,
) -> dict:
    """Decide si el aviso esta activo. Sin base de datos, para poder testearlo.

    `mes` es el periodo que se esta preparando: el siguiente al ultimo publicado.
    Asi, si octubre se publica tarde, el aviso sigue diciendo octubre y no saltea uno.
    """
    if dia is None:
        return {"dia": None, "preparando": False, "mes": None}

    inicio = inicio_ventana(ahora, dia)
    if ultima_publicacion is not None and ultima_publicacion >= inicio:
        return {"dia": dia, "preparando": False, "mes": None}
    # Sin nada publicado todavia, el mejor dato es el mes en que abrio la ventana.
    mes = _periodo_siguiente(ultimo_periodo) if ultimo_periodo else inicio.strftime("%Y-%m")
    return {"dia": dia, "preparando": True, "mes": mes}


def obtener_dia() -> int | None:
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT valor FROM configuracion WHERE clave = %s", (CLAVE_DIA,))
            row = cur.fetchone()
    return int(row[0]) if row else None


def guardar_dia(dia: int | None) -> None:
    """Guarda el dia; con None desactiva el aviso."""
    with db_conn() as conn:
        with conn.cursor() as cur:
            if dia is None:
                cur.execute("DELETE FROM configuracion WHERE clave = %s", (CLAVE_DIA,))
            else:
                cur.execute(
                    "INSERT INTO configuracion (clave, valor) VALUES (%s, %s) "
                    "ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor",
                    (CLAVE_DIA, str(dia)),
                )
        conn.commit()


def _ultima_publicacion() -> tuple[datetime | None, str | None]:
    """Cuando fue la ultima publicacion (cierra la ventana) y el periodo mas nuevo publicado."""
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(publicado_at), MAX(periodo) FROM boleta_periodos WHERE publicado")
            return cur.fetchone()


def estado_actual() -> dict:
    publicado_at, periodo = _ultima_publicacion()
    return calcular_estado(datetime.now(timezone.utc), obtener_dia(), publicado_at, periodo)
