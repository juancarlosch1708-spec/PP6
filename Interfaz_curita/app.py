import os
import json
import smtplib
import threading
from email.message import EmailMessage
from urllib import request as urlrequest
from urllib.error import URLError
import certifi
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify
from pymongo import MongoClient
from pymongo.server_api import ServerApi

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))

MONGO_URI = os.environ.get("MONGO_URI")
ALERTA_WEBHOOK_URL = os.environ.get("ALERTA_WEBHOOK_URL")
ALERTA_COOLDOWN_MIN = int(os.environ.get("ALERTA_COOLDOWN_MIN", "30"))
BOTON_COOLDOWN_MIN = int(os.environ.get("BOTON_COOLDOWN_MIN", "5"))

SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASS = os.environ.get("SMTP_PASS")
SMTP_FROM = os.environ.get("SMTP_FROM") or SMTP_USER

client = None
db = None
registros_col = None
alertas_col = None

if MONGO_URI:
    client = MongoClient(
        MONGO_URI,
        server_api=ServerApi("1"),
        tls=True,
        tlsCAFile=certifi.where(),
        serverSelectionTimeoutMS=15000,
    )
    db = client["curita_db"]
    registros_col = db["mediciones"]
    alertas_col = db["alertas_enviadas"]


def evaluar_estado(glucosa, sistolica, diastolica):
    """Evalúa niveles clínicos orientativos para hipertensión y diabetes."""
    alertas = []
    nivel = "normal"

    if glucosa < 70:
        alertas.append("Hipoglucemia detectada (< 70 mg/dL). Consume 15g de carbohidratos rápidos y vuelve a medir en 15 min.")
        nivel = "peligro"
    elif glucosa > 180:
        alertas.append("Hiperglucemia elevada (> 180 mg/dL). Hidrátate con agua y consulta tu pauta médica.")
        nivel = "precaucion" if nivel != "peligro" else nivel

    if sistolica >= 180 or diastolica >= 120:
        alertas.append("Crisis hipertensiva (>= 180/120 mmHg). Busca atención médica inmediata.")
        nivel = "peligro"
    elif sistolica >= 140 or diastolica >= 90:
        alertas.append("Presión arterial alta (>= 140/90 mmHg). Descansa 5 minutos sentado y repite la toma.")
        nivel = "precaucion" if nivel != "peligro" else nivel
    elif sistolica < 90 or diastolica < 60:
        alertas.append("Presión arterial baja (< 90/60 mmHg). Si sientes mareo, recuéstate y eleva las piernas.")
        nivel = "precaucion" if nivel != "peligro" else nivel

    if not alertas:
        mensaje = "¡Excelente! Tus niveles de glucosa y presión arterial están dentro de rangos estables."
    else:
        mensaje = " ".join(alertas)

    return nivel, mensaje


def _enviar_webhook_json(url, payload):
    if not url:
        return False
    data = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=8) as resp:
            return 200 <= resp.status < 300
    except URLError as exc:
        print(f"[ALERTA] Error enviando webhook: {exc}")
        return False


def _enviar_correo_contacto(destinatario, asunto, cuerpo):
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS and destinatario):
        return False
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = SMTP_FROM
    msg["To"] = destinatario
    msg.set_content(cuerpo)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as exc:
        print(f"[ALERTA] Error enviando correo: {exc}")
        return False


def _despachar_notificaciones(payload, contacto_emergencia):
    if ALERTA_WEBHOOK_URL:
        _enviar_webhook_json(ALERTA_WEBHOOK_URL, payload)

    correo_contacto = (contacto_emergencia or {}).get("correo", "").strip()
    if correo_contacto:
        paciente = payload.get("paciente", "Paciente")
        severidad = payload.get("severidad", "ALERTA")
        asunto = f"[{severidad}] Alerta de salud - {paciente}"
        lineas = [
            f"Paciente: {paciente}",
            f"Severidad: {severidad}",
            f"Fecha (UTC): {payload.get('timestamp_utc', '')}",
        ]
        if "mediciones" in payload:
            m = payload["mediciones"]
            lineas.append(f"Glucosa: {m.get('glucosa_mg_dl')} mg/dL")
            lineas.append(f"Presión arterial: {m.get('presion_sistolica_mmhg')}/{m.get('presion_diastolica_mmhg')} mmHg")
        if payload.get("recomendacion"):
            lineas.append(f"Recomendación: {payload['recomendacion']}")
        if payload.get("motivo"):
            lineas.append(f"Motivo: {payload['motivo']}")
        if (contacto_emergencia or {}).get("telefono"):
            lineas.append(f"Teléfono de contacto registrado: {contacto_emergencia['telefono']}")
        _enviar_correo_contacto(correo_contacto, asunto, "\n".join(lineas))


