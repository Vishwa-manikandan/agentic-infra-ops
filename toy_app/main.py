from fastapi import FastAPI, Response
from prometheus_client import Counter, Histogram, generate_latest
import uvicorn
import logging
import json
import time
import random
import threading
from datetime import datetime

# Configure JSON logging to stdout
logging.basicConfig(level=logging.INFO, format='%(message)s')
logger = logging.getLogger("toy-app")

def log_error(msg):
    """Logs a structured JSON error message."""
    log_entry = {
        "timestamp": datetime.now().isoformat(),
        "level": "ERROR",
        "message": msg,
        "service": "toy-service"
    }
    logger.error(json.dumps(log_entry))


app = FastAPI()

# Metrics
REQUEST_COUNT = Counter("http_requests_total", "Total HTTP Requests", ["method", "endpoint", "status"])
REQUEST_LATENCY = Histogram("http_request_duration_seconds", "Request duration", ["endpoint"])

# State for incident simulation
state = {
    "incident_mode": False,
    "last_toggle": time.time()
}

def simulate_traffic():
    """Generates continuous background traffic to create a signal."""
    while True:
        try:
            # Simulate a request to /work
            # In a real scenario, this would be an external client.
            # We manually increment metrics to simulate this traffic.
            status = "200"
            latency = random.uniform(0.01, 0.1)
            
            if state["incident_mode"]:
                if random.random() < 0.35:
                    status = "500"
                    log_error(f"Simulated internal server error: {random.randint(1000, 9999)}")
                latency = random.uniform(0.5, 2.0)

            REQUEST_COUNT.labels(method="GET", endpoint="/work", status=status).inc()
            REQUEST_LATENCY.labels(endpoint="/work").observe(latency)
            
        except Exception as e:
            print(f"Traffic simulation error: {e}")
        time.sleep(0.5)

def incident_scheduler():
    """Toggles incident mode every ~90 seconds."""
    while True:
        time.sleep(90)
        state["incident_mode"] = not state["incident_mode"]
        mode = "ON" if state["incident_mode"] else "OFF"
        print(f"[{datetime.now()}] Incident mode toggled to: {mode}")

@app.get("/work")
def work(response: Response):
    status = "200"
    latency = random.uniform(0.01, 0.1)
    
    if state["incident_mode"]:
        if random.random() < 0.35:
            status = "500"
            response.status_code = 500
            log_error(f"Request failed during incident: {random.randint(1000, 9999)}")
        latency = random.uniform(0.5, 2.0)
    
    # Simulate latency
    time.sleep(latency)
    
    REQUEST_COUNT.labels(method="GET", endpoint="/work", status=status).inc()
    REQUEST_LATENCY.labels(endpoint="/work").observe(latency)
    
    return {"status": "ok" if status == "200" else "error", "incident_mode": state["incident_mode"]}

@app.get("/metrics")
def metrics():
    return Response(content=generate_latest(), media_type="text/plain; version=0.0.4")

# Start background threads
threading.Thread(target=simulate_traffic, daemon=True).start()
threading.Thread(target=incident_scheduler, daemon=True).start()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
