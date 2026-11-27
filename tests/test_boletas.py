import uuid

import pytest

from app import boletas_processor, storage


@pytest.mark.parametrize("texto,esperado", [
    ("N° Socio: 345", 345),
    ("N° Socio:   7 algo", 7),
    ("sin numero", None),
    ("", None),
    (None, None),
])
def test_extract_ncon(texto, esperado):
    assert boletas_processor._extract_ncon(texto) == esperado


@pytest.mark.parametrize("texto,esperado", [
    ("Total $1,234.56", 1234.56),
    ("$10.00 recargo $20.50", 20.50),  # vale el ultimo monto de la pagina
    ("$1,000,000.00", 1000000.0),
    ("sin monto", None),
    ("$12", None),
    (None, None),
])
def test_extract_importe(texto, esperado):
    assert boletas_processor._extract_importe(texto) == esperado


def subir(client, headers, archivos, periodo="2026-10"):
    return client.post(
        "/boletas/upload",
        headers=headers,
        data={"periodo": periodo},
        files=[("files", (nombre, data)) for nombre, data in archivos],
    )


def test_upload_procesa_y_deja_el_periodo_en_borrador(
    client, sql, admin_headers, r2, hacer_pdf
):
    pdf1 = hacer_pdf(
        "N\xb0 Socio: 1 Total $1,500.25",
        "pagina sin socio",
        "N\xb0 Socio: 2 Total $200.00",
    )
    pdf2 = hacer_pdf("N\xb0 Socio: 3 sin monto")

    res = subir(client, admin_headers, [("SECTOR1.pdf", pdf1), ("SECTOR2.PDF", pdf2)])

    assert res.status_code == 200
    cuerpo = res.json()
    assert cuerpo["estado"] == "procesando"
    assert cuerpo["sectores"] == ["SECTOR1", "SECTOR2"]

    # TestClient corre las background tasks antes de devolver la respuesta.
    status = client.get(
        f"/boletas/status/{cuerpo['job_id']}", headers=admin_headers).json()
    assert status == {
        "job_id": cuerpo["job_id"],
        "periodo": "2026-10",
        "estado": "listo",
        "total": 4,
        "procesadas": 4,
        "error": None,
        "socios_creados": 0,
        "socios_sin_datos": 3,  # these pages have the ncon but no data block
    }

    filas = sql(
        "SELECT ncon, sector, pagina, importe::float FROM boletas ORDER BY ncon")
    assert filas == [
        (1, "SECTOR1", 1, 1500.25),
        (2, "SECTOR1", 3, 200.0),
        (3, "SECTOR2", 1, None),
    ]
    assert sorted(r2.objetos) == [
        "boletas/2026-10/SECTOR1.pdf", "boletas/2026-10/SECTOR2.pdf"]

    periodos = client.get("/boletas/periodos", headers=admin_headers).json()
    assert periodos == [{
        "periodo": "2026-10", "publicado": False, "publicado_at": None, "boletas": 3,
    }]


def test_upload_rechaza_periodo_mal_formado(client, admin_headers, hacer_pdf):
    res = subir(client, admin_headers, [("S.pdf", hacer_pdf("x"))], periodo="10-2026")
    assert res.status_code == 400


def test_upload_rechaza_archivos_que_no_son_pdf(client, admin_headers):
    assert subir(client, admin_headers, [("datos.txt", b"x")]).status_code == 400


def test_upload_solo_con_archivos_vacios_da_400(client, admin_headers):
    assert subir(client, admin_headers, [("S.pdf", b"")]).status_code == 400


def test_pdf_corrupto_deja_el_job_en_error(client, admin_headers):
    res = subir(client, admin_headers, [("S.pdf", b"esto no es un pdf")])

    status = client.get(
        f"/boletas/status/{res.json()['job_id']}", headers=admin_headers).json()
    assert status["estado"] == "error"
    assert status["error"]


def test_status_de_job_inexistente_da_404(client, admin_headers):
    res = client.get(f"/boletas/status/{uuid.uuid4()}", headers=admin_headers)
    assert res.status_code == 404


