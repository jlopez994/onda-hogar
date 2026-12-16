# Solo el binario estático de ffmpeg: el diferido y las grabaciones copian a HLS; la ventana reducida usa su libx264.
FROM mwader/static-ffmpeg:9.0.2 AS ffmpeg

FROM python:3.15.2-alpine AS app
ARG ONDA_VERSION=dev
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ONDA_VERSION=${ONDA_VERSION}
COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
# Los volúmenes nacen con el dueño de la carpeta de la imagen: sin esto serían de root y el diferido daría 500.
RUN mkdir -p /var/onda/timeshift /var/onda/grabaciones /var/onda/organizador && chown -R 1000:1000 /var/onda
WORKDIR /app
COPY server.py ./
COPY onda ./onda
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/onda/v1/health || exit 1
CMD ["python", "server.py"]

# Si un test falla, la imagen no se construye.
FROM app AS test
COPY tests ./tests
RUN for t in tests/test_*.py; do echo "== $t" && python "$t" || exit 1; done && touch /tmp/probada

FROM app
# BuildKit solo construye las etapas de las que depende la final: esta copia obliga a pasar los tests.
COPY --from=test /tmp/probada /tmp/probada
