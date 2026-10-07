FROM golang:alpine AS builder
WORKDIR /app
COPY go.mod ./
COPY main.go ./
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o moodle-ai-import main.go

FROM alpine:3.20
RUN apk add --no-cache poppler-utils ca-certificates
WORKDIR /app
COPY --from=builder /app/moodle-ai-import /app/moodle-ai-import
EXPOSE 8000
CMD ["/app/moodle-ai-import"]
