"""
Envío de OT y guías al PC de Valida por LocalSend.

El programa habla el protocolo de LocalSend (v2, abierto:
https://github.com/localsend/protocol) directamente: en esta PC no hace falta
tener LocalSend instalado. En el PC de Valida sí, abierto, y es quien acepta
cada envío (o lo recibe solo si tiene activado "Guardado rápido").

Cómo viaja un envío:

1. **Buscar** el PC: se anuncia por multicast UDP y a la vez se pregunta a
   cada IP de la red local (/24) por HTTP. Responde todo el que tenga
   LocalSend abierto.
2. **Emparejar**: el PC elegido queda en 'localsend.json' junto con la huella
   (SHA-256) de su certificado HTTPS. Los envíos siguientes van directo a ese
   PC y solo si presenta el MISMO certificado: si otro equipo toma su IP, el
   envío se corta antes de mandar nada.
3. **Enviar**: un solo pedido con todos los archivos de las OT elegidas (el
   PC de Valida acepta una vez) y después cada archivo. Cada OT llega en su
   carpeta, por ejemplo 'ENTREGA - ACME - OT-553/'.

Lo que se manda de cada OT: todos sus archivos visibles (HTML, JSON
individuales y FUSIONADO). Los marcadores ocultos ('.cerrado', '.lote'...) no
viajan. Una OT enviada queda con '.enviado_valida'; si después cambia, el
marcador se borra y vuelve a estar pendiente (ver lotes.marcar_pendiente_envio).

Este módulo no importa nada de la interfaz: se prueba con un receptor falso.
"""

import hashlib
import ipaddress
import json
import mimetypes
import os
import socket
import ssl
import struct
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from . import lotes

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.exceptions import InsecureRequestWarning

    DISPONIBLE = True
except ImportError:  # pragma: no cover - requests viene en requirements.txt
    DISPONIBLE = False

PUERTO = 53317
GRUPO_MULTICAST = "224.0.0.167"
VERSION_PROTOCOLO = "2.1"
API = "/api/localsend/v2"

def _carpeta_config():
    """
    Donde viven el PC elegido y el certificado: %PROGRAMDATA%\\Reporte3 (o
    ~/.reporte3), como fog_api.json. NUNCA al lado del ejecutable: esa carpeta
    se copia a cada equipo clonado por FOG, y todos se harían pasar por esta PC
    ante el PC de Valida.
    """
    programdata = os.environ.get("PROGRAMDATA")
    if programdata:
        return os.path.join(programdata, "Reporte3")
    return os.path.join(os.path.expanduser("~"), ".reporte3")


ARCHIVO_PREFERENCIAS = os.path.join(_carpeta_config(), "localsend.json")
# Certificado de ESTA PC. LocalSend exige que quien envía presente uno (TLS
# mutuo) y que su 'fingerprint' sea el SHA-256 de ese certificado. Se crea la
# primera vez y se conserva: así el PC de Valida reconoce siempre a esta PC
# (sirve para marcarla como favorita y aceptar sus envíos solo). La clave
# solo identifica a esta PC ante LocalSend; no abre nada más.
ARCHIVO_CERT = os.path.join(_carpeta_config(), "localsend_cert.pem")
ARCHIVO_CLAVE = os.path.join(_carpeta_config(), "localsend_clave.pem")
MARCADOR_ENVIADO_VALIDA = lotes.MARCADOR_ENVIADO_VALIDA

# Cuánto se espera a que alguien en el PC de Valida acepte el envío.
ESPERA_ACEPTAR = 180
# Por archivo: conectar / sin recibir respuesta.
TIMEOUT_SUBIDA = (5, 120)
TIMEOUT_CONSULTA = (2, 4)

_identidad_cache = {}


class ErrorLocalSend(Exception):
    """Algo impidió el envío. El texto ya está listo para mostrar."""


class PinRequerido(ErrorLocalSend):
    """El PC de Valida pide un PIN (o el que se mandó no es el correcto)."""


