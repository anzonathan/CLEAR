# CLEAR Django Backend Dockerfile
FROM python:3.12-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Set work directory
WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Commit id for improvement-cycle records (Coolify passes SOURCE_COMMIT when enabled;
# without it cycles are still told apart by a hash of the vision code).
ARG SOURCE_COMMIT=
ENV CLEAR_COMMIT=${SOURCE_COMMIT}

# Copy project
COPY . .

# Bake the pose model into the image (stroke analysis), so production never downloads it at run time
RUN mkdir -p /app/models && cd /app/models \
    && python -c "import os, shutil; from ultralytics import YOLO; m = YOLO('yolov8n-pose.pt'); src = getattr(m, 'ckpt_path', None) or 'yolov8n-pose.pt'; os.path.abspath(src) != os.path.abspath('yolov8n-pose.pt') and shutil.copy(src, 'yolov8n-pose.pt')" \
    && test -f /app/models/yolov8n-pose.pt

# Collect static files
RUN python manage.py collectstatic --noinput || true

# Create directories
RUN mkdir -p /app/media /app/staticfiles

# Copy and set entrypoint
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Expose port
EXPOSE 8000

# Run entrypoint (migrations + seed + daphne)
ENTRYPOINT ["/entrypoint.sh"]
