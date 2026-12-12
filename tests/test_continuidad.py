"""Pruebas offline de la actualización de catálogo y de las rutas generadas."""
from contextlib import redirect_stdout
from datetime import date
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import build_pages as web
import fetch_data as bdns


DIC = date(2026, 12, 31)
ENE = date(2027, 1, 1)
PYME = web.TOKEN_AUTONOMO_PYME


def detalle(codigo, titulo, inicio, fin, *, registrada="2026-12-10", **extras):
    return dict(
        codigoBDNS=codigo,
        descripcion=titulo,
        fechaRecepcion=registrada,
        fechaInicioSolicitud=inicio,
        fechaFinSolicitud=fin,
        tipoConvocatoria="Concurrencia competitiva - canónica",
        tiposBeneficiarios=[{"descripcion": PYME}],
        descripcionFinalidad="Cultura",
        regiones=[{"descripcion": "ES21 - País Vasco"}],
        organo={"nivel1": "Local", "nivel3": "Diputación"},
        abierto=bool(inicio and inicio <= "2027-01-01" and (not fin or fin >= "2027-01-01")),
    ) | extras


# Control real: código y fechas públicas; demás campos de prueba. Los demás son ficticios.
BIZKAIA = detalle("947789", "Decreto Foral 107/2026, de 10 de diciembre, de la DFB, que aprueba bases",
                 "2027-01-18", "2027-02-15")
CERRADA = detalle("990001", "Plazo ya terminado", "2026-12-01", "2026-12-20")
SIN_FIN = detalle("990002", "Plazo todavía sin fecha de cierre", "2026-11-15", None, abierto=True)
NUEVA = detalle("990003", "Nueva convocatoria de enero", "2027-01-02", "2027-02-28",
                registrada="2027-01-01")


def congelada(dia):
    class Fecha(date):
        @classmethod
        def today(cls):
            return dia
    return Fecha