def test_publicar_y_despublicar_cambia_lo_que_ve_el_socio(
    client, sql, admin_headers, socio_headers, hacer_pdf
):
    subir(client, admin_headers, [("S.pdf", hacer_pdf("N\xb0 Socio: 345 $100.00"))])
    assert client.get("/importe", headers=socio_headers).json()["importe"] == 0

    res = client.post(
        "/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)
    assert res.json() == {"periodo": "2026-10", "publicado": True}
    assert client.get("/importe", headers=socio_headers).json()["importe"] == 100
    assert sql("SELECT publicado_at IS NOT NULL FROM boleta_periodos") == [(True,)]

    res = client.post(
        "/boletas/unpublish", json={"periodo": "2026-10"}, headers=admin_headers)
    assert res.json() == {"periodo": "2026-10", "publicado": False}
    assert client.get("/importe", headers=socio_headers).json()["importe"] == 0
    assert sql("SELECT publicado_at FROM boleta_periodos") == [(None,)]


def test_reprocesar_no_despublica_el_periodo(client, sql, admin_headers, hacer_pdf):
    pdf = hacer_pdf("N\xb0 Socio: 1 $100.00")
    subir(client, admin_headers, [("S.pdf", pdf)])
    client.post("/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)

    subir(client, admin_headers, [("S.pdf", pdf)])

    assert sql("SELECT publicado FROM boleta_periodos") == [(True,)]


@pytest.mark.parametrize("ruta", ["/boletas/publish", "/boletas/unpublish"])
def test_publish_valida_el_periodo(client, admin_headers, ruta):
    mal = client.post(ruta, json={"periodo": "2026"}, headers=admin_headers)
    inexistente = client.post(ruta, json={"periodo": "2020-01"}, headers=admin_headers)

    assert mal.status_code == 400
    assert inexistente.status_code == 404


def test_resubir_un_periodo_no_sirve_el_pdf_viejo_de_la_cache(
    client, admin_headers, socio_headers, hacer_pdf, texto_pdf
):
    """Si las paginas se mueven, servir la cache entrega la boleta de otro socio."""
    subir(client, admin_headers, [("S.pdf", hacer_pdf("N\xb0 Socio: 345 version vieja"))])
    client.post("/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)
    assert storage.get_sector_pdf_path("2026-10", "S").is_file()  # queda en cache

    subir(
        client, admin_headers,
        [("S.pdf", hacer_pdf("N\xb0 Socio: 1 otro", "N\xb0 Socio: 345 version nueva"))],
    )

    res = client.get("/download-pdf", headers=socio_headers)
    assert "version nueva" in texto_pdf(res.content)


def test_no_se_puede_publicar_un_periodo_anterior_al_publicado(
    client, sql, admin_headers
):
    sql("INSERT INTO boleta_periodos (periodo) VALUES ('2026-03'), ('2026-10')")
    client.post("/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)

    res = client.post(
        "/boletas/publish", json={"periodo": "2026-03"}, headers=admin_headers)

    assert res.status_code == 409
    assert "2026-10" in res.json()["detail"]
    assert sql("SELECT publicado FROM boleta_periodos WHERE periodo = '2026-03'") == [(False,)]


def test_republicar_el_mas_nuevo_se_permite(client, sql, admin_headers):
    sql("INSERT INTO boleta_periodos (periodo) VALUES ('2026-10')")
    client.post("/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)

    res = client.post(
        "/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)

    assert res.status_code == 200


def test_borrar_un_borrador_limpia_boletas_jobs_y_r2(
    client, sql, admin_headers, r2, hacer_pdf
):
    subir(client, admin_headers, [("S.pdf", hacer_pdf("N\xb0 Socio: 1 $100.00"))], "2026-03")
    subir(client, admin_headers, [("S.pdf", hacer_pdf("N\xb0 Socio: 1 $200.00"))], "2026-10")

    res = client.delete("/boletas/periodos/2026-03", headers=admin_headers)

    assert res.json() == {"periodo": "2026-03", "borrado": True}
    assert sql("SELECT periodo FROM boleta_periodos") == [("2026-10",)]
    assert sql("SELECT DISTINCT periodo FROM boletas") == [("2026-10",)]
    assert sql("SELECT DISTINCT periodo FROM boleta_jobs") == [("2026-10",)]
    assert list(r2.objetos) == ["boletas/2026-10/S.pdf"]


def test_no_se_puede_borrar_un_periodo_publicado(client, sql, admin_headers, r2, hacer_pdf):
    subir(client, admin_headers, [("S.pdf", hacer_pdf("N\xb0 Socio: 1 $100.00"))])
    client.post("/boletas/publish", json={"periodo": "2026-10"}, headers=admin_headers)

    res = client.delete("/boletas/periodos/2026-10", headers=admin_headers)

    assert res.status_code == 409
    assert sql("SELECT count(*) FROM boletas") == [(1,)]
    assert list(r2.objetos) == ["boletas/2026-10/S.pdf"]


def test_no_se_puede_borrar_mientras_se_procesa(client, sql, admin_headers):
    sql("INSERT INTO boleta_periodos (periodo) VALUES ('2026-11')")
    sql("INSERT INTO boleta_jobs (id, periodo) VALUES (gen_random_uuid(), '2026-11')")

    res = client.delete("/boletas/periodos/2026-11", headers=admin_headers)

    assert res.status_code == 409
    assert sql("SELECT periodo FROM boleta_periodos") == [("2026-11",)]


@pytest.mark.parametrize("periodo,status", [("2026", 400), ("2020-01", 404)])
def test_borrar_valida_el_periodo(client, admin_headers, periodo, status):
    res = client.delete(f"/boletas/periodos/{periodo}", headers=admin_headers)
    assert res.status_code == status


# ---------------------------------------------------------------------------
# Socios from the PDFs
# ---------------------------------------------------------------------------

def boleta(ncon, nombre, medidor_cuit, domicilio="RIVADAVIA 55", importe="$100.00"):
    """Page text shaped like what pypdf extracts from a real boleta."""
    return (
        f"Socio: {nombre} N\xb0 Conexi\xf3n:\nMedidor N\xb0:\n{ncon}\n"
        f"{medidor_cuit}Cuit:\nSector: 1\nDomicilio: {domicilio}\n"
        f"N\xb0 Socio: {ncon}\nTotal {importe}"
    )


@pytest.mark.parametrize("medidor_cuit,medidor,cuit", [
    ("20500820-16391402/7", "205008", 20163914027),
    ("20-18246961/1", None, 20182469611),            # no medidor
    ("21592800-00000000/0", "215928", 0),            # no CUIT
    ("10762  23/8/2620-40335367/2", "10762  23/8/26", 20403353672),  # medidor with date
    ("A12N02725600-00000000/0", "A12N027256", 0),
])
def test_extract_socio(medidor_cuit, medidor, cuit):
    texto = boleta(29, "TERESCHUK ALBERTO CESAR", medidor_cuit)
    assert boletas_processor._extract_socio(texto, 29) == {
        "nombre": "TERESCHUK ALBERTO CESAR",
        "cuit": cuit,
        "medidor": medidor,
        "domicilio": "RIVADAVIA 55",
    }


def test_extract_socio_descarta_si_el_ncon_no_coincide():
    assert boletas_processor._extract_socio(boleta(29, "X", "20-18246961/1"), 30) is None
    assert boletas_processor._extract_socio("N\xb0 Socio: 29", 29) is None


def test_upload_crea_los_socios_que_faltan(client, sql, admin_headers, hacer_pdf):
    pdf = hacer_pdf(
        boleta(1545, "NUEVO SOCIO", "1076220-40335367/2"),
        "N\xb0 Socio: 1546 pagina sin bloque de datos",
    )
    res = subir(client, admin_headers, [("S.pdf", pdf)])

    status = client.get(
        f"/boletas/status/{res.json()['job_id']}", headers=admin_headers).json()
    assert (status["socios_creados"], status["socios_sin_datos"]) == (1, 1)
    assert sql("SELECT ncon, nombre, dni, cuit, medidor, domicilio FROM socios") == [
        (1545, "NUEVO SOCIO", 0, 20403353672, "10762", "RIVADAVIA 55"),
    ]
    assert client.post("/login", json={"ncon": "1545"}).status_code == 200


def test_upload_actualiza_al_mismo_titular_sin_borrar_lo_que_el_pdf_no_trae(
    client, sql, admin_headers, hacer_pdf
):
    sql("INSERT INTO socios (ncon, nombre, dni, cuit, medidor, domicilio) VALUES "
        "(29, 'TERESCHUK  ALBERTO CESAR', 4756226, 20163914027, '205008', 'VIEJO 1')")

    # Same holder (spacing differs), no medidor in the PDF, new address.
    subir(client, admin_headers, [("S.pdf", hacer_pdf(
        boleta(29, "TERESCHUK ALBERTO CESAR", "20-16391402/7", domicilio="NUEVO 2")))])

    assert sql("SELECT nombre, dni, cuit, medidor, domicilio FROM socios") == [
        ("TERESCHUK ALBERTO CESAR", 4756226, 20163914027, "205008", "NUEVO 2"),
    ]


def test_cambio_de_titular_pisa_todo_y_resetea_el_dni(client, sql, admin_headers, hacer_pdf):
    sql("INSERT INTO socios (ncon, nombre, dni, cuit, medidor, domicilio) VALUES "
        "(570, 'TALAVERA POLICARPO', 12345678, 20123456789, '999', 'CASA')")

    subir(client, admin_headers, [("S.pdf", hacer_pdf(
        boleta(570, "TALAVERA MARISA", "00-00000000/0", domicilio="CASA")))])

    assert sql("SELECT nombre, dni, cuit, medidor, domicilio FROM socios") == [
        ("TALAVERA MARISA", 0, 0, None, "CASA"),
    ]


def test_un_periodo_viejo_crea_pero_no_actualiza(client, sql, admin_headers, hacer_pdf):
    sql("INSERT INTO boleta_periodos (periodo, publicado) VALUES ('2026-11', TRUE)")
    sql("INSERT INTO socios (ncon, nombre, dni, cuit, medidor, domicilio) VALUES (1, 'NOMBRE NUEVO', 0, 0, NULL, 'DOM NUEVO')")

    subir(client, admin_headers, [("S.pdf", hacer_pdf(
        boleta(1, "NOMBRE VIEJO", "00-00000000/0"),
        boleta(2, "OTRO", "00-00000000/0"),
    ))], periodo="2026-10")

    assert sql("SELECT ncon, nombre FROM socios ORDER BY ncon") == [
        (1, "NOMBRE NUEVO"), (2, "OTRO"),
    ]