@dataclass
class Dispositivo:
    alias: str
    ip: str
    puerto: int = PUERTO
    protocolo: str = "https"
    fingerprint: str = ""
    modelo: str = ""
    tipo: str = ""
    # SHA-256 (hex) del certificado HTTPS visto al emparejar. Vacío = sin fijar.
    huella_cert: str = field(default="", compare=False)

    def url(self, ruta):
        return f"{self.protocolo}://{self.ip}:{self.puerto}{API}{ruta}"

    def descripcion(self):
        extra = f" · {self.modelo}" if self.modelo else ""
        return f"{self.alias} ({self.ip}){extra}"


# ---------------------------------------------------------------------------
#  Identidad y preferencias
# ---------------------------------------------------------------------------


def _crear_certificado(ruta_cert, ruta_clave):
    """Certificado autofirmado nuevo para esta PC (como el que crea LocalSend)."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError as e:  # viene con paramiko
        raise ErrorLocalSend("Falta la librería 'cryptography'.") from e

    os.makedirs(os.path.dirname(ruta_cert), exist_ok=True)
    clave = ec.generate_private_key(ec.SECP256R1())
    sujeto = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Reporte3 LocalSend")])
    ahora = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(sujeto)
        .issuer_name(sujeto)
        .public_key(clave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - timedelta(days=1))
        .not_valid_after(ahora + timedelta(days=365 * 20))
        .sign(clave, hashes.SHA256())
    )
    with open(ruta_clave, "wb") as f:
        f.write(
            clave.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    with open(ruta_cert, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def identidad():
    """
    (ruta del certificado, ruta de la clave, fingerprint) de esta PC. Crea el
    certificado si todavía no existe.
    """
    clave_cache = (os.path.abspath(ARCHIVO_CERT), os.path.abspath(ARCHIVO_CLAVE))
    if clave_cache in _identidad_cache:
        return _identidad_cache[clave_cache]
    ruta_cert, ruta_clave = clave_cache
    if not (os.path.exists(ruta_cert) and os.path.exists(ruta_clave)):
        _crear_certificado(ruta_cert, ruta_clave)
    with open(ruta_cert, encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    resultado = (ruta_cert, ruta_clave, hashlib.sha256(der).hexdigest().upper())
    _identidad_cache[clave_cache] = resultado
    return resultado


def info_propia():
    """Lo que esta PC dice de sí misma en cada pedido."""
    return {
        "alias": f"Reporte3 · {socket.gethostname()}",
        "version": VERSION_PROTOCOLO,
        "deviceModel": "Reporte3",
        "deviceType": "desktop",
        "fingerprint": identidad()[2],
        "port": PUERTO,
        "protocol": "https",
        "download": False,
    }


def cargar_dispositivo():
    """El PC de Valida guardado, o None si todavía no se eligió ninguno."""
    try:
        with open(ARCHIVO_PREFERENCIAS, encoding="utf-8") as f:
            datos = json.load(f)
        return Dispositivo(**{k: v for k, v in datos.items() if k in Dispositivo.__dataclass_fields__})
    except (OSError, ValueError, TypeError):
        return None


def guardar_dispositivo(dispositivo):
    os.makedirs(os.path.dirname(os.path.abspath(ARCHIVO_PREFERENCIAS)), exist_ok=True)
    with open(ARCHIVO_PREFERENCIAS, "w", encoding="utf-8") as f:
        json.dump(asdict(dispositivo), f, ensure_ascii=False, indent=2)


def olvidar_dispositivo():
    try:
        os.remove(ARCHIVO_PREFERENCIAS)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
#  Búsqueda en la red
# ---------------------------------------------------------------------------


def dispositivo_desde_mensaje(datos, ip, protocolo=None):
    """
    Dispositivo a partir de un anuncio multicast o una respuesta de /register,
    o None si el mensaje no sirve o es de esta misma PC.
    """
    if not isinstance(datos, dict):
        return None
    huella = str(datos.get("fingerprint") or "")
    if not huella or huella.upper() == identidad()[2]:
        return None
    try:
        puerto = int(datos.get("port") or PUERTO)
    except (TypeError, ValueError):
        puerto = PUERTO
    proto = protocolo or datos.get("protocol") or "https"
    if proto not in ("http", "https"):
        proto = "https"
    return Dispositivo(
        alias=str(datos.get("alias") or ip),
        ip=ip,
        puerto=puerto,
        protocolo=proto,
        fingerprint=huella,
        modelo=str(datos.get("deviceModel") or ""),
        tipo=str(datos.get("deviceType") or ""),
    )


def ip_local():
    """IP de esta PC en la red local (la de la ruta por defecto), o None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no manda nada: solo elige la interfaz
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