def procesar_alerta_cuidador(
    paciente,
    nivel,
    recomendacion,
    glucosa,
    sistolica,
    diastolica,
    contacto_emergencia=None,
    notificar_en_precaucion=False,
    ahora=None,
):
    """Notifica al contacto de emergencia o cuidador en estado grave o revisión."""
    if nivel == "normal":
        return {"enviada": False, "motivo": "estado_normal"}

    if nivel == "precaucion" and not notificar_en_precaucion:
        return {"enviada": False, "motivo": "precaucion_sin_alerta_inmediata"}

    ahora = ahora or datetime.now(timezone.utc)
    limite = ahora - timedelta(minutes=ALERTA_COOLDOWN_MIN)

    if alertas_col is not None:
        reciente = alertas_col.find_one({
            "paciente": paciente,
            "tipo": {"$ne": "boton_emergencia"},
            "nivel": nivel,
            "timestamp": {"$gte": limite},
        })
        if reciente:
            return {"enviada": False, "motivo": "cooldown_activo"}

    contacto_limpio = contacto_emergencia if isinstance(contacto_emergencia, dict) else {}
    payload = {
        "evento": "alerta_paciente",
        "tipo": "medicion_automatica",
        "severidad": "GRAVE" if nivel == "peligro" else "REVISION",
        "nivel": nivel,
        "paciente": paciente,
        "contacto_emergencia": contacto_limpio,
        "mediciones": {
            "glucosa_mg_dl": glucosa,
            "presion_sistolica_mmhg": sistolica,
            "presion_diastolica_mmhg": diastolica,
        },
        "recomendacion": recomendacion,
        "timestamp_utc": ahora.isoformat(),
    }

    threading.Thread(
        target=_despachar_notificaciones,
        args=(payload, contacto_limpio),
        daemon=True,
    ).start()

    if alertas_col is not None:
        alertas_col.insert_one({
            "paciente": paciente,
            "tipo": "medicion_automatica",
            "nivel": nivel,
            "contacto_emergencia": contacto_limpio,
            "payload": payload,
            "timestamp": ahora,
        })

    return {"enviada": True, "motivo": "alerta_programada"}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/registrar", methods=["POST"])
def registrar_medicion():
    if registros_col is None:
        return jsonify({"error": "Base de datos no configurada. Revisa MONGO_URI en Render."}), 500

    data = request.get_json() or {}
    try:
        paciente = (data.get("paciente") or "Paciente").strip() or "Paciente"
        glucosa = float(data.get("glucosa"))
        sistolica = int(data.get("sistolica"))
        diastolica = int(data.get("diastolica"))
        notas = (data.get("notas") or "").strip()
        contacto_emergencia = data.get("contacto_emergencia")
        notificar_en_precaucion = bool(data.get("notificar_en_precaucion", False))
    except (TypeError, ValueError):
        return jsonify({"error": "Por favor ingresa valores numéricos válidos."}), 400

    nivel, recomendacion = evaluar_estado(glucosa, sistolica, diastolica)
    ahora = datetime.now(timezone.utc)

    documento = {
        "paciente": paciente,
        "glucosa": glucosa,
        "sistolica": sistolica,
        "diastolica": diastolica,
        "notas": notas,
        "nivel": nivel,
        "recomendacion": recomendacion,
        "fecha": ahora.strftime("%Y-%m-%d %H:%M"),
        "timestamp": ahora,
    }

    registros_col.insert_one(documento)

    alerta_resultado = procesar_alerta_cuidador(
        paciente=paciente,
        nivel=nivel,
        recomendacion=recomendacion,
        glucosa=glucosa,
        sistolica=sistolica,
        diastolica=diastolica,
        contacto_emergencia=contacto_emergencia,
        notificar_en_precaucion=notificar_en_precaucion,
        ahora=ahora,
    )

    return jsonify({
        "status": "ok",
        "nivel": nivel,
        "recomendacion": recomendacion,
        "alerta_cuidador": alerta_resultado,
    })


@app.route("/api/alerta-emergencia", methods=["POST"])
def alerta_emergencia_manual():
    data = request.get_json() or {}
    paciente = (data.get("paciente") or "Paciente").strip() or "Paciente"
    motivo = (data.get("motivo") or "El paciente presionó el botón de ayuda de emergencia.").strip()
    contacto_emergencia = data.get("contacto_emergencia")
    contacto_limpio = contacto_emergencia if isinstance(contacto_emergencia, dict) else {}

    ahora = datetime.now(timezone.utc)
    limite = ahora - timedelta(minutes=BOTON_COOLDOWN_MIN)

    if alertas_col is not None:
        reciente = alertas_col.find_one({
            "paciente": paciente,
            "tipo": "boton_emergencia",
            "timestamp": {"$gte": limite},
        })
        if reciente:
            return jsonify({
                "status": "cooldown",
                "enviada": False,
                "mensaje": f"Ya se envió una alerta manual reciente. Espera {BOTON_COOLDOWN_MIN} min antes de reenviar.",
            }), 200

    payload = {
        "evento": "boton_emergencia_paciente",
        "severidad": "URGENTE",
        "tipo": "boton_emergencia",
        "paciente": paciente,
        "contacto_emergencia": contacto_limpio,
        "motivo": motivo,
        "timestamp_utc": ahora.isoformat(),
    }

    threading.Thread(
        target=_despachar_notificaciones,
        args=(payload, contacto_limpio),
        daemon=True,
    ).start()

    if alertas_col is not None:
        alertas_col.insert_one({
            "paciente": paciente,
            "tipo": "boton_emergencia",
            "nivel": "peligro",
            "contacto_emergencia": contacto_limpio,
            "payload": payload,
            "timestamp": ahora,
        })

    return jsonify({
        "status": "ok",
        "enviada": True,
        "mensaje": "Alerta de emergencia enviada a tu contacto o cuidador.",
    })


