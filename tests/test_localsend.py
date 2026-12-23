"""
Envío al PC de Valida por LocalSend, contra un receptor falso que habla el
protocolo por HTTPS con un certificado autofirmado, como el LocalSend real.
"""

import datetime as dt
import hashlib
import json
import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from inventario.nucleo import localsend, lotes


# ---------------------------------------------------------------------------
#  Receptor falso
# ---------------------------------------------------------------------------


def _certificado(directorio, nombre):
    """Certificado autofirmado (como el que genera LocalSend) y su huella."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    clave = ec.generate_private_key(ec.SECP256R1())
    sujeto = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, nombre)])
    ahora = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(sujeto)
        .issuer_name(sujeto)
        .public_key(clave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - dt.timedelta(days=1))
        .not_valid_after(ahora + dt.timedelta(days=30))
        .sign(clave, hashes.SHA256())
    )
    ruta_cert = directorio / f"{nombre}.crt"
    ruta_clave = directorio / f"{nombre}.key"
    ruta_cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    ruta_clave.write_bytes(
        clave.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    huella = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    return str(ruta_cert), str(ruta_clave), huella


class ReceptorFalso:
    """
    LocalSend en el "PC de Valida". 'respuesta_preparar' fija qué contesta a
    prepare-upload: 'aceptar', 'parcial' (no acepta el primer archivo), un
    código HTTP, o 'pin:<valor>' para exigir PIN.
    """

    def __init__(self, directorio, nombre="valida"):
        self.cert, self.clave, self.huella = _certificado(directorio, nombre)
        self.respuesta_preparar = "aceptar"
        self.fallar_subida = None  # código HTTP a devolver en la 2ª subida
        self.preparado = None
        self.recibidos = {}  # fileName -> bytes
        self.cancelados = []
        self.pedidos = []
        self.huellas_cliente = []
        receptor = self

        class Manejador(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _responder(self, codigo, cuerpo=None):
                datos = json.dumps(cuerpo).encode() if cuerpo is not None else b""
                self.send_response(codigo)
                self.send_header("Content-Length", str(len(datos)))
                if cuerpo is not None:
                    self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(datos)

            def do_POST(self):
                url = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = self.rfile.read(largo)
                receptor.pedidos.append(url.path)
                der = self.connection.getpeercert(binary_form=True)
                receptor.huellas_cliente.append(hashlib.sha256(der).hexdigest().upper())
                ruta = url.path.removeprefix(localsend.API)
                if ruta == "/register":
                    return self._responder(200, receptor.info())
                if ruta == "/prepare-upload":
                    return receptor._preparar(self, q, json.loads(cuerpo))
                if ruta == "/upload":
                    return receptor._subir(self, q, cuerpo)
                if ruta == "/cancel":
                    receptor.cancelados.append(q.get("sessionId"))
                    return self._responder(200)
                return self._responder(404)

        self.servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.clave)
        # Como el LocalSend real: exige certificado al que se conecta. Acá se
        # confía en el de esta PC; el real acepta cualquiera y lo identifica
        # por su huella.
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(localsend.identidad()[0])
        self.servidor.socket = ctx.wrap_socket(self.servidor.socket, server_side=True)
        self.puerto = self.servidor.server_address[1]
        self.hilo = threading.Thread(target=self.servidor.serve_forever, daemon=True)
        self.hilo.start()
        self.tokens = {}

    def info(self):
        return {
            "alias": "PC Valida",
            "version": "2.1",
            "deviceModel": "Windows",
            "deviceType": "desktop",
            "fingerprint": self.huella.upper(),
            "download": False,
        }

    def dispositivo(self, **cambios):
        datos = dict(
            alias="PC Valida", ip="127.0.0.1", puerto=self.puerto, protocolo="https",
            fingerprint=self.huella.upper(), huella_cert=self.huella,
        )
        datos.update(cambios)
        return localsend.Dispositivo(**datos)

    def _preparar(self, h, q, cuerpo):
        self.preparado = cuerpo
        modo = self.respuesta_preparar
        if isinstance(modo, int):
            return h._responder(modo)
        if modo.startswith("pin:") and q.get("pin") != modo[4:]:
            return h._responder(401)
        ids = list(cuerpo["files"])
        if modo == "parcial":
            ids = ids[1:]
        self.tokens = {i: f"tok-{i}" for i in ids}
        return h._responder(200, {"sessionId": "S1", "files": self.tokens})

    def _subir(self, h, q, cuerpo):
        if q.get("sessionId") != "S1" or self.tokens.get(q.get("fileId")) != q.get("token"):
            return h._responder(403)
        if self.fallar_subida and len(self.recibidos) == 1:
            return h._responder(self.fallar_subida)
        desc = self.preparado["files"][q["fileId"]]
        if hashlib.sha256(cuerpo).hexdigest() != desc["sha256"]:
            return h._responder(422)
        self.recibidos[desc["fileName"]] = cuerpo
        return h._responder(200)

    def cerrar(self):
        self.servidor.shutdown()
        self.servidor.server_close()


@pytest.fixture
def receptor(tmp_path):
    r = ReceptorFalso(tmp_path)
    yield r
    r.cerrar()


@pytest.fixture
def dos_ots(lote_con_equipos):
    """La OT de lote_con_equipos más una guía de retiro con un equipo."""
    from conftest import datos_equipo

    retiro = lotes.abrir_lote(lotes.hacer_lote("Retiro", "BETA", "G77"))
    lotes.guardar_equipo_general(retiro, datos_equipo("SN9"), "", False, "", "", [])
    return lote_con_equipos, retiro


def _tupla(lote):
    """(grupo, cliente, ot, ruta) como las da pendientes()."""
    ruta = lote["ruta"]
    return (
        os.path.basename(os.path.dirname(os.path.dirname(ruta))),
        os.path.basename(os.path.dirname(ruta)),
        os.path.basename(ruta),
        ruta,
    )


# ---------------------------------------------------------------------------
#  Qué se manda
# ---------------------------------------------------------------------------


def test_archivos_de_la_ot_sin_marcadores_ocultos(lote_con_equipos):
    lote = lote_con_equipos
    lotes.marcar_enviado(lote["ruta"])  # '.enviado' no tiene que viajar
    nombres = [os.path.basename(a) for a in localsend.archivos_de(lote["ruta"])]
    assert os.path.basename(lotes.ruta_html_lote(lote)) in nombres
    assert os.path.basename(lotes.ruta_fusionado(lote)) in nombres
    assert sum(n.endswith(".json") for n in nombres) == 3  # 2 equipos + FUSIONADO
    assert not any(n.startswith(".") for n in nombres)


def test_carpeta_destino_sin_caracteres_invalidos():
    assert localsend.carpeta_destino("ENTREGA", "ACME", "OT-553") == "ENTREGA - ACME - OT-553"
    assert "/" not in localsend.carpeta_destino("ENTREGA", "A/B", "OT:1")


# ---------------------------------------------------------------------------
#  Envío
# ---------------------------------------------------------------------------


def test_envio_completo_llega_en_carpetas_y_marca(receptor, dos_ots):
    entrega, retiro = dos_ots
    ots = [_tupla(entrega), _tupla(retiro)]
    avances = []

    n_ots, n_archivos, omitidos = localsend.enviar_ots(
        receptor.dispositivo(), ots, progreso=avances.append
    )

    esperados = len(localsend.archivos_de(entrega["ruta"])) + len(
        localsend.archivos_de(retiro["ruta"])
    )
    assert (n_ots, n_archivos, omitidos) == (2, esperados, [])
    # Un solo prepare-upload para todo: en Valida se acepta una vez.
    assert receptor.pedidos.count(localsend.API + "/prepare-upload") == 1
    html = os.path.basename(lotes.ruta_html_lote(entrega))
    nombre = f"{localsend.carpeta_destino(*_tupla(entrega)[:3])}/{html}"
    with open(lotes.ruta_html_lote(entrega), "rb") as f:
        assert receptor.recibidos[nombre] == f.read()
    assert any(n.startswith("RETIROS - BETA - GUIA-G77/") for n in receptor.recibidos)
    # Lo que dice esta PC de sí misma
    # LocalSend identifica a quien envía por el certificado: la huella que
    # anuncia tiene que ser la del certificado que presenta.
    info = receptor.preparado["info"]
    assert info["deviceType"] == "desktop"
    assert set(receptor.huellas_cliente) == {info["fingerprint"]}
    assert localsend.fecha_envio(entrega["ruta"]) and localsend.fecha_envio(retiro["ruta"])
    assert localsend.pendientes() == []
    assert avances and avances[0].startswith("Esperando")


def test_certificado_distinto_corta_antes_de_mandar(receptor, lote_con_equipos):
    otro = "0" * 64
    with pytest.raises(localsend.ErrorLocalSend, match="OTRO certificado"):
        localsend.enviar_ots(receptor.dispositivo(huella_cert=otro), [_tupla(lote_con_equipos)])
    assert receptor.preparado is None and receptor.recibidos == {}
    assert localsend.fecha_envio(lote_con_equipos["ruta"]) is None


@pytest.mark.parametrize(
    "codigo, texto", [(403, "rechazaron"), (409, "otro envío"), (500, "error 500")]
)
def test_errores_al_preparar(receptor, lote_con_equipos, codigo, texto):
    receptor.respuesta_preparar = codigo
    with pytest.raises(localsend.ErrorLocalSend, match=texto):
        localsend.enviar_ots(receptor.dispositivo(), [_tupla(lote_con_equipos)])
    assert localsend.fecha_envio(lote_con_equipos["ruta"]) is None


def test_pin(receptor, lote_con_equipos):
    receptor.respuesta_preparar = "pin:1234"
    ot = [_tupla(lote_con_equipos)]
    with pytest.raises(localsend.PinRequerido, match="pide un PIN"):
        localsend.enviar_ots(receptor.dispositivo(), ot)
    with pytest.raises(localsend.PinRequerido, match="no es correcto"):
        localsend.enviar_ots(receptor.dispositivo(), ot, pin="9")
    assert localsend.enviar_ots(receptor.dispositivo(), ot, pin="1234")[0] == 1


def test_aceptado_en_parte_no_marca_la_ot_incompleta(receptor, dos_ots):
    entrega, retiro = dos_ots
    receptor.respuesta_preparar = "parcial"  # el primer archivo (de la entrega) no
    n_ots, _n, omitidos = localsend.enviar_ots(
        receptor.dispositivo(), [_tupla(entrega), _tupla(retiro)]
    )
    assert n_ots == 1 and len(omitidos) == 1
    assert localsend.fecha_envio(entrega["ruta"]) is None
    assert localsend.fecha_envio(retiro["ruta"])


def test_subida_cortada_cancela_y_no_marca(receptor, lote_con_equipos):
    receptor.fallar_subida = 500
    with pytest.raises(localsend.ErrorLocalSend, match="Se cortó"):
        localsend.enviar_ots(receptor.dispositivo(), [_tupla(lote_con_equipos)])
    assert receptor.cancelados == ["S1"]
    assert localsend.fecha_envio(lote_con_equipos["ruta"]) is None


def test_sin_conexion(lote_con_equipos, receptor):
    receptor.cerrar()
    with pytest.raises(localsend.ErrorLocalSend, match="LocalSend esté abierto"):
        localsend.enviar_ots(receptor.dispositivo(), [_tupla(lote_con_equipos)])


# ---------------------------------------------------------------------------
#  Pendientes: una OT enviada que cambia vuelve a estar pendiente
# ---------------------------------------------------------------------------


def test_cambio_en_la_ot_la_vuelve_pendiente(lote_con_equipos):
    from conftest import datos_equipo

    lote = lote_con_equipos
    localsend.marcar_enviado(lote["ruta"])
    lotes.marcar_enviado(lote["ruta"])
    assert localsend.pendientes() == []
    lotes.guardar_equipo_general(lote, datos_equipo("SN3"), "", False, "", "", [])
    assert [p[3] for p in localsend.pendientes()] == [lote["ruta"]]
    assert [p[3] for p in lotes.pendientes_envio()[0]] == [lote["ruta"]]


def test_reabrir_la_vuelve_pendiente(lote_con_equipos):
    lote = lote_con_equipos
    localsend.marcar_enviado(lote["ruta"])
    lotes.reabrir_lote(lote)
    assert localsend.fecha_envio(lote["ruta"]) is None


def test_todas_con_fecha_de_envio(dos_ots):
    entrega, retiro = dos_ots
    localsend.marcar_enviado(retiro["ruta"])
    filas = {f[3]: f for f in localsend.todas()}
    assert filas[entrega["ruta"]][5] is None
    assert filas[retiro["ruta"]][5]


# ---------------------------------------------------------------------------
#  Búsqueda y emparejamiento
# ---------------------------------------------------------------------------


def test_mensaje_de_descubrimiento():
    d = localsend.dispositivo_desde_mensaje(
        {"alias": "Valida", "fingerprint": "AB", "port": 53318, "protocol": "http",
         "deviceModel": "Windows", "announce": True},
        "192.168.1.20",
    )
    assert (d.alias, d.ip, d.puerto, d.protocolo, d.modelo) == (
        "Valida", "192.168.1.20", 53318, "http", "Windows"
    )
    # Lo que anuncia esta misma PC, o basura, no cuenta.
    propio = localsend.info_propia()
    assert localsend.dispositivo_desde_mensaje(propio, "192.168.1.5") is None
    assert localsend.dispositivo_desde_mensaje({"alias": "x"}, "1.2.3.4") is None
    assert localsend.dispositivo_desde_mensaje("x", "1.2.3.4") is None


@pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
def test_consultar_y_emparejar_fija_el_certificado(receptor, carpeta):
    d = localsend.consultar("127.0.0.1", receptor.puerto)
    assert d.alias == "PC Valida" and d.protocolo == "https" and d.huella_cert == ""

    guardado = localsend.emparejar(d)
    assert guardado.huella_cert == receptor.huella
    assert localsend.cargar_dispositivo() == guardado
    assert localsend.cargar_dispositivo().huella_cert == receptor.huella
    localsend.olvidar_dispositivo()
    assert localsend.cargar_dispositivo() is None


def test_emparejar_equipo_que_no_responde(receptor, carpeta):
    d = receptor.dispositivo()
    receptor.cerrar()
    with pytest.raises(localsend.ErrorLocalSend, match="no responde"):
        localsend.emparejar(d)
    assert localsend.cargar_dispositivo() is None


def test_consultar_ip_sin_localsend():
    assert localsend.consultar("127.0.0.1", 9, timeout=(0.5, 0.5)) is None


def test_identidad_se_crea_una_vez_y_su_huella_es_la_del_certificado():
    ruta_cert, _clave, huella = localsend.identidad()
    with open(ruta_cert, encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    assert huella == hashlib.sha256(der).hexdigest().upper() and len(huella) == 64
    localsend._identidad_cache.clear()
    assert localsend.identidad()[2] == huella  # se reusa el del disco
    assert localsend.info_propia()["fingerprint"] == huella


def test_emparejar_rechaza_huella_que_no_es_la_del_certificado(receptor, monkeypatch):
    real = receptor.info
    monkeypatch.setattr(receptor, "info", lambda: {**real(), "fingerprint": "A" * 64})
    with pytest.raises(localsend.ErrorLocalSend, match="no coincide"):
        localsend.emparejar(receptor.dispositivo())
    assert localsend.cargar_dispositivo() is None
