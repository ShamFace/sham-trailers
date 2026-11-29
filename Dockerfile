# SHAM trailer helper - see app/helper.py
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir open_clip_torch pillow numpy "yt-dlp[default]" deno
# the trim model is baked in, so nothing is fetched at start-up
RUN python -c "import open_clip; open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k')"
COPY app /app
WORKDIR /app
ENV DATA=/data PORT=8770 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8770
CMD ["python", "-u", "/app/helper.py"]
