# The specs and the application under test of one commit as an ordinary OCI
# image, so a spec Job mounts them read-only as an image volume and names
# them by digest (ADR 7): the bytes that ran are the bytes the digest names.
# Built the way the models are (models/Dockerfile, scripts/models.sh): from
# scratch, timestamps rewritten, modes normalized by scripts/specs.sh.
FROM scratch
COPY . /
