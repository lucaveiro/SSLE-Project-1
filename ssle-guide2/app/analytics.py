"""Analytics Service: transforma dados em informação (média, min, max, anomalias).

Projeto 2 — Mecanismo de tolerância: Anomaly Detection and Correction.
  - Deteção: z-score robusto (mediana + MAD), não contaminável por valores extremos.
  - Correção: média calculada só sobre leituras limpas (average_raw mantida para comparação).
  - Quarentena: device_id com >= QUARANTINE_RATIO de leituras anómalas é excluído
    por inteiro e registado em log ([QUARANTINE]) para correlação no Wazuh.
"""
import os
import statistics

import requests
from flask import Flask, jsonify, request

from common import BIND_HOST, service_url, discover, make_instance_id, register_service

SERVICE_NAME = "analytics-service"
PORT = int(os.getenv("PORT", 5003))
ANOMALY_THRESHOLD = 28.0

# Parâmetros do mecanismo de tolerância (configuráveis por variável de ambiente)
MAD_K = float(os.getenv("MAD_K", 3.5))                       # limiar de Iglewicz & Hoaglin
MAD_FLOOR = float(os.getenv("MAD_FLOOR", 0.5))               # °C, evita divisão por ~0
QUARANTINE_RATIO = float(os.getenv("QUARANTINE_RATIO", 0.5)) # fração de leituras anómalas
MIN_SAMPLES = int(os.getenv("MIN_SAMPLES", 3))               # leituras mínimas por device

INSTANCE_ID = make_instance_id(SERVICE_NAME, PORT)

app = Flask(__name__)


def get_limit():
    """Limite validado: 1..1000 (fecha também o CWE-770 do limit=-1 do Projeto 1)."""
    limit = request.args.get("limit", 100, type=int)
    return max(1, min(limit, 1000))


def fetch_readings(limit):
    storage_url = discover("storage-service")
    if not storage_url:
        return None
    try:
        r = requests.get(f"{storage_url}/temperatures", params={"limit": limit}, timeout=3)
        return r.json() if r.ok else None
    except requests.RequestException:
        return None


def robust_filter(readings):
    """Devolve (leituras_limpas, nº_suspeitas, devices_em_quarentena, mediana)."""
    temps = [r["temperature"] for r in readings]
    med = statistics.median(temps)
    mad = max(statistics.median([abs(t - med) for t in temps]), MAD_FLOOR)

    # z-score robusto: 0.6745 * |x - mediana| / MAD
    flags = [0.6745 * abs(r["temperature"] - med) / mad > MAD_K for r in readings]

    per_dev = {}
    for r, bad in zip(readings, flags):
        tot, nbad = per_dev.get(r["device_id"], (0, 0))
        per_dev[r["device_id"]] = (tot + 1, nbad + bad)

    quarantined = sorted(d for d, (tot, nbad) in per_dev.items()
                         if tot >= MIN_SAMPLES and nbad / tot >= QUARANTINE_RATIO)
    for d in quarantined:
        print(f"[QUARANTINE] device_id={d} instance={INSTANCE_ID}", flush=True)

    clean = [r for r, bad in zip(readings, flags)
             if not bad and r["device_id"] not in quarantined]
    return clean, sum(flags), quarantined, med


@app.get("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.get("/average")
def average_temp():
    readings = fetch_readings(get_limit())
    if readings is None:
        return jsonify({"error": "storage-service unavailable"}), 503
    if not readings:
        return jsonify({"average_temperature": None, "count": 0})

    raw = [r["temperature"] for r in readings]
    clean, n_suspect, quarantined, med = robust_filter(readings)
    temps = [r["temperature"] for r in clean] or [med]

    return jsonify({
        "average_temperature": round(sum(temps) / len(temps), 2),  # valor corrigido
        "average_raw": round(sum(raw) / len(raw), 2),              # sem correção (comparação)
        "median": round(med, 2),
        # min/max continuam a ser os valores BRUTOS: o poller do Projeto 1
        # (regra Wazuh 100300) deteta a fraude a partir do "max" do /average
        "min": min(raw),
        "max": max(raw),
        "count": len(readings),
        "used": len(clean),
        "suspect_readings": n_suspect,
        "quarantined_devices": quarantined,
    })


@app.get("/anomalies")
def anomalies():
    readings = fetch_readings(get_limit())
    if readings is None:
        return jsonify({"error": "storage-service unavailable"}), 503
    return jsonify([r for r in readings if r["temperature"] > ANOMALY_THRESHOLD])


if __name__ == "__main__":
    register_service(SERVICE_NAME, service_url(PORT), INSTANCE_ID)
    app.run(host=BIND_HOST, port=PORT)