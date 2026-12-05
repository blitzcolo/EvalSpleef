# envlink images: static, CGO-free binaries in scratch final images.
#   docker build --target relay -t envlink/relay:dev envlink/
#   docker build --target agent -t envlink/agent:dev envlink/
# Both targets build for the requested --platform (linux/amd64, linux/arm64).
FROM --platform=$BUILDPLATFORM golang:1.27 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY internal ./internal
ARG TARGETOS=linux TARGETARCH
RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} go build -trimpath -ldflags="-s -w" -o /out/ ./...

FROM scratch AS relay
COPY --from=build /out/envlink-relay /envlink-relay
COPY --from=build /out/envlink-dev /envlink-dev
EXPOSE 8443
ENTRYPOINT ["/envlink-relay"]

FROM scratch AS agent
COPY --from=build /out/env-agent /env-agent
ENTRYPOINT ["/env-agent"]