@app.route("/api/dashboard", methods=["GET"])
def obtener_dashboard():
    if registros_col is None:
        return jsonify({"registros": [], "promedios": {"glucosa": 0, "sistolica": 0, "diastolica": 0}, "total": 0})

    try:
        cursor = registros_col.find({}, {"_id": 0, "timestamp": 0}).sort("timestamp", -1).limit(15)
        ultimos = list(cursor)[::-1]

        total = registros_col.count_documents({})
        if total > 0:
            pipeline = [
                {
                    "$group": {
                        "_id": None,
                        "avg_glucosa": {"$avg": "$glucosa"},
                        "avg_sistolica": {"$avg": "$sistolica"},
                        "avg_diastolica": {"$avg": "$diastolica"},
                    }
                }
            ]
            agg = list(registros_col.aggregate(pipeline))[0]
            promedios = {
                "glucosa": round(agg["avg_glucosa"], 1),
                "sistolica": round(agg["avg_sistolica"], 1),
                "diastolica": round(agg["avg_diastolica"], 1),
            }
        else:
            promedios = {"glucosa": 0, "sistolica": 0, "diastolica": 0}

        return jsonify({
            "registros": ultimos,
            "promedios": promedios,
            "total": total,
        })
    except Exception as e:
        return jsonify({
            "registros": [],
            "promedios": {"glucosa": 0, "sistolica": 0, "diastolica": 0},
            "total": 0,
            "error": str(e),
        }), 200


@app.route("/api/simular", methods=["POST"])
def simular_glucosa():
    """
    Modelo compartimental continuo (EDO resuelta por método de Euler)
    inspirado en el Modelo Mínimo de Bergman para dinámica Glucosa-Insulina:
      dG/dt = -p1*(G - Gb) - X*G + D(t)
      dX/dt = -p2*X + p3*(I(t) - Ib)
    """
    data = request.get_json() or {}
    g0 = float(data.get("glucosa_inicial", 110))
    carbohidratos = float(data.get("carbohidratos", 45))   # gramos de CHO
    sensibilidad = float(data.get("sensibilidad", 1.0))     # factor 0.5 (resistencia) a 1.5 (alta)
    actividad = float(data.get("actividad", 0))             # minutos de caminata/ejercicio

    # Parámetros fisiológicos del modelo compartimental
    gb = 95.0                                # Glucosa basal objetivo (mg/dL)
    p1 = 0.012 + (actividad * 0.00025)       # Tasa de captación independiente de insulina + ejercicio
    p2 = 0.025                               # Tasa de decaimiento de acción de insulina
    p3 = 0.00045 * sensibilidad              # Sensibilidad a la insulina efectiva

    g = g0
    x = 0.0
    dt = 5.0  # Paso de integración: 5 minutos
    tiempos = []
    valores_glucosa = []
    valores_basal = []

    for minuto in range(0, 245, int(dt)):
        tiempos.append(f"{minuto} min")
        valores_glucosa.append(round(g, 1))
        valores_basal.append(gb)

        # Función de absorción intestinal gamma/exponencial D(t) tras ingesta en t=0
        absorcion = (carbohidratos * 0.09) * (minuto / 35.0) * (2.71828 ** (1 - (minuto / 35.0))) if minuto > 0 else 0.0

        # Respuesta insulínica proporcional a hiperglucemia
        exceso_g = max(0.0, g - gb)
        dg_dt = -p1 * (g - gb) - (x * g) + absorcion
        dx_dt = -p2 * x + p3 * exceso_g

        g = max(55.0, g + dg_dt * dt)
        x = max(0.0, x + dx_dt * dt)

    pico_max = max(valores_glucosa)
    final_4h = valores_glucosa[-1]

    return jsonify({
        "tiempos": tiempos,
        "glucosa": valores_glucosa,
        "basal": valores_basal,
        "pico_max": pico_max,
        "final_4h": final_4h,
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
