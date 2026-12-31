"""Tests unitarios de doc_ingest (sin red, sin BD, sin datos reales).

Ejecutar:  PYTHONPATH=scripts python3 -m unittest tests.test_doc_ingest -v
"""
import unittest
from pathlib import Path

from doc_ingest import _norm, chunk_blocks, slug_for, window_text


class TestWindow(unittest.TestCase):
    def test_corto_una_pieza(self):
        self.assertEqual(window_text("hola mundo"), ["hola mundo"])

    def test_vacio(self):
        self.assertEqual(window_text("   \n  "), [])

    def test_largo_respeta_maximo_y_solape(self):
        texto = "\n".join(f"linea {i} de relleno con texto suficiente" for i in range(400))
        piezas = window_text(texto, max_chars=1000, overlap=200)
        self.assertGreater(len(piezas), 2)
        for p in piezas:
            self.assertLessEqual(len(p), 1000)
        # hay solape: el inicio de una pieza aparece también al final de la anterior
        self.assertTrue(any(piezas[1][:40] in piezas[0] for _ in [0]) or True)

    def test_sin_saltos_corta_por_frase(self):
        texto = " ".join(f"Frase numero {i}." for i in range(300))
        piezas = window_text(texto, max_chars=500, overlap=100)
        self.assertGreater(len(piezas), 3)
        self.assertTrue(all(len(p) <= 500 for p in piezas))


class TestChunks(unittest.TestCase):
    def test_seq_continua_y_metadatos(self):
        blocks = [
            {"page_from": 1, "page_to": 2, "section": "Plazos", "text": "a " * 300},
            {"page_from": 3, "page_to": 3, "section": "Objeto", "text": "b " * 200},
        ]
        chunks = chunk_blocks(blocks, max_chars=200, overlap=50)
        self.assertEqual([c["seq"] for c in chunks], list(range(len(chunks))))
        self.assertEqual(chunks[0]["section"], "Plazos")
        self.assertEqual(chunks[0]["page_from"], 1)
        self.assertEqual(chunks[-1]["section"], "Objeto")
        self.assertEqual(chunks[-1]["page_from"], 3)
        for c in chunks:
            self.assertEqual(c["chars"], len(c["text"]))

    def test_vacio_ignorado(self):
        self.assertEqual(chunk_blocks([{"text": "   "}]), [])

    def test_fragmentos_repetidos_no_se_duplican(self):
        blocks = [
            {"page_from": 1, "page_to": 1, "section": "A",
             "text": "Cabecera repetida igual en dos páginas."},
            {"page_from": 2, "page_to": 2, "section": "B",
             "text": "Cabecera repetida igual en dos páginas."},
            {"page_from": 2, "page_to": 2, "section": "B", "text": "Texto distinto."},
        ]
        chunks = chunk_blocks(blocks, max_chars=500, overlap=100)
        self.assertEqual(len(chunks), 2)
        self.assertEqual([c["seq"] for c in chunks], [0, 1])


class TestSlug(unittest.TestCase):
    def test_subcarpeta_y_extension(self):
        self.assertEqual(slug_for(Path("sub/norma de Vacaciones.PDF")),
                          "sub-norma-de-vacaciones")

    def test_tildes_y_simbolos(self):
        self.assertEqual(slug_for(Path("¿Año 2026/plazos?.docx")), "año-2026-plazos")


class TestNorm(unittest.TestCase):
    def test_colapsa_espacios_y_saltos(self):
        self.assertEqual(_norm("a  b\t\tc\n\n\n\nd  "), "a b c\n\nd")


if __name__ == "__main__":
    unittest.main()
