# syntax=docker/dockerfile:1
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS python

FROM python AS graphviz

WORKDIR /src

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    bison flex g++ make pkg-config xz-utils libcairo2-dev libexpat1-dev libpango1.0-dev zlib1g-dev

ADD --checksum=sha256:9780938f03659e2effbbfbbaec94940108e794199b73196fa339ca911890e8c9 \
    https://gitlab.com/api/v4/projects/4207231/packages/generic/graphviz-releases/16.1.2/graphviz-16.1.2.tar.xz \
    graphviz.tar.xz

RUN tar -xJf graphviz.tar.xz --strip-components=1 \
    && ./configure --prefix=/opt/graphviz --disable-static --disable-swig --disable-tcl \
    --without-x --without-gtk --without-qt --without-smyrna \
    && make -j"$(nproc)" \
    && make install \
    && rm -rf /opt/graphviz/include /opt/graphviz/share /opt/graphviz/lib/pkgconfig

FROM python AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    curl fontconfig fonts-liberation libcairo2 libexpat1 libpango-1.0-0 libpangocairo-1.0-0 zlib1g \
    && find /usr/share/fonts /usr/local/share/fonts -type d -exec touch -d @0 {} + \
    && fc-cache -f

COPY --link --from=graphviz /opt/graphviz /opt/graphviz

RUN echo /opt/graphviz/lib > /etc/ld.so.conf.d/graphviz.conf \
    && ldconfig \
    && /opt/graphviz/bin/dot -c \
    && useradd --system --no-create-home --shell /usr/sbin/nologin graphviz \
    && mkdir /renders \
    && chown graphviz /renders

RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    pip install --root-user-action=ignore -r /tmp/requirements.txt

LABEL org.opencontainers.image.source="https://github.com/Edgaras0x4E/graphviz-render"

COPY --link server.py tests.py ./

USER graphviz

EXPOSE 8000

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--lifespan", "off", "--timeout-graceful-shutdown", "5"]
