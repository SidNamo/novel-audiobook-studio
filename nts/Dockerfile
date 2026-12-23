# Web API + text worker (S0–S5, S9). CPU only.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DATA_DIR=/data
# INSTALL_FFMPEG=0 exists only for restricted build sandboxes; production images must install FFmpeg (S9 needs it).
ARG INSTALL_FFMPEG=1
RUN if [ "$INSTALL_FFMPEG" = "1" ]; then apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*; fi
# OCR for PDF / image-ZIP uploads (TASK-088): Tesseract with script detection (osd), English and Korean. Other
# languages are downloaded on first use into data/ocr/tessdata. INSTALL_OCR=0 only for restricted build sandboxes.
ARG INSTALL_OCR=1
RUN if [ "$INSTALL_OCR" = "1" ]; then apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-osd tesseract-ocr-eng tesseract-ocr-kor \
 && rm -rf /var/lib/apt/lists/*; fi
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
EXPOSE 8000
# Compose publishes this port on all host interfaces as .env WEB_PORT (default 8000).
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-ping-interval", "20", "--ws-ping-timeout", "20"]
