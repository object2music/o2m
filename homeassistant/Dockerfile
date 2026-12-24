FROM python:3.13-alpine
RUN pip install --no-cache-dir "paho-mqtt>=2,<3"
COPY o2m_mqtt.py /o2m_mqtt.py
USER nobody
CMD ["python", "-u", "/o2m_mqtt.py"]
