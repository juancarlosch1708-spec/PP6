import os
from datetime import datetime, timezone
from flask import Flask, render_template, request, jsonify
from pymongo import MongoClient
from pymongo.server_api import ServerApi

app = Flask(__name__)

# Configuración de MongoDB Atlas mediante variable de entorno en Render
MONGO_URI = os.environ.get("MONGO_URI")

client = None
db = None
registros_col = None

if MONGO_URI:
    client = MongoClient(MONGO_URI, server_api=ServerApi('1'))
    db = client["curita_db"]
    registros_col = db["mediciones"]

def evaluar_estado(glucosa, sistolica, diastolica):
    """Evalúa niveles clínicos orientativos para hipertensión y diabetes."""
    alertas = []
    nivel = "normal"

    # Evaluación de Glucosa (mg/dL)
    if glucosa < 70:
        alertas.append("Hipoglucemia detectada (< 70 mg/dL). Consume 15g de carbohidratos rápidos y vuelve a medir en 15 min.")
        nivel = "peligro"
    elif glucosa > 180:
        alertas.append("Hiperglucemia elevada (> 180 mg/dL). Hidrátate con agua y consulta tu pauta médica.")
        nivel = "precaucion" if nivel != "peligro" else nivel

    # Evaluación de Presión Arterial (mmHg)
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

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/registrar", methods=["POST"])
def registrar_medicion():
    if registros_col is None:
        return jsonify({"error": "Base de datos no configurada. Revisa MONGO_URI en Render."}), 500

    data = request.get_json()
    try:
        paciente = data.get("paciente", "Paciente").strip() or "Paciente"
        glucosa = float(data.get("glucosa"))
        sistolica = int(data.get("sistolica"))
        diastolica = int(data.get("diastolica"))
        notas = data.get("notas", "").strip()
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
        "timestamp": ahora
    }

    registros_col.insert_one(documento)

    return jsonify({
        "status": "ok",
        "nivel": nivel,
        "recomendacion": recomendacion
    })

@app.route("/api/dashboard", methods=["GET"])
def obtener_dashboard():
    if registros_col is None:
        return jsonify({"registros": [], "promedios": {"glucosa": 0, "sistolica": 0, "diastolica": 0}, "total": 0})

    # Obtener los últimos 15 registros ordenados cronológicamente para las gráficas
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
                    "avg_diastolica": {"$avg": "$diastolica"}
                }
            }
        ]
        agg = list(registros_col.aggregate(pipeline))[0]
        promedios = {
            "glucosa": round(agg["avg_glucosa"], 1),
            "sistolica": round(agg["avg_sistolica"], 1),
            "diastolica": round(agg["avg_diastolica"], 1)
        }
    else:
        promedios = {"glucosa": 0, "sistolica": 0, "diastolica": 0}

    return jsonify({
        "registros": ultimos,
        "promedios": promedios,
        "total": total
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)