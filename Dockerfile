# Solo el binario estático de ffmpeg: el diferido y las grabaciones copian a HLS; la ventana reducida usa su libx264.
FROM mwader/static-ffmpeg:9.0.2 AS ffmpeg

FROM python:3.15.2-alpine AS app
ARG ONDA_VERSION=dev
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ONDA_VERSION=${ONDA_VERSION}
COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
# Los volúmenes nacen con el dueño de la carpeta de la imagen: sin esto serían de root y el diferido daría 500.
RUN mkdir -p /var/onda/timeshift /var/onda/grabaciones /var/onda/organizador && chown -R 1000:1000 /var/onda
WORKDIR /app
COPY server.py ajustes.py dispatcharr.py acceso.py directo.py fuentes.py grabar.py panel.py informe.py remoto.py \
     admin.py creadores.py timeshift.py reducido.py grabaciones.py mando.py reglas.py organizador.py origenes.py clasificar.py numeracion.py plantilla_movistar.py ./
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/onda/v1/health || exit 1
CMD ["python", "server.py"]

# Si un test falla, la imagen no se construye.
FROM app AS test
COPY test_server.py test_timeshift.py test_reducido.py test_grabaciones.py test_mando.py test_reglas.py test_organizador.py test_origenes.py \
     test_clasificar.py test_admin.py test_numeracion.py test_creadores.py test_arquitectura.py ./
RUN python test_server.py && python test_timeshift.py && python test_reducido.py && python test_grabaciones.py && python test_mando.py && python test_reglas.py \
    && python test_organizador.py && python test_origenes.py && python test_clasificar.py && python test_admin.py && python test_numeracion.py && python test_creadores.py && python test_arquitectura.py \
    && touch /tmp/probada

FROM app
# BuildKit solo construye las etapas de las que depende la final: esta copia obliga a pasar los tests.
COPY --from=test /tmp/probada /tmp/probada