@contextmanager
def _sin_aviso_certificado():
    """
    Los certificados de LocalSend son autofirmados y se validan por huella
    (ver _AdaptadorHuella): el aviso de urllib3 por cada pedido no aporta.
    Va alrededor de toda la operación, no de cada pedido, porque
    catch_warnings no es seguro entre hilos y la búsqueda usa muchos.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", InsecureRequestWarning)
        yield


def consultar(ip, puerto=PUERTO, timeout=TIMEOUT_CONSULTA):
    """
    Pregunta a una IP si tiene LocalSend abierto (POST /register, primero por
    HTTPS y, si no habla TLS, por HTTP). Devuelve el Dispositivo o None.
    """
    for proto in ("https", "http"):
        url = f"{proto}://{ip}:{puerto}{API}/register"
        try:
            r = requests.post(
                url, json=info_propia(), timeout=timeout, verify=False, cert=identidad()[:2]
            )
        except requests.exceptions.SSLError:
            continue  # responde, pero no por TLS: probar HTTP
        except requests.exceptions.RequestException:
            return None
        if r.status_code != 200:
            return None
        try:
            datos = r.json()
        except ValueError:
            return None
        datos = {**datos, "port": puerto}
        return dispositivo_desde_mensaje(datos, ip, protocolo=proto)
    return None


def _escuchar_multicast(espera, encontrados, propia):
    """Anuncia esta PC por multicast y junta lo que respondan en 'espera' s."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            s.bind(("", PUERTO))
        except OSError:
            # El puerto lo tiene otro programa (LocalSend abierto en esta PC):
            # se anuncia igual; las respuestas llegan por la búsqueda HTTP.
            s.bind(("", 0))
        interfaz = socket.inet_aton(propia or "0.0.0.0")
        try:
            s.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                struct.pack("4s4s", socket.inet_aton(GRUPO_MULTICAST), interfaz),
            )
        except OSError:
            pass
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        if propia:
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, interfaz)
            except OSError:
                pass

        anuncio = json.dumps({**info_propia(), "announce": True}).encode()
        fin = time.monotonic() + espera
        proximo_anuncio = 0.0
        while True:
            ahora = time.monotonic()
            if ahora >= fin:
                break
            if ahora >= proximo_anuncio:  # tres anuncios: un paquete UDP se puede perder
                try:
                    s.sendto(anuncio, (GRUPO_MULTICAST, PUERTO))
                except OSError:
                    return
                proximo_anuncio = ahora + espera / 3
            s.settimeout(max(0.05, min(fin, proximo_anuncio) - ahora))
            try:
                paquete, (ip, _p) = s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                datos = json.loads(paquete.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            d = dispositivo_desde_mensaje(datos, ip)
            if d:
                encontrados.setdefault(d.fingerprint, d)
    finally:
        s.close()


def _escanear_red(propia, encontrados, candado):
    """Pregunta en paralelo a cada IP de la /24 de esta PC."""
    if not propia:
        return
    red = ipaddress.ip_network(f"{propia}/24", strict=False)
    ips = [str(h) for h in red.hosts() if str(h) != propia]

    def _uno(ip):
        d = consultar(ip, timeout=(0.7, 2))
        if d:
            with candado:
                encontrados.setdefault(d.fingerprint, d)

    with ThreadPoolExecutor(max_workers=64) as pool:
        list(pool.map(_uno, ips))


def buscar_dispositivos(espera=3.0, escanear_red=True):
    """
    Equipos con LocalSend abierto en la red local, ordenados por nombre.
    Combina el anuncio multicast con la pregunta IP por IP: alcanza con que
    funcione uno de los dos (hay redes que bloquean el multicast).
    """
    if not DISPONIBLE:
        raise ErrorLocalSend("Falta la librería 'requests'.")
    identidad()  # antes de los hilos: que no la creen varios a la vez
    propia = ip_local()
    encontrados = {}
    candado = threading.Lock()
    multicast = {}
    with _sin_aviso_certificado():
        hilo = None
        if escanear_red:
            hilo = threading.Thread(
                target=_escanear_red, args=(propia, encontrados, candado), daemon=True
            )
            hilo.start()
        _escuchar_multicast(espera, multicast, propia)
        if hilo:
            hilo.join()
    with candado:
        for huella, d in multicast.items():
            encontrados.setdefault(huella, d)
    return sorted(encontrados.values(), key=lambda d: (d.alias.lower(), d.ip))


# ---------------------------------------------------------------------------
#  Emparejar (fijar el certificado)
# ---------------------------------------------------------------------------


def huella_certificado(ip, puerto, timeout=4):
    """SHA-256 (hex, minúsculas) del certificado que presenta ip:puerto."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(*identidad()[:2])  # LocalSend pide certificado al cliente
    try:
        with socket.create_connection((ip, puerto), timeout=timeout) as crudo:
            with ctx.wrap_socket(crudo) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError) as e:
        raise ErrorLocalSend(f"No se pudo conectar con {ip}:{puerto}.\n\n{e}") from e
    return hashlib.sha256(der).hexdigest()


def emparejar(dispositivo):
    """
    Confirma que el equipo responde, fija la huella de su certificado y lo
    guarda como el PC de Valida. Devuelve el Dispositivo guardado.
    """
    with _sin_aviso_certificado():
        vivo = consultar(dispositivo.ip, dispositivo.puerto)
    if not vivo:
        raise ErrorLocalSend(
            f"{dispositivo.descripcion()} no responde.\n\n"
            "Revisá que LocalSend esté abierto en ese PC."
        )
    vivo.alias = vivo.alias or dispositivo.alias
    if vivo.protocolo == "https":
        vivo.huella_cert = huella_certificado(vivo.ip, vivo.puerto)
        # En LocalSend la huella que anuncia ES el SHA-256 de su certificado:
        # si no coincide, quien respondió no es quien dice ser.
        anunciada = vivo.fingerprint.lower()
        if len(anunciada) == 64 and anunciada != vivo.huella_cert:
            raise ErrorLocalSend(
                f"{vivo.descripcion()} presenta un certificado que no coincide "
                "con su huella. No se guardó."
            )
    guardar_dispositivo(vivo)
    return vivo


# ---------------------------------------------------------------------------
#  OT pendientes y archivos
# ---------------------------------------------------------------------------


def pendientes():
    """
    OT y guías que todavía no se mandaron a Valida, ordenadas, como
    (grupo, cliente, ot, ruta, abierta). Ver lotes.pendientes_envio.
    """
    filas, _hay = lotes.pendientes_envio(MARCADOR_ENVIADO_VALIDA)
    return sorted(filas, key=lambda f: f[:3])


def todas():
    """Todas las OT y guías, con la fecha del último envío a Valida o None."""
    filas = []
    base = lotes.ruta_reportes()
    for grupo in ("ENTREGA", "RETIROS"):
        ruta_grupo = os.path.join(base, grupo)
        if not os.path.isdir(ruta_grupo):
            continue
        for cli in sorted(os.listdir(ruta_grupo)):
            ruta_cli = os.path.join(ruta_grupo, cli)
            if not os.path.isdir(ruta_cli):
                continue
            for ot in sorted(os.listdir(ruta_cli)):
                ruta_ot = os.path.join(ruta_cli, ot)
                if os.path.isdir(ruta_ot):
                    filas.append(
                        (grupo, cli, ot, ruta_ot, not lotes.esta_cerrado(ruta_ot),
                         fecha_envio(ruta_ot))
                    )
    return filas


def fecha_envio(ruta_ot):
    """Cuándo se mandó por última vez a Valida (ISO), o None."""
    try:
        with open(os.path.join(ruta_ot, MARCADOR_ENVIADO_VALIDA), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def marcar_enviado(ruta_ot):
    lotes.marcar_enviado(ruta_ot, MARCADOR_ENVIADO_VALIDA)


def archivos_de(ruta_ot):
    """Archivos que viajan de una OT: todos los visibles, sin subcarpetas."""
    return sorted(
        os.path.join(ruta_ot, a)
        for a in os.listdir(ruta_ot)
        if not a.startswith(".") and os.path.isfile(os.path.join(ruta_ot, a))
    )


def carpeta_destino(grupo, cliente, ot):
    """Nombre de la carpeta en que cae la OT en el PC de Valida."""
    nombre = f"{grupo} - {cliente} - {ot}"
    return "".join(c for c in nombre if c not in '\\/:*?"<>|').strip()


def _sha256(ruta):
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1 << 16), b""):
            h.update(bloque)
    return h.hexdigest()


def _descriptor(id_archivo, ruta, nombre):
    modificado = datetime.fromtimestamp(os.path.getmtime(ruta), timezone.utc)
    return {
        "id": id_archivo,
        "fileName": nombre,
        "size": os.path.getsize(ruta),
        "fileType": mimetypes.guess_type(ruta)[0] or "application/octet-stream",
        "sha256": _sha256(ruta),
        "preview": None,
        "metadata": {"modified": modificado.strftime("%Y-%m-%dT%H:%M:%SZ"), "accessed": None},
    }


# ---------------------------------------------------------------------------
#  Envío
# ---------------------------------------------------------------------------

if DISPONIBLE:

    class _AdaptadorHuella(HTTPAdapter):
        """
        HTTPS que acepta el certificado autofirmado de LocalSend solo si es el
        mismo que se vio al emparejar (urllib3 compara el SHA-256 del
        certificado de ESTA conexión, no de una anterior).
        """

        def __init__(self, huella, **kw):
            self._huella = huella
            super().__init__(**kw)

        def init_poolmanager(self, *args, **kw):
            kw["assert_fingerprint"] = self._huella
            return super().init_poolmanager(*args, **kw)


def _sesion(dispositivo):
    s = requests.Session()
    s.verify = False
    s.cert = identidad()[:2]
    if dispositivo.protocolo == "https" and dispositivo.huella_cert:
        s.mount("https://", _AdaptadorHuella(dispositivo.huella_cert))
    return s


_ERRORES_PREPARAR = {
    400: "El PC de Valida no entendió el pedido (400).",
    403: "En el PC de Valida rechazaron el envío.",
    409: "El PC de Valida está recibiendo otro envío. Probá en un momento.",
    429: "Demasiados intentos seguidos. Esperá un poco y volvé a probar.",
}


def _error_conexion(dispositivo, e):
    if isinstance(e, requests.exceptions.SSLError) and "ingerprint" in str(e):
        return ErrorLocalSend(
            f"{dispositivo.descripcion()} presentó OTRO certificado que el "
            "guardado al emparejarlo.\n\nNo se mandó nada. Si LocalSend se "
            "reinstaló en ese PC, volvé a buscarlo y elegirlo."
        )
    if isinstance(e, requests.exceptions.Timeout):
        return ErrorLocalSend(
            f"{dispositivo.descripcion()} no respondió a tiempo.\n\n"
            "Si nadie aceptó el envío en ese PC, volvé a intentar."
        )
    return ErrorLocalSend(
        f"No se pudo conectar con {dispositivo.descripcion()}.\n\n"
        "Revisá que LocalSend esté abierto en ese PC y que estén en la misma red."
        f"\n\nDetalle: {e}"
    )


def enviar_ots(dispositivo, ots, pin=None, progreso=None, espera_aceptar=ESPERA_ACEPTAR):
    """
    Manda las OT al PC de Valida en un solo envío. 'ots' es una lista de
    (grupo, cliente, ot, ruta_ot) —las tuplas de pendientes()/todas() sirven
    tal cual—. Marca cada OT que llegó completa con '.enviado_valida'.

    Devuelve (ots_enviadas, archivos_enviados, omitidos), con omitidos como
    los nombres que el PC de Valida no quiso recibir.
    """
    if not DISPONIBLE:
        raise ErrorLocalSend("Falta la librería 'requests'.")
    avisar = progreso or (lambda _t: None)

    archivos = {}  # id -> (ruta local, ruta_ot)
    descriptores = {}
    for grupo, cliente, ot, ruta_ot, *_ in ots:
        carpeta = carpeta_destino(grupo, cliente, ot)
        for ruta in archivos_de(ruta_ot):
            id_archivo = f"f{len(archivos) + 1}"
            archivos[id_archivo] = (ruta, ruta_ot)
            descriptores[id_archivo] = _descriptor(
                id_archivo, ruta, f"{carpeta}/{os.path.basename(ruta)}"
            )
    if not archivos:
        raise ErrorLocalSend("Las OT elegidas no tienen archivos para enviar.")

    with _sin_aviso_certificado(), _sesion(dispositivo) as sesion:
        avisar(f"Esperando que acepten en {dispositivo.alias}…")
        params = {"pin": pin} if pin else None
        try:
            r = sesion.post(
                dispositivo.url("/prepare-upload"),
                params=params,
                json={"info": info_propia(), "files": descriptores},
                timeout=(5, espera_aceptar),
            )
        except requests.exceptions.RequestException as e:
            raise _error_conexion(dispositivo, e) from e

        if r.status_code == 401:
            raise PinRequerido(
                "El PC de Valida pide un PIN." if not pin else "El PIN no es correcto."
            )
        nada_que_enviar = r.status_code == 204  # el PC de Valida ya lo tiene
        if nada_que_enviar:
            tokens, sesion_id = {}, ""
        elif r.status_code == 200:
            try:
                cuerpo = r.json()
                sesion_id = cuerpo["sessionId"]
                tokens = cuerpo.get("files") or {}
            except (ValueError, KeyError, TypeError) as e:
                raise ErrorLocalSend("Respuesta inesperada del PC de Valida.") from e
        else:
            raise ErrorLocalSend(
                _ERRORES_PREPARAR.get(
                    r.status_code, f"El PC de Valida respondió con error {r.status_code}."
                )
            )

        enviados = set()
        total = len(tokens)
        for n, (id_archivo, token) in enumerate(tokens.items(), 1):
            if id_archivo not in archivos:
                continue
            ruta, _ruta_ot = archivos[id_archivo]
            avisar(f"Enviando {n} de {total}: {os.path.basename(ruta)}")
            try:
                with open(ruta, "rb") as f:
                    r = sesion.post(
                        dispositivo.url("/upload"),
                        params={"sessionId": sesion_id, "fileId": id_archivo, "token": token},
                        data=f,
                        headers={"Content-Type": "application/octet-stream"},
                        timeout=TIMEOUT_SUBIDA,
                    )
            except requests.exceptions.RequestException as e:
                _cancelar(sesion, dispositivo, sesion_id)
                raise _error_conexion(dispositivo, e) from e
            if r.status_code != 200:
                _cancelar(sesion, dispositivo, sesion_id)
                motivo = {
                    403: "el PC de Valida canceló el envío",
                    409: "el PC de Valida empezó otro envío",
                    422: "el archivo llegó dañado (no coincide su SHA-256)",
                }.get(r.status_code, f"error {r.status_code}")
                raise ErrorLocalSend(
                    f"Se cortó el envío en {os.path.basename(ruta)}: {motivo}.\n\n"
                    f"Llegaron {len(enviados)} de {total} archivos. "
                    "Ninguna OT quedó marcada como enviada."
                )
            enviados.add(id_archivo)

    if nada_que_enviar:
        enviados = set(archivos)
    omitidos = [descriptores[i]["fileName"] for i in archivos if i not in enviados]
    ots_completas = 0
    for _g, _c, _o, ruta_ot, *_ in ots:
        ids = [i for i, (_r, ro) in archivos.items() if ro == ruta_ot]
        if ids and all(i in enviados for i in ids):
            marcar_enviado(ruta_ot)
            ots_completas += 1
    return ots_completas, 0 if nada_que_enviar else len(enviados), omitidos


def _cancelar(sesion, dispositivo, sesion_id):
    try:
        sesion.post(
            dispositivo.url("/cancel"), params={"sessionId": sesion_id}, timeout=TIMEOUT_CONSULTA
        )
    except requests.exceptions.RequestException:
        pass
