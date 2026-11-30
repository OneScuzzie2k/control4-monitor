FROM python:3.13-alpine
RUN apk add --no-cache iputils \
    && pip install --no-cache-dir paho-mqtt==2.1.0 paramiko==5.1.0 pyControl4==2.0.1
WORKDIR /app
COPY app/ /app/
ENV PYTHONUNBUFFERED=1
CMD ["python", "main.py"]
