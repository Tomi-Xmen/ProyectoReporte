"""
Enviar OT y guías al PC de Valida por LocalSend (la lógica está en
nucleo/localsend.py). En el PC de Valida tiene que estar LocalSend abierto.
"""

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QTableWidgetItem,
    QVBoxLayout,
)

from ...nucleo import localsend
from .. import avisos
from ..tareas import con_espera
from ..widgets import Tarjeta, agregar_fila, boton, etiqueta, fila_botones, tabla

_COL_MARCA = 0

AYUDA = (
    "En el PC de Valida tiene que estar LocalSend abierto y en la misma red. "
    "Cada OT llega a su carpeta dentro de la carpeta de descargas de LocalSend. "
    "Para no tener que aceptar cada envío allá: LocalSend → Ajustes → "
    "«Guardado rápido» (o «Guardado rápido para favoritos», marcando esta PC "
    "como favorita)."
)


def _fecha(iso):
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError):
        return "—"


class DialogoEnviarValida(QDialog):
    def __init__(self, padre):
        super().__init__(padre)
        self.setWindowTitle("Enviar a Valida")
        self.resize(900, 620)
        self.dispositivo = localsend.cargar_dispositivo()
        self.filas = []
        self.enviados = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(etiqueta("📤 Enviar a Valida por LocalSend", "titulo-dialogo"))
        layout.addWidget(etiqueta(AYUDA, "subtitulo", ajustar=True))

        self.tarjeta_pc = Tarjeta()
        self.lbl_pc = etiqueta("", ajustar=True)
        self.tarjeta_pc.cuerpo.addWidget(self.lbl_pc)
        fila_pc = QHBoxLayout()
        fila_pc.addWidget(boton("🔍 Buscar PC", self._buscar, variante="ot"))
        fila_pc.addWidget(boton("⌨️ Ingresar IP", self._ingresar_ip, variante="fantasma"))
        self.btn_olvidar = boton("Olvidar", self._olvidar, variante="fantasma")
        fila_pc.addWidget(self.btn_olvidar)
        fila_pc.addStretch(1)
        self.tarjeta_pc.cuerpo.addLayout(fila_pc)
        layout.addWidget(self.tarjeta_pc)

        self.chk_todas = QCheckBox("Mostrar también las ya enviadas a Valida")
        self.chk_todas.toggled.connect(self._cargar)
        layout.addWidget(self.chk_todas)

        self.tabla = tabla(
            [("", 34), ("Movimiento", 110), ("Cliente", None), ("OT / Guía", 130),
             ("Estado", 90), ("Enviada a Valida", 150)],
            estirar=2,
        )
        layout.addWidget(self.tabla, 1)

        layout.addLayout(
            fila_botones(
                boton("☑️ Marcar / desmarcar todas", self._alternar, variante="fantasma"),
                boton("📤 Enviar marcadas", self._enviar, variante="envio"),
                boton("Cerrar", self.reject),
            )
        )
        self._mostrar_pc()
        self._cargar()

    # --- PC de Valida -----------------------------------------------------

    def _mostrar_pc(self):
        if self.dispositivo:
            self.tarjeta_pc.fijar_estado("ok")
            self.lbl_pc.setText(f"🖥️ PC de Valida: {self.dispositivo.descripcion()}")
        else:
            self.tarjeta_pc.fijar_estado("aviso")
            self.lbl_pc.setText(
                "⚠️ Todavía no se eligió el PC de Valida. Abrí LocalSend allá y "
                "tocá «Buscar PC»."
            )
        self.btn_olvidar.setVisible(bool(self.dispositivo))

    def _emparejar(self, candidato):
        try:
            self.dispositivo = con_espera(
                self, "Conectando…", f"🔗 Conectando con {candidato.descripcion()}",
                localsend.emparejar, candidato,
            )
        except localsend.ErrorLocalSend as e:
            avisos.error(self, "No se pudo conectar", str(e))
            return
        self._mostrar_pc()

    def _buscar(self):
        try:
            encontrados = con_espera(
                self, "Buscando…", "🔍 Buscando equipos con LocalSend en la red",
                localsend.buscar_dispositivos,
                detalle="Tarda unos segundos.",
            )
        except localsend.ErrorLocalSend as e:
            avisos.error(self, "No se pudo buscar", str(e))
            return
        if not encontrados:
            avisos.aviso(
                self,
                "No se encontró ningún equipo",
                "Nadie respondió en la red.\n\n"
                "• Revisá que LocalSend esté ABIERTO en el PC de Valida.\n"
                "• Las dos PC tienen que estar en la misma red.\n"
                "• Si la red bloquea la búsqueda, usá «Ingresar IP» con la IP "
                "que muestra LocalSend allá (abajo de su nombre, en «Recibir»).",
            )
            return
        nombres = [d.descripcion() for d in encontrados]
        elegido, ok = QInputDialog.getItem(
            self, "Elegir PC de Valida", "Equipos con LocalSend abierto:", nombres, 0, False
        )
        if ok and elegido:
            self._emparejar(encontrados[nombres.index(elegido)])

    def _ingresar_ip(self):
        ip, ok = QInputDialog.getText(
            self, "Ingresar IP", "IP del PC de Valida (la muestra LocalSend allá):",
            QLineEdit.EchoMode.Normal, self.dispositivo.ip if self.dispositivo else "",
        )
        ip = (ip or "").strip()
        if ok and ip:
            self._emparejar(localsend.Dispositivo(alias=ip, ip=ip))

    def _olvidar(self):
        if avisos.confirmar(
            self, "Olvidar PC", f"¿Olvidar {self.dispositivo.descripcion()}?"
        ):
            localsend.olvidar_dispositivo()
            self.dispositivo = None
            self._mostrar_pc()

    # --- OT -------------------------------------------------------------------

    def _cargar(self, *_):
        if self.chk_todas.isChecked():
            self.filas = localsend.todas()
        else:
            self.filas = [(*p, None) for p in localsend.pendientes()]
        self.tabla.setRowCount(0)
        for grupo, cliente, ot, _ruta, abierta, enviada in self.filas:
            fila = agregar_fila(
                self.tabla,
                ("", "Entrega" if grupo == "ENTREGA" else "Retiro",
                 cliente.replace("_", " "), ot, "Abierta" if abierta else "Cerrada",
                 _fecha(enviada)),
            )
            marca = QTableWidgetItem()
            marca.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            marca.setCheckState(Qt.CheckState.Unchecked if enviada else Qt.CheckState.Checked)
            self.tabla.setItem(fila, _COL_MARCA, marca)

    def _marcadas(self):
        return [
            self.filas[f]
            for f in range(self.tabla.rowCount())
            if self.tabla.item(f, _COL_MARCA).checkState() == Qt.CheckState.Checked
        ]

    def _alternar(self):
        todas = len(self._marcadas()) == self.tabla.rowCount()
        estado = Qt.CheckState.Unchecked if todas else Qt.CheckState.Checked
        for f in range(self.tabla.rowCount()):
            self.tabla.item(f, _COL_MARCA).setCheckState(estado)

    def _enviar(self):
        ots = self._marcadas()
        if not ots:
            avisos.info(self, "Nada marcado", "Marcá al menos una OT o guía.")
            return
        if not self.dispositivo:
            avisos.aviso(
                self, "Falta el PC de Valida",
                "Primero elegí el PC de Valida con «Buscar PC» o «Ingresar IP».",
            )
            return
        archivos = sum(len(localsend.archivos_de(o[3])) for o in ots)
        abiertas = sum(1 for o in ots if o[4])
        aviso_abiertas = (
            f"\n\n⚠️ {abiertas} siguen ABIERTAS: van tal como están y vuelven a "
            "quedar pendientes si les agregás equipos."
            if abiertas else ""
        )
        if not avisos.confirmar(
            self,
            "Confirmar envío",
            f"¿Enviar {len(ots)} OT/guía(s) ({archivos} archivos) a "
            f"{self.dispositivo.descripcion()}?\n\n"
            f"Si allá no está el «Guardado rápido», alguien tiene que aceptar el "
            f"envío en LocalSend.{aviso_abiertas}",
        ):
            return

        pin = None
        while True:
            try:
                n_ots, n_archivos, omitidos = con_espera(
                    self, "Enviando…", f"📤 Enviando a {self.dispositivo.alias}",
                    localsend.enviar_ots, self.dispositivo, ots, pin,
                    detalle="Conectando…", con_progreso=True,
                )
                break
            except localsend.PinRequerido as e:
                pin, ok = QInputDialog.getText(
                    self, "PIN de LocalSend", f"{e}\n\nPIN configurado en el PC de Valida:",
                    QLineEdit.EchoMode.Password,
                )
                if not ok or not pin:
                    return
            except localsend.ErrorLocalSend as e:
                avisos.error(self, "No se pudo enviar", str(e))
                self._cargar()
                return

        self.enviados += n_ots
        if omitidos:
            avisos.aviso(
                self,
                "Envío incompleto",
                f"Llegaron {n_archivos} archivo(s), pero en el PC de Valida no "
                f"aceptaron {len(omitidos)}. Las OT incompletas siguen pendientes.",
                detalle="\n".join(omitidos),
            )
        else:
            avisos.info(
                self, "✅ Enviado",
                f"{n_ots} OT/guía(s) llegaron a {self.dispositivo.alias}.",
            )
        self._cargar()


def abrir(ventana):
    if not localsend.DISPONIBLE:
        avisos.error(
            ventana, "Falta dependencia",
            "El envío por LocalSend necesita la librería 'requests'.\n\n"
            "Instalala con:  pip install requests",
        )
        return False
    dlg = DialogoEnviarValida(ventana)
    dlg.exec()
    return dlg.enviados > 0
