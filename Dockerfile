FROM python:3.12-slim
WORKDIR /app
ENV PIP_DEFAULT_TIMEOUT=100 PIP_RETRIES=10
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir ultralytics opencv-python-headless requests
# ultralytics pulls in the GUI build of OpenCV, which needs desktop libraries; keep only the headless one
RUN pip uninstall -y opencv-python && pip install --no-cache-dir --force-reinstall --no-deps opencv-python-headless
COPY gatewatch ./gatewatch
COPY scripts ./scripts
RUN python -c "from ultralytics import YOLO; YOLO('yolov8n.pt')"
CMD ["python", "-m", "gatewatch.main"]
