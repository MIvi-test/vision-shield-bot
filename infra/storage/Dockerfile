FROM golang:1.25-alpine@sha256:1ae0735f00daffa3aaf1363a5184c0d2dc55c78e3db4ec70241cdac97bf84b59 AS build
RUN apk add --no-cache git
ARG COMPONENT
ARG REVISION
WORKDIR /src
RUN git init && git remote add origin "https://github.com/minio/${COMPONENT}.git" && \
    git fetch --depth 1 origin "${REVISION}" && git checkout --detach FETCH_HEAD && \
    test "$(git rev-parse HEAD)" = "${REVISION}" && \
    CGO_ENABLED=0 go build -p 2 -trimpath -o /out/tool .
FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
ARG COMPONENT
COPY --from=build /out/tool /usr/local/bin/${COMPONENT}
