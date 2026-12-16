FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY grabber.py settings.json test_grabber.py render_web.py ./
RUN python -m unittest -v test_grabber && python -m compileall -q grabber.py render_web.py
CMD ["python","-u","render_web.py"]
