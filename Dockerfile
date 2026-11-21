FROM python:3.11-slim

WORKDIR /app

# Install lightweight live-demo dependencies
COPY demo_app/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy demo application & CI eval report (for /api/metrics showcase)
COPY demo_app/ ./demo_app/
COPY eval/ ./eval/

# Default port 7860 works out of the box on Hugging Face Spaces;
# Render/Railway override via $PORT automatically.
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "uvicorn demo_app.server:app --host 0.0.0.0 --port ${PORT:-7860}"]
