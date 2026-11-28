"""El guardia es la pieza que no puede fallar: lo prueba todo lo que rechaza."""

import pytest

from app.guardia import TOPE, Rechazo, revisar


def test_select_por_particion_pasa_y_recibe_tope():
    v = revisar("SELECT * FROM links_by_code WHERE code = %(code)s")
    assert v.verbo == "SELECT"
    assert not v.escribe
    assert v.cql.endswith(f"LIMIT {TOPE}")


def test_select_con_limit_propio_se_respeta():
    v = revisar("SELECT * FROM links_by_owner WHERE owner = %(owner)s LIMIT 3")
    assert v.cql.endswith("LIMIT 3")


@pytest.mark.parametrize(
    "cql",
    [
        "DROP TABLE links_by_code",
        "TRUNCATE links_by_code",
        "ALTER TABLE links_by_code ADD x text",
        "CREATE TABLE x (a text PRIMARY KEY)",
        "GRANT ALL ON KEYSPACE shortener TO alguien",
    ],
)
def test_lo_que_no_esta_en_la_lista_blanca_se_rechaza(cql):
    with pytest.raises(Rechazo):
        revisar(cql)


def test_tabla_inventada_se_rechaza():
    with pytest.raises(Rechazo, match="invento"):
        revisar("SELECT * FROM usuarios WHERE id = %(id)s")


def test_otro_keyspace_se_rechaza():
    with pytest.raises(Rechazo, match="keyspace"):
        revisar("SELECT * FROM system_auth.roles")


def test_allow_filtering_se_rechaza():
    with pytest.raises(Rechazo, match="ALLOW FILTERING"):
        revisar("SELECT * FROM links_by_code WHERE owner = %(owner)s ALLOW FILTERING")


def test_varias_sentencias_sueltas_se_rechazan():
    with pytest.raises(Rechazo, match="varias"):
        revisar(
            "SELECT * FROM click_counts WHERE code = %(code)s; "
            "DELETE FROM click_counts WHERE code = %(code)s"
        )


def test_delete_sin_where_se_rechaza():
    with pytest.raises(Rechazo, match="WHERE"):
        revisar("DELETE FROM clicks_by_code")


def test_contador_no_admite_insert():
    with pytest.raises(Rechazo, match="contadores"):
        revisar("INSERT INTO click_counts (code, total) VALUES (%(code)s, %(total)s)")


def test_contador_no_admite_valor_fijo():
    with pytest.raises(Rechazo, match="valor fijo"):
        revisar("UPDATE click_counts SET total = 5 WHERE code = %(code)s")


def test_contador_admite_suma_y_pide_confirmacion():
    v = revisar("UPDATE click_counts SET total = total + 5 WHERE code = %(code)s")
    assert v.escribe


def test_escribir_una_sola_gemela_se_rechaza():
    with pytest.raises(Rechazo, match="BATCH"):
        revisar("DELETE FROM links_by_code WHERE code = %(code)s")


def test_batch_con_las_dos_gemelas_pasa():
    v = revisar(
        "BEGIN BATCH "
        "DELETE FROM links_by_code WHERE code = %(code)s; "
        "DELETE FROM links_by_owner WHERE owner = %(owner)s "
        "AND created_at = %(created_at)s AND code = %(code_2)s; "
        "APPLY BATCH"
    )
    assert v.verbo == "BATCH"
    assert v.escribe
    assert v.tabla == "links_by_code, links_by_owner"


def test_batch_con_una_sola_gemela_se_rechaza():
    with pytest.raises(Rechazo, match="links_by_owner"):
        revisar(
            "BEGIN BATCH DELETE FROM links_by_code WHERE code = %(code)s; APPLY BATCH"
        )


def test_batch_no_admite_contadores():
    with pytest.raises(Rechazo, match="contadores"):
        revisar(
            "BEGIN BATCH "
            "UPDATE click_counts SET total = total + 1 WHERE code = %(code)s; "
            "APPLY BATCH"
        )


def test_batch_no_admite_lecturas():
    with pytest.raises(Rechazo, match="escrituras"):
        revisar(
            "BEGIN BATCH SELECT * FROM links_by_code WHERE code = %(code)s; APPLY BATCH"
        )
