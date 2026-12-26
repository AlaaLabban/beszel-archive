# Beszel hub, archive fork: upstream v0.19.0 + beszel-archive.patch
# (longer 1m / 20m / 480m retention; adds detail, 90d / 1y / all chart ranges).
# Upstream's dockerfile_hub expects a pre-built site; this one builds it too.

FROM oven/bun:1-alpine AS site
WORKDIR /app/internal/site
COPY internal/site/package.json internal/site/bun.lock ./
RUN bun install
COPY internal/site ./
RUN bun run build

FROM golang:alpine AS builder
WORKDIR /app
COPY go.mod go.sum ./
RUN go mod download
COPY . ./
COPY --from=site /app/internal/site/dist ./internal/site/dist
RUN apk add --no-cache ca-certificates && update-ca-certificates
RUN CGO_ENABLED=0 GOGC=75 go build -ldflags "-w -s" -o /beszel ./internal/cmd/hub

FROM scratch
COPY --from=builder /beszel /
COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
VOLUME ["/beszel_data"]
EXPOSE 8090
ENTRYPOINT [ "/beszel" ]
CMD ["serve", "--http=0.0.0.0:8090"]