class Continuidad(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "convocatorias.json"
        self.paths = dict(
            DATA_FILE=self.data, INDEX_FILE=self.root / "index.html",
            SUBV_DIR=self.root / "subvenciones", AYUDAS_DIR=self.root / "ayudas",
            SITEMAP=self.root / "sitemap.xml", ROBOTS=self.root / "robots.txt",
        )
        self.indice = [NUEVA]
        self.detalles = {r["codigoBDNS"]: r for r in (BIZKAIA, CERRADA, SIN_FIN, NUEVA)}
        self.reset(BIZKAIA, CERRADA)
        self.params, self.solicitados = [], []
        self.alterar_pagina = lambda pagina, result: result

    def reset(self, *anteriores):
        rows = [bdns.normaliza(d) for d in anteriores]
        self.data.write_text(json.dumps({
            "generado": "2026-12-31T05:30:00", "total": len(rows), "convocatorias": rows,
        }), encoding="utf-8")

    def get_json(self, base, endpoint, params, timeout=30):
        if endpoint == bdns.EP_DETALLE:
            k = params["numConv"]
            self.solicitados.append(k)
            return self.detalles[k]
        if "fechaDesde" not in params:
            return {}
        self.params.append(params.copy())
        page, size = params["page"], params["pageSize"]
        lim = bdns.datetime.strptime(params["fechaDesde"], "%d/%m/%Y").date().isoformat()
        all_rows = [d for d in self.indice if d["fechaRecepcion"] >= lim]
        chunk = all_rows[page*size:(page+1)*size]
        result = {
            "content": [{"numeroConvocatoria": d["codigoBDNS"], "fechaRecepcion": d["fechaRecepcion"]}
                        for d in chunk],
            "number": page, "size": size, "numberOfElements": len(chunk),
            "totalElements": len(all_rows), "last": (page+1)*size >= len(all_rows),
        }
        return self.alterar_pagina(page, result)

    def capturar(self, dia=ENE, pages=3, size=2, with_flags=()):
        with (patch.object(sys, "argv", ["fetch_data.py", "--conservar-vigentes", "--paginas",
                                        str(pages), "--page-size", str(size), *with_flags]),
              patch.multiple(bdns, date=congelada(dia), OUT_FILE=self.data, DATA_DIR=self.root,
                             RAW_FILE=self.root/"raw.json", get_json=self.get_json),
              patch.object(bdns.time, "sleep", lambda _: None), redirect_stdout(io.StringIO())):
            bdns.main()
        rows = json.loads(self.data.read_text())["convocatorias"]
        return {r["codigo_bdns"]: r for r in rows}

    def publicar_copia(self, dia=ENE):
        with patch.multiple(web, date=congelada(dia), ANYO=dia.year, **self.paths), redirect_stdout(io.StringIO()):
            web.main()
        return {n.text for n in ElementTree.parse(self.paths["SITEMAP"]).iter() if n.tag.endswith("}loc")}

    def ruta(self, raw):
        slug = web.slug_ficha(bdns.normaliza(raw))
        return self.root / "ayudas" / slug / "index.html", f"{web.DOMAIN}/ayudas/{slug}/"

    def falla_sin_sustituir(self, espera, **kw):
        antes = self.data.read_bytes()
        with self.assertRaisesRegex(bdns.CapturaIncompleta, espera):
            self.capturar(**kw)
        self.assertEqual(self.data.read_bytes(), antes)

    def test_paso_de_ano_y_enlaces_en_compilacion_real(self):
        anterior = self.publicar_copia(DIC)
        biz_url = self.ruta(BIZKAIA)[1]
        self.assertIn(biz_url, anterior)
        rows = self.capturar()
        self.assertEqual(set(rows), {"947789", "990003"})
        self.assertIn("947789", self.solicitados)  # ausente del índice, revalidado por BDNS
        self.assertNotIn("990001", self.solicitados)
        self.assertEqual(self.params[0]["fechaDesde"], "31/12/2025")
        sitemap = self.publicar_copia()
        archivo, url = self.ruta(CERRADA)
        self.assertIn(biz_url, sitemap)
        self.assertIn(self.ruta(NUEVA)[1], sitemap)
        self.assertIn("18/01/2027", self.ruta(BIZKAIA)[0].read_text())
        self.assertNotIn(url, sitemap)
        self.assertIn("noindex,follow", archivo.read_text())
        self.assertNotIn("Plazo ya terminado", archivo.read_text())  # no arrastra un estado anterior
        self.assertIn("convocatorias/990001", archivo.read_text())
        self.publicar_copia()
        self.assertTrue(archivo.exists())

    def test_consulta_de_diciembre_no_se_reinicia_en_enero(self):
        self.indice = [BIZKAIA]
        self.capturar(DIC)
        self.assertTrue(self.params[0]["fechaDesde"].endswith("/2025"))
        self.assertEqual(self.solicitados.count("947789"), 1)

    def test_indice_vacio_consistente_revalida_fichas(self):
        self.indice = []
        self.assertEqual(set(self.capturar()), {"947789"})
        self.assertEqual(self.solicitados, ["947789"])

    def test_revalida_sin_fecha_y_actualiza_plazo(self):
        self.reset(BIZKAIA, SIN_FIN)
        self.detalles["947789"] = BIZKAIA | {"fechaFinSolicitud": "2027-02-22"}
        rows = self.capturar()
        self.assertEqual(rows["947789"]["fecha_fin"], "2027-02-22")
        self.assertIn("990002", self.solicitados)
        self.assertIsNone(rows["990002"]["fecha_fin"])

    def test_no_inventa_plazo_sin_datos(self):
        self.detalles["947789"] = BIZKAIA | {
            "fechaFinSolicitud": None, "fechaInicioSolicitud": None, "abierto": None,
        }
        self.falla_sin_sustituir("Plazo sin confirmar")

    def test_cierre_revalidado_sale_del_sitemap_sin_perder_url(self):
        self.detalles["947789"] = BIZKAIA | {
            "fechaInicioSolicitud": "2026-12-21", "fechaFinSolicitud": "2026-12-30", "abierto": False,
        }
        self.capturar()
        self.assertNotIn(self.ruta(BIZKAIA)[1], self.publicar_copia())
        self.assertIn("noindex, follow", self.ruta(BIZKAIA)[0].read_text())

    def test_titulo_cambiado_conserva_enlace_anterior(self):
        self.publicar_copia(DIC)
        nuevo = BIZKAIA | {"descripcion": "Nuevo título del decreto de Bizkaia"}
        self.detalles["947789"] = nuevo
        self.capturar()
        sitemap = self.publicar_copia()
        self.assertNotIn(self.ruta(BIZKAIA)[1], sitemap)
        self.assertIn(self.ruta(nuevo)[1], sitemap)
        self.assertIn(self.ruta(nuevo)[1], self.ruta(BIZKAIA)[0].read_text())

    def test_cambio_oficial_de_elegibilidad_se_archiva(self):
        self.publicar_copia(DIC)
        self.detalles["947789"] = BIZKAIA | {"tipoConvocatoria": "Concesión directa"}
        self.assertNotIn("947789", self.capturar())
        self.assertNotIn(self.ruta(BIZKAIA)[1], self.publicar_copia())
        self.assertIn("noindex,follow", self.ruta(BIZKAIA)[0].read_text())

    def test_representante_anterior_del_grupo_se_preserva(self):
        ant = bdns.normaliza(BIZKAIA) | {"importe": 10}
        nuevo = bdns.normaliza(BIZKAIA) | {"codigo_bdns": "990099", "importe": 300}
        r, = bdns.colapsa_grupos([ant, nuevo], {ant["grupo"]: "947789"})
        self.assertEqual((r["codigo_bdns"], r["_extra"]), ("947789", 1))
        r2, = bdns.colapsa_grupos([ant, nuevo])
        self.assertEqual(r2["codigo_bdns"], "990099")

    def test_error_indice_no_trunca_captura(self):
        self.indice = [NUEVA, BIZKAIA]
        def error(page, result):
            if page == 1:
                raise TimeoutError("API sin respuesta")
            return result
        self.alterar_pagina = error
        self.falla_sin_sustituir("página 1", size=1)
        self.assertEqual(self.solicitados, [])

    def test_metadatos_incompletos_y_recuento_mutable(self):
        self.alterar_pagina = lambda p,r: {"content": []}
        self.falla_sin_sustituir("Metadatos inconsistentes")
        self.indice = [NUEVA, BIZKAIA, SIN_FIN]
        self.alterar_pagina = lambda p,r: (r | {"totalElements": 4}) if p==1 else r
        self.falla_sin_sustituir("índice cambió", size=1)

    def test_pagina_repetida_no_se_enmascara(self):
        self.indice = [NUEVA, NUEVA]
        self.falla_sin_sustituir("repitió registros", size=1)

    def test_limite_exige_solape_y_nunca_mas_de_n_paginas(self):
        self.indice = [NUEVA, BIZKAIA]
        self.falla_sin_sustituir("límite de páginas", size=1, pages=1)
        self.assertEqual(len(self.params), 1)
        self.params.clear()
        antiguo = NUEVA | {"fechaRecepcion": "2026-12-21"}
        self.indice = [antiguo, BIZKAIA]
        self.assertIn("947789", self.capturar(size=1, pages=1))
        self.assertEqual(len(self.params), 1)

    def test_detalle_vacio_ajeno_o_incompleto_no_se_publica(self):
        for invalido, patron in ((None, "Detalle ausente"), (NUEVA, "otra convocatoria"),
                                 (BIZKAIA | {"tiposBeneficiarios": None}, "sin clasificación completa")):
            with self.subTest(patron=patron):
                self.detalles["947789"] = invalido
                self.falla_sin_sustituir(patron)

    def test_detalle_nuevo_no_disponible_protege_captura(self):
        self.detalles["990003"] = None
        self.falla_sin_sustituir("BDNS 990003")

    def test_no_se_publica_una_captura_completamente_vacia(self):
        self.indice = []
        self.reset(CERRADA)
        self.falla_sin_sustituir("dejaría vacío")

    def test_no_acepta_captura_previa_rota_o_filtro_parcial(self):
        self.data.write_text("{", encoding="utf-8")
        self.falla_sin_sustituir("validar el catálogo previo")
        self.reset(BIZKAIA)
        antes = self.data.read_bytes()
        with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.capturar(with_flags=("--solo-abiertas",))
        self.assertEqual(self.data.read_bytes(), antes)


if __name__ == "__main__":
    unittest.main()
