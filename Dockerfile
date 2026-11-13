# syntax=docker/dockerfile:1
FROM golang:1.27-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /vupload ./cmd/vupload

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /vupload /vupload
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=4s --start-period=10s --retries=3 CMD ["/vupload", "healthcheck"]
ENTRYPOINT ["/vupload"]
CMD ["serve"]
