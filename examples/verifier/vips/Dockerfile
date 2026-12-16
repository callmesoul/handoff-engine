ARG VIPS_BASE_IMAGE=scratch
FROM ${VIPS_BASE_IMAGE}

COPY smoke.sh /opt/handoff/vips-smoke.sh
ENV VIPS_CONCURRENCY=2
USER 65532:65532
WORKDIR /tmp
RUN ["/bin/sh", "-ec", "command -v vips && command -v vipsheader"]
HEALTHCHECK NONE
ENTRYPOINT ["/bin/sh", "/opt/handoff/vips-smoke.sh"]
CMD []
